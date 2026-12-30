#include "server/io_thread.h"

#include <fcntl.h>
#include <unistd.h>

#include <array>
#include <cerrno>
#include <cstdint>
#include <memory>
#include <mutex>
#include <span>
#include <string>
#include <string_view>
#include <system_error>
#include <thread>
#include <utility>
#include <vector>

#include "connection/connection.h"
#include "event_loop/file_event.h"
#include "event_loop/loop.h"
#include "event_loop/time_event.h"
#include "logging/logger.h"
#include "server/client.h"
#include "server/client_connection/write_reply.h"
#include "server/push_state.h"
#include "utils/check.h"

namespace erukv {
namespace {
bool SetNonBlockingCloseOnExec(int fd) {
  const int status_flags = fcntl(fd, F_GETFL);
  return status_flags >= 0 &&
         fcntl(fd, F_SETFL, status_flags | O_NONBLOCK) == 0 &&
         fcntl(fd, F_SETFD, FD_CLOEXEC) == 0;
}

event_loop::CallbackStatus OnWakeup(event_loop::Loop* /*loop*/, int /*fd*/,
                                    std::function<void()>* const handler,
                                    int /*mask*/) {
  (*handler)();
  return event_loop::CallbackStatus::kOk;
}

// Registers `handler` for when `wakeup` is signalled. The handler must
// outlive the registration.
bool Watch(event_loop::Loop* const loop, const Wakeup& wakeup,
           std::function<void()>* const handler) {
  return loop->CreateFileEvent(
             wakeup.ReadFd(),
             event_loop::FileEvent::Create(
                 OnWakeup, nullptr, handler,
                 event_loop::ToInt(event_loop::EventFlag::kReadable))) ==
         event_loop::Status::kOk;
}
}  // namespace

std::unique_ptr<Wakeup> Wakeup::Create() {
  std::array<int, 2> fds{};
  if (pipe(fds.data()) < 0) {
    return nullptr;
  }
  auto wakeup = std::unique_ptr<Wakeup>(new Wakeup(fds[0], fds[1]));
  if (!SetNonBlockingCloseOnExec(fds[0]) ||
      !SetNonBlockingCloseOnExec(fds[1])) {
    return nullptr;
  }
  return wakeup;
}

Wakeup::~Wakeup() {
  close(read_fd_);
  close(write_fd_);
}

void Wakeup::Signal() const {
  const char byte = 1;
  while (true) {
    // Retry only when a signal interrupts the write. Any other failure is
    // EAGAIN from a full pipe, which is already readable, so it loses nothing.
    if (write(write_fd_, &byte, 1) >= 0 || errno != EINTR) {
      return;
    }
  }
}

void Wakeup::Drain() const {
  std::array<char, 64> bytes{};
  while (true) {
    const ssize_t result = read(read_fd_, bytes.data(), bytes.size());
    // A read that does not fill the buffer emptied the pipe, so the usual
    // single pending byte costs one call, not a second that finds nothing.
    // Keep reading after a full buffer or a signal interruption.
    if (std::cmp_less(result, bytes.size()) &&
        (result >= 0 || errno != EINTR)) {
      return;
    }
  }
}

std::unique_ptr<IoThread> IoThread::Create(
    size_t index, event_loop::Loop* const main_loop, ReadyCallback on_ready,
    MemoryPurger::Shared* const purge_state,
    const RunningFlag* const main_running, const int64_t cron_interval_ms) {
  std::unique_ptr<event_loop::Loop> loop = event_loop::Loop::Create();
  std::unique_ptr<Wakeup> inbox_wakeup = Wakeup::Create();
  std::unique_ptr<Wakeup> outbox_wakeup = Wakeup::Create();
  if (main_loop == nullptr || loop == nullptr || inbox_wakeup == nullptr ||
      outbox_wakeup == nullptr) {
    return nullptr;
  }
  auto thread = std::unique_ptr<IoThread>(
      new IoThread(index, std::move(loop), std::move(inbox_wakeup),
                   std::move(outbox_wakeup), main_loop, std::move(on_ready),
                   purge_state, main_running, cron_interval_ms));
  // The I/O thread's loop is set up before the thread starts, which orders
  // these writes before its first access.
  if (!Watch(thread->loop_.get(), *thread->inbox_wakeup_,
             &thread->inbox_handler_) ||
      !Watch(main_loop, *thread->outbox_wakeup_, &thread->outbox_handler_)) {
    return nullptr;
  }
  thread->outbox_watched_ = true;
  thread->loop_->SetBeforeSleep(
      [instance = thread.get()] { instance->BeforeSleep(); });
  thread->loop_->SetAfterSleep(
      [instance = thread.get()] { instance->running_.SetRunning(); });
  thread->loop_->CreateTimeEvent(event_loop::TimeEvent::Create(
      [instance = thread.get()](int64_t /*id*/) { return instance->Cron(); },
      nullptr));
  // The project does not throw, but std::thread reports a failure to start
  // only by throwing std::system_error; catch it at this boundary so the
  // caller sees an ordinary error.
  try {
    thread->thread_ =
        std::thread([instance = thread.get()] { instance->Run(); });
  } catch (const std::system_error&) {
    return nullptr;
  }
  return thread;
}

IoThread::IoThread(size_t index, std::unique_ptr<event_loop::Loop> loop,
                   std::unique_ptr<Wakeup> inbox_wakeup,
                   std::unique_ptr<Wakeup> outbox_wakeup,
                   event_loop::Loop* const main_loop, ReadyCallback on_ready,
                   MemoryPurger::Shared* const purge_state,
                   const RunningFlag* const main_running,
                   const int64_t cron_interval_ms)
    : index_(index),
      loop_(std::move(loop)),
      inbox_wakeup_(std::move(inbox_wakeup)),
      outbox_wakeup_(std::move(outbox_wakeup)),
      main_loop_(main_loop),
      on_ready_(std::move(on_ready)),
      cron_interval_ms_(cron_interval_ms),
      inbox_handler_([this] { HandleInbox(); }),
      outbox_handler_([this] { HandleOutbox(); }),
      memory_purger_(purge_state),
      main_running_(main_running) {}

int64_t IoThread::Cron() {
  static_assert(
      IdleClientSweeper::kIntervalMs * MemoryPurger::kTicksPerPurge == 1000,
      "kTicksPerPurge cron ticks must take one second");
  // Freeing idle clients' buffers counts as work, like an event.
  const bool released_buffers = idle_client_sweeper_.Sweep();
  const uint64_t file_events = loop_->FileEventsPolled();
  memory_purger_.Tick(released_buffers || file_events != cron_file_events_);
  cron_file_events_ = file_events;
  return cron_interval_ms_;
}

IoThread::~IoThread() {
  Stop();
  if (outbox_watched_) {
    main_loop_->DeleteFileEvent(outbox_wakeup_->ReadFd(),
                                event_loop::EventFlag::kReadable);
  }
}

void IoThread::Queue::Take(Queue* const other) {
  messages.swap(other->messages);
  // Most batches only return clients.
  if (!other->frames.empty()) {
    frames.swap(other->frames);
    bytes.swap(other->bytes);
    std::swap(frame_bytes, other->frame_bytes);
  }
}

void IoThread::Queue::Append(Queue* const other) {
  const auto first_frame = static_cast<uint32_t>(frames.size());
  const size_t first_byte = bytes.size();
  messages.reserve(messages.size() + other->messages.size());
  for (const Message& message : other->messages) {
    messages.push_back(
        {message.client, message.kind, message.frame + first_frame});
  }
  for (QueuedFrame& frame : other->frames) {
    frames.push_back(
        {frame.offset + first_byte, frame.size, std::move(frame.shared)});
  }
  bytes.append(other->bytes);
  frame_bytes += other->frame_bytes;
}

void IoThread::Queue::Clear() {
  if (messages.capacity() * sizeof(Message) > kMaxKeptQueueBytes) {
    std::vector<Message>().swap(messages);
  }
  messages.clear();
  if (frames.empty()) {
    return;
  }
  if (frames.capacity() * sizeof(QueuedFrame) > kMaxKeptQueueBytes) {
    std::vector<QueuedFrame>().swap(frames);
  }
  if (bytes.capacity() > kMaxKeptQueueBytes) {
    std::string().swap(bytes);
  }
  frames.clear();
  bytes.clear();
  frame_bytes = 0;
}

void IoThread::Assign(Client* const client) {
  ++clients_;
  bool was_empty = false;
  {
    const std::scoped_lock lock(mutex_);
    was_empty = inbox_.messages.empty();
    inbox_.messages.push_back({client, Message::Kind::kAssign, 0});
  }
  WakeForInbox(was_empty);
}

void IoThread::Return(std::span<Client* const> clients) {
  if (clients.empty()) {
    return;
  }
  // Before the clients, as an entry may be the last for one of them.
  SendOutput();
  bool was_empty = false;
  {
    const std::scoped_lock lock(mutex_);
    was_empty = inbox_.messages.empty();
    for (Client* const client : clients) {
      inbox_.messages.push_back({client, Message::Kind::kReturn, 0});
    }
  }
  WakeForInbox(was_empty);
}

void IoThread::WakeForInbox(bool was_empty) {
  // The thread takes the whole inbox before it sleeps and on each wakeup,
  // so only the first message since then needs to wake it, and only if it
  // is asleep, as Redis' sendPendingClientsToIOThreads does. If it went to
  // sleep after this read of its flag, it took the inbox again after
  // saying so (BeforeSleep), and the lock orders that after the push.
  if (was_empty && !running_.Running()) {
    inbox_wakeup_->Signal();
  }
}

uint32_t IoThread::StoreFrame(std::string_view bytes,
                              std::shared_ptr<const std::string> shared) {
  const auto index = static_cast<uint32_t>(batch_.frames.size());
  const size_t size = shared != nullptr ? shared->size() : bytes.size();
  batch_.frames.push_back({batch_.bytes.size(), size, std::move(shared)});
  batch_.bytes.append(bytes);
  batch_.frame_bytes += size;
  queued_frame_bytes_ += size;
  return index;
}

uint32_t IoThread::AddFrame(const Frame& frame) {
  const uint32_t index = frame.Shared() != nullptr
                             ? StoreFrame({}, frame.Shared())
                             : StoreFrame(frame.Bytes(), nullptr);
  recent_frames_[next_recent_frame_] = {frame.Id(), index};
  next_recent_frame_ = 1 - next_recent_frame_;
  return index;
}

void IoThread::QueueReply(Client* const client, std::string_view reply) {
  AddEntry(client, Message::Kind::kReply, StoreFrame(reply, nullptr),
           reply.size());
}

void IoThread::QueueReply(Client* const client,
                          std::shared_ptr<const std::string> reply) {
  AddEntry(client, Message::Kind::kReply, StoreFrame({}, std::move(reply)),
           kSharedFrameCost);
}

void IoThread::QueueRelease(Client* const client) {
  AddEntry(client, Message::Kind::kRelease, 0, 0);
}

void IoThread::SendOutput() {
  if (batch_.messages.empty()) {
    return;
  }
  bool was_empty = false;
  {
    const std::scoped_lock lock(mutex_);
    was_empty = inbox_.messages.empty();
    if (was_empty) {
      inbox_.Take(&batch_);
    } else {
      inbox_.Append(&batch_);
    }
  }
  batch_.Clear();
  recent_frames_ = {};
  WakeForInbox(was_empty);
}

void IoThread::Stop() {
  if (stopped_) {
    return;
  }
  stopped_ = true;
  {
    const std::scoped_lock lock(mutex_);
    stopping_ = true;
  }
  pause_changed_.notify_all();
  inbox_wakeup_->Signal();
  if (thread_.joinable()) {
    thread_.join();
  }
}

void IoThread::Pause() {
  if (stopped_) {
    return;
  }
  std::unique_lock<std::mutex> lock(mutex_);
  pause_requested_ = true;
  lock.unlock();
  inbox_wakeup_->Signal();
  lock.lock();
  pause_changed_.wait(lock, [this] { return paused_; });
}

void IoThread::Resume() {
  {
    const std::scoped_lock lock(mutex_);
    pause_requested_ = false;
  }
  pause_changed_.notify_all();
}

IoThreadInfo IoThread::Info() const {
  return {clients_, reads_processed_.load(std::memory_order_relaxed),
          writes_processed_.load(std::memory_order_relaxed)};
}

void IoThread::Run() { loop_->Run(); }

void IoThread::HandleInbox() {
  inbox_wakeup_->Drain();
  {
    std::unique_lock<std::mutex> lock(mutex_);
    WaitWhilePaused(&lock);
    if (stopping_) {
      lock.unlock();
      // What the main thread sent before it stops this thread still leaves,
      // in one write for each client, which never waits.
      ProcessInbox(true);
      WriteOutput(true);
      loop_->Stop();
      return;
    }
  }
  ProcessInbox();
}

void IoThread::BeforeSleep() {
  // Messages sent while this thread was awake came without a wakeup, as in
  // Redis' IOThreadBeforeSleep. If there were some, more may follow soon,
  // so poll without waiting and stay awake; the main thread then keeps
  // sending without wakeups.
  const bool took_messages = ProcessInbox();
  // Clients left with output wait for the next iteration, after a poll for
  // the others.
  bool output_left = HasOutput() && WriteOutput();
  if (!took_messages && !output_left) {
    // A message sent before WakeForInbox could see the flag cleared came
    // without a wakeup, so the inbox is taken again once it is. ProcessInbox
    // finishes what it takes, so the poll may wait whether or not there was
    // any, unless it brought more output than one iteration writes.
    running_.SleepAndTake([this] { return ProcessInbox(); });
    output_left = HasOutput() && WriteOutput();
  }
  loop_->SetDontWait(took_messages || output_left);
}

bool IoThread::ProcessInbox(bool last) {
  {
    const std::scoped_lock lock(mutex_);
    // HandleInbox takes the inbox a last time once the thread shall stop.
    if ((stopping_ && !last) || inbox_.messages.empty()) {
      return false;
    }
    incoming_.Take(&inbox_);
  }
  for (const Message& message : incoming_.messages) {
    switch (message.kind) {
      case Message::Kind::kAssign:
        idle_client_sweeper_.Add(message.client);
        StartReading(message.client);
        break;
      case Message::Kind::kReturn:
        TakeBackClient(message.client);
        break;
      case Message::Kind::kOutput:
      case Message::Kind::kReply:
        TakeOutput(message, last);
        break;
      case Message::Kind::kRelease:
        taken_bytes_ += sizeof(Message);
        HandToMain(message.client, Handoff::Kind::kReleased);
        break;
    }
  }
  if (incoming_.frame_bytes != 0) {
    taken_frame_bytes_.store(taken_frame_bytes_.load() + incoming_.frame_bytes);
  }
  incoming_.Clear();
  return true;
}

void IoThread::TakeBackClient(Client* const client) {
  // Its commands ran: send the replies, then read again unless the output is
  // too far behind. The main thread gives each handoff back once.
  RS_CHECK(client->HandedToMain());
  client->SetHandedToMain(false);
  if (PushState* const push = client->Push(); push != nullptr) {
    if (push->closed || push->overflowed) {
      Close(client);
      return;
    }
    // Once the redirect has ended, every entry for the client came before the
    // client, whose output is again written only while this thread holds it.
    push->takes_entries = push->redirected;
    if (!push->redirected) {
      LeaveOutput(push);
    }
  }
  client->SetReadsPaused(client->ShouldPauseReads());
  WriteReplies(client);
}

void IoThread::TakeOutput(const Message& message, bool last) {
  QueuedFrame& frame = incoming_.frames[message.frame];
  const size_t cost = sizeof(Message) +
                      (frame.shared != nullptr ? kSharedFrameCost : frame.size);
  taken_bytes_ += cost;
  Client* const client = message.client;
  PushState* const push = client->Push();
  if (push->closed) {
    return;
  }
  push->takes_entries = true;
  bool appended = false;
  if (frame.shared == nullptr) {
    appended = client->AppendOutput(
        std::string_view(incoming_.bytes).substr(frame.offset, frame.size),
        nullptr);
  } else if (message.kind == Message::Kind::kReply) {
    // Moved, since only the main thread may add a reference to a string value
    // of the database (RedisObject::SharedStringBytes).
    appended = client->AppendOutput({}, std::move(frame.shared));
  } else {
    appended = client->AppendOutput({}, frame.shared);
  }
  if (!appended) {
    RS_LOG_DEBUG("client output buffer limit exceeded\n");
    Close(client);
    return;
  }
  SetLagging(push, client->PendingReplyBytes() > PushState::kLagBytes);
  // With a write callback the last write filled the socket, so another try
  // now would only walk the backlog. The callback writes once there is room,
  // but none runs after the last pass, which therefore tries once more.
  if (!client->Connection()->HasWriteCallback() || last) {
    output_list_.Add(push, cost);
  }
}

bool IoThread::WriteOutput(bool all) {
  size_t writes = 0;
  size_t bytes = 0;
  while (PushState* const push = output_list_.Front()) {
    if (!all &&
        (writes >= kMaxWritesPerIteration || bytes >= kMaxBytesPerIteration)) {
      break;
    }
    if (const PushState* const next = push->next; next != nullptr) {
      next->client->PrefetchOutput();
      if (next->next != nullptr) {
        next->next->client->PrefetchObject();
      }
    }
    ++writes;
    bytes += WriteReplies(push->client);
  }
  ReportProgress();
  return !output_list_.Empty();
}

void IoThread::ReportProgress() {
  // This thread alone stores the count, so comparing it needs no order.
  const uint64_t tried = taken_bytes_ - output_list_.UntriedBytes();
  if (tried == tried_bytes_.load(std::memory_order_relaxed)) {
    return;
  }
  tried_bytes_.store(tried);
  if (tried >= wake_at_tried_.load()) {
    // A newer request this overwrites is not lost: the wakeup makes the main
    // thread look at the counts, and ask again.
    wake_at_tried_.store(kNoWakeup);
    outbox_wakeup_->Signal();
  }
}

void IoThread::SetLagging(PushState* const push, bool lagging) {
  if (push->lagging.load(std::memory_order_relaxed) == lagging) {
    return;
  }
  push->lagging.store(lagging, std::memory_order_relaxed);
  if (lagging) {
    lagging_clients_.fetch_add(1);
  } else if (lagging_clients_.fetch_sub(1) == 1 &&
             wake_when_none_lags_.load()) {
    wake_when_none_lags_.store(false);
    outbox_wakeup_->Signal();
  }
}

void IoThread::LeaveOutput(PushState* const push) {
  output_list_.Remove(push);
  SetLagging(push, false);
}

void IoThread::WaitWhilePaused(std::unique_lock<std::mutex>* const lock) {
  while (pause_requested_ && !stopping_) {
    paused_ = true;
    pause_changed_.notify_all();
    pause_changed_.wait(*lock);
  }
  paused_ = false;
}

void IoThread::StartReading(Client* const client) {
  if (!client->Connection()->SetReadCallback(
          [this, client](connection::Connection* /*connection*/) {
            OnReadable(client);
          })) {
    RS_LOG_DEBUG("failed to set the read callback\n");
    Close(client);
  }
}

void IoThread::OnReadable(Client* const client) {
  if (client->HandedToMain() || client->ReadsPaused()) {
    // More input arrived while the main thread runs this client's commands,
    // or while its output is too far behind. Stop watching the socket, which
    // stays readable, until WriteReplies starts reading again. Most clients
    // wait for their replies, so this is rare, and the socket otherwise stays
    // registered across handoffs, as in Redis 8.
    client->Connection()->UnsetReadCallback();
    return;
  }
  const ssize_t nread = client->ReadQuery();
  reads_processed_.fetch_add(1, std::memory_order_relaxed);
  if (nread <= 0) {
    if (client->Connection()->State() !=
        connection::ConnectionState::kConnected) {
      Close(client);
    }
    return;
  }
  if (client->ParseQueries()) {
    HandToMain(client, Handoff::Kind::kReady);
  }
}

size_t IoThread::WriteReplies(Client* const client) {
  connection::Connection* const connection = client->Connection();
  PushState* const push = client->Push();
  if (push != nullptr) {
    // Whatever this write leaves behind was tried.
    output_list_.Remove(push);
  }
  const ssize_t written = client_connection::WritePendingReplies(client);
  writes_processed_.fetch_add(1, std::memory_order_relaxed);
  if (written < 0) {
    Close(client);
    return 0;
  }
  const auto bytes = static_cast<size_t>(written);
  if (push != nullptr && push->takes_entries) {
    SetLagging(push, client->PendingReplyBytes() > PushState::kLagBytes);
  }
  if (client->HasPendingReplies()) {
    if (!connection->HasWriteCallback() &&
        !connection->SetWriteCallback(
            [this, client](connection::Connection* /*connection*/) {
              WriteReplies(client);
            })) {
      RS_LOG_DEBUG("failed to install the write callback\n");
    }
  } else if (connection->HasWriteCallback() &&
             !connection->UnsetWriteCallback()) {
    RS_LOG_DEBUG("failed to unset the write callback\n");
  }
  if (client->HandedToMain()) {
    // Only the output is this thread's now. Whether the connection ends or
    // is read again waits for the client's return.
    return bytes;
  }
  if (!client->HasPendingReplies() && client->ShouldCloseAfterReply()) {
    Close(client);
    return bytes;
  }
  if (client->ReadsPaused() && client->ShouldResumeReads()) {
    client->SetReadsPaused(false);
  }
  if (!client->ReadsPaused() && !connection->HasReadCallback()) {
    StartReading(client);
  }
  return bytes;
}

void IoThread::HandToMain(Client* const client, Handoff::Kind kind) {
  if (kind != Handoff::Kind::kReady) {
    // The main thread may free the client as soon as it sees it.
    idle_client_sweeper_.Remove(client);
  } else {
    // The main thread owns the client until it returns it. The read callback
    // stays registered, saving two epoll_ctl calls per request; OnReadable
    // leaves the client alone meanwhile. The write callback goes, as only
    // WriteReplies sends replies, once the client is back, unless this thread
    // keeps the client's output.
    client->SetHandedToMain(true);
    connection::Connection* const connection = client->Connection();
    if (connection->HasWriteCallback() &&
        (client->Push() == nullptr || !client->Push()->takes_entries)) {
      connection->UnsetWriteCallback();
    }
  }
  // Hand clients over only after this iteration's events: the connection's
  // event callback reads its state after the client callback returns, and
  // the main thread may free a closed client as soon as it sees it. One
  // batch per iteration also takes the lock and wakes the main thread once.
  handoffs_.push_back({client, kind});
  if (!handoffs_scheduled_) {
    handoffs_scheduled_ = true;
    loop_->Defer([this] { SendHandoffs(); });
  }
}

void IoThread::SendHandoffs() {
  handoffs_scheduled_ = false;
  bool was_empty = false;
  {
    const std::scoped_lock lock(mutex_);
    was_empty = outbox_.empty();
    outbox_.insert(outbox_.end(), handoffs_.begin(), handoffs_.end());
  }
  handoffs_.clear();
  // As WakeForInbox does: the main thread takes the outbox before it sleeps
  // (TakeHandoffs), so it needs a wakeup only if it is asleep.
  if (was_empty && (main_running_ == nullptr || !main_running_->Running())) {
    outbox_wakeup_->Signal();
  }
}

void IoThread::Close(Client* const client) {
  connection::Connection* const connection = client->Connection();
  if (PushState* const push = client->Push(); push != nullptr) {
    push->closed = true;
    LeaveOutput(push);
    if (client->HandedToMain()) {
      // TakeBackClient closes it. Nothing is written to it before.
      if (connection->HasWriteCallback()) {
        connection->UnsetWriteCallback();
      }
      return;
    }
  }
  // Unregisters the socket from this thread's loop, so freeing the client on
  // the main thread touches no loop.
  connection->Close();
  HandToMain(client, Handoff::Kind::kClosed);
}

void IoThread::HandleOutbox() {
  outbox_wakeup_->Drain();
  TakeHandoffs();
}

bool IoThread::TakeHandoffs() {
  {
    const std::scoped_lock lock(mutex_);
    if (outbox_.empty()) {
      return false;
    }
    ready_.swap(outbox_);
  }
  on_ready_(this, &ready_);
  ready_.clear();
  return true;
}
}  // namespace erukv

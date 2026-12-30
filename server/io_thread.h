#ifndef ERUKV_SERVER_IO_THREAD_H_
#define ERUKV_SERVER_IO_THREAD_H_

#include <algorithm>
#include <array>
#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <limits>
#include <memory>
#include <mutex>
#include <span>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#include "containers/reply_chunk.h"
#include "event_loop/loop.h"
#include "server/idle_client_sweeper.h"
#include "server/memory_purger.h"
#include "server/push_state.h"
#include "utils/cache_line.h"

namespace erukv {
class Client;

// A pipe that wakes an event loop; signalling it is safe from any thread.
class Wakeup {
 public:
  static std::unique_ptr<Wakeup> Create();
  Wakeup(const Wakeup&) = delete;
  Wakeup& operator=(const Wakeup&) = delete;
  Wakeup(Wakeup&&) = delete;
  Wakeup& operator=(Wakeup&&) = delete;
  ~Wakeup();

  int ReadFd() const { return read_fd_; }
  // Makes ReadFd() readable until Drain().
  void Signal() const;
  void Drain() const;

 private:
  Wakeup(int read_fd, int write_fd) : read_fd_(read_fd), write_fd_(write_fd) {}
  int read_fd_;
  int write_fd_;
};

// Whether a thread is awake, not waiting in its poll, as Redis' `running`
// flags: a thread that sends to it signals its wakeup only when it is not,
// since the thread takes its queue before it sleeps. That is safe only with
// this order on both sides. The sender queues, then reads the flag. The
// thread clears the flag, then takes its queue once more (SleepAndTake), so
// what a sender queued without a wakeup is taken before the thread waits.
//
// The flag has cache lines of its own. Senders read it for every batch, and
// beside data its thread keeps writing each of those reads would miss.
class alignas(utils::kCacheLineBytes) RunningFlag {
 public:
  // Any thread.
  [[nodiscard]] bool Running() const { return running_.load(); }
  // The thread itself, when its poll returns. A poll that did not follow
  // SleepAndTake finds the flag set and leaves it, since a store would take
  // the cache line from the senders that read it. Only this thread writes
  // the flag, so its own read needs no ordering.
  void SetRunning() {
    if (!running_.load(std::memory_order_relaxed)) {
      running_.store(true);
    }
  }
  // The thread itself, before a poll that may wait and after it took its
  // queue and found nothing: clears the flag, then runs `take_queue`, which
  // takes the queue again, and returns what that returns: whether the queue
  // held anything.
  template <typename TakeQueue>
  bool SleepAndTake(TakeQueue&& take_queue) {
    running_.store(false);
    return std::forward<TakeQueue>(take_queue)();
  }

 private:
  std::atomic<bool> running_{true};
};
static_assert(alignof(RunningFlag) == utils::kCacheLineBytes &&
              sizeof(RunningFlag) == utils::kCacheLineBytes);

// Counters for INFO, like Redis' per-thread "io_thread_<n>" lines.
struct IoThreadInfo {
  size_t clients{};
  uint64_t reads_processed{};
  uint64_t writes_processed{};
};

// One I/O thread, as in Redis 8: an event loop on its own thread that owns
// the sockets of the clients assigned to it. It reads a client's requests
// and frames them, then hands the client to the main thread, which runs the
// commands and hands it back; the I/O thread then writes the replies and
// resumes reading. A client belongs to exactly one side at a time, and the
// queues between them order every access, so neither touches a client the
// other holds.
//
// The exception is a client whose replies are redirected
// (Client::RedirectReplies), because commands of other clients send it
// messages. Its socket and output buffer stay with the I/O thread also while
// the main thread runs its commands. The main thread sends all output for it,
// its own replies too, through the queue that returns clients, as entries the
// I/O thread appends in the order they were queued (QueueOutput). The rest of
// the client still belongs to the side that holds it.
//
// A connection closed on the I/O thread (by the peer, an error, or after a
// reply that ends it) is closed there and handed to the main thread, which
// frees the client. Entries for a client with redirected replies may still be
// queued then, so the main thread first sends it around once more
// (QueueRelease).
class IoThread {
 public:
  // A client handed to the main thread.
  struct Handoff {
    enum class Kind : uint8_t {
      // Has requests for the main thread to run.
      kReady,
      // The connection is closed. The main thread frees the client, or, if
      // its replies are redirected, stops queueing output for it, calls
      // QueueRelease, and frees it once it comes back as kReleased.
      kClosed,
      // No entry of the queue names the client any more.
      kReleased,
    };
    Client* client;
    Kind kind;
  };
  // Runs on the main thread with the clients this thread handed over.
  using ReadyCallback = std::function<void(IoThread*, std::vector<Handoff>*)>;

  // Starts the thread; `main_loop` runs `on_ready`. Returns nullptr if the
  // thread or its event loop cannot be created.
  // `purge_state` is the server's, shared by every thread's MemoryPurger;
  // this thread purges its own heap with it. `main_running`, if given, is
  // the main thread's flag; that thread then calls TakeHandoffs before it
  // sleeps, so a handoff made while it is awake needs no wakeup.
  // `cron_interval_ms` is how often the thread's cron runs; a test lengthens
  // it so that only a wakeup ends the thread's poll.
  static std::unique_ptr<IoThread> Create(
      size_t index, event_loop::Loop* main_loop, ReadyCallback on_ready,
      MemoryPurger::Shared* purge_state = nullptr,
      const RunningFlag* main_running = nullptr,
      int64_t cron_interval_ms = IdleClientSweeper::kIntervalMs);
  IoThread(const IoThread&) = delete;
  IoThread& operator=(const IoThread&) = delete;
  IoThread(IoThread&&) = delete;
  IoThread& operator=(IoThread&&) = delete;
  // Stops the thread; its event loop lives on until destruction so clients
  // can still close their connections single-threaded.
  ~IoThread();

  size_t Index() const { return index_; }
  // The loop clients of this thread register their sockets with.
  event_loop::Loop* Loop() { return loop_.get(); }

  // Main thread. Assign starts reading a new client; Return hands back
  // clients whose commands ran, to write their replies and resume reading.
  // Return takes the queue's lock and wakes the thread at most once for all
  // of them, as Redis' sendPendingClientsToIOThreads sends each thread its
  // clients as one list.
  // It sends the queued output first, so that a client finds all its entries
  // handled. Assign does not: with `appendfsync always` that output may wait
  // for the AOF, and a new client has none.
  void Assign(Client* client);
  void Return(std::span<Client* const> clients);
  // Main thread: adds output for a client of this thread whose replies are
  // redirected to a batch, which SendOutput or the next Return sends. The
  // batch holds the frame once for all the clients that get it.
  void QueueOutput(Client* client, const Frame& frame) {
    // A command encodes a message once for each protocol version, and its
    // clients come in any order, so the last two frames are kept in mind.
    uint32_t index = 0;
    if (recent_frames_[0].id == frame.Id()) {
      index = recent_frames_[0].index;
    } else if (recent_frames_[1].id == frame.Id()) {
      index = recent_frames_[1].index;
    } else {
      index = AddFrame(frame);
    }
    AddEntry(
        client, Message::Kind::kOutput, index,
        frame.Shared() != nullptr ? kSharedFrameCost : frame.Bytes().size());
  }
  // Main thread: the same for a reply, which only this client gets.
  void QueueReply(Client* client, std::string_view reply);
  void QueueReply(Client* client, std::shared_ptr<const std::string> reply);
  // Main thread: the last entry for a closed client, which then comes back as
  // Handoff::Kind::kReleased.
  void QueueRelease(Client* client);
  // Main thread: whether a batch waits, and sends it, under one lock and with
  // at most one wakeup.
  bool HasQueuedOutput() const { return !batch_.messages.empty(); }
  void SendOutput();

  // Main thread: what this thread has left of the output queued for it.
  // Publishers wait while it is much. The memory of the output it has not
  // tried to send yet, which includes what is still in the queue: 16 bytes
  // for each entry, and the bytes to copy, or a list node for a shared frame.
  // What a full socket left behind was tried.
  uint64_t UntriedBytes() const { return queued_bytes_ - tried_bytes_.load(); }
  // The bytes of the frames it has not taken from the queue, each frame once.
  uint64_t QueuedFrameBytes() const {
    return queued_frame_bytes_ - taken_frame_bytes_.load();
  }
  // Its clients with more than PushState::kLagBytes unsent.
  size_t LaggingClients() const { return lagging_clients_.load(); }
  // Main thread: each asks for one wakeup of the main thread. The first comes
  // when at most `untried_bytes` of the output queued so far are untried, or
  // when the thread next takes output, if that is so already, and the second
  // when the last lagging client has caught up. That may have happened just
  // before the request, so look at the counts again after it. A later request
  // replaces an earlier one.
  void WakeWhenTried(uint64_t untried_bytes) {
    wake_at_tried_.store(queued_bytes_ -
                         std::min(untried_bytes, queued_bytes_));
  }
  void WakeWhenNoneLags() { wake_when_none_lags_.store(true); }
  // Main thread: runs `on_ready` with the clients this thread handed over,
  // if any, and returns whether there were. With `main_running`, the main
  // thread calls it before it sleeps, as Redis' beforeSleep calls
  // processClientsOfAllIOThreads.
  bool TakeHandoffs();
  // Stops the thread for good; the main thread then owns every client. The
  // thread first takes its queue a last time and writes once to every client
  // that came back or got output in it, or that still waited for its write, so
  // what was sent to the thread before leaves as far as the sockets take it.
  // Left out is a client that got nothing new and whose last write filled its
  // socket: only its write callback goes on with that. A batch that was not
  // sent never leaves.
  void Stop();
  // Waits until the thread is idle between events, and keeps it there until
  // Resume, for work such as fork() that must not race the thread's
  // allocations.
  void Pause();
  void Resume();
  // Clients assigned and not yet freed; maintained by the main thread.
  size_t ClientCount() const { return clients_; }
  void ClientFreed() { --clients_; }
  IoThreadInfo Info() const;

 private:
  struct Message {
    enum class Kind : uint32_t {
      kAssign,
      kReturn,
      // Output for the client: a frame others may get too, or its own reply.
      kOutput,
      kReply,
      kRelease,
    };
    Client* client;
    Kind kind;
    // The place in `frames` of what kOutput and kReply send.
    uint32_t frame;
  };
  static_assert(sizeof(Message) == 16);
  struct QueuedFrame {
    // In Queue::bytes, unless the frame is shared.
    size_t offset;
    size_t size;
    std::shared_ptr<const std::string> shared;
  };
  struct Queue {
    std::vector<Message> messages;
    std::vector<QueuedFrame> frames;
    // The frames that are copied, one after the other.
    std::string bytes;
    // The bytes of all frames, copied and shared.
    size_t frame_bytes{0};

    // Takes what `other` holds, and leaves it this queue's storage. This
    // queue must be empty.
    void Take(Queue* other);
    void Append(Queue* other);
    // Keeps the storage for the next batch, unless a burst made it large.
    void Clear();
  };
  static constexpr size_t kMaxKeptQueueBytes = size_t{1024} * 1024;
  // What the list node of a shared frame takes in a client's output buffer.
  static constexpr size_t kSharedFrameCost = sizeof(containers::ReplyChunk);
  // What the I/O thread writes in one iteration before it polls again, so
  // that its other clients do not wait for a message to thousands.
  static constexpr size_t kMaxWritesPerIteration = 128;
  static constexpr size_t kMaxBytesPerIteration = size_t{4} * 1024 * 1024;
  static constexpr uint64_t kNoWakeup = std::numeric_limits<uint64_t>::max();

  IoThread(size_t index, std::unique_ptr<event_loop::Loop> loop,
           std::unique_ptr<Wakeup> inbox_wakeup,
           std::unique_ptr<Wakeup> outbox_wakeup, event_loop::Loop* main_loop,
           ReadyCallback on_ready, MemoryPurger::Shared* purge_state,
           const RunningFlag* main_running, int64_t cron_interval_ms);
  // Main thread.
  void AddEntry(Client* client, Message::Kind kind, uint32_t frame,
                size_t frame_cost) {
    queued_bytes_ += sizeof(Message) + frame_cost;
    batch_.messages.push_back({client, kind, frame});
  }
  uint32_t AddFrame(const Frame& frame);
  uint32_t StoreFrame(std::string_view bytes,
                      std::shared_ptr<const std::string> shared);
  // Wakes the thread, if it sleeps, for messages put into an empty inbox.
  void WakeForInbox(bool was_empty);

  // I/O thread.
  void Run();
  // This thread's cron: sweeps idle clients and, once a second after any
  // thread's work, returns this thread's free memory.
  int64_t Cron();
  void HandleInbox();
  // Handles the messages the main thread sent; returns whether there were.
  // Once the thread is told to stop, only the call with `last` does.
  bool ProcessInbox(bool last = false);
  void TakeBackClient(Client* client);
  // Appends an entry's frame to its client's output, and lists the client. In
  // the `last` pass, that includes one with a write callback.
  void TakeOutput(const Message& message, bool last);
  // Whether output was taken that is not counted as tried: some client is
  // listed, or left the list since the last report.
  bool HasOutput() const {
    return taken_bytes_ != tried_bytes_.load(std::memory_order_relaxed);
  }
  // Writes to the listed clients, up to an iteration's worth or, with `all`,
  // once to each. Returns whether some are left.
  bool WriteOutput(bool all = false);
  // Publishes the counts the main thread reads, if they changed, and wakes
  // it if it asked for that.
  void ReportProgress();
  void SetLagging(PushState* push, bool lagging);
  // This thread stops being the client's output side: nothing counts it.
  void LeaveOutput(PushState* push);
  void BeforeSleep();
  void WaitWhilePaused(std::unique_lock<std::mutex>* lock);
  void StartReading(Client* client);
  void OnReadable(Client* client);
  // Returns the bytes written.
  size_t WriteReplies(Client* client);
  void HandToMain(Client* client, Handoff::Kind kind);
  void SendHandoffs();
  // Closes the connection and hands the client over, or leaves both to its
  // return if the main thread holds it.
  void Close(Client* client);

  // Main thread.
  void HandleOutbox();

  size_t index_;
  std::unique_ptr<event_loop::Loop> loop_;
  std::unique_ptr<Wakeup> inbox_wakeup_;
  std::unique_ptr<Wakeup> outbox_wakeup_;
  event_loop::Loop* main_loop_;
  ReadyCallback on_ready_;
  int64_t cron_interval_ms_;
  // Registered with the two loops; they run HandleInbox and HandleOutbox.
  std::function<void()> inbox_handler_;
  std::function<void()> outbox_handler_;
  bool outbox_watched_{false};
  std::thread thread_;

  // Guarded by `mutex_`.
  std::mutex mutex_;
  std::condition_variable pause_changed_;
  Queue inbox_;
  std::vector<Handoff> outbox_;
  bool stopping_{false};
  bool pause_requested_{false};
  bool paused_{false};

  // I/O thread only: the inbox being handled, and the clients to hand over
  // once the current iteration's events are done.
  Queue incoming_;
  std::vector<Handoff> handoffs_;
  bool handoffs_scheduled_{false};
  // I/O thread only: the clients with output to write, and the cost of all
  // the output taken from the queue, as `queued_bytes_` counts it.
  OutputList output_list_;
  uint64_t taken_bytes_{0};
  // I/O thread only: the clients assigned to this thread and not closed.
  // A time event on this thread's loop sweeps them.
  IdleClientSweeper idle_client_sweeper_;
  // I/O thread only: returns this thread's free memory, and the loop's event
  // count at the previous cron tick.
  MemoryPurger memory_purger_;
  uint64_t cron_file_events_{0};
  // Main thread only: the output not sent to the thread yet, the last two
  // frames in it, of which `next_recent_frame_` is the older, and the totals
  // of all that was queued since the start.
  struct RecentFrame {
    uint64_t id{0};
    uint32_t index{0};
  };
  Queue batch_;
  std::array<RecentFrame, 2> recent_frames_;
  size_t next_recent_frame_{0};
  uint64_t queued_bytes_{0};
  uint64_t queued_frame_bytes_{0};
  // Main thread only.
  std::vector<Handoff> ready_;
  size_t clients_{};
  bool stopped_{false};

  // How far this thread is with those totals, which only it changes, and the
  // wakeups the main thread wants. Each side stores its own part before it
  // reads the other's, so one of them sees that the wait is over.
  std::atomic<uint64_t> tried_bytes_{0};
  std::atomic<uint64_t> taken_frame_bytes_{0};
  std::atomic<size_t> lagging_clients_{0};
  std::atomic<uint64_t> wake_at_tried_{kNoWakeup};
  std::atomic<bool> wake_when_none_lags_{false};

  std::atomic<uint64_t> reads_processed_{0};
  std::atomic<uint64_t> writes_processed_{0};
  // This thread's flag, as Redis' IOThread.running: WakeForInbox wakes it only
  // when it is not awake, since it takes its inbox before it sleeps. The
  // main thread's flag, when given, does the same for SendHandoffs.
  RunningFlag running_;
  const RunningFlag* main_running_;
};
}  // namespace erukv

#endif  // ERUKV_SERVER_IO_THREAD_H_

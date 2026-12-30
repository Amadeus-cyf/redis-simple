#include "server/io_thread.h"

#include <gtest/gtest.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <random>
#include <span>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

#include "connection/connection.h"
#include "event_loop/loop.h"
#include "server/client.h"
#include "server/db/db.h"
#include "server/idle_client_sweeper.h"
#include "server/push_state.h"
#include "tcp/tcp.h"

namespace erukv {
namespace {
using Handoff = IoThread::Handoff;

// Plays the server's main thread: runs handed-over clients' commands and
// returns them, or records closed ones.
class MainThread {
 public:
  MainThread()
      : loop_(event_loop::Loop::Create()), db_(db::RedisDb::Create()) {}
  MainThread(const MainThread&) = delete;
  MainThread& operator=(const MainThread&) = delete;
  MainThread(MainThread&&) = delete;
  MainThread& operator=(MainThread&&) = delete;

  std::unique_ptr<IoThread> StartThread(
      const RunningFlag* main_running = nullptr,
      int64_t cron_interval_ms = IdleClientSweeper::kIntervalMs) {
    return IoThread::Create(
        1, loop_.get(),
        [this](IoThread* const thread, std::vector<Handoff>* const handoffs) {
          ++handoff_batches_;
          std::vector<Client*> ran;
          for (const Handoff& handoff : *handoffs) {
            if (handoff.kind != Handoff::Kind::kReady) {
              closed_.push_back(handoff.client);
              continue;
            }
            if (hold_) {
              held_thread_ = thread;
              held_.push_back(handoff.client);
              continue;
            }
            handoff.client->RunParsedQueries();
            ran.push_back(handoff.client);
          }
          thread->Return(ran);
          if (return_twice_) {
            thread->Return(ran);
          }
        },
        nullptr, main_running, cron_interval_ms);
  }

  // Starts a thread that wakes this one only while it sleeps, as the
  // server's does: the loop takes the thread's handoffs before it sleeps,
  // says it sleeps, and takes them once more (Server::BeforeSleep). The
  // thread's timer runs every `cron_interval_ms`.
  std::unique_ptr<IoThread> StartThreadThatSkipsWakeups(
      int64_t cron_interval_ms) {
    std::unique_ptr<IoThread> thread = StartThread(&running_, cron_interval_ms);
    IoThread* const instance = thread.get();
    loop_->SetBeforeSleep([this, instance] {
      if (!instance->TakeHandoffs()) {
        running_.SleepAndTake([instance] { return instance->TakeHandoffs(); });
      }
    });
    loop_->SetAfterSleep([this] { running_.SetRunning(); });
    return thread;
  }

  // Watches `fd` on this loop, so waiting for events returns when it gets
  // data, which goes to `received`.
  void Watch(int fd, std::string* const received) {
    ASSERT_EQ(
        loop_->CreateFileEvent(
            fd,
            event_loop::FileEvent::Create(
                [received](event_loop::Loop*, int ready_fd, int) {
                  std::array<char, 4096> buffer{};
                  const ssize_t size =
                      recv(ready_fd, buffer.data(), buffer.size(), 0);
                  if (size > 0) {
                    received->append(buffer.data(), static_cast<size_t>(size));
                  }
                  return event_loop::CallbackStatus::kOk;
                },
                nullptr, event_loop::ToInt(event_loop::EventFlag::kReadable))),
        event_loop::Status::kOk);
  }

  // One iteration of this loop, waiting for events as the server's does.
  void ProcessEvents() { loop_->ProcessEvents(); }

  // Creates a client on `thread` and returns it with the peer's socket.
  std::pair<std::unique_ptr<Client>, int> Connect(IoThread* const thread) {
    std::array<int, 2> fds{};
    EXPECT_EQ(socketpair(AF_UNIX, SOCK_STREAM, 0, fds.data()), 0);
    EXPECT_EQ(tcp::NonBlock(fds[0]), tcp::TcpStatusCode::kOk);
    auto connection = std::make_unique<connection::Connection>(
        connection::Context{.loop = thread->Loop(), .fd = fds[0]});
    connection->SetState(connection::ConnectionState::kConnected);
    auto client = Client::Create(std::move(connection), &server_);
    thread->Assign(client.get());
    peers_.push_back(fds[1]);
    return {std::move(client), fds[1]};
  }

  // Runs the main loop until `done` or a timeout.
  bool RunUntil(const std::function<bool()>& done) {
    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::seconds(5);
    while (!done()) {
      if (std::chrono::steady_clock::now() > deadline) {
        return false;
      }
      loop_->Defer([] {});
      loop_->ProcessEvents();
      std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
    return true;
  }

  // Runs the main loop for `duration`.
  void RunFor(std::chrono::milliseconds duration) {
    const auto end = std::chrono::steady_clock::now() + duration;
    while (std::chrono::steady_clock::now() < end) {
      loop_->Defer([] {});
      loop_->ProcessEvents();
      std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
  }

  ~MainThread() {
    for (const int fd : peers_) {
      close(fd);
    }
  }

  // While holding, handed-over clients wait on this thread, as when the main
  // thread is busy, until ReturnHeld runs their commands and returns them
  // together.
  void Hold() { hold_ = true; }
  void ReturnHeld() {
    hold_ = false;
    for (Client* const client : held_) {
      client->RunParsedQueries();
    }
    if (held_thread_ != nullptr) {
      held_thread_->Return(held_);
    }
    held_.clear();
  }
  [[nodiscard]] size_t HeldCount() const { return held_.size(); }
  // Makes this thread give each handoff's clients back twice, a mistake the
  // I/O thread must catch.
  void ReturnTwice() { return_twice_ = true; }

  [[nodiscard]] int HandoffBatches() const { return handoff_batches_; }
  [[nodiscard]] const std::vector<Client*>& Closed() const { return closed_; }

 private:
  std::unique_ptr<event_loop::Loop> loop_;
  std::unique_ptr<db::RedisDb> db_;
  ServerContext server_{.db = db_.get(),
                        .aof = nullptr,
                        .required_password = {},
                        .io_threads = {}};
  std::vector<int> peers_;
  std::vector<Client*> closed_;
  // Every test holds the clients of one thread.
  IoThread* held_thread_{nullptr};
  std::vector<Client*> held_;
  bool hold_{};
  bool return_twice_{};
  int handoff_batches_{0};
  RunningFlag running_;
};

void Send(int fd, std::string_view data) {
  ASSERT_EQ(write(fd, data.data(), data.size()),
            static_cast<ssize_t>(data.size()));
}

// Reads from the peer until `expected` bytes arrive or a timeout.
std::string Receive(MainThread* const main, int fd, size_t expected) {
  std::string received;
  EXPECT_TRUE(main->RunUntil([fd, expected, &received] {
    std::array<char, 4096> buffer{};
    const ssize_t size = recv(fd, buffer.data(), buffer.size(), MSG_DONTWAIT);
    if (size > 0) {
      received.append(buffer.data(), static_cast<size_t>(size));
    }
    return received.size() >= expected;
  }));
  return received;
}

// Hands a client to the main thread, which gives it back twice. Returns only
// if the I/O thread lets that pass.
void ReturnAHandoffTwice() {
  MainThread main;
  main.ReturnTwice();
  const std::unique_ptr<IoThread> thread = main.StartThread();
  auto [client, peer] = main.Connect(thread.get());
  Send(peer, "*1\r\n$4\r\nPING\r\n");
  main.RunFor(std::chrono::seconds(5));
  thread->Stop();
}

// Lets this process open `count` descriptors if the system allows that. The
// default is 256 on macOS, and as low on some BSDs.
void AllowDescriptors(rlim_t count) {
  rlimit limit{};
  ASSERT_EQ(getrlimit(RLIMIT_NOFILE, &limit), 0);
  if (limit.rlim_cur < count) {
    limit.rlim_cur = std::min(count, limit.rlim_max);
    ASSERT_EQ(setrlimit(RLIMIT_NOFILE, &limit), 0);
  }
}

// Waits until the thread's once-a-second sweeper has released the buffers of
// a client that sends nothing, within two of its rounds, and returns the bytes
// they still hold. A busy machine can delay its timer (CI's macOS Intel runner
// once took longer than 2.5 s), so this waits for the release instead of a
// fixed time. A paused thread touches no client, so this thread may read one.
size_t WaitForReleasedBuffers(IoThread* const thread, Client* const client) {
  const auto deadline =
      std::chrono::steady_clock::now() + std::chrono::seconds(10);
  while (true) {
    thread->Pause();
    const size_t capacity = client->BufferCapacity();
    thread->Resume();
    if (capacity == 0 || std::chrono::steady_clock::now() >= deadline) {
      return capacity;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(200));
  }
}

// Plays the main thread of a server whose clients get messages: it runs
// handed-over clients' commands, starts and ends subscriptions, and queues
// numbered frames for the subscribers.
class Publisher {
 public:
  struct Subscriber {
    std::unique_ptr<Client> client;
    IoThread* thread{nullptr};
    int peer{-1};
    bool subscribed{false};
    // Handed over and not returned yet.
    bool held{false};
    // How often the thread gave the client back as closed and as released.
    int closed{0};
    int released{0};
  };

  explicit Publisher(size_t thread_count = 1) {
    // A write to a socket whose peer is gone fails, as in the server.
    std::signal(SIGPIPE, SIG_IGN);
    // Two for each of the 300 clients of the largest tests.
    AllowDescriptors(1024);
    for (size_t index = 0; index < thread_count; ++index) {
      threads_.push_back(IoThread::Create(
          index + 1, loop_.get(),
          [this](IoThread*, std::vector<Handoff>* const handoffs) {
            for (const Handoff& handoff : *handoffs) {
              HandleHandoff(handoff);
            }
          }));
    }
  }
  Publisher(const Publisher&) = delete;
  Publisher& operator=(const Publisher&) = delete;
  Publisher(Publisher&&) = delete;
  Publisher& operator=(Publisher&&) = delete;
  ~Publisher() {
    Stop();
    for (const std::unique_ptr<Subscriber>& subscriber : subscribers_) {
      ClosePeer(subscriber.get());
    }
    subscribers_.clear();
  }

  IoThread& Thread(size_t index = 0) { return *threads_[index]; }
  Subscriber& At(size_t index) { return *subscribers_[index]; }
  size_t Size() const { return subscribers_.size(); }
  db::RedisDb* Db() { return db_.get(); }
  void Stop() {
    for (const std::unique_ptr<IoThread>& thread : threads_) {
      thread->Stop();
    }
  }

  Subscriber* Connect(OutputBufferLimits limits = {}) {
    std::array<int, 2> fds{};
    EXPECT_EQ(socketpair(AF_UNIX, SOCK_STREAM, 0, fds.data()), 0);
    EXPECT_EQ(tcp::NonBlock(fds[0]), tcp::TcpStatusCode::kOk);
    EXPECT_EQ(tcp::NonBlock(fds[1]), tcp::TcpStatusCode::kOk);
    auto subscriber = std::make_unique<Subscriber>();
    subscriber->thread = threads_[subscribers_.size() % threads_.size()].get();
    auto connection = std::make_unique<connection::Connection>(
        connection::Context{.loop = subscriber->thread->Loop(), .fd = fds[0]});
    connection->SetState(connection::ConnectionState::kConnected);
    subscriber->client =
        Client::Create(std::move(connection), &server_, limits);
    subscriber->peer = fds[1];
    by_client_[subscriber->client.get()] = subscriber.get();
    subscriber->thread->Assign(subscriber->client.get());
    subscribers_.push_back(std::move(subscriber));
    return subscribers_.back().get();
  }

  // What the thread hands over runs at once, or, while holding, waits until
  // Run.
  void Hold() { hold_ = true; }
  void SetBeforeRun(std::function<void(Subscriber*)> before_run) {
    before_run_ = std::move(before_run);
  }
  // Runs the subscriber's requests, and gives it back unless `keep`.
  void Run(Subscriber* const subscriber, bool keep = false) {
    if (before_run_) {
      before_run_(subscriber);
    }
    subscriber->client->RunParsedQueries();
    if (!keep) {
      GiveBack(subscriber);
    }
  }
  static void GiveBack(Subscriber* const subscriber) {
    subscriber->held = false;
    Client* const client = subscriber->client.get();
    subscriber->thread->Return(std::span<Client* const>(&client, 1));
  }
  // While the subscriber is held, before its requests run, as the first and
  // the last SUBSCRIBE of a read would.
  static void Subscribe(Subscriber* const subscriber) {
    subscriber->client->RedirectReplies(subscriber->thread);
    subscriber->subscribed = true;
  }
  static void Unsubscribe(Subscriber* const subscriber) {
    subscriber->client->EndRedirect();
    subscriber->subscribed = false;
  }
  // Connects a client and makes it a subscriber that its thread holds.
  Subscriber* ConnectSubscriber(OutputBufferLimits limits = {}) {
    Subscriber* const subscriber = Connect(limits);
    HoldWithRequest(subscriber, "*1\r\n$4\r\nPING\r\n");
    Subscribe(subscriber);
    Run(subscriber);
    EXPECT_EQ(Read(subscriber, 7), "+PONG\r\n");
    return subscriber;
  }
  // Sends a request and waits until the thread has handed the client over.
  void HoldWithRequest(Subscriber* const subscriber, std::string_view request) {
    hold_ = true;
    Send(subscriber->peer, request);
    EXPECT_TRUE(RunUntil([subscriber] { return subscriber->held; }));
  }

  // The next numbered frame, of at least `size` bytes, to every subscriber but
  // those that a reply of theirs is to close: nothing may follow that reply.
  void Publish(size_t size = 0) {
    const Frame frame(NextMessage(size));
    for (const std::unique_ptr<Subscriber>& subscriber : subscribers_) {
      if (subscriber->subscribed &&
          !subscriber->client->ShouldCloseAfterReply()) {
        subscriber->thread->QueueOutput(subscriber->client.get(), frame);
      }
    }
  }
  void SendOutput() {
    for (const std::unique_ptr<IoThread>& thread : threads_) {
      thread->SendOutput();
    }
  }
  int NextNumber() const { return next_number_; }

  // Runs the main loop until `done` or a timeout.
  bool RunUntil(const std::function<bool()>& done) {
    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::seconds(30);
    while (!done()) {
      if (std::chrono::steady_clock::now() > deadline) {
        return false;
      }
      loop_->Defer([] {});
      loop_->ProcessEvents();
      std::this_thread::sleep_for(std::chrono::microseconds(200));
    }
    return true;
  }
  // One iteration of the main loop, which waits for an event for a second at
  // most: it has no timer.
  void WaitForEvent() { loop_->ProcessEvents(); }
  bool AllTried() {
    return std::ranges::all_of(threads_, [](const auto& thread) {
      return !thread->HasQueuedOutput() && thread->UntriedBytes() == 0;
    });
  }

  // What the peer has got so far, without waiting. `ended` tells whether the
  // server closed the connection.
  static std::string ReadNow(int peer, bool* const ended = nullptr) {
    std::string received;
    std::array<char, 65536> buffer{};
    while (true) {
      const ssize_t size = recv(peer, buffer.data(), buffer.size(), 0);
      if (size > 0) {
        received.append(buffer.data(), static_cast<size_t>(size));
        continue;
      }
      if (ended != nullptr) {
        *ended = size == 0 || errno == ECONNRESET;
      }
      return received;
    }
  }
  // Reads `size` bytes from the peer, or what comes before a timeout.
  std::string Read(const Subscriber* const subscriber, size_t size) {
    std::string received;
    EXPECT_TRUE(RunUntil([subscriber, size, &received] {
      received += ReadNow(subscriber->peer);
      return received.size() >= size;
    }));
    return received;
  }
  // Reads until the server closes the connection.
  std::string ReadToEnd(const Subscriber* const subscriber) {
    std::string received;
    bool ended = false;
    EXPECT_TRUE(RunUntil([subscriber, &received, &ended] {
      received += ReadNow(subscriber->peer, &ended);
      return ended;
    }));
    return received;
  }
  static void ClosePeer(Subscriber* const subscriber) {
    if (subscriber->peer >= 0) {
      close(std::exchange(subscriber->peer, -1));
    }
  }
  // The frame Publish made for `number`.
  static std::string Message(int number, size_t size = 0) {
    std::string message = "+M" + std::to_string(number) + " ";
    message.resize(std::max(message.size(), size), 'x');
    return message + "\r\n";
  }

 private:
  std::string NextMessage(size_t size) { return Message(next_number_++, size); }
  void HandleHandoff(const Handoff& handoff) {
    Subscriber* const subscriber = by_client_.at(handoff.client);
    switch (handoff.kind) {
      case Handoff::Kind::kReady:
        subscriber->held = true;
        if (!hold_) {
          Run(subscriber);
        }
        break;
      case Handoff::Kind::kClosed:
        ++subscriber->closed;
        // As the server frees a client: one whose output may be queued only
        // after its last entry.
        if (subscriber->client->Push() != nullptr &&
            subscriber->client->Push()->redirected) {
          subscriber->subscribed = false;
          subscriber->thread->QueueRelease(subscriber->client.get());
          subscriber->thread->SendOutput();
        } else {
          Free(subscriber);
        }
        break;
      case Handoff::Kind::kReleased:
        Free(subscriber);
        break;
    }
  }
  void Free(Subscriber* const subscriber) {
    ++subscriber->released;
    subscriber->subscribed = false;
    by_client_.erase(subscriber->client.get());
    subscriber->client.reset();
  }

  std::unique_ptr<event_loop::Loop> loop_{event_loop::Loop::Create()};
  std::unique_ptr<db::RedisDb> db_{db::RedisDb::Create()};
  ServerContext server_{.db = db_.get(),
                        .aof = nullptr,
                        .required_password = {},
                        .io_threads = {}};
  std::vector<std::unique_ptr<IoThread>> threads_;
  std::vector<std::unique_ptr<Subscriber>> subscribers_;
  std::unordered_map<Client*, Subscriber*> by_client_;
  std::function<void(Subscriber*)> before_run_;
  bool hold_{false};
  int next_number_{0};
};

std::string Echo(int number) {
  const std::string text = "E" + std::to_string(number);
  return "*2\r\n$4\r\nECHO\r\n$" + std::to_string(text.size()) + "\r\n" + text +
         "\r\n";
}

std::string EchoReply(int number) {
  const std::string text = "E" + std::to_string(number);
  return "$" + std::to_string(text.size()) + "\r\n" + text + "\r\n";
}

// Checks what one peer of Publisher received, as it comes: the replies to its
// numbered ECHO requests, "+S<n>" where a subscription starts before frame n,
// "+U<n>" where it ends before frame n, and the frames in between.
class ReceivedOrder {
 public:
  void Take(std::string_view bytes) {
    text_ += bytes;
    size_t start = 0;
    for (size_t end = 0; (end = text_.find("\r\n", start)) != std::string::npos;
         start = end + 2) {
      TakeLine(std::string_view(text_).substr(start, end - start));
    }
    text_.erase(0, start);
  }
  // Whether nothing came twice, in the wrong order, or outside of a
  // subscription.
  [[nodiscard]] bool Right() const { return right_; }
  [[nodiscard]] int Echoes() const { return echoes_; }
  [[nodiscard]] bool Subscribed() const { return subscribed_; }
  [[nodiscard]] int NextFrame() const { return next_frame_; }
  [[nodiscard]] int Frames() const { return frames_; }

 private:
  void TakeLine(std::string_view line) {
    if (line.starts_with('$')) {
      return;
    }
    const bool simple = line.starts_with('+');
    const char kind = line[simple ? 1 : 0];
    const int number = std::stoi(std::string(line.substr(simple ? 2 : 1)));
    switch (kind) {
      case 'E':
        right_ = right_ && number == echoes_++;
        break;
      case 'S':
        right_ = right_ && !subscribed_;
        subscribed_ = true;
        next_frame_ = number;
        break;
      case 'M':
        right_ = right_ && subscribed_ && number == next_frame_++;
        ++frames_;
        break;
      case 'U':
        right_ = right_ && subscribed_ && number == next_frame_;
        subscribed_ = false;
        break;
      default:
        right_ = false;
    }
  }
  std::string text_;
  bool right_{true};
  bool subscribed_{false};
  int echoes_{0};
  int next_frame_{0};
  int frames_{0};
};
}  // namespace

TEST(IoThreadTest, WakeupSignalsUntilDrained) {
  auto wakeup = Wakeup::Create();
  ASSERT_NE(wakeup, nullptr);
  EXPECT_EQ(event_loop::WaitForEvent(wakeup->ReadFd(),
                                     event_loop::EventFlag::kReadable, 0),
            0);
  wakeup->Signal();
  wakeup->Signal();
  EXPECT_NE(event_loop::WaitForEvent(wakeup->ReadFd(),
                                     event_loop::EventFlag::kReadable, 0),
            0);
  wakeup->Drain();
  EXPECT_EQ(event_loop::WaitForEvent(wakeup->ReadFd(),
                                     event_loop::EventFlag::kReadable, 0),
            0);
}

TEST(IoThreadTest, RunsCommandsOnTheMainThreadAndWritesReplies) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());

  Send(peer, "*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$1\r\nv\r\n");
  EXPECT_EQ(Receive(&main, peer, 5), "+OK\r\n");
  Send(peer, "*2\r\n$3\r\nGET\r\n$1\r\nk\r\n");
  EXPECT_EQ(Receive(&main, peer, 7), "$1\r\nv\r\n");

  const IoThreadInfo info = thread->Info();
  EXPECT_EQ(info.clients, 1);
  EXPECT_GE(info.reads_processed, 2);
  EXPECT_GE(info.writes_processed, 2);
  thread->Stop();
}

TEST(IoThreadTest, RunningFlagIsClearedBeforeTheQueueIsTakenAgain) {
  RunningFlag flag;
  EXPECT_TRUE(flag.Running());
  // A sender that queued while the flag was set sent no wakeup, so the
  // thread must look at its queue after the flag is cleared, not before.
  bool running_when_taken = true;

  const bool took = flag.SleepAndTake([&flag, &running_when_taken] {
    running_when_taken = flag.Running();
    return true;
  });

  EXPECT_TRUE(took);
  EXPECT_FALSE(running_when_taken);
  EXPECT_FALSE(flag.Running());
  EXPECT_FALSE(flag.SleepAndTake([] { return false; }));
  flag.SetRunning();
  EXPECT_TRUE(flag.Running());
}

TEST(IoThreadTest, NoRoundTripWaitsForATimerWhenWakeupsAreSkipped) {
  MainThread main;
  // Each side sleeps between requests, so each handoff either finds the
  // other awake and sends no wakeup, or finds it asleep and wakes it. A
  // wakeup skipped while the other side was going to sleep leaves the
  // request waiting until that side's poll gives up. With no timer due, a
  // poll waits a second: the main loop here has no timer, and the I/O
  // thread's is put a minute away instead of its usual 100 ms. A second is
  // far longer than any delay the machine's scheduling adds, so a round
  // trip that takes half of one lost a wakeup.
  constexpr int64_t kCronIntervalMs = 60'000;
  auto thread = main.StartThreadThatSkipsWakeups(kCronIntervalMs);
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());
  std::string received;
  main.Watch(peer, &received);
  int slow = 0;
  for (int i = 1; i <= 300; ++i) {
    const auto start = std::chrono::steady_clock::now();
    const std::string expected = ":" + std::to_string(i) + "\r\n";
    received.clear();
    Send(peer, "*2\r\n$4\r\nINCR\r\n$1\r\nn\r\n");
    while (received.size() < expected.size() &&
           std::chrono::steady_clock::now() - start < std::chrono::seconds(5)) {
      main.ProcessEvents();
    }
    ASSERT_EQ(received, expected);
    if (std::chrono::steady_clock::now() - start >=
        std::chrono::milliseconds(500)) {
      ++slow;
    }
  }
  EXPECT_EQ(slow, 0);
  thread->Stop();
}

TEST(IoThreadTest, HandsOverAPipelineAtOnceAndRepliesInOrder) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());

  std::string pipeline;
  std::string expected;
  for (int i = 0; i < 20; ++i) {
    pipeline += "*2\r\n$4\r\nINCR\r\n$1\r\nn\r\n";
    expected += ":" + std::to_string(i + 1) + "\r\n";
  }
  Send(peer, pipeline);
  EXPECT_EQ(Receive(&main, peer, expected.size()), expected);
  EXPECT_EQ(main.HandoffBatches(), 1);
  thread->Stop();
}

TEST(IoThreadTest, ReturnsSeveralClientsTogetherAndRepliesToEach) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  constexpr size_t kClients = 8;
  std::vector<std::unique_ptr<Client>> clients;
  std::vector<int> peers;
  for (size_t i = 0; i < kClients; ++i) {
    auto [client, peer] = main.Connect(thread.get());
    clients.push_back(std::move(client));
    peers.push_back(peer);
  }

  main.Hold();
  for (const int peer : peers) {
    Send(peer, "*2\r\n$4\r\nINCR\r\n$1\r\nn\r\n");
  }
  ASSERT_TRUE(main.RunUntil([&main] { return main.HeldCount() == kClients; }));
  main.ReturnHeld();
  for (size_t i = 0; i < kClients; ++i) {
    EXPECT_EQ(Receive(&main, peers[i], 4),
              ":" + std::to_string(i + 1) + "\r\n");
  }
  // Each client reads again after the batch that returned it.
  Send(peers.back(), "*2\r\n$4\r\nINCR\r\n$1\r\nn\r\n");
  EXPECT_EQ(Receive(&main, peers.back(), 4), ":9\r\n");
  thread->Stop();
}

TEST(IoThreadTest, ReturningNoClientsDoesNothing) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());

  thread->Return({});
  Send(peer, "*2\r\n$4\r\nINCR\r\n$1\r\nn\r\n");
  EXPECT_EQ(Receive(&main, peer, 4), ":1\r\n");
  thread->Stop();
}

TEST(IoThreadTest, ReadsInputThatArrivedWhileTheMainThreadHeldTheClient) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());

  main.Hold();
  Send(peer, "*2\r\n$4\r\nINCR\r\n$1\r\nn\r\n");
  ASSERT_TRUE(main.RunUntil([&main] { return main.HeldCount() == 1; }));
  // The socket turns readable while the client is away: the thread must
  // leave it alone, then read it once the client is back.
  Send(peer, "*2\r\n$4\r\nINCR\r\n$1\r\nn\r\n");
  main.RunFor(std::chrono::milliseconds(20));
  main.ReturnHeld();
  EXPECT_EQ(Receive(&main, peer, 8), ":1\r\n:2\r\n");
  thread->Stop();
}

TEST(IoThreadTest, ClosesAClientWhosePeerLeftWhileItWasHeld) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());

  main.Hold();
  Send(peer, "*1\r\n$4\r\nPING\r\n");
  ASSERT_TRUE(main.RunUntil([&main] { return main.HeldCount() == 1; }));
  shutdown(peer, SHUT_WR);
  main.RunFor(std::chrono::milliseconds(20));
  EXPECT_TRUE(main.Closed().empty());
  main.ReturnHeld();
  EXPECT_EQ(Receive(&main, peer, 7), "+PONG\r\n");
  ASSERT_TRUE(main.RunUntil([&main] { return main.Closed().size() == 1; }));
  thread->Stop();
}

TEST(IoThreadTest, HandsOverClosedClients) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [quitting, quitting_peer] = main.Connect(thread.get());
  auto [leaving, leaving_peer] = main.Connect(thread.get());

  // QUIT closes after its reply; a peer that hangs up closes at once.
  Send(quitting_peer, "*1\r\n$4\r\nQUIT\r\n");
  EXPECT_EQ(Receive(&main, quitting_peer, 5), "+OK\r\n");
  shutdown(leaving_peer, SHUT_WR);
  ASSERT_TRUE(main.RunUntil([&main] { return main.Closed().size() == 2; }));
  for (Client* const client : main.Closed()) {
    EXPECT_EQ(client->Connection()->State(),
              connection::ConnectionState::kClosed);
  }
  thread->Stop();
}

TEST(IoThreadTest, PausedThreadHandlesNothingUntilResumed) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());
  // Let the thread start reading the client before pausing it.
  Send(peer, "*1\r\n$4\r\nPING\r\n");
  EXPECT_EQ(Receive(&main, peer, 7), "+PONG\r\n");

  thread->Pause();
  Send(peer, "*1\r\n$4\r\nPING\r\n");
  main.RunFor(std::chrono::milliseconds(100));
  EXPECT_EQ(main.HandoffBatches(), 1);
  thread->Resume();
  EXPECT_EQ(Receive(&main, peer, 7), "+PONG\r\n");
  thread->Stop();
}

TEST(IoThreadTest, ReleasesAnIdleClientsBuffersOnItsThread) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());
  Send(peer, "*1\r\n$4\r\nPING\r\n");
  EXPECT_EQ(Receive(&main, peer, 7), "+PONG\r\n");

  EXPECT_EQ(WaitForReleasedBuffers(thread.get(), client.get()), 0);

  Send(peer, "*1\r\n$4\r\nPING\r\n");
  EXPECT_EQ(Receive(&main, peer, 7), "+PONG\r\n");
  thread->Stop();
}

TEST(IoThreadTest, ReleasesTheRedirectedRepliesOfAnIdleClient) {
  Publisher main;
  Publisher::Subscriber* const staying = main.ConnectSubscriber();
  Publisher::Subscriber* const leaving = main.ConnectSubscriber();
  // Below Frame::kMinSharedBytes, so the replies are copied into the queue and
  // the string they were collected in keeps its storage.
  std::string request;
  std::string reply;
  for (int i = 0; i < 80; ++i) {
    request += Echo(i);
    reply += EchoReply(i);
  }
  ASSERT_LT(reply.size(), Frame::kMinSharedBytes);
  for (Publisher::Subscriber* const subscriber : {staying, leaving}) {
    main.HoldWithRequest(subscriber, request);
    if (subscriber == leaving) {
      Publisher::Unsubscribe(subscriber);
    }
    main.Run(subscriber, /*keep=*/true);
    EXPECT_GE(subscriber->client->Push()->ReplyCapacity(), reply.size());
    Publisher::GiveBack(subscriber);
    EXPECT_EQ(main.Read(subscriber, reply.size()), reply);
  }
  for (Publisher::Subscriber* const subscriber : {staying, leaving}) {
    EXPECT_EQ(WaitForReleasedBuffers(&main.Thread(), subscriber->client.get()),
              0);
    // They come back with the next request.
    main.HoldWithRequest(subscriber, request);
    main.Run(subscriber);
    EXPECT_EQ(main.Read(subscriber, reply.size()), reply);
  }
}

TEST(IoThreadTest, StopsWithClientsStillAssigned) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());
  Send(peer, "*1\r\n$4\r\nPING\r\n");
  EXPECT_EQ(Receive(&main, peer, 7), "+PONG\r\n");
  // The thread stops first; the client then closes its socket alone.
  thread->Stop();
  client.reset();
  thread.reset();
}

TEST(IoThreadTest, SubscribersGetEachFrameAndReplyOnceAndInOrder) {
  constexpr size_t kClients = 16;
  constexpr int kEchoes = 400;
  Publisher main(2);
  // Seeded with constants, so that a failure can be repeated.
  // NOLINTNEXTLINE(bugprone-random-generator-seed)
  std::mt19937 random(7);
  std::vector<int> peers;
  peers.reserve(kClients);
  for (size_t i = 0; i < kClients; ++i) {
    peers.push_back(main.Connect()->peer);
  }
  main.SetBeforeRun([&main, &random](Publisher::Subscriber* const subscriber) {
    if (random() % 4 != 0) {
      return;
    }
    // The confirmations a SUBSCRIBE and an UNSUBSCRIBE would send.
    const std::string number = std::to_string(main.NextNumber()) + "\r\n";
    if (subscriber->subscribed) {
      subscriber->client->AddReply("+U" + number);
      Publisher::Unsubscribe(subscriber);
    } else {
      Publisher::Subscribe(subscriber);
      subscriber->client->AddReply("+S" + number);
    }
  });

  // The peers send pipelines and read on a thread of their own, so that both
  // sides of each client are busy at once.
  std::vector<ReceivedOrder> received(kClients);
  std::atomic<bool> all_echoed{false};
  std::atomic<bool> stop{false};
  std::thread peer_thread([&peers, &received, &all_echoed, &stop] {
    std::vector<int> sent(kClients, 0);
    // NOLINTNEXTLINE(bugprone-random-generator-seed)
    std::mt19937 pipeline_random(11);
    while (!stop.load()) {
      bool done = true;
      for (size_t i = 0; i < kClients; ++i) {
        // At most one pipeline is unanswered, so that there are many.
        if (sent[i] < kEchoes && received[i].Echoes() == sent[i]) {
          std::string pipeline;
          for (size_t count = 1 + (pipeline_random() % 8);
               count > 0 && sent[i] < kEchoes; --count) {
            pipeline += Echo(sent[i]++);
          }
          Send(peers[i], pipeline);
        }
        received[i].Take(Publisher::ReadNow(peers[i]));
        done = done && received[i].Echoes() == kEchoes;
      }
      if (done) {
        all_echoed.store(true);
      }
    }
  });
  EXPECT_TRUE(main.RunUntil([&main, &random, &all_echoed] {
    for (size_t count = random() % 4; count > 0; --count) {
      // Copied and shared frames, in one batch.
      main.Publish(random() % 3 == 0 ? Frame::kMinSharedBytes : 0);
    }
    main.SendOutput();
    return all_echoed.load();
  }));
  EXPECT_TRUE(main.RunUntil([&main] { return main.AllTried(); }));
  stop.store(true);
  peer_thread.join();

  int frames = 0;
  for (size_t i = 0; i < kClients; ++i) {
    ReceivedOrder& order = received[i];
    EXPECT_TRUE(main.RunUntil([&main, &order, &peers, i] {
      order.Take(Publisher::ReadNow(peers[i]));
      return !order.Subscribed() || order.NextFrame() == main.NextNumber();
    }));
    EXPECT_TRUE(order.Right()) << "client " << i;
    EXPECT_EQ(order.Echoes(), kEchoes);
    EXPECT_EQ(order.Subscribed(), main.At(i).subscribed);
    frames += order.Frames();
  }
  EXPECT_GT(frames, 0);
}

TEST(IoThreadTest, ListedClientsUnsubscribeGoOnOrDisconnect) {
  // More than one iteration writes to, so that some stay listed.
  constexpr size_t kClients = 300;
  constexpr size_t kThird = kClients / 3;
  Publisher main;
  std::vector<Publisher::Subscriber*> clients;
  clients.reserve(kClients);
  for (size_t i = 0; i < kClients; ++i) {
    clients.push_back(main.ConnectSubscriber());
  }
  // The first third unsubscribes. The thread gets their return right after
  // the entries that list everyone.
  for (size_t i = 0; i < kThird; ++i) {
    main.HoldWithRequest(clients[i], Echo(0));
  }
  // The last third's peers leave while the thread stands still, so it finds
  // them gone in the poll after its first writes.
  main.Thread().Pause();
  for (size_t i = 2 * kThird; i < kClients; ++i) {
    Publisher::ClosePeer(clients[i]);
  }
  main.Publish();
  for (size_t i = 0; i < kThird; ++i) {
    Publisher::Unsubscribe(clients[i]);
    main.Run(clients[i]);
    // An ordinary client again, whose replies take the short way.
    EXPECT_FALSE(clients[i]->client->Push()->redirected);
  }
  main.Publish();
  main.SendOutput();
  main.Thread().Resume();

  EXPECT_TRUE(main.RunUntil([&clients] {
    return std::ranges::all_of(
        std::span(clients).subspan(2 * kThird),
        [](const auto* client) { return client->released == 1; });
  }));
  const std::string first = Publisher::Message(0);
  const std::string second = Publisher::Message(1);
  for (size_t i = 0; i < 2 * kThird; ++i) {
    const std::string expected =
        i < kThird ? first + EchoReply(0) : first + second;
    EXPECT_EQ(main.Read(clients[i], expected.size()), expected);
  }
  EXPECT_TRUE(main.RunUntil([&main] { return main.AllTried(); }));
  // Those that are left still get replies, and messages only if subscribed.
  main.Publish();
  main.SendOutput();
  for (size_t i = 0; i < 2 * kThird; ++i) {
    main.HoldWithRequest(clients[i], Echo(1));
    main.Run(clients[i]);
    const std::string expected =
        (i < kThird ? "" : Publisher::Message(2)) + EchoReply(1);
    EXPECT_EQ(main.Read(clients[i], expected.size()), expected);
    EXPECT_EQ(clients[i]->closed, 0);
  }
  EXPECT_EQ(main.Thread().QueuedFrameBytes(), 0);
  EXPECT_EQ(main.Thread().LaggingClients(), 0);
}

TEST(IoThreadTest, FreesASubscriberOnceWhereverItsPeerLeaves) {
  enum class Step : uint8_t {
    kBeforeAnyOutput,
    kWithOutputQueued,
    kWhileMainThreadHolds,
    kBeforeItUnsubscribes,
    kWithASocketThatIsFull,
  };
  for (const Step step :
       {Step::kBeforeAnyOutput, Step::kWithOutputQueued,
        Step::kWhileMainThreadHolds, Step::kBeforeItUnsubscribes,
        Step::kWithASocketThatIsFull}) {
    SCOPED_TRACE(static_cast<int>(step));
    Publisher main;
    Publisher::Subscriber* const leaving = main.ConnectSubscriber();
    Publisher::Subscriber* const staying = main.ConnectSubscriber();
    switch (step) {
      case Step::kBeforeAnyOutput:
        Publisher::ClosePeer(leaving);
        break;
      case Step::kWithOutputQueued:
        main.Publish();
        Publisher::ClosePeer(leaving);
        main.Publish(Frame::kMinSharedBytes);
        break;
      case Step::kWhileMainThreadHolds:
      case Step::kBeforeItUnsubscribes:
        main.HoldWithRequest(leaving, Echo(0));
        Publisher::ClosePeer(leaving);
        main.Publish();
        main.SendOutput();
        // The write fails, but the client is the main thread's until it goes
        // back.
        EXPECT_TRUE(main.RunUntil([&main] { return main.AllTried(); }));
        EXPECT_EQ(leaving->closed, 0);
        main.Publish();
        if (step == Step::kBeforeItUnsubscribes) {
          Publisher::Unsubscribe(leaving);
        }
        main.Run(leaving);
        break;
      case Step::kWithASocketThatIsFull:
        main.Publish(size_t{8} * 1024 * 1024);
        main.SendOutput();
        EXPECT_TRUE(main.RunUntil(
            [&main] { return main.Thread().LaggingClients() == 2; }));
        Publisher::ClosePeer(leaving);
        break;
    }
    // Entries go on until the main thread learns that the client is closed.
    main.Publish();
    main.SendOutput();
    EXPECT_TRUE(main.RunUntil([leaving] { return leaving->released == 1; }));
    EXPECT_EQ(leaving->closed, 1);
    EXPECT_EQ(staying->closed, 0);

    // The other one got all of it, and nothing counts the one that left.
    ReceivedOrder order;
    order.Take("+S0\r\n");
    EXPECT_TRUE(main.RunUntil([&main, &order, staying] {
      order.Take(Publisher::ReadNow(staying->peer));
      return order.NextFrame() == main.NextNumber();
    }));
    EXPECT_TRUE(order.Right());
    EXPECT_TRUE(main.RunUntil([&main] {
      return main.AllTried() && main.Thread().LaggingClients() == 0;
    }));
    EXPECT_EQ(main.Thread().QueuedFrameBytes(), 0);
  }
}

TEST(IoThreadTest, AReplyThatEndsTheConnectionFollowsTheFramesBeforeIt) {
  Publisher main;
  Publisher::Subscriber* const subscriber = main.ConnectSubscriber();
  Publisher::Subscriber* const other = main.ConnectSubscriber();
  main.HoldWithRequest(subscriber, Echo(0) + "*1\r\n$4\r\nQUIT\r\n" + Echo(1));
  main.Publish();
  main.Publish(Frame::kMinSharedBytes);
  // The thread writes these while QUIT runs here, so it must not look at what
  // QUIT sets (ThreadSanitizer would tell).
  main.SendOutput();
  main.Run(subscriber, /*keep=*/true);
  main.Publish();
  // The thread writes the replies while this thread still has the client, and
  // leaves the connection open until it comes back.
  const std::string expected = Publisher::Message(0) +
                               Publisher::Message(1, Frame::kMinSharedBytes) +
                               EchoReply(0) + "+OK\r\n";
  main.SendOutput();
  EXPECT_EQ(main.Read(subscriber, expected.size()), expected);
  EXPECT_EQ(subscriber->closed, 0);
  EXPECT_TRUE(subscriber->client->ShouldCloseAfterReply());
  Publisher::GiveBack(subscriber);
  // This thread has not heard yet that the connection is closed.
  main.Publish();
  main.SendOutput();
  EXPECT_EQ(main.ReadToEnd(subscriber), "");
  EXPECT_TRUE(
      main.RunUntil([subscriber] { return subscriber->released == 1; }));
  EXPECT_EQ(subscriber->closed, 1);

  // The other one got the frames before the QUIT and those after it.
  const std::string all = Publisher::Message(0) +
                          Publisher::Message(1, Frame::kMinSharedBytes) +
                          Publisher::Message(2) + Publisher::Message(3);
  EXPECT_EQ(main.Read(other, all.size()), all);
  EXPECT_EQ(subscriber->released, 1);
}

TEST(IoThreadTest, RepliesBeforeARedirectStayFirst) {
  Publisher main;
  Publisher::Subscriber* const subscriber = main.Connect();
  main.HoldWithRequest(subscriber, Echo(0));
  subscriber->client->AddReply(std::string_view("+before\r\n"));
  Publisher::Subscribe(subscriber);
  main.Publish();
  main.Run(subscriber);
  const std::string expected =
      "+before\r\n" + Publisher::Message(0) + EchoReply(0);
  EXPECT_EQ(main.Read(subscriber, expected.size()), expected);
}

TEST(IoThreadTest, RedirectsEveryKindOfReply) {
  Publisher main;
  Publisher::Subscriber* const subscriber = main.ConnectSubscriber();
  main.HoldWithRequest(subscriber, Echo(0));
  Client* const client = subscriber->client.get();
  const std::string moved(5000, 'm');
  const auto stored = std::make_shared<const std::string>(20000, 's');
  const auto small = std::make_shared<const std::string>("small");
  EXPECT_EQ(client->AddIntegerReply(42), 5);
  EXPECT_EQ(client->AddReply(std::string(moved)), moved.size());
  EXPECT_EQ(client->AddReply(std::string("*1\r\n"), std::string(":7\r\n")), 8);
  EXPECT_EQ(client->AddBulkReply("text"), 10);
  EXPECT_EQ(client->AddBulkReply(small), 11);
  EXPECT_EQ(client->AddBulkReply(stored), 20010);
  // The large value is queued by reference, once.
  EXPECT_EQ(stored.use_count(), 2);
  main.Run(subscriber);
  const std::string expected = ":42\r\n" + moved + "*1\r\n:7\r\n" +
                               "$4\r\ntext\r\n$5\r\nsmall\r\n$20000\r\n" +
                               *stored + "\r\n" + EchoReply(0);
  EXPECT_EQ(main.Read(subscriber, expected.size()), expected);
  EXPECT_TRUE(main.RunUntil([&stored] { return stored.use_count() == 1; }));
}

TEST(IoThreadTest, OnlyAppendsForAFullSocketAndWakesWhenItCatchesUp) {
  Publisher main;
  Publisher::Subscriber* const subscriber = main.ConnectSubscriber();
  constexpr size_t kFrameBytes = size_t{1024} * 1024;
  std::string expected;
  for (int i = 0; i < 6; ++i) {
    expected += Publisher::Message(main.NextNumber(), kFrameBytes);
    main.Publish(kFrameBytes);
  }
  main.SendOutput();
  // Tried means tried: what the socket did not take no longer counts.
  EXPECT_TRUE(main.RunUntil([&main] { return main.AllTried(); }));
  EXPECT_EQ(main.Thread().LaggingClients(), 1);
  EXPECT_TRUE(subscriber->client->Push()->lagging.load());

  // No later frame makes the thread try the full socket.
  const uint64_t writes = main.Thread().Info().writes_processed;
  for (int i = 0; i < 100; ++i) {
    expected += Publisher::Message(main.NextNumber());
    main.Publish();
    main.SendOutput();
  }
  EXPECT_TRUE(main.RunUntil([&main] { return main.AllTried(); }));
  EXPECT_EQ(main.Thread().Info().writes_processed, writes);

  // The main loop, which has no timer, sleeps for a second if nobody wakes
  // it. The peer reads on another thread.
  main.Thread().WakeWhenNoneLags();
  std::string received;
  std::chrono::steady_clock::time_point caught_up;
  std::thread reader(
      [&main, &received, &expected, &caught_up, peer = subscriber->peer] {
        const auto deadline =
            std::chrono::steady_clock::now() + std::chrono::seconds(30);
        while ((received.size() < expected.size() ||
                main.Thread().LaggingClients() != 0) &&
               std::chrono::steady_clock::now() < deadline) {
          received += Publisher::ReadNow(peer);
        }
        caught_up = std::chrono::steady_clock::now();
      });
  const auto start = std::chrono::steady_clock::now();
  while (main.Thread().LaggingClients() != 0 &&
         std::chrono::steady_clock::now() - start < std::chrono::seconds(30)) {
    main.WaitForEvent();
  }
  const auto woken = std::chrono::steady_clock::now();
  reader.join();
  EXPECT_LT(woken - caught_up, std::chrono::milliseconds(500));
  EXPECT_EQ(main.Thread().LaggingClients(), 0);
  EXPECT_FALSE(subscriber->client->Push()->lagging.load());
  EXPECT_TRUE(received == expected);
}

TEST(IoThreadTest, WritesTheBacklogOfAClientTheMainThreadHolds) {
  Publisher main;
  Publisher::Subscriber* const subscriber = main.ConnectSubscriber();
  constexpr size_t kFrameBytes = size_t{4} * 1024 * 1024;
  main.Publish(kFrameBytes);
  main.SendOutput();
  EXPECT_TRUE(main.RunUntil([&main] { return main.AllTried(); }));
  // The socket is full when the client is handed over, and nothing new comes
  // for it while its commands wait.
  main.HoldWithRequest(subscriber, Echo(0));
  const std::string message = Publisher::Message(0, kFrameBytes);
  EXPECT_TRUE(main.Read(subscriber, message.size()) == message);
  EXPECT_TRUE(subscriber->held);
  main.Run(subscriber);
  EXPECT_EQ(main.Read(subscriber, EchoReply(0).size()), EchoReply(0));
}

TEST(IoThreadTest, AClientThatUnsubscribesNoLongerLags) {
  Publisher main;
  Publisher::Subscriber* const subscriber = main.ConnectSubscriber();
  constexpr size_t kFrameBytes = size_t{6} * 1024 * 1024;
  main.Publish(kFrameBytes);
  main.SendOutput();
  EXPECT_TRUE(main.RunUntil([&main] { return main.AllTried(); }));
  EXPECT_EQ(main.Thread().LaggingClients(), 1);
  main.HoldWithRequest(subscriber, Echo(0));
  Publisher::Unsubscribe(subscriber);
  main.Run(subscriber);
  // Its peer has read nothing yet, but no publisher waits for it now.
  EXPECT_TRUE(
      main.RunUntil([&main] { return main.Thread().LaggingClients() == 0; }));
  const std::string expected =
      Publisher::Message(0, kFrameBytes) + EchoReply(0);
  EXPECT_TRUE(main.Read(subscriber, expected.size()) == expected);
}

TEST(IoThreadTest, WakesTheMainThreadOnceEnoughOutputWasTried) {
  Publisher main;
  for (int i = 0; i < 300; ++i) {
    main.ConnectSubscriber();
  }
  int slow = 0;
  for (int round = 0; round < 50; ++round) {
    main.Publish();
    main.SendOutput();
    const auto start = std::chrono::steady_clock::now();
    const uint64_t left = round % 2 == 0 ? 0 : 2000;
    main.Thread().WakeWhenTried(left);
    // As the server does: ask, look again, and only then sleep. A lost
    // wakeup leaves the loop asleep for a second, since it has no timer.
    while (main.Thread().UntriedBytes() > left) {
      main.WaitForEvent();
      main.Thread().WakeWhenTried(left);
    }
    if (std::chrono::steady_clock::now() - start >=
        std::chrono::milliseconds(500)) {
      ++slow;
    }
  }
  EXPECT_EQ(slow, 0);
}

TEST(IoThreadTest, PausedThreadKeepsQueuedOutputForLater) {
  constexpr size_t kClients = 300;
  Publisher main;
  for (size_t i = 0; i < kClients; ++i) {
    main.ConnectSubscriber();
  }
  main.Thread().Pause();
  main.Publish();
  main.SendOutput();
  main.Publish(Frame::kMinSharedBytes);
  main.SendOutput();
  EXPECT_EQ(main.Thread().QueuedFrameBytes(),
            Publisher::Message(0).size() +
                Publisher::Message(1, Frame::kMinSharedBytes).size());
  for (size_t i = 0; i < kClients; ++i) {
    EXPECT_EQ(Publisher::ReadNow(main.At(i).peer), "");
  }
  main.Thread().Resume();
  const std::string expected =
      Publisher::Message(0) + Publisher::Message(1, Frame::kMinSharedBytes);
  for (size_t i = 0; i < kClients; ++i) {
    EXPECT_EQ(main.Read(&main.At(i), expected.size()), expected);
  }
}

TEST(IoThreadTest, AFrameGoesOnInTheNextBatch) {
  // A message to very many clients is sent in several batches.
  Publisher main;
  Publisher::Subscriber* const first = main.ConnectSubscriber();
  Publisher::Subscriber* const second = main.ConnectSubscriber();
  const Frame message("+message\r\n");
  const Frame other("+other\r\n");
  first->thread->QueueOutput(first->client.get(), message);
  main.SendOutput();
  first->thread->QueueOutput(first->client.get(), other);
  second->thread->QueueOutput(second->client.get(), message);
  second->thread->QueueOutput(second->client.get(), other);
  main.SendOutput();
  const std::string expected = "+message\r\n+other\r\n";
  EXPECT_EQ(main.Read(first, expected.size()), expected);
  EXPECT_EQ(main.Read(second, expected.size()), expected);
}

TEST(IoThreadTest, StopWritesOnceToEveryClientWithQueuedOutput) {
  constexpr size_t kClients = 300;
  Publisher main;
  for (size_t i = 0; i < kClients; ++i) {
    main.ConnectSubscriber();
  }
  main.HoldWithRequest(&main.At(0), Echo(0));
  // Paused, the thread cannot take anything before it is told to stop.
  main.Thread().Pause();
  main.Publish();
  main.Run(&main.At(0));
  main.SendOutput();
  // A batch that was not sent, as after a failed AOF flush, never leaves.
  main.Publish();
  main.Stop();
  for (size_t i = 0; i < kClients; ++i) {
    EXPECT_EQ(Publisher::ReadNow(main.At(i).peer),
              Publisher::Message(0) + (i == 0 ? EchoReply(0) : ""));
  }
}

TEST(IoThreadTest, StopWritesTheRepliesOfClientsGivenBackBefore) {
  // Ordinary clients, whose replies no entry carries.
  constexpr int kClients = 20;
  Publisher main;
  for (int i = 0; i < kClients; ++i) {
    main.HoldWithRequest(main.Connect(), Echo(i));
  }
  main.Thread().Pause();
  for (int i = 0; i < kClients; ++i) {
    main.Run(&main.At(static_cast<size_t>(i)));
  }
  main.Stop();
  for (int i = 0; i < kClients; ++i) {
    EXPECT_EQ(Publisher::ReadNow(main.At(static_cast<size_t>(i)).peer),
              EchoReply(i));
  }
}

TEST(IoThreadTest, StopWritesToAClientWhoseSocketWasFull) {
  Publisher main;
  Publisher::Subscriber* const subscriber = main.ConnectSubscriber();
  constexpr size_t kFrameBytes = size_t{1024} * 1024;
  main.Publish(kFrameBytes);
  main.SendOutput();
  EXPECT_TRUE(main.RunUntil([&main] { return main.AllTried(); }));
  // The peer makes room while the thread is paused, so its write callback
  // cannot run, and one more frame comes before the stop.
  main.Thread().Pause();
  std::string received = Publisher::ReadNow(subscriber->peer);
  EXPECT_LT(received.size(), kFrameBytes);
  main.Publish();
  main.SendOutput();
  main.Stop();
  const std::string last = Publisher::ReadNow(subscriber->peer);
  EXPECT_FALSE(last.empty());
  received += last;
  const std::string expected =
      Publisher::Message(0, kFrameBytes) + Publisher::Message(1);
  EXPECT_TRUE(expected.starts_with(received));
}

TEST(IoThreadTest, AssigningAClientSendsNoQueuedOutput) {
  Publisher main;
  Publisher::Subscriber* const subscriber = main.ConnectSubscriber();
  main.Publish();
  // Under `appendfsync always` the output waits for the AOF, and a client
  // that connects meanwhile must not send it.
  Publisher::Subscriber* const other = main.Connect();
  main.HoldWithRequest(other, Echo(0));
  EXPECT_TRUE(main.Thread().HasQueuedOutput());
  EXPECT_EQ(Publisher::ReadNow(subscriber->peer), "");
  // Giving a client back does.
  main.Run(other);
  EXPECT_FALSE(main.Thread().HasQueuedOutput());
  EXPECT_EQ(main.Read(subscriber, Publisher::Message(0).size()),
            Publisher::Message(0));
}

TEST(IoThreadTest, ClosesASubscriberPastItsHardLimit) {
  constexpr OutputBufferLimits kLimits{
      .resume_bytes = 0, .soft_bytes = 0, .hard_bytes = size_t{1024} * 1024};
  // Its messages pass the limit on the I/O thread.
  Publisher main;
  Publisher::Subscriber* const slow = main.ConnectSubscriber(kLimits);
  for (int i = 0; i < 40; ++i) {
    main.Publish(size_t{64} * 1024);
  }
  main.SendOutput();
  EXPECT_TRUE(main.RunUntil([slow] { return slow->released == 1; }));
  EXPECT_EQ(slow->closed, 1);

  // Its own replies to one read pass it on the main thread, which then runs
  // no more of its requests and sends none of the replies.
  constexpr size_t kReplyBytes = size_t{600} * 1024;
  Publisher::Subscriber* const greedy = main.ConnectSubscriber(kLimits);
  main.HoldWithRequest(greedy, Echo(0) + Echo(1));
  EXPECT_NE(greedy->client->AddReply(std::string(kReplyBytes, 'a')), 0);
  EXPECT_EQ(greedy->client->AddReply(std::string(kReplyBytes, 'b')), 0);
  EXPECT_EQ(greedy->client->AddReply(std::string_view("c")), 0);
  EXPECT_TRUE(greedy->client->ShouldCloseAfterReply());
  main.Run(greedy);
  EXPECT_EQ(main.ReadToEnd(greedy), "");
  EXPECT_TRUE(main.RunUntil([greedy] { return greedy->released == 1; }));
}

TEST(IoThreadDeathTest, AbortsWhenAClientComesBackTwice) {
  // The I/O thread starts inside the statement: the child process that runs
  // it is forked from this thread alone.
  EXPECT_DEATH(ReturnAHandoffTwice(), "Check failed: client->HandedToMain");
}
}  // namespace erukv

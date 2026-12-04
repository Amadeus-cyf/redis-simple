#include "server/io_thread.h"

#include <gtest/gtest.h>
#include <sys/socket.h>
#include <unistd.h>

#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#include "connection/connection.h"
#include "containers/reply_buffer.h"
#include "event_loop/loop.h"
#include "server/client.h"
#include "server/db/db.h"
#include "server/idle_client_sweeper.h"
#include "tcp/tcp.h"

namespace redis_simple {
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
            if (handoff.closed) {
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

  // Two rounds of the thread's sweeper pass with no request.
  main.RunFor(std::chrono::milliseconds(2500));
  // A paused thread touches no client, so this thread may read one.
  thread->Pause();
  EXPECT_EQ(client->BufferCapacity(), 0);
  thread->Resume();

  Send(peer, "*1\r\n$4\r\nPING\r\n");
  EXPECT_EQ(Receive(&main, peer, 7), "+PONG\r\n");
  thread->Stop();
}

TEST(IoThreadTest, ClientsGiveTheThreadTheirQueryBufferOnceTheirRequestsRan) {
  MainThread main;
  auto thread = main.StartThread();
  ASSERT_NE(thread, nullptr);
  auto [first, first_peer] = main.Connect(thread.get());
  auto [second, second_peer] = main.Connect(thread.get());
  Send(first_peer, "*1\r\n$4\r\nPING\r\n");
  EXPECT_EQ(Receive(&main, first_peer, 7), "+PONG\r\n");
  Send(second_peer, "*1\r\n$4\r\nPING\r\n");
  EXPECT_EQ(Receive(&main, second_peer, 7), "+PONG\r\n");

  // Each returned its query buffer to the thread with its reply, and holds
  // at most its reply buffer, which the idle sweep may have freed too.
  thread->Pause();
  EXPECT_LE(first->BufferCapacity(), containers::ReplyBuffer::kFirstBufferSize);
  EXPECT_LE(second->BufferCapacity(),
            containers::ReplyBuffer::kFirstBufferSize);
  thread->Resume();
  thread->Stop();
}

TEST(IoThreadTest, ClientGivesTheThreadItsQueryBufferWhenItReadsNoRequest) {
  MainThread main;
  // The thread's timer is put a minute away, so no idle sweep frees the
  // client's buffers during the test: only the read's return can.
  constexpr int64_t kCronIntervalMs = 60'000;
  auto thread = main.StartThread(nullptr, kCronIntervalMs);
  ASSERT_NE(thread, nullptr);
  auto [client, peer] = main.Connect(thread.get());
  // An empty line is skipped without a reply, as in Redis, so the read
  // frames no request and the client stays on its thread.
  Send(peer, "\r\n");
  EXPECT_TRUE(
      main.RunUntil([&thread] { return thread->Info().reads_processed > 0; }));

  // Pausing waits for the read callback to finish.
  thread->Pause();
  EXPECT_EQ(client->BufferCapacity(), 0);
  EXPECT_EQ(main.HandoffBatches(), 0);
  thread->Resume();
  thread->Stop();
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

TEST(IoThreadDeathTest, AbortsWhenAClientComesBackTwice) {
  // The I/O thread starts inside the statement: the child process that runs
  // it is forked from this thread alone.
  EXPECT_DEATH(ReturnAHandoffTwice(),
               "Check failed: message.client->HandedToMain");
}
}  // namespace redis_simple

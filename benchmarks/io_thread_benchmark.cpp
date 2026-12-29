#include <benchmark/benchmark.h>
#include <poll.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <memory>
#include <span>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#include "connection/connection.h"
#include "event_loop/loop.h"
#include "server/client.h"
#include "server/db/db.h"
#include "server/io_thread.h"
#include "server/push_state.h"
#include "server/server_context.h"
#include "tcp/tcp.h"

// Output the main thread queues for clients their I/O threads own, as a
// message to many subscribers does. Their times depend on the scheduler, so
// compare instructions: benchmarks/README.md has the command.
namespace erukv {
namespace {
// Clients on I/O threads, and this thread's side of them.
class Subscribers {
 public:
  Subscribers(size_t thread_count, size_t client_count) {
    // Two descriptors a client, and some to spare. Only raised: Valgrind
    // keeps its own descriptors just below the limit it started with.
    const rlim_t descriptors = (2 * client_count) + 100;
    rlimit limit{};
    if (getrlimit(RLIMIT_NOFILE, &limit) == 0 && limit.rlim_cur < descriptors) {
      limit.rlim_cur = std::min(limit.rlim_max, descriptors);
      setrlimit(RLIMIT_NOFILE, &limit);
    }
    for (size_t index = 0; index < thread_count; ++index) {
      threads_.push_back(IoThread::Create(
          index + 1, loop_.get(),
          [this](IoThread* const thread,
                 std::vector<IoThread::Handoff>* const handoffs) {
            for (const IoThread::Handoff& handoff : *handoffs) {
              Client* const client = handoff.client;
              client->RedirectReplies(thread);
              client->RunParsedQueries();
              thread->Return(std::span<Client* const>(&client, 1));
              ++subscribed_;
            }
          }));
    }
    for (size_t index = 0; index < client_count; ++index) {
      Connect(threads_[index % thread_count].get());
    }
    while (subscribed_ < client_count) {
      loop_->ProcessEvents();
    }
    WaitUntilTried();
  }
  Subscribers(const Subscribers&) = delete;
  Subscribers& operator=(const Subscribers&) = delete;
  Subscribers(Subscribers&&) = delete;
  Subscribers& operator=(Subscribers&&) = delete;
  ~Subscribers() {
    for (const std::unique_ptr<IoThread>& thread : threads_) {
      thread->Stop();
    }
    clients_.clear();
    for (const int peer : peers_) {
      close(peer);
    }
  }

  [[nodiscard]] const std::vector<int>& Peers() const { return peers_; }

  // What a PUBLISH and the end of its event-loop iteration do. A function of
  // its own, so that a profile tells it from the waiting.
  [[gnu::noinline]] void Publish(const Frame& frame) {
    for (const auto& [client, thread] : clients_) {
      thread->QueueOutput(client.get(), frame);
    }
    for (const std::unique_ptr<IoThread>& thread : threads_) {
      thread->SendOutput();
    }
  }
  void WaitUntilTried() {
    for (const std::unique_ptr<IoThread>& thread : threads_) {
      while (thread->HasQueuedOutput() || thread->UntriedBytes() > 0) {
        thread->WakeWhenTried(0);
        if (thread->UntriedBytes() > 0) {
          loop_->ProcessEvents();
        }
      }
    }
  }

 private:
  void Connect(IoThread* const thread) {
    std::array<int, 2> fds{};
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, fds.data()) != 0) {
      return;
    }
    tcp::NonBlock(fds[0]);
    tcp::NonBlock(fds[1]);
    auto connection = std::make_unique<connection::Connection>(
        connection::Context{.loop = thread->Loop(), .fd = fds[0]});
    connection->SetState(connection::ConnectionState::kConnected);
    clients_.emplace_back(Client::Create(std::move(connection), &server_),
                          thread);
    peers_.push_back(fds[1]);
    thread->Assign(clients_.back().first.get());
    constexpr std::string_view kRequest = "PING\r\n";
    if (write(fds[1], kRequest.data(), kRequest.size()) < 0) {
      std::abort();
    }
  }

  std::unique_ptr<event_loop::Loop> loop_{event_loop::Loop::Create()};
  std::unique_ptr<db::RedisDb> db_{db::RedisDb::Create()};
  ServerContext server_{.db = db_.get(),
                        .aof = nullptr,
                        .required_password = {},
                        .io_threads = {}};
  std::vector<std::unique_ptr<IoThread>> threads_;
  std::vector<std::pair<std::unique_ptr<Client>, IoThread*>> clients_;
  std::vector<int> peers_;
  size_t subscribed_{0};
};

// Reads what the peers get, on a thread of its own.
class PeerReader {
 public:
  explicit PeerReader(const std::vector<int>& peers)
      : thread_([this, &peers] {
          std::vector<pollfd> ready;
          ready.reserve(peers.size());
          for (const int peer : peers) {
            ready.push_back({.fd = peer, .events = POLLIN, .revents = 0});
          }
          std::array<char, 4096> buffer{};
          while (!stop_.load()) {
            poll(ready.data(), static_cast<nfds_t>(ready.size()), 10);
            for (const pollfd& peer : ready) {
              if ((peer.revents & POLLIN) != 0) {
                benchmark::DoNotOptimize(
                    read(peer.fd, buffer.data(), buffer.size()));
              }
            }
          }
        }) {}
  PeerReader(const PeerReader&) = delete;
  PeerReader& operator=(const PeerReader&) = delete;
  PeerReader(PeerReader&&) = delete;
  PeerReader& operator=(PeerReader&&) = delete;
  ~PeerReader() {
    stop_.store(true);
    thread_.join();
  }

 private:
  std::atomic<bool> stop_{false};
  std::thread thread_;
};

// One message of `bytes` to 1,000 clients on three threads, until each was
// written to.
void IoThreadOutput(benchmark::State& state) {
  constexpr size_t kThreads = 3;
  constexpr size_t kClients = 1000;
  const std::string message(static_cast<size_t>(state.range(0)), 'm');
  Subscribers subscribers(kThreads, kClients);
  const PeerReader reader(subscribers.Peers());
  for (auto _ : state) {
    (void)_;
    subscribers.Publish(Frame(message));
    subscribers.WaitUntilTried();
  }
  state.SetItemsProcessed(state.iterations() * static_cast<int64_t>(kClients));
}

// Messages to one client that reads nothing. Each costs the same however many
// are unsent.
void IoThreadOutputFullSocket(benchmark::State& state) {
  const auto messages = static_cast<size_t>(state.range(0));
  const std::string message(static_cast<size_t>(state.range(1)), 'm');
  for (auto _ : state) {
    (void)_;
    state.PauseTiming();
    {
      Subscribers subscribers(1, 1);
      state.ResumeTiming();
      for (size_t i = 1; i <= messages; ++i) {
        subscribers.Publish(Frame(message));
        // Rarely, so that the wakeups, whose number depends on the
        // scheduler, do not hide what a message costs.
        if (i % 250 == 0) {
          subscribers.WaitUntilTried();
        }
      }
      state.PauseTiming();
    }
    state.ResumeTiming();
  }
  state.SetItemsProcessed(state.iterations() * state.range(0));
}

}  // namespace

// NOLINTBEGIN(cppcoreguidelines-avoid-non-const-global-variables,bugprone-throwing-static-initialization)
BENCHMARK(IoThreadOutput)->ArgName("bytes")->Arg(100)->Arg(3000)->UseRealTime();
// The difference between two counts of messages is the cost of the last ones.
BENCHMARK(IoThreadOutputFullSocket)
    ->ArgsProduct({{1000, 2000, 19000, 20000}, {100, 1100}})
    ->ArgNames({"messages", "bytes"})
    ->UseRealTime();
// NOLINTEND(cppcoreguidelines-avoid-non-const-global-variables,bugprone-throwing-static-initialization)
}  // namespace erukv

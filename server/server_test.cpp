#include "server/server.h"

#include <arpa/inet.h>
#include <fcntl.h>
#include <gtest/gtest.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/uio.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cstdio>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <csignal>
#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <system_error>
#include <thread>
#include <vector>

#include "server/aof/aof.h"
#include "server/aof/file_ops.h"
#include "server/server_options.h"
#include "utils/check.h"

namespace redis_simple {
namespace {
constexpr std::chrono::seconds kTimeout{10};
// How long one attempt to connect may take before the client gives up on it
// and tries again with a new socket.
constexpr std::chrono::seconds kConnectAttemptTime{1};
// How often a connecting socket's state is read.
constexpr int kConnectPollMilliseconds = 10;
// Long enough for requests sent to reach the server, and for replies it
// sends to arrive.
constexpr std::chrono::milliseconds kArrivalTime{300};
constexpr std::string_view kOkReply = "+OK\r\n";
// More clients than the main thread runs before it gives some back to their
// I/O thread, unless replies wait for the AOF (`always`): such a handoff
// goes back in two parts.
constexpr size_t kLargeHandoff = Server::kClientsPerReturn + 32;
// Enough for both ends of that many connections and the server's own files.
constexpr rlim_t kOpenFiles = 1024;

// The real file operations, with a write or a sync the test can hold, and
// syncs it can fail.
class GatedFileOps final : public aof::FileOps {
 public:
  ssize_t Write(int fd, const void* data, size_t size) override {
    WaitIfWriteHeld();
    return real_->Write(fd, data, size);
  }
  ssize_t WriteVector(int fd, const iovec* blocks, int count) override {
    WaitIfWriteHeld();
    return real_->WriteVector(fd, blocks, count);
  }
  int Sync(int fd) override {
    std::unique_lock lock(mutex_);
    ++sync_calls_;
    if (fail_syncs_) {
      errno = EIO;
      return -1;
    }
    const int call = sync_calls_;
    DiagTrace("gate Sync %d: enters, hold_next=%d", call,
              hold_next_sync_ ? 1 : 0);
    if (hold_next_sync_) {
      hold_next_sync_ = false;
      holding_ = true;
      changed_.notify_all();
      changed_.wait(lock, [this] { return !holding_; });
      DiagTrace("gate Sync %d: released", call);
    }
    lock.unlock();
    const int result = real_->Sync(fd);
    DiagTrace("gate Sync %d: fsync returned %d, errno %d", call, result,
              result < 0 ? errno : 0);
    return result;
  }
  int Rename(const char* source, const char* destination) override {
    return real_->Rename(source, destination);
  }

  void HoldNextWrite() {
    const std::scoped_lock lock(mutex_);
    hold_next_write_ = true;
  }
  // False if no write was held in time.
  bool WaitForHeldWrite() {
    std::unique_lock lock(mutex_);
    return changed_.wait_for(lock, kTimeout, [this] { return holding_write_; });
  }
  void ReleaseWrite() {
    const std::scoped_lock lock(mutex_);
    holding_write_ = false;
    changed_.notify_all();
  }
  void HoldNextSync() {
    const std::scoped_lock lock(mutex_);
    hold_next_sync_ = true;
  }
  // False if no sync was held in time.
  bool WaitForHeldSync() {
    std::unique_lock lock(mutex_);
    return changed_.wait_for(lock, kTimeout, [this] { return holding_; });
  }
  void ReleaseSync() {
    const std::scoped_lock lock(mutex_);
    holding_ = false;
    changed_.notify_all();
  }
  void FailSyncs() {
    const std::scoped_lock lock(mutex_);
    fail_syncs_ = true;
  }
  // Releases a held write or sync and drops a hold armed for the next one.
  // A test that stops early, at a failed assertion, can leave a hold armed,
  // and the server would then wait forever in its next write or sync, such
  // as the one at shutdown, and the test with it.
  void ReleaseAll() {
    const std::scoped_lock lock(mutex_);
    hold_next_write_ = false;
    hold_next_sync_ = false;
    holding_write_ = false;
    holding_ = false;
    changed_.notify_all();
  }
  int SyncCalls() {
    const std::scoped_lock lock(mutex_);
    return sync_calls_;
  }

 private:
  void WaitIfWriteHeld() {
    std::unique_lock lock(mutex_);
    if (hold_next_write_) {
      hold_next_write_ = false;
      holding_write_ = true;
      changed_.notify_all();
      changed_.wait(lock, [this] { return !holding_write_; });
    }
  }

  std::shared_ptr<aof::FileOps> real_{aof::DefaultFileOps()};
  std::mutex mutex_;
  std::condition_variable changed_;
  int sync_calls_{};
  bool hold_next_write_{};
  bool holding_write_{};
  bool hold_next_sync_{};
  bool holding_{};
  bool fail_syncs_{};
};

sockaddr_in LoopbackAddress(int port) {
  sockaddr_in address{};
  address.sin_family = AF_INET;
  address.sin_port = htons(static_cast<uint16_t>(port));
  address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  return address;
}

// A port nothing listens on, found by binding port 0.
int UnusedPort() {
  const int fd = socket(AF_INET, SOCK_STREAM, 0);
  RS_CHECK(fd >= 0);
  sockaddr_in address = LoopbackAddress(0);
  socklen_t size = sizeof(address);
  // NOLINTBEGIN(cppcoreguidelines-pro-type-reinterpret-cast)
  RS_CHECK(bind(fd, reinterpret_cast<sockaddr*>(&address), size) == 0);
  RS_CHECK(getsockname(fd, reinterpret_cast<sockaddr*>(&address), &size) == 0);
  // NOLINTEND(cppcoreguidelines-pro-type-reinterpret-cast)
  close(fd);
  return ntohs(address.sin_port);
}

// Raises the limit on open files to `count`, or to the hard limit if that is
// lower: the test and the server hold both ends of each connection in this
// process.
void AllowOpenFiles(rlim_t count) {
  rlimit limit{};
  RS_CHECK(getrlimit(RLIMIT_NOFILE, &limit) == 0);
  if (limit.rlim_cur < count) {
    limit.rlim_cur = std::min(count, limit.rlim_max);
    RS_CHECK(setrlimit(RLIMIT_NOFILE, &limit) == 0);
  }
}

// A blocking client socket whose reads give up after kTimeout.
class TestClient {
 public:
  // Retries while the server is still starting, and after an attempt that
  // has not connected in kConnectAttemptTime.
  explicit TestClient(int port) {
    const sockaddr_in address = LoopbackAddress(port);
    const auto deadline = std::chrono::steady_clock::now() + kTimeout;
    while (fd_ < 0 && std::chrono::steady_clock::now() < deadline) {
      fd_ = Connect(address);
      if (fd_ < 0) {
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
      }
    }
    RS_CHECK(fd_ >= 0);
    const timeval timeout{.tv_sec = kTimeout.count(), .tv_usec = 0};
    RS_CHECK(setsockopt(fd_, SOL_SOCKET, SO_RCVTIMEO, &timeout,
                        sizeof(timeout)) == 0);
  }
  TestClient(const TestClient&) = delete;
  TestClient& operator=(const TestClient&) = delete;
  TestClient(TestClient&& other) noexcept : fd_(other.fd_) { other.fd_ = -1; }
  TestClient& operator=(TestClient&&) = delete;
  ~TestClient() {
    if (fd_ >= 0) {
      close(fd_);
    }
  }

  void Send(std::string_view request) const {
    RS_CHECK(send(fd_, request.data(), request.size(), 0) ==
             static_cast<ssize_t>(request.size()));
  }
  // The next `size` bytes, or fewer if the server closed the connection or
  // sent nothing in time.
  [[nodiscard]] std::string Receive(size_t size) const {
    std::string reply(size, '\0');
    size_t received = 0;
    while (received < size) {
      const ssize_t count =
          recv(fd_, reply.data() + received, size - received, 0);
      if (count <= 0) {
        break;
      }
      received += static_cast<size_t>(count);
    }
    reply.resize(received);
    return reply;
  }
  [[nodiscard]] bool HasReply() const {
    pollfd descriptor{.fd = fd_, .events = POLLIN, .revents = 0};
    return poll(&descriptor, 1, 0) > 0;
  }
  // DIAGNOSTIC ONLY: what has arrived by `wait` from now, without blocking
  // longer.
  [[nodiscard]] std::string ReceiveAvailable(
      std::chrono::milliseconds wait) const {
    std::string reply;
    const auto deadline = std::chrono::steady_clock::now() + wait;
    while (std::chrono::steady_clock::now() < deadline) {
      pollfd descriptor{.fd = fd_, .events = POLLIN, .revents = 0};
      if (poll(&descriptor, 1, 50) <= 0) {
        continue;
      }
      std::array<char, 4096> bytes{};
      const ssize_t count = recv(fd_, bytes.data(), bytes.size(), MSG_DONTWAIT);
      if (count == 0) {
        reply += "<EOF>";
        break;
      }
      if (count > 0) {
        reply.append(bytes.data(), static_cast<size_t>(count));
      }
    }
    return reply;
  }

 private:
  // A blocking socket connected to `address`, or -1 if the attempt failed or
  // has not connected in kConnectAttemptTime. A blocking connect() can sleep
  // forever on OpenBSD 8.0 after its handshake has ended: CI saw one still
  // asleep minutes after the server refused it, and another after the
  // server had accepted the connection. So the socket connects without
  // blocking, and its state is read every kConnectPollMilliseconds rather
  // than left to a wakeup.
  static int Connect(const sockaddr_in& address) {
    const int fd = socket(AF_INET, SOCK_STREAM, 0);
    RS_CHECK(fd >= 0);
    const int flags = fcntl(fd, F_GETFL);
    RS_CHECK(flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0);
    // NOLINTBEGIN(cppcoreguidelines-pro-type-reinterpret-cast)
    const bool started =
        connect(fd, reinterpret_cast<const sockaddr*>(&address),
                sizeof(address)) == 0 ||
        errno == EINPROGRESS;
    // NOLINTEND(cppcoreguidelines-pro-type-reinterpret-cast)
    const auto deadline =
        std::chrono::steady_clock::now() + kConnectAttemptTime;
    bool connected = false;
    while (started && std::chrono::steady_clock::now() < deadline) {
      int error = 0;
      socklen_t size = sizeof(error);
      RS_CHECK(getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &size) == 0);
      if (error != 0) {
        break;
      }
      sockaddr_in peer{};
      size = sizeof(peer);
      // NOLINTNEXTLINE(cppcoreguidelines-pro-type-reinterpret-cast)
      if (getpeername(fd, reinterpret_cast<sockaddr*>(&peer), &size) == 0) {
        connected = true;
        break;
      }
      pollfd descriptor{.fd = fd, .events = POLLOUT, .revents = 0};
      poll(&descriptor, 1, kConnectPollMilliseconds);
    }
    if (!connected) {
      close(fd);
      return -1;
    }
    RS_CHECK(fcntl(fd, F_SETFL, flags) == 0);
    return fd;
  }

  int fd_{-1};
};

// A server running on its own thread, with `appendfsync always` unless a
// test chooses another policy.
class ServerTest : public testing::Test {
 protected:
  void StartServer(int io_threads,
                   aof::FsyncPolicy fsync = aof::FsyncPolicy::kAlways) {
    constexpr std::string_view kTemplate = "/tmp/redis_simple_server_XXXXXX";
    std::array<char, kTemplate.size() + 1> path{};
    std::ranges::copy(kTemplate, path.begin());
    RS_CHECK(mkdtemp(path.data()) != nullptr);
    root_ = path.data();
    ServerOptions options;
    options.port = UnusedPort();
    options.append_only = true;
    // No RDB file is saved at shutdown.
    options.rdb_options.save_points.clear();
    options.aof_options.directory = root_ + "/appendonlydir";
    options.aof_options.fsync = fsync;
    options.aof_options.file_ops = file_ops_;
    options.io_threads = io_threads;
    port_ = options.port;
    thread_ = std::thread(
        [this, options] { run_succeeded_ = server_->Run(options); });
  }

  // Connected clients the server has already answered once, so each is
  // registered with the event loop or its I/O thread. Stops at the first
  // client without a reply, rather than wait kTimeout for each of the
  // others.
  [[nodiscard]] std::vector<TestClient> ConnectClients(size_t count) const {
    std::vector<TestClient> clients;
    for (size_t index = 0; index < count; ++index) {
      clients.emplace_back(port_);
      clients.back().Send("PING\r\n");
      const std::string reply = clients.back().Receive(7);
      if (reply != "+PONG\r\n") {
        ADD_FAILURE() << "client " << index << " of " << count << " got \""
                      << reply << "\" for PING";
        break;
      }
    }
    return clients;
  }

  // The server stops at its next cron run after SIGTERM, as when a user
  // signals the process. The signal goes to the server's thread, so the
  // handler's flag is written on the thread that reads it.
  void StopServer() {
    if (thread_.joinable()) {
      // The server's handler catches the signal; nothing is terminated.
      // NOLINTNEXTLINE(bugprone-bad-signal-to-kill-thread)
      pthread_kill(thread_.native_handle(), SIGTERM);
      thread_.join();
    }
  }

  // Waits for a server that stops by itself. Returns whether Run
  // reported success.
  bool JoinServer() {
    thread_.join();
    return run_succeeded_;
  }

  void HoldNextWrite() { file_ops_->HoldNextWrite(); }
  // False if no write was held in time.
  [[nodiscard]] bool WaitForHeldWrite() {
    return file_ops_->WaitForHeldWrite();
  }
  void ReleaseWrite() { file_ops_->ReleaseWrite(); }
  void HoldNextSync() { file_ops_->HoldNextSync(); }
  // False if no sync was held in time.
  [[nodiscard]] bool WaitForHeldSync() { return file_ops_->WaitForHeldSync(); }
  void ReleaseSync() { file_ops_->ReleaseSync(); }
  void FailSyncs() { file_ops_->FailSyncs(); }
  [[nodiscard]] bool JoinedServerSucceeded() const { return run_succeeded_; }
  // DIAGNOSTIC ONLY.
  [[nodiscard]] int DiagSyncCalls() { return file_ops_->SyncCalls(); }
  [[nodiscard]] int DiagPort() const { return port_; }

  void TearDown() override {
    file_ops_->ReleaseAll();
    StopServer();
    std::error_code error;
    std::filesystem::remove_all(root_, error);
  }

  // One client's write is being synced while four more clients send theirs:
  // the first client has no reply until its sync ends, and the four share
  // the next sync.
  void ExpectOneSyncForClientsOfOneIteration() {
    constexpr size_t kLateClients = 4;
    const TestClient first = std::move(ConnectClients(1).front());
    const std::vector<TestClient> late = ConnectClients(kLateClients);
    const int syncs_before = file_ops_->SyncCalls();

    file_ops_->HoldNextSync();
    first.Send("SET first 1\r\n");
    ASSERT_TRUE(file_ops_->WaitForHeldSync());
    EXPECT_FALSE(first.HasReply());
    for (const TestClient& client : late) {
      client.Send("SET late 1\r\n");
    }
    // The requests reach the server, and with threaded I/O the main thread's
    // queue, while the main thread is still in the held sync.
    std::this_thread::sleep_for(kArrivalTime);
    EXPECT_FALSE(first.HasReply());
    file_ops_->ReleaseSync();

    EXPECT_EQ(first.Receive(kOkReply.size()), kOkReply);
    for (const TestClient& client : late) {
      EXPECT_EQ(client.Receive(kOkReply.size()), kOkReply);
    }
    EXPECT_EQ(file_ops_->SyncCalls() - syncs_before, 2);
  }

 private:
  std::shared_ptr<GatedFileOps> file_ops_{std::make_shared<GatedFileOps>()};
  std::unique_ptr<Server> server_{Server::Create()};
  std::string root_;
  int port_{};
  std::thread thread_;
  bool run_succeeded_{};
};

TEST_F(ServerTest, SyncsTheAofOnceForTheClientsOfOneIteration) {
  StartServer(1);
  ExpectOneSyncForClientsOfOneIteration();
  StopServer();
  EXPECT_TRUE(JoinedServerSucceeded());
}

TEST_F(ServerTest, SyncsTheAofOnceForClientsHandedOverByIoThreads) {
  StartServer(4);
  ExpectOneSyncForClientsOfOneIteration();
  StopServer();
  EXPECT_TRUE(JoinedServerSucceeded());
}

TEST_F(ServerTest, NeverRepliesToAWriteTheAofCouldNotSync) {
  StartServer(1);
  const TestClient client = std::move(ConnectClients(1).front());
  FailSyncs();
  client.Send("SET key value\r\n");
  // The server stops and closes the connection without a reply.
  EXPECT_EQ(client.Receive(kOkReply.size()), "");
  EXPECT_TRUE(JoinServer());
}

TEST_F(ServerTest, NeverRepliesThroughAnIoThreadToAWriteTheAofCouldNotSync) {
  StartServer(4);
  const TestClient client = std::move(ConnectClients(1).front());
  FailSyncs();
  client.Send("SET key value\r\n");
  EXPECT_EQ(client.Receive(kOkReply.size()), "");
  EXPECT_TRUE(JoinServer());
}

TEST_F(ServerTest, HoldsRepliesOfALargeHandoffUntilTheAofSyncs) {
  AllowOpenFiles(kOpenFiles);
  // One I/O thread, so that the late clients come in one handoff.
  StartServer(2);
  const TestClient first = std::move(ConnectClients(1).front());
  const std::vector<TestClient> late = ConnectClients(kLargeHandoff);

  HoldNextSync();
  first.Send("SET first 1\r\n");
  ASSERT_TRUE(WaitForHeldSync());
  for (const TestClient& client : late) {
    client.Send("SET late 1\r\n");
  }
  std::this_thread::sleep_for(kArrivalTime);
  // The late clients' writes run after this sync, and the next one
  // persists them.
  HoldNextSync();
  g_diag_trace = true;
  DiagTrace("test: releases the first sync");
  ReleaseSync();
  const std::string first_reply = first.Receive(kOkReply.size());
  DiagTrace("test: the first client's Receive returned %zu bytes",
            first_reply.size());
  // NOLINTNEXTLINE(concurrency-mt-unsafe)
  if (first_reply != kOkReply || std::getenv("DIAG_DUMP_ALWAYS") != nullptr) {
    // DIAGNOSTIC ONLY: was the reply written, and can it be read now?
    const bool readable = first.HasReply();
    std::fprintf(stderr,
                 "\nDIAG the first client got %zu bytes, errno %d; readable "
                 "right after: %d; sync calls: %d\n",
                 first_reply.size(), errno, readable ? 1 : 0, DiagSyncCalls());
    std::fprintf(stderr, "DIAG read without blocking now: \"%s\"\n",
                 first.ReceiveAvailable(std::chrono::seconds(2)).c_str());
    g_diag_trace = false;
    DiagDump();
  }
  g_diag_trace = false;
  EXPECT_EQ(first_reply, kOkReply);
  ASSERT_TRUE(WaitForHeldSync());
  std::this_thread::sleep_for(kArrivalTime);
  EXPECT_EQ(
      std::ranges::count_if(
          late, [](const TestClient& client) { return client.HasReply(); }),
      0);
  ReleaseSync();
  // DIAGNOSTIC ONLY: which clients have no reply 10 s later, and what the
  // server does then.
  const auto released = std::chrono::steady_clock::now();
  std::vector<size_t> missing;
  while (true) {
    missing.clear();
    for (size_t index = 0; index < late.size(); ++index) {
      if (!late[index].HasReply()) {
        missing.push_back(index);
      }
    }
    if (missing.empty() ||
        std::chrono::steady_clock::now() - released > kTimeout) {
      break;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
  if (!missing.empty()) {
    std::string indexes;
    for (const size_t index : missing) {
      indexes += " " + std::to_string(index);
    }
    std::fprintf(stderr, "\nDIAG %zu of %zu late clients have no reply 10 s "
                 "after the sync was released:%s\n", missing.size(),
                 late.size(), indexes.c_str());
    std::fprintf(stderr, "DIAG sync calls so far: %d\n",
                 DiagSyncCalls());
    first.Send("INFO\r\n");
    std::fprintf(stderr, "DIAG INFO through the first client:\n%s\n",
                 first.ReceiveAvailable(std::chrono::seconds(3)).c_str());
    const TestClient probe(DiagPort());
    probe.Send("PING\r\n");
    std::fprintf(stderr, "DIAG a new client's PING: %s\n",
                 probe.ReceiveAvailable(std::chrono::seconds(3)).c_str());
    late[missing.front()].Send("PING\r\n");
    std::fprintf(stderr, "DIAG a PING from late client %zu: %s\n",
                 missing.front(),
                 late[missing.front()]
                     .ReceiveAvailable(std::chrono::seconds(3))
                     .c_str());
    std::this_thread::sleep_for(std::chrono::seconds(15));
    size_t still = 0;
    for (const size_t index : missing) {
      still += late[index].HasReply() ? 0 : 1;
    }
    std::fprintf(stderr, "DIAG 15 s later %zu of them still have none\n",
                 still);
    std::fprintf(stderr, "DIAG sync calls now: %d\n", DiagSyncCalls());
    first.Send("INFO\r\n");
    std::fprintf(stderr, "DIAG INFO again:\n%s\n",
                 first.ReceiveAvailable(std::chrono::seconds(3)).c_str());
    ADD_FAILURE() << "late clients without a reply";
  }
  StopServer();
  EXPECT_TRUE(JoinedServerSucceeded());
}

TEST_F(ServerTest, RepliesThroughAnIoThreadBeforeTheAofWriteWithEverysec) {
  // One I/O thread. Unless the AOF syncs every write, a handed-over client's
  // reply does not wait for the write, as in Redis 8.
  StartServer(2, aof::FsyncPolicy::kEverySecond);
  const TestClient client = std::move(ConnectClients(1).front());
  HoldNextWrite();
  client.Send("SET key 1\r\n");
  ASSERT_TRUE(WaitForHeldWrite());
  EXPECT_EQ(client.Receive(kOkReply.size()), kOkReply);
  ReleaseWrite();
  StopServer();
  EXPECT_TRUE(JoinedServerSucceeded());
}

TEST_F(ServerTest, RepliesAfterTheAofWriteWithoutIoThreadsWithEverysec) {
  // The main thread's own clients get their replies after the write, as in
  // Redis, whose beforeSleep writes the AOF before it sends replies.
  StartServer(1, aof::FsyncPolicy::kEverySecond);
  const TestClient client = std::move(ConnectClients(1).front());
  HoldNextWrite();
  client.Send("SET key 1\r\n");
  ASSERT_TRUE(WaitForHeldWrite());
  std::this_thread::sleep_for(kArrivalTime);
  EXPECT_FALSE(client.HasReply());
  ReleaseWrite();
  EXPECT_EQ(client.Receive(kOkReply.size()), kOkReply);
  StopServer();
  EXPECT_TRUE(JoinedServerSucceeded());
}

TEST_F(ServerTest, RepliesToALargeHandoffBeforeTheAofWriteWithEverysec) {
  AllowOpenFiles(kOpenFiles);
  // One I/O thread, so that the late clients come in one handoff.
  StartServer(2, aof::FsyncPolicy::kEverySecond);
  const TestClient first = std::move(ConnectClients(1).front());
  const std::vector<TestClient> late = ConnectClients(kLargeHandoff);

  // While the main thread is in the write of the first client's SET, the
  // late clients' requests reach the I/O thread, which hands them over
  // together.
  HoldNextWrite();
  first.Send("SET first 1\r\n");
  ASSERT_TRUE(WaitForHeldWrite());
  for (const TestClient& client : late) {
    client.Send("SET late 1\r\n");
  }
  std::this_thread::sleep_for(kArrivalTime);
  // Their replies do not wait for the write of their own SETs, which is the
  // next one.
  HoldNextWrite();
  ReleaseWrite();
  ASSERT_TRUE(WaitForHeldWrite());
  // Stops at the first client without a reply rather than wait for each.
  for (const TestClient& client : late) {
    ASSERT_EQ(client.Receive(kOkReply.size()), kOkReply);
  }
  ReleaseWrite();
  EXPECT_EQ(first.Receive(kOkReply.size()), kOkReply);
  StopServer();
  EXPECT_TRUE(JoinedServerSucceeded());
}
}  // namespace
}  // namespace redis_simple

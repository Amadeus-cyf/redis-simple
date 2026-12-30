#include "server/client.h"

#include <gtest/gtest.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <csignal>
#include <cstdio>
#include <filesystem>
#include <memory>
#include <string>
#include <string_view>
#include <system_error>
#include <utility>
#include <vector>

#include "containers/reply_buffer.h"
#include "server/aof/aof.h"
#include "server/client_connection/write_reply.h"
#include "server/db/db.h"
#include "server/output_buffer_limits.h"
#include "server/push_state.h"
#include "server/reply.h"
#include "tcp/tcp.h"

namespace erukv {
namespace {
class ScopedFd {
 public:
  explicit ScopedFd(int fd = -1) : fd_(fd) {}
  ScopedFd(const ScopedFd&) = delete;
  ScopedFd& operator=(const ScopedFd&) = delete;
  ScopedFd(ScopedFd&& other) noexcept : fd_(std::exchange(other.fd_, -1)) {}
  ScopedFd& operator=(ScopedFd&&) = delete;
  ~ScopedFd() {
    if (fd_ >= 0) {
      close(fd_);
    }
  }

  [[nodiscard]] int Get() const { return fd_; }
  int Release() { return std::exchange(fd_, -1); }

 private:
  int fd_;
};

db::RedisDb* TestDb() {
  // Leaked on purpose: static objects must be trivially destructible.
  static db::RedisDb* const kDb = db::RedisDb::Create().release();
  return kDb;
}

// The server context of test clients, with and without a password.
const ServerContext* TestServer() {
  static const ServerContext* const kServer =
      new ServerContext{.db = TestDb(),
                        .aof = nullptr,
                        .required_password = {},
                        .io_threads = {}};
  return kServer;
}

const ServerContext* PasswordTestServer() {
  static const ServerContext* const kServer =
      new ServerContext{.db = TestDb(),
                        .aof = nullptr,
                        .required_password = "s3cret",
                        .io_threads = {}};
  return kServer;
}

std::array<ScopedFd, 2> CreateSocketPair() {
  std::array<int, 2> fds{-1, -1};
  EXPECT_EQ(socketpair(AF_UNIX, SOCK_STREAM, 0, fds.data()), 0);
  return {ScopedFd(fds[0]), ScopedFd(fds[1])};
}

std::pair<std::unique_ptr<Client>, ScopedFd> CreateClient(
    OutputBufferLimits limits = {},
    const ServerContext* const server = TestServer()) {
  auto sockets = CreateSocketPair();
  EXPECT_EQ(tcp::NonBlock(sockets[0].Get()), tcp::TcpStatusCode::kOk);
  auto connection = std::make_unique<connection::Connection>(
      connection::Context{.loop = nullptr, .fd = sockets[0].Release()});
  connection->SetState(connection::ConnectionState::kConnected);
  return {Client::Create(std::move(connection), server, limits),
          std::move(sockets[1])};
}

// File operations whose writes can be made to fail, as on a full disk.
class FailableFileOps final : public aof::FileOps {
 public:
  ssize_t Write(int fd, const void* data, size_t size) override {
    if (fail_writes.load()) {
      errno = ENOSPC;
      return -1;
    }
    return write(fd, data, size);
  }
  ssize_t WriteVector(int fd, const iovec* blocks, int count) override {
    return writev(fd, blocks, count);
  }
  int Sync(int fd) override { return fsync(fd); }
  int Rename(const char* source, const char* destination) override {
    return std::rename(source, destination);
  }

  std::atomic<bool> fail_writes{false};
};

std::string EncodeRequest(const std::vector<std::string_view>& parts) {
  std::string request = reply::FromArrayHeader(parts.size());
  for (const auto part : parts) {
    reply::AppendBulkString(part, &request);
  }
  return request;
}

std::string SendAndReadReply(Client* client, int peer_fd) {
  while (client->HasPendingReplies()) {
    const ssize_t bytes_written = client->SendReply();
    EXPECT_GT(bytes_written, 0);
    if (bytes_written <= 0) {
      break;
    }
  }
  std::array<char, 4096> buffer{};
  const ssize_t bytes_read = read(peer_fd, buffer.data(), buffer.size());
  EXPECT_GT(bytes_read, 0);
  return bytes_read > 0
             ? std::string(buffer.data(), static_cast<size_t>(bytes_read))
             : std::string();
}
std::string Roundtrip(Client* client, int peer_fd, std::string_view request) {
  EXPECT_EQ(write(peer_fd, request.data(), request.size()),
            static_cast<ssize_t>(request.size()));
  EXPECT_EQ(client->ReadQuery(), static_cast<ssize_t>(request.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  return SendAndReadReply(client, peer_fd);
}
}  // namespace

TEST(ClientTest, ReadQueryReadsOncePerCall) {
  auto sockets = CreateSocketPair();
  ASSERT_EQ(tcp::NonBlock(sockets[0].Get()), tcp::TcpStatusCode::kOk);
  auto connection = std::make_unique<connection::Connection>(
      connection::Context{.loop = nullptr, .fd = sockets[0].Release()});
  connection->SetState(connection::ConnectionState::kConnected);
  auto client = Client::Create(std::move(connection), TestServer());

  const std::string query(8192, 'x');
  ASSERT_EQ(write(sockets[1].Get(), query.data(), query.size()),
            static_cast<ssize_t>(query.size()));

  EXPECT_EQ(client->ReadQuery(), static_cast<ssize_t>(query.size()));
  EXPECT_EQ(client->ReadQuery(), 0);
  EXPECT_EQ(client->Connection()->State(),
            connection::ConnectionState::kConnected);
}

TEST(ClientTest, ProcessesFragmentedRespRequest) {
  auto [client, peer] = CreateClient();
  constexpr std::string_view kFirst = "*2\r\n$3\r\nGET\r\n$9\r\nmis";
  constexpr std::string_view kSecond = "sing-1\r\n";

  ASSERT_EQ(write(peer.Get(), kFirst.data(), kFirst.size()),
            static_cast<ssize_t>(kFirst.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(kFirst.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  EXPECT_FALSE(client->HasPendingReplies());

  ASSERT_EQ(write(peer.Get(), kSecond.data(), kSecond.size()),
            static_cast<ssize_t>(kSecond.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(kSecond.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), "$-1\r\n");
}

TEST(ClientTest, ResumesLargeRequestAcrossBufferGrowth) {
  auto [client, peer] = CreateClient();
  const std::string value(60000, 'v');
  const std::string request = EncodeRequest({"SET", "large-key", value}) +
                              EncodeRequest({"GET", "large-key"});

  // Deliver the request in pieces so the query buffer grows and compacts
  // while the parser holds partial state.
  constexpr size_t kPieceSize = 7000;
  for (size_t offset = 0; offset < request.size(); offset += kPieceSize) {
    const size_t size = std::min(kPieceSize, request.size() - offset);
    ASSERT_EQ(write(peer.Get(), request.data() + offset, size),
              static_cast<ssize_t>(size));
    ASSERT_GT(client->ReadQuery(), 0);
    ASSERT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  }
  // The read that completes a big argument stops at its end, so the GET may
  // still be in the socket. The event loop reports the socket as readable
  // until it is empty.
  while (client->ReadQuery() > 0) {
    ASSERT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  }

  std::string expected = "+OK\r\n$60000\r\n";
  expected.append(value).append("\r\n");
  // Interleave sends and reads: the reply is larger than some platforms'
  // socket buffers (about 8 KiB for macOS socket pairs).
  std::string response;
  std::array<char, 4096> buffer{};
  while (response.size() < expected.size()) {
    if (client->HasPendingReplies()) {
      // A full socket buffer makes this a would-block, not an error.
      client->SendReply();
      ASSERT_EQ(client->Connection()->State(),
                connection::ConnectionState::kConnected);
    }
    const ssize_t bytes_read = read(peer.Get(), buffer.data(), buffer.size());
    ASSERT_GT(bytes_read, 0);
    response.append(buffer.data(), static_cast<size_t>(bytes_read));
  }
  EXPECT_EQ(response, expected);
  client->Db()->DeleteKey("large-key");
}

namespace {
// The bytes written before each read: less than the 8 KiB a macOS socket
// pair buffers.
constexpr size_t kPieceBytes = 7000;

// Writes `request` to the peer in pieces and has `client` read and parse
// after each one, as a readable event does. Returns the client's buffer
// capacity after each read.
std::vector<size_t> DeliverInPieces(Client* const client, int peer_fd,
                                    std::string_view request) {
  std::vector<size_t> capacities;
  for (size_t offset = 0; offset < request.size(); offset += kPieceBytes) {
    const size_t size = std::min(kPieceBytes, request.size() - offset);
    EXPECT_EQ(write(peer_fd, request.data() + offset, size),
              static_cast<ssize_t>(size));
    EXPECT_GT(client->ReadQuery(), 0);
    capacities.push_back(client->BufferCapacity());
    EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  }
  return capacities;
}
}  // namespace

TEST(ClientTest, ReadsTheEndOfABigArgumentWithoutGrowingTheBuffer) {
  auto [client, peer] = CreateClient();
  const std::string value(100000, 'v');
  const std::string request = EncodeRequest({"SET", "big-key", value});

  // The first read brings the argument's length and the second sizes the
  // buffer for it. The last pieces arrive when less than a read's usual room
  // is missing.
  const std::vector<size_t> capacities =
      DeliverInPieces(client.get(), peer.Get(), request);
  ASSERT_GT(capacities.size(), 2);
  EXPECT_EQ(capacities.back(), capacities[1]);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), "+OK\r\n");
  client->Db()->DeleteKey("big-key");
}

TEST(ClientTest, ReadsArgumentsAfterABigArgumentInTheSameRead) {
  auto [client, peer] = CreateClient();
  const std::string value(100000, 'v');
  const std::string request =
      EncodeRequest({"SET", "big-key", value, "KEEPTTL"});

  // The last piece holds the end of the value and the option.
  const std::vector<size_t> capacities =
      DeliverInPieces(client.get(), peer.Get(), request);
  ASSERT_GT(capacities.size(), 2);
  EXPECT_EQ(capacities.back(), capacities[1]);
  EXPECT_TRUE(client->HasPendingReplies());
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), "+OK\r\n");
  client->Db()->DeleteKey("big-key");
}

TEST(ClientTest, RespRequestsPreserveSpacesAndBinaryData) {
  auto [client, peer] = CreateClient();
  const std::string key = "client test key";
  const std::string value("hello\0world", 11);
  const std::string request =
      EncodeRequest({"SET", key, value}) + EncodeRequest({"GET", key});

  ASSERT_EQ(write(peer.Get(), request.data(), request.size()),
            static_cast<ssize_t>(request.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(request.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);

  std::string expected = "+OK\r\n$11\r\n";
  expected.append(value).append("\r\n");
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), expected);
  client->Db()->DeleteKey(key);
}

TEST(ClientTest, LargeGetReplySurvivesOverwriteAndDeleteBeforeFlush) {
  auto [client, peer] = CreateClient();
  const std::string first(100'000, 'a');
  const std::string second(100'000, 'b');
  db::RedisDb* const redis_db = client->Db();
  const std::string get = EncodeRequest({"GET", "shared-get-key"});
  const auto run_get = [&] {
    ASSERT_EQ(write(peer.Get(), get.data(), get.size()),
              static_cast<ssize_t>(get.size()));
    ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(get.size()));
    ASSERT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  };

  redis_db->SetStringKey("shared-get-key", first, 0);
  const std::shared_ptr<const std::string> stored =
      redis_db->LookupKey("shared-get-key")->SharedStringBytes();
  ASSERT_NE(stored, nullptr);
  ASSERT_EQ(stored.use_count(), 2);
  run_get();
  // The reply holds the value instead of a copy of it.
  EXPECT_EQ(stored.use_count(), 3);

  // Nothing was sent yet: overwrite the value, read it again, delete it.
  redis_db->SetStringKey("shared-get-key", second, 0);
  run_get();
  redis_db->DeleteKey("shared-get-key");
  run_get();

  std::string expected = "$100000\r\n" + first + "\r\n$100000\r\n";
  expected.append(second).append("\r\n$-1\r\n");
  std::string response;
  std::array<char, 4096> buffer{};
  while (response.size() < expected.size()) {
    if (client->HasPendingReplies()) {
      // A full socket buffer makes this a would-block, not an error.
      client->SendReply();
      ASSERT_EQ(client->Connection()->State(),
                connection::ConnectionState::kConnected);
    }
    const ssize_t bytes_read = read(peer.Get(), buffer.data(), buffer.size());
    ASSERT_GT(bytes_read, 0);
    response.append(buffer.data(), static_cast<size_t>(bytes_read));
  }
  EXPECT_EQ(response, expected);
  EXPECT_FALSE(client->HasPendingReplies());
  EXPECT_EQ(stored.use_count(), 1);
}

TEST(ClientTest, LargeGetReplyObeysOutputLimitsAndDiscardedReplies) {
  const std::string value(100'000, 'a');
  auto [client, peer] = CreateClient(
      {.resume_bytes = 1024, .soft_bytes = 2048, .hard_bytes = 50'000});
  (void)peer;
  const auto shared = std::make_shared<const std::string>(value);
  EXPECT_EQ(client->AddBulkReply(shared), 0);
  EXPECT_TRUE(client->ShouldCloseAfterReply());
  EXPECT_FALSE(client->HasPendingReplies());
  EXPECT_EQ(shared.use_count(), 1);

  auto [unlimited_client, unlimited_peer] = CreateClient();
  (void)unlimited_peer;
  EXPECT_EQ(unlimited_client->AddBulkReply(shared), value.size() + 11);
  EXPECT_EQ(unlimited_client->PendingReplyBytes(), value.size() + 11);
  EXPECT_EQ(shared.use_count(), 2);
  unlimited_client.reset();
  EXPECT_EQ(shared.use_count(), 1);
}

TEST(ClientTest, HelloNegotiatesResp3) {
  auto [client, peer] = CreateClient();
  const std::string request = EncodeRequest({"HELLO", "3"}) +
                              EncodeRequest({"GET", "missing-resp3-key"}) +
                              EncodeRequest({"HGETALL", "missing-resp3-hash"}) +
                              EncodeRequest({"SMEMBERS", "missing-resp3-set"});

  ASSERT_EQ(write(peer.Get(), request.data(), request.size()),
            static_cast<ssize_t>(request.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(request.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);

  const std::string response = SendAndReadReply(client.get(), peer.Get());
  EXPECT_EQ(client->Protocol(), reply::ProtocolVersion::kResp3);
  EXPECT_EQ(response.rfind("%7\r\n", 0), 0);
  EXPECT_EQ(response.substr(response.size() - 11), "_\r\n%0\r\n~0\r\n");
}

TEST(ClientTest, HandlesConnectionCommandsAndStopsAfterQuit) {
  auto [client, peer] = CreateClient();
  const std::string payload("hello\0world", 11);
  const std::string request = EncodeRequest({"PING"}) +
                              EncodeRequest({"PING", payload}) +
                              EncodeRequest({"ECHO", payload}) +
                              EncodeRequest({"QUIT"}) + EncodeRequest({"PING"});

  ASSERT_EQ(write(peer.Get(), request.data(), request.size()),
            static_cast<ssize_t>(request.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(request.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  EXPECT_TRUE(client->ShouldCloseAfterReply());

  std::string expected = "+PONG\r\n$11\r\n";
  expected.append(payload).append("\r\n$11\r\n").append(payload);
  expected.append("\r\n+OK\r\n");
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), expected);
}

TEST(ClientTest, ProtocolErrorsCloseAfterReply) {
  auto [client, peer] = CreateClient();
  constexpr std::string_view kRequest = "*1\r\n+GET\r\n";

  ASSERT_EQ(write(peer.Get(), kRequest.data(), kRequest.size()),
            static_cast<ssize_t>(kRequest.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(kRequest.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  EXPECT_TRUE(client->ShouldCloseAfterReply());
  EXPECT_TRUE(client->ShouldPauseReads());
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()),
            "-ERR Protocol error: expected '$', got '+'\r\n");
}

TEST(ClientTest, RejectsInvalidArityBeforeDispatch) {
  auto [client, peer] = CreateClient();
  const std::string request =
      EncodeRequest(std::vector<std::string_view>{"GET"}) +
      EncodeRequest(std::vector<std::string_view>{"PING"});

  ASSERT_EQ(write(peer.Get(), request.data(), request.size()),
            static_cast<ssize_t>(request.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(request.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()),
            "-ERR wrong number of arguments for 'get' command\r\n+PONG\r\n");
}

TEST(ClientTest, RequiresAuthWhenPasswordIsSet) {
  auto [client, peer] = CreateClient({}, PasswordTestServer());
  EXPECT_FALSE(client->Authenticated());
  const std::string request =
      EncodeRequest({"PING"}) + EncodeRequest({"GET", "key"}) +
      EncodeRequest({"AUTH", "wrong"}) +
      EncodeRequest({"AUTH", "other", "s3cret"}) + EncodeRequest({"PING"}) +
      EncodeRequest({"AUTH", "s3cret"}) + EncodeRequest({"PING"}) +
      EncodeRequest({"AUTH", "default", "s3cret"});

  ASSERT_EQ(write(peer.Get(), request.data(), request.size()),
            static_cast<ssize_t>(request.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(request.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  EXPECT_TRUE(client->Authenticated());

  constexpr std::string_view kNoAuth = "-NOAUTH Authentication required.\r\n";
  constexpr std::string_view kWrongPass =
      "-WRONGPASS invalid username-password pair or user is disabled.\r\n";
  std::string expected;
  expected.append(kNoAuth).append(kNoAuth);
  expected.append(kWrongPass).append(kWrongPass).append(kNoAuth);
  expected.append("+OK\r\n+PONG\r\n+OK\r\n");
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), expected);
}

TEST(ClientTest, QuitWorksBeforeAuth) {
  auto [client, peer] = CreateClient({}, PasswordTestServer());
  const std::string request = EncodeRequest({"QUIT"});

  ASSERT_EQ(write(peer.Get(), request.data(), request.size()),
            static_cast<ssize_t>(request.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(request.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  EXPECT_TRUE(client->ShouldCloseAfterReply());
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), "+OK\r\n");
}

TEST(ClientTest, AuthWithoutConfiguredPasswordFails) {
  auto [client, peer] = CreateClient();
  EXPECT_TRUE(client->Authenticated());
  const std::string request =
      EncodeRequest({"AUTH", "anything"}) + EncodeRequest({"PING"});

  ASSERT_EQ(write(peer.Get(), request.data(), request.size()),
            static_cast<ssize_t>(request.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(request.size()));
  EXPECT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  const std::string reply = SendAndReadReply(client.get(), peer.Get());
  EXPECT_EQ(reply.rfind("-ERR AUTH <password> called without any password", 0),
            0);
  EXPECT_NE(reply.find("\r\n+PONG\r\n"), std::string::npos);
}

TEST(ClientTest, OutputLimitsControlBackpressure) {
  auto [client, peer] =
      CreateClient({.resume_bytes = 4, .soft_bytes = 8, .hard_bytes = 16});
  EXPECT_EQ(client->AddReply(std::string_view("12345678")), 8);
  EXPECT_TRUE(client->ShouldPauseReads());
  client->SetReadsPaused(true);

  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), "12345678");
  EXPECT_TRUE(client->ShouldResumeReads());

  auto [limited_client, limited_peer] =
      CreateClient({.resume_bytes = 4, .soft_bytes = 8, .hard_bytes = 16});
  (void)limited_peer;
  EXPECT_EQ(limited_client->AddReply(std::string(17, 'x')), 0);
  EXPECT_TRUE(limited_client->ShouldCloseAfterReply());
  EXPECT_FALSE(limited_client->HasPendingReplies());
}

TEST(ClientTest, AddsIntegerRepliesWithoutAString) {
  auto [client, peer] = CreateClient();
  EXPECT_EQ(client->AddIntegerReply(0), 4);
  EXPECT_EQ(client->AddIntegerReply(1), 4);
  EXPECT_EQ(client->AddIntegerReply(-1), 5);
  EXPECT_EQ(client->AddIntegerReply(1234567), 10);
  EXPECT_EQ(client->AddIntegerReply(std::numeric_limits<int64_t>::max()), 22);
  EXPECT_EQ(client->AddIntegerReply(std::numeric_limits<int64_t>::min()), 23);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()),
            ":0\r\n:1\r\n:-1\r\n:1234567\r\n:9223372036854775807\r\n"
            ":-9223372036854775808\r\n");

  auto [limited_client, limited_peer] =
      CreateClient({.resume_bytes = 1, .soft_bytes = 2, .hard_bytes = 3});
  (void)limited_peer;
  EXPECT_EQ(limited_client->AddIntegerReply(1), 0);
  EXPECT_TRUE(limited_client->ShouldCloseAfterReply());
}

TEST(ClientTest, AddsFloatRepliesInTheNegotiatedProtocol) {
  auto [client, peer] = CreateClient();
  EXPECT_EQ(client->AddFloatReply(1.5), 9);
  EXPECT_EQ(client->AddFloatReply(-3), 8);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()),
            "$3\r\n1.5\r\n$2\r\n-3\r\n");

  const std::string hello = EncodeRequest({"HELLO", "3"});
  EXPECT_FALSE(Roundtrip(client.get(), peer.Get(), hello).empty());
  EXPECT_EQ(client->AddFloatReply(1.5), 6);
  EXPECT_EQ(client->AddFloatReply(std::numeric_limits<double>::infinity()), 6);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), ",1.5\r\n,inf\r\n");
}

TEST(ClientTest, QueuesSplitReplyAtomically) {
  auto [client, peer] =
      CreateClient({.resume_bytes = 4, .soft_bytes = 8, .hard_bytes = 16});
  EXPECT_EQ(client->AddReply(std::string("header"), std::string("body")), 10);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), "headerbody");

  auto [limited_client, limited_peer] =
      CreateClient({.resume_bytes = 4, .soft_bytes = 8, .hard_bytes = 16});
  (void)limited_peer;
  EXPECT_EQ(limited_client->AddReply(std::string(8, 'h'), std::string(9, 'b')),
            0);
  EXPECT_TRUE(limited_client->ShouldCloseAfterReply());
  EXPECT_FALSE(limited_client->HasPendingReplies());
}

TEST(ClientTest, ExecRunsQueuedCommandsInOrder) {
  auto [client, peer] = CreateClient();
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"MULTI"}) +
                          EncodeRequest({"SET", "tx-key", "1"}) +
                          EncodeRequest({"INCR", "tx-key"})),
            "+OK\r\n+QUEUED\r\n+QUEUED\r\n");
  EXPECT_TRUE(client->InTransaction());
  // Commands are not applied until EXEC.
  EXPECT_EQ(client->Db()->LookupKey("tx-key"), nullptr);

  // Queued arguments must survive later reads reusing the query buffer.
  EXPECT_EQ(
      Roundtrip(client.get(), peer.Get(),
                EncodeRequest({"GET", "tx-key"}) + EncodeRequest({"EXEC"})),
      "+QUEUED\r\n*3\r\n+OK\r\n:2\r\n$1\r\n2\r\n");
  EXPECT_FALSE(client->InTransaction());
  client->Db()->DeleteKey("tx-key");
}

TEST(ClientTest, ExecReportsRuntimeErrorsAndKeepsGoing) {
  auto [client, peer] = CreateClient();
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"SET", "tx-string", "text"}) +
                          EncodeRequest({"MULTI"}) +
                          EncodeRequest({"LPUSH", "tx-string", "x"}) +
                          EncodeRequest({"SET", "tx-after", "1"}) +
                          EncodeRequest({"EXEC"})),
            std::string("+OK\r\n+OK\r\n+QUEUED\r\n+QUEUED\r\n*2\r\n")
                .append(reply::kWrongTypeError)
                .append("+OK\r\n"));
  EXPECT_NE(client->Db()->LookupKey("tx-after"), nullptr);
  client->Db()->DeleteKey("tx-string");
  client->Db()->DeleteKey("tx-after");
}

TEST(ClientTest, RejectedCommandsAbortTransaction) {
  auto [client, peer] = CreateClient();
  EXPECT_EQ(
      Roundtrip(client.get(), peer.Get(),
                EncodeRequest({"MULTI"}) +
                    EncodeRequest({"SET", "tx-aborted", "1"}) +
                    EncodeRequest({"GET"}) + EncodeRequest({"EXEC"})),
      "+OK\r\n+QUEUED\r\n-ERR wrong number of arguments for 'get' command\r\n"
      "-EXECABORT Transaction discarded because of previous "
      "errors.\r\n");
  EXPECT_FALSE(client->InTransaction());
  EXPECT_EQ(client->Db()->LookupKey("tx-aborted"), nullptr);

  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"MULTI"}) + EncodeRequest({"NOSUCH"}) +
                          EncodeRequest({"EXEC"})),
            "+OK\r\n-ERR unknown command 'NOSUCH'\r\n"
            "-EXECABORT Transaction discarded because of previous "
            "errors.\r\n");
}

TEST(ClientTest, TransactionCommandsValidateState) {
  auto [client, peer] = CreateClient();
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"EXEC"}) + EncodeRequest({"DISCARD"}) +
                          EncodeRequest({"MULTI"}) + EncodeRequest({"MULTI"}) +
                          EncodeRequest({"WATCH", "key"}) +
                          EncodeRequest({"SET", "tx-discarded", "1"}) +
                          EncodeRequest({"DISCARD"}) + EncodeRequest({"EXEC"})),
            "-ERR EXEC without MULTI\r\n-ERR DISCARD without MULTI\r\n"
            "+OK\r\n-ERR MULTI calls can not be nested\r\n"
            "-ERR WATCH inside MULTI is not allowed\r\n+QUEUED\r\n"
            "+OK\r\n-ERR EXEC without MULTI\r\n");
  EXPECT_EQ(client->Db()->LookupKey("tx-discarded"), nullptr);
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"MULTI"}) + EncodeRequest({"EXEC"})),
            "+OK\r\n*0\r\n");
}

TEST(ClientTest, WatchAbortsExecWhenAnotherClientWrites) {
  auto [watching, watching_peer] = CreateClient();
  auto [writer, writer_peer] = CreateClient();
  EXPECT_EQ(Roundtrip(writer.get(), writer_peer.Get(),
                      EncodeRequest({"RPUSH", "tx-watched", "a"})),
            ":1\r\n");
  EXPECT_EQ(Roundtrip(watching.get(), watching_peer.Get(),
                      EncodeRequest({"WATCH", "tx-watched"})),
            "+OK\r\n");

  // A failed write does not modify the key.
  EXPECT_EQ(Roundtrip(writer.get(), writer_peer.Get(),
                      EncodeRequest({"INCR", "tx-watched"})),
            reply::kWrongTypeError);
  EXPECT_EQ(Roundtrip(watching.get(), watching_peer.Get(),
                      EncodeRequest({"MULTI"}) +
                          EncodeRequest({"LLEN", "tx-watched"}) +
                          EncodeRequest({"EXEC"})),
            "+OK\r\n+QUEUED\r\n*1\r\n:1\r\n");

  // EXEC unwatched the key; watch again, then edit the list in place.
  EXPECT_EQ(Roundtrip(watching.get(), watching_peer.Get(),
                      EncodeRequest({"WATCH", "tx-watched"})),
            "+OK\r\n");
  EXPECT_EQ(Roundtrip(writer.get(), writer_peer.Get(),
                      EncodeRequest({"RPUSH", "tx-watched", "b"})),
            ":2\r\n");
  EXPECT_EQ(Roundtrip(watching.get(), watching_peer.Get(),
                      EncodeRequest({"MULTI"}) +
                          EncodeRequest({"RPUSH", "tx-watched", "c"}) +
                          EncodeRequest({"EXEC"})),
            "+OK\r\n+QUEUED\r\n*-1\r\n");
  EXPECT_EQ(Roundtrip(writer.get(), writer_peer.Get(),
                      EncodeRequest({"LLEN", "tx-watched"})),
            ":2\r\n");
  EXPECT_FALSE(watching->Db()->HasWatchedKeys());
  watching->Db()->DeleteKey("tx-watched");
}

TEST(ClientTest, UnwatchAndDisconnectReleaseWatchedKeys) {
  auto [client, peer] = CreateClient();
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"HELLO", "3"}) +
                          EncodeRequest({"WATCH", "tx-a", "tx-b"}) +
                          EncodeRequest({"SET", "tx-b", "1"}) +
                          EncodeRequest({"MULTI"}) + EncodeRequest({"EXEC"}))
                .substr(0, 4),
            "%7\r\n");
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"WATCH", "tx-a"}) +
                          EncodeRequest({"SET", "tx-a", "1"}) +
                          EncodeRequest({"MULTI"}) + EncodeRequest({"EXEC"})),
            "+OK\r\n+OK\r\n+OK\r\n_\r\n");
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"WATCH", "tx-a"}) +
                          EncodeRequest({"SET", "tx-a", "2"}) +
                          EncodeRequest({"UNWATCH"}) +
                          EncodeRequest({"MULTI"}) + EncodeRequest({"EXEC"})),
            "+OK\r\n+OK\r\n+OK\r\n+OK\r\n*0\r\n");

  EXPECT_EQ(
      Roundtrip(client.get(), peer.Get(), EncodeRequest({"WATCH", "tx-a"})),
      "+OK\r\n");
  EXPECT_TRUE(client->Db()->HasWatchedKeys());
  db::RedisDb* const redis_db = client->Db();
  client.reset();
  EXPECT_FALSE(redis_db->HasWatchedKeys());
  redis_db->DeleteKey("tx-a");
  redis_db->DeleteKey("tx-b");
}

TEST(ClientTest, SetOverwritesStringsInPlaceAndReplacesOtherTypes) {
  auto [client, peer] = CreateClient();
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"SET", "overwrite-key", "first"}) +
                          EncodeRequest({"SET", "overwrite-key", "2"}) +
                          EncodeRequest({"INCR", "overwrite-key"}) +
                          EncodeRequest({"MSET", "overwrite-key", "third",
                                         "overwrite-list", "x"}) +
                          EncodeRequest({"GET", "overwrite-key"})),
            "+OK\r\n+OK\r\n:3\r\n+OK\r\n$5\r\nthird\r\n");
  // SET replaces a key holding another type with a string.
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(),
                      EncodeRequest({"DEL", "overwrite-list"}) +
                          EncodeRequest({"RPUSH", "overwrite-list", "a"}) +
                          EncodeRequest({"SET", "overwrite-list", "text"}) +
                          EncodeRequest({"TYPE", "overwrite-list"}) +
                          EncodeRequest({"GET", "overwrite-list"})),
            ":1\r\n:1\r\n+OK\r\n+string\r\n$4\r\ntext\r\n");
  client->Db()->DeleteKey("overwrite-key");
  client->Db()->DeleteKey("overwrite-list");
}
TEST(ClientTest, RejectsWritesWithMisconfWhileTheAofCannotWrite) {
  std::string path = "/tmp/erukv_client_aof.XXXXXX";
  ASSERT_NE(mkdtemp(path.data()), nullptr);
  auto file_ops = std::make_shared<FailableFileOps>();
  auto db = db::RedisDb::Create();
  aof::Options options{path + "/appendonlydir", "appendonly.aof",
                       aof::FsyncPolicy::kEverySecond};
  options.file_ops = file_ops;
  auto aof = aof::Aof::Open(options, db.get());
  ASSERT_NE(aof, nullptr);

  auto sockets = CreateSocketPair();
  ASSERT_EQ(tcp::NonBlock(sockets[0].Get()), tcp::TcpStatusCode::kOk);
  auto connection = std::make_unique<connection::Connection>(
      connection::Context{.loop = nullptr, .fd = sockets[0].Release()});
  connection->SetState(connection::ConnectionState::kConnected);
  const ServerContext server{.db = db.get(),
                             .aof = aof.get(),
                             .required_password = {},
                             .io_threads = {}};
  auto client = Client::Create(std::move(connection), &server);
  const int peer = sockets[1].Get();

  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"SET", "key", "v"})),
            "+OK\r\n");
  // The server flushes after each read; this flush fails, as on a full disk.
  // Without `always` the reply already sent stands: the bytes are kept and
  // retried.
  file_ops->fail_writes.store(true);
  ASSERT_TRUE(aof->Flush());
  ASSERT_FALSE(aof->AcceptingWrites());

  const std::string misconf =
      "-MISCONF Errors writing to the AOF file: No space left on device\r\n";
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"SET", "key", "w"})),
            misconf);
  // Reads keep working, but PING is refused too, as in Redis.
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"GET", "key"})),
            "$1\r\nv\r\n");
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"PING"})), misconf);
  // A transaction with a write aborts, whether the write was rejected while
  // queueing or the AOF failed after it was queued.
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"MULTI"})), "+OK\r\n");
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"SET", "key", "w"})),
            misconf);
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"EXEC"})),
            "-EXECABORT Transaction discarded because of previous errors.\r\n");

  // The retried write succeeds once the disk has room again.
  file_ops->fail_writes.store(false);
  ASSERT_TRUE(aof->Flush());
  EXPECT_TRUE(aof->AcceptingWrites());
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"SET", "key", "w"})),
            "+OK\r\n");
  client.reset();
  aof.reset();
  std::error_code error;
  std::filesystem::remove_all(path, error);
}

TEST(ClientTest, ExecRejectsQueuedWritesWhenTheAofFailsAfterQueueing) {
  std::string path = "/tmp/erukv_client_aof.XXXXXX";
  ASSERT_NE(mkdtemp(path.data()), nullptr);
  auto file_ops = std::make_shared<FailableFileOps>();
  auto db = db::RedisDb::Create();
  aof::Options options{path + "/appendonlydir", "appendonly.aof",
                       aof::FsyncPolicy::kEverySecond};
  options.file_ops = file_ops;
  auto aof = aof::Aof::Open(options, db.get());
  ASSERT_NE(aof, nullptr);
  auto sockets = CreateSocketPair();
  ASSERT_EQ(tcp::NonBlock(sockets[0].Get()), tcp::TcpStatusCode::kOk);
  auto connection = std::make_unique<connection::Connection>(
      connection::Context{.loop = nullptr, .fd = sockets[0].Release()});
  connection->SetState(connection::ConnectionState::kConnected);
  const ServerContext server{.db = db.get(),
                             .aof = aof.get(),
                             .required_password = {},
                             .io_threads = {}};
  auto client = Client::Create(std::move(connection), &server);
  const int peer = sockets[1].Get();

  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"MULTI"})), "+OK\r\n");
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"SET", "key", "v"})),
            "+QUEUED\r\n");
  // Another client's write fails to reach the file.
  file_ops->fail_writes.store(true);
  ASSERT_TRUE(aof->Append("SET", {"key", "v"}, db.get()));
  ASSERT_TRUE(aof->Flush());
  // Redis refuses EXEC as a write, which discards the transaction.
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"EXEC"})),
            "-EXECABORT Transaction discarded because of: MISCONF Errors "
            "writing to the AOF file: No space left on device\r\n");
  EXPECT_EQ(Roundtrip(client.get(), peer, EncodeRequest({"GET", "key"})),
            "$-1\r\n");
  file_ops->fail_writes.store(false);
  client.reset();
  aof.reset();
  std::error_code error;
  std::filesystem::remove_all(path, error);
}

TEST(ClientTest, WritingRepliesCountsWhatAFullSocketTook) {
  // A write to a socket whose peer is gone fails, as in the server.
  std::signal(SIGPIPE, SIG_IGN);
  auto [socket, peer] = CreateSocketPair();
  ASSERT_EQ(tcp::NonBlock(socket.Get()), tcp::TcpStatusCode::kOk);
  // The first write fills this socket with less than an event may write, so
  // a second one finds it full.
  const int buffer_bytes = 8 * 1024;
  ASSERT_EQ(setsockopt(socket.Get(), SOL_SOCKET, SO_SNDBUF, &buffer_bytes,
                       sizeof(buffer_bytes)),
            0);
  ASSERT_EQ(setsockopt(peer.Get(), SOL_SOCKET, SO_RCVBUF, &buffer_bytes,
                       sizeof(buffer_bytes)),
            0);
  auto connection = std::make_unique<connection::Connection>(
      connection::Context{.loop = nullptr, .fd = socket.Release()});
  connection->SetState(connection::ConnectionState::kConnected);
  const std::unique_ptr<Client> client =
      Client::Create(std::move(connection), TestServer());
  constexpr size_t kReplyBytes = size_t{1024} * 1024;
  ASSERT_EQ(client->AddReply(std::string(kReplyBytes, 'r')), kReplyBytes);
  const ssize_t written = client_connection::WritePendingReplies(client.get());
  EXPECT_GT(written, 0);
  EXPECT_EQ(static_cast<size_t>(written),
            kReplyBytes - client->PendingReplyBytes());
  EXPECT_TRUE(client->HasPendingReplies());

  // Nothing more fits, which is no failure. A peer that is gone is one.
  EXPECT_EQ(client_connection::WritePendingReplies(client.get()), 0);
  EXPECT_EQ(client->Connection()->State(),
            connection::ConnectionState::kConnected);
  close(peer.Release());
  EXPECT_EQ(client_connection::WritePendingReplies(client.get()), -1);
  EXPECT_NE(client->Connection()->State(),
            connection::ConnectionState::kConnected);
}

TEST(ClientTest, ReleasesBuffersOnceIdleBetweenTwoSweeps) {
  auto [client, peer] = CreateClient();
  ASSERT_EQ(Roundtrip(client.get(), peer.Get(), EncodeRequest({"PING"})),
            "+PONG\r\n");
  ASSERT_GT(client->BufferCapacity(), 0);

  // The first sweep after a read only notes that the client was active.
  EXPECT_FALSE(client->ReleaseIdleBuffers());
  EXPECT_GT(client->BufferCapacity(), 0);
  EXPECT_TRUE(client->ReleaseIdleBuffers());
  EXPECT_EQ(client->BufferCapacity(), 0);
  // Nothing is left to free.
  EXPECT_FALSE(client->ReleaseIdleBuffers());

  // The buffers come back with the next request.
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(), EncodeRequest({"PING"})),
            "+PONG\r\n");
  EXPECT_GT(client->BufferCapacity(), 0);
}

namespace {
// Queues 24,000 bytes of copied replies and reads them: 16 KiB fill the
// main reply buffer and the rest goes to one chunk, which the client keeps
// once it is sent.
void SendOverflowingReplies(Client* const client, const int peer_fd) {
  constexpr size_t kReplies = 6;
  const std::string reply(4000, 'r');
  for (size_t i = 0; i < kReplies; ++i) {
    ASSERT_EQ(client->AddReply(std::string_view(reply)), reply.size());
  }
  std::string response;
  std::array<char, 4096> buffer{};
  while (response.size() < kReplies * reply.size()) {
    if (client->HasPendingReplies()) {
      // A full socket buffer makes this a would-block, not an error.
      client->SendReply();
      ASSERT_EQ(client->Connection()->State(),
                connection::ConnectionState::kConnected);
    }
    const ssize_t bytes_read = read(peer_fd, buffer.data(), buffer.size());
    ASSERT_GT(bytes_read, 0);
    response.append(buffer.data(), static_cast<size_t>(bytes_read));
  }
  EXPECT_EQ(response, std::string(kReplies * reply.size(), 'r'));
  ASSERT_FALSE(client->HasPendingReplies());
}
}  // namespace

TEST(ClientTest, IdleSweepFreesTheReplyChunksKeptForReuse) {
  auto [client, peer] = CreateClient();
  ASSERT_EQ(Roundtrip(client.get(), peer.Get(), EncodeRequest({"PING"})),
            "+PONG\r\n");
  const size_t capacity = client->BufferCapacity();
  ASSERT_NO_FATAL_FAILURE(SendOverflowingReplies(client.get(), peer.Get()));
  EXPECT_EQ(client->BufferCapacity(),
            capacity + containers::ReplyBuffer::kDefaultChunkSize);

  // The kept chunk was never used again, so the first sweep frees it, though
  // the client read since the previous one; the second frees the rest.
  EXPECT_TRUE(client->ReleaseIdleBuffers());
  EXPECT_EQ(client->BufferCapacity(), capacity);
  EXPECT_TRUE(client->ReleaseIdleBuffers());
  EXPECT_EQ(client->BufferCapacity(), 0);
  EXPECT_EQ(Roundtrip(client.get(), peer.Get(), EncodeRequest({"PING"})),
            "+PONG\r\n");
}

TEST(ClientTest, BusyClientKeepsTheReplyChunksOnlyWhileItReusesThem) {
  auto [client, peer] = CreateClient();
  ASSERT_EQ(Roundtrip(client.get(), peer.Get(), EncodeRequest({"PING"})),
            "+PONG\r\n");
  const size_t capacity = client->BufferCapacity();
  ASSERT_NO_FATAL_FAILURE(SendOverflowingReplies(client.get(), peer.Get()));
  // The second batch takes the kept chunk, and it is kept again.
  ASSERT_NO_FATAL_FAILURE(SendOverflowingReplies(client.get(), peer.Get()));
  const size_t with_chunk =
      capacity + containers::ReplyBuffer::kDefaultChunkSize;
  EXPECT_FALSE(client->ReleaseIdleBuffers());
  EXPECT_EQ(client->BufferCapacity(), with_chunk);

  // The client keeps reading, but no longer overflows: the next sweep takes
  // the chunk, and only the chunk.
  ASSERT_EQ(Roundtrip(client.get(), peer.Get(), EncodeRequest({"PING"})),
            "+PONG\r\n");
  EXPECT_TRUE(client->ReleaseIdleBuffers());
  EXPECT_EQ(client->BufferCapacity(), capacity);
  ASSERT_EQ(Roundtrip(client.get(), peer.Get(), EncodeRequest({"PING"})),
            "+PONG\r\n");
  EXPECT_FALSE(client->ReleaseIdleBuffers());
  EXPECT_EQ(client->BufferCapacity(), capacity);
}

TEST(ClientTest, IdleSweepKeepsAPartialRequestAndAnUnsentReply) {
  auto [client, peer] = CreateClient();
  constexpr std::string_view kFirst = "*2\r\n$4\r\nECHO\r\n$5\r\nhe";
  constexpr std::string_view kSecond = "llo\r\n";
  ASSERT_EQ(write(peer.Get(), kFirst.data(), kFirst.size()),
            static_cast<ssize_t>(kFirst.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(kFirst.size()));
  ASSERT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  client->ReleaseIdleBuffers();
  client->ReleaseIdleBuffers();

  ASSERT_EQ(write(peer.Get(), kSecond.data(), kSecond.size()),
            static_cast<ssize_t>(kSecond.size()));
  ASSERT_EQ(client->ReadQuery(), static_cast<ssize_t>(kSecond.size()));
  ASSERT_EQ(client->ProcessInputBuffer(), ClientStatus::kOk);
  ASSERT_TRUE(client->HasPendingReplies());
  client->ReleaseIdleBuffers();
  client->ReleaseIdleBuffers();
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), "$5\r\nhello\r\n");
}

// A subscriber that reads nothing itself, and gets a message now and then.
TEST(ClientTest, IdleSweepKeepsTheReplyBufferWhileMessagesArrive) {
  auto [client, peer] = CreateClient();
  client->StartPushes(kSubscriberOutputLimits);
  ASSERT_EQ(Roundtrip(client.get(), peer.Get(), EncodeRequest({"PING"})),
            "+PONG\r\n");
  const Frame message(std::string(100, 'm'));
  // Notes that the client was active.
  client->ReleaseIdleBuffers();
  for (int visit = 0; visit < 3; ++visit) {
    client->AddPush(message);
    EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), message.Bytes());
    // The query buffer goes at the first of these visits, as messages do not
    // use it.
    EXPECT_EQ(client->ReleaseIdleBuffers(), visit == 0);
    EXPECT_EQ(client->BufferCapacity(), PushState::kBufferBytes);
  }

  // Eleven at once also need a chunk. It stays while they come more than once
  // between two visits.
  for (int visit = 0; visit < 3; ++visit) {
    for (int batch = 0; batch < 2; ++batch) {
      for (int count = 0; count < 11; ++count) {
        client->AddPush(message);
      }
      EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()).size(), 1100);
    }
    EXPECT_FALSE(client->ReleaseIdleBuffers());
    EXPECT_EQ(client->BufferCapacity(),
              PushState::kBufferBytes + PushState::kChunkBytes);
  }

  // Once none came between two visits, everything goes.
  EXPECT_TRUE(client->ReleaseIdleBuffers());
  EXPECT_EQ(client->BufferCapacity(), 0);
  EXPECT_FALSE(client->ReleaseIdleBuffers());
}

TEST(ClientTest, ALimitLoweredBelowTheRedirectedRepliesTakesNoMore) {
  auto [client, peer] = CreateClient({.soft_bytes = 0, .hard_bytes = 200});
  // The replies only collect here, so no I/O thread is needed.
  client->RedirectReplies(nullptr);
  const std::string reply(150, 'r');
  EXPECT_EQ(client->AddReply(std::string_view(reply)), reply.size());
  client->StartPushes({.soft_bytes = 0, .hard_bytes = 100});
  EXPECT_EQ(client->AddReply(reply::kOk), 0);
  EXPECT_TRUE(client->ShouldCloseAfterReply());
  EXPECT_TRUE(client->Push()->overflowed);
}

TEST(ClientTest, SweepReplacesTheBufferFromBeforeTheFirstSubscription) {
  auto [client, peer] = CreateClient();
  // A reply still waits when the client subscribes, so its buffer stays.
  client->AddReply(reply::kOk);
  client->StartPushes(kSubscriberOutputLimits);
  // This visit frees only the query buffer.
  client->ReleaseIdleBuffers();
  EXPECT_EQ(client->BufferCapacity(),
            containers::ReplyBuffer::kDefaultBufferSize);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), "+OK\r\n");

  // Also while messages arrive.
  const Frame message(std::string(100, 'm'));
  client->AddPush(message);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), message.Bytes());
  EXPECT_TRUE(client->ReleaseIdleBuffers());
  EXPECT_EQ(client->BufferCapacity(), 0);
  client->AddPush(message);
  EXPECT_EQ(client->BufferCapacity(), PushState::kBufferBytes);
  EXPECT_EQ(SendAndReadReply(client.get(), peer.Get()), message.Bytes());
}
}  // namespace erukv

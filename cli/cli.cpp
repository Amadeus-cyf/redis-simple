#include "cli/cli.h"

#include <arpa/inet.h>
#include <sys/types.h>

#include <array>
#include <cstdint>
#include <cstdio>
#include <future>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

#include "cli/resp_parser.h"
#include "logging/logger.h"
#include "server/reply.h"
#include "tcp/tcp.h"

namespace redis_simple::cli {
namespace {
// How long connecting may wait. The kernel completes the handshake with a
// listening socket by itself, so a busy server does not slow it.
constexpr int64_t kConnectMilliseconds = 1000;
// How long a read or a write may wait for the server. On a slow machine its
// main thread can be busy for more than a second, as Redis' can: a rewrite
// starts by syncing the new manifest and its directory and then forks, and
// SAVE writes and syncs a whole file. A wait that runs out still fails the
// test rather than hanging it.
constexpr int64_t kReadWriteMilliseconds = 10'000;

bool WriteToConnection(const connection::Connection* connection,
                       std::string_view commands) {
  RS_LOG_DEBUG("client write %.*s\n", static_cast<int>(commands.size()),
               commands.data());
  const ssize_t written =
      connection->SyncWrite(commands, kReadWriteMilliseconds);
  return written >= 0 && static_cast<size_t>(written) == commands.size();
}

std::string ReplyListToString(const std::vector<std::string>& reply) {
  std::string output;
  for (const std::string& line : reply) {
    output.append(line).push_back('\n');
  }
  return output;
}

std::string EncodeCommand(const std::vector<std::string_view>& args) {
  std::string encoded = reply::FromArrayHeader(args.size());
  for (const auto argument : args) {
    reply::AppendBulkString(argument, &encoded);
  }
  return encoded;
}
}  // namespace

RedisCli::RedisCli() : ip_(std::nullopt), port_(std::nullopt) {}

RedisCli::RedisCli(const std::string& ip, int port) : ip_(ip), port_(port) {}

CliStatus RedisCli::Connect(const std::string& ip, int port) {
  // A blocking client connection with no event loop.
  connection_ = std::make_unique<connection::Connection>(
      connection::Context{.loop = nullptr, .fd = -1});
  const connection::AddressInfo remote(ip, port);
  std::optional<connection::AddressInfo> local;
  if (ip_.has_value() && port_.has_value()) {
    local.emplace(connection::AddressInfo(*ip_, *port_));
  }
  connection::ConnectionStatus status =
      connection_->BindAndBlockingConnect(remote, local, kConnectMilliseconds);
  return status == connection::ConnectionStatus::kError ? CliStatus::kError
                                                        : CliStatus::kOk;
}

void RedisCli::AddCommand(const std::string& command) {
  const std::scoped_lock lock(lock_);
  query_buffer_.Append(command.c_str(), command.size());
}

void RedisCli::AddCommand(const std::vector<std::string_view>& args) {
  const std::scoped_lock lock(lock_);
  const std::string encoded = EncodeCommand(args);
  query_buffer_.Append(encoded.data(), encoded.size());
}

std::string RedisCli::ReadReply() {
  const std::scoped_lock lock(lock_);
  // Drain any buffered complete reply before touching the socket.
  const std::optional<std::string> result = MaybeReadReply();
  return result.has_value() ? *result : ReadReplyFromConnection();
}

std::future<std::string> RedisCli::ReadReplyAsync() {
  return std::async(std::launch::async, [this] { return ReadReply(); });
}

std::optional<std::string> RedisCli::MaybeReadReply() {
  std::vector<std::string> reply;
  if (reply_buffer_.Empty()) {
    return std::nullopt;
  }
  const resp_parser::ParseStatus status = ProcessReply(reply);
  if (status == resp_parser::ParseStatus::kComplete) {
    return ReplyListToString(reply);
  }
  if (status == resp_parser::ParseStatus::kInvalid) {
    reply_buffer_.Clear();
    return std::string(kErrorResponse);
  }
  return std::nullopt;
}

std::string RedisCli::ReadReplyFromConnection() {
  std::vector<std::string> reply;
  if (!query_buffer_.Empty()) {
    if (!WriteToConnection(connection_.get(), query_buffer_.View())) {
      return std::string(kErrorResponse);
    }
    query_buffer_.Clear();
  }

  std::array<char, 4096> buffer{};
  while (true) {
    const ssize_t read = connection_->SyncRead(buffer, kReadWriteMilliseconds);
    if (read <= 0) {
      return std::string(kNoReplyResponse);
    }
    reply_buffer_.Append(buffer.data(), static_cast<size_t>(read));
    const resp_parser::ParseStatus status = ProcessReply(reply);
    if (status == resp_parser::ParseStatus::kComplete) {
      return ReplyListToString(reply);
    }
    if (status == resp_parser::ParseStatus::kInvalid) {
      reply_buffer_.Clear();
      return std::string(kErrorResponse);
    }
  }
}

resp_parser::ParseStatus RedisCli::ProcessReply(
    std::vector<std::string>& reply) {
  const resp_parser::ParseResult result =
      resp_parser::Parse(reply_buffer_.View(), reply);
  if (result.status == resp_parser::ParseStatus::kComplete) {
    reply_buffer_.Consume(result.consumed);
    reply_buffer_.Compact();
  }
  return result.status;
}
}  // namespace redis_simple::cli

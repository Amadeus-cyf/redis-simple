#include "connection/connection.h"

#include <sys/uio.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cinttypes>
#include <cstdint>
#include <cstring>
#include <limits>
#include <optional>
#include <utility>
#include <vector>

#include "event_loop/file_event.h"
#include "event_loop/loop.h"
#include "logging/logger.h"
#include "tcp/tcp.h"
#include "utils/posix.h"

namespace redis_simple::connection {
namespace {
class ScopedFd {
 public:
  explicit ScopedFd(int fd) : fd_(fd) {}
  ScopedFd(const ScopedFd&) = delete;
  ScopedFd& operator=(const ScopedFd&) = delete;
  ScopedFd(ScopedFd&&) = delete;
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

int BindAndConnectTcp(const AddressInfo& remote,
                      const std::optional<AddressInfo>& local) {
  const tcp::TcpAddress remote_address(remote.ip, remote.port);
  const auto local_address =
      local.has_value()
          ? std::make_optional<tcp::TcpAddress>(local->ip, local->port)
          : std::nullopt;
  return tcp::TcpBindAndConnect(remote_address, local_address);
}

bool WouldBlock(int error) { return error == EAGAIN || error == EWOULDBLOCK; }

}  // namespace

Connection::Connection(const Context& context)
    : fd_(context.fd),
      state_(ConnectionState::kConnect),
      loop_(context.loop),
      read_callback_(nullptr),
      write_callback_(nullptr) {}

Connection::~Connection() { Close(); }

void Connection::Close() {
  if (fd_ < 0) {
    return;
  }
  if (loop_ != nullptr) {
    const int event_mask =
        flags_ & (event_loop::ToInt(event_loop::EventFlag::kReadable) |
                  event_loop::ToInt(event_loop::EventFlag::kWritable));
    if (event_mask != 0) {
      loop_->DeleteFileEvent(fd_, event_mask);
    }
  }
  read_callback_ = nullptr;
  write_callback_ = nullptr;
  flags_ = 0;
  close(fd_);
  fd_ = -1;
  state_ = ConnectionState::kClosed;
}

ConnectionStatus Connection::BindAndConnect(
    const AddressInfo& remote, const std::optional<AddressInfo>& local) {
  if (loop_ == nullptr) {
    RS_LOG_DEBUG("no event loop\n");
    return ConnectionStatus::kError;
  }
  ScopedFd fd(BindAndConnectTcp(remote, local));
  if (fd.Get() < 0) {
    return ConnectionStatus::kError;
  }
  fd_ = fd.Get();
  state_ = ConnectionState::kConnecting;
  auto event = event_loop::FileEvent::Create(
      nullptr, WritableEventCallback, this,
      event_loop::ToInt(event_loop::EventFlag::kWritable));
  if (loop_->CreateFileEvent(fd_, std::move(event)) ==
      event_loop::Status::kError) {
    RS_LOG_DEBUG("adding connection socket event callback error\n");
    fd_ = -1;
    return ConnectionStatus::kError;
  }
  flags_ |= event_loop::EventFlag::kWritable;
  fd.Release();
  return ConnectionStatus::kOk;
}

ConnectionStatus Connection::BindAndBlockingConnect(
    const AddressInfo& remote, const std::optional<AddressInfo>& local,
    int64_t timeout_ms) {
  ScopedFd fd(BindAndConnectTcp(remote, local));
  if (fd.Get() < 0) {
    return ConnectionStatus::kError;
  }
  fd_ = fd.Get();
  // Says why a connection connect() left in progress failed, as
  // TcpBindAndConnect says for one that fails at once; a client that cannot
  // connect otherwise exits without a word.
  const int ready = event_loop::WaitForEvent(
      fd_, event_loop::EventFlag::kWritable, timeout_ms);
  if (ready <= 0) {
    if (ready == 0) {
      RS_LOG_WARN("connect to %s:%d timed out after %" PRId64 " ms\n",
                  remote.ip.c_str(), remote.port, timeout_ms);
    } else {
      RS_LOG_WARN("connect to %s:%d failed: %s\n", remote.ip.c_str(),
                  remote.port, std::strerror(errno));
    }
    fd_ = -1;
    return ConnectionStatus::kError;
  }
  if (const int error = tcp::SocketError(fd_); error != 0) {
    RS_LOG_WARN("connect to %s:%d failed: %s\n", remote.ip.c_str(), remote.port,
                std::strerror(error));
    fd_ = -1;
    return ConnectionStatus::kError;
  }
  fd.Release();
  state_ = ConnectionState::kConnected;
  return ConnectionStatus::kOk;
}

ConnectionStatus Connection::BindAndListen(const AddressInfo& address) {
  ScopedFd socket(tcp::TcpCreateSocket(AF_INET, true));
  if (socket.Get() < 0) {
    RS_LOG_DEBUG("create socket failed\n");
    return ConnectionStatus::kError;
  }
  const tcp::TcpAddress tcp_address(address.ip, address.port);
  if (tcp::TcpBind(socket.Get(), tcp_address) == tcp::TcpStatusCode::kError) {
    return ConnectionStatus::kError;
  }
  if (tcp::TcpListen(socket.Get()) == tcp::TcpStatusCode::kError) {
    return ConnectionStatus::kError;
  }
  fd_ = socket.Release();
  return ConnectionStatus::kOk;
}

ConnectionStatus Connection::Accept(int listener_fd, AddressInfo* address) {
  if (listener_fd < 0 || fd_ >= 0 || state_ != ConnectionState::kAccepting) {
    return ConnectionStatus::kError;
  }
  tcp::TcpAddress tcp_address;
  const int fd = tcp::TcpAccept(listener_fd, &tcp_address);
  if (fd < 0) {
    return ConnectionStatus::kError;
  }
  if (address != nullptr) {
    address->ip = tcp_address.ip;
    address->port = tcp_address.port;
    RS_LOG_DEBUG("accept %s %d\n", address->ip.c_str(), address->port);
  }
  state_ = ConnectionState::kConnected;
  fd_ = fd;
  RS_LOG_DEBUG("connection state after accept: %d\n", static_cast<int>(state_));
  return ConnectionStatus::kOk;
}

bool Connection::SetReadCallback(ConnectionCallback read_callback) {
  if (!read_callback) {
    return UnsetReadCallback();
  }
  if (event_loop::Loop* loop = loop_) {
    auto event = event_loop::FileEvent::Create(
        ReadableEventCallback, nullptr, this,
        event_loop::ToInt(event_loop::EventFlag::kReadable));
    if (loop->CreateFileEvent(fd_, std::move(event)) ==
        event_loop::Status::kError) {
      RS_LOG_DEBUG("failed to set read callback\n");
      return false;
    }
    read_callback_ = std::move(read_callback);
    flags_ |= event_loop::EventFlag::kReadable;
  } else {
    RS_LOG_DEBUG("no event loop\n");
    return false;
  }
  return true;
}

bool Connection::UnsetReadCallback() {
  if (event_loop::Loop* loop = loop_) {
    if (loop->DeleteFileEvent(fd_, event_loop::EventFlag::kReadable) ==
        event_loop::Status::kError) {
      RS_LOG_DEBUG("failed to unset read callback\n");
      return false;
    }
    read_callback_ = nullptr;
    flags_ &= ~event_loop::EventFlag::kReadable;
  } else {
    RS_LOG_DEBUG("no event loop\n");
    return false;
  }
  return true;
}

bool Connection::SetWriteCallback(ConnectionCallback callback, bool barrier) {
  if (!callback) {
    return UnsetWriteCallback();
  }
  if (event_loop::Loop* loop = loop_) {
    int event_mask = event_loop::ToInt(event_loop::EventFlag::kWritable);
    if (barrier) {
      event_mask |= event_loop::EventFlag::kBarrier;
    }
    auto event = event_loop::FileEvent::Create(nullptr, WritableEventCallback,
                                               this, event_mask);
    if (loop->CreateFileEvent(fd_, std::move(event)) ==
        event_loop::Status::kError) {
      RS_LOG_DEBUG("failed to set write callback\n");
      return false;
    }
    write_callback_ = std::move(callback);
    flags_ |= event_loop::EventFlag::kWritable;
    if (barrier) {
      flags_ |= event_loop::EventFlag::kBarrier;
    } else {
      flags_ &= ~event_loop::EventFlag::kBarrier;
    }
  } else {
    RS_LOG_DEBUG("no event loop\n");
    return false;
  }
  return true;
}

bool Connection::UnsetWriteCallback() {
  if (event_loop::Loop* loop = loop_) {
    if (loop->DeleteFileEvent(fd_, event_loop::EventFlag::kWritable) ==
        event_loop::Status::kError) {
      RS_LOG_DEBUG("failed to unset write callback\n");
      return false;
    }
    write_callback_ = nullptr;
    flags_ &= ~event_loop::EventFlag::kWritable;
    flags_ &= ~event_loop::EventFlag::kBarrier;
  } else {
    RS_LOG_DEBUG("no event loop\n");
    return false;
  }
  return true;
}

ssize_t Connection::Read(std::span<char> buffer) {
  ssize_t bytes_read = read(fd_, buffer.data(), buffer.size());
  while (bytes_read < 0 && errno == EINTR) {
    bytes_read = read(fd_, buffer.data(), buffer.size());
  }
  if (bytes_read < 0 && !WouldBlock(errno)) {
    if (state_ == ConnectionState::kConnected) {
      state_ = ConnectionState::kError;
    }
    return -1;
  }
  if (bytes_read == 0) {
    state_ = ConnectionState::kClosed;
  }
  return bytes_read;
}

ssize_t Connection::SyncRead(std::span<char> buffer, int64_t timeout_ms) {
  // Try the syscall first so already-ready sockets avoid an extra poll().
  ssize_t bytes_read = read(fd_, buffer.data(), buffer.size());
  while (bytes_read < 0 && errno == EINTR) {
    bytes_read = read(fd_, buffer.data(), buffer.size());
  }
  if (bytes_read >= 0) {
    return bytes_read;
  }
  if (!WouldBlock(errno)) {
    return -1;
  }
  if (WaitRead(timeout_ms) < 0) {
    return -1;
  }
  return Read(buffer);
}

ssize_t Connection::Write(std::span<const char> data) {
  ssize_t n = write(fd_, data.data(), data.size());
  while (n < 0 && errno == EINTR) {
    n = write(fd_, data.data(), data.size());
  }
  if (n < 0 && !WouldBlock(errno)) {
    if (state_ == ConnectionState::kConnected) {
      state_ = ConnectionState::kError;
    }
    RS_LOG_DEBUG("write failed\n");
    return -1;
  }
  return n;
}

ssize_t Connection::SyncWrite(std::span<const char> data,
                              int64_t timeout_ms) const {
  size_t total_written = 0;
  while (total_written < data.size()) {
    const std::span<const char> rest = data.subspan(total_written);
    const ssize_t written = write(fd_, rest.data(), rest.size());
    if (written > 0) {
      total_written += static_cast<size_t>(written);
      continue;
    }
    if (written < 0 && errno != EAGAIN && errno != EWOULDBLOCK &&
        errno != EINTR) {
      return -1;
    }
    if (WaitWrite(timeout_ms) < 0) {
      RS_LOG_DEBUG("wait failed\n");
      return -1;
    }
  }
  if (total_written >
      static_cast<size_t>(std::numeric_limits<ssize_t>::max())) {
    return -1;
  }
  return static_cast<ssize_t>(total_written);
}

ssize_t Connection::WriteVector(std::span<const iovec> blocks) {
  if (blocks.empty()) {
    return 0;
  }
  const auto block_count =
      static_cast<int>(std::min(blocks.size(), utils::MaxIovCount()));
  ssize_t n = -1;
  n = writev(fd_, blocks.data(), block_count);
  while (n < 0 && errno == EINTR) {
    n = writev(fd_, blocks.data(), block_count);
  }
  if (n < 0 && !WouldBlock(errno)) {
    if (state_ == ConnectionState::kConnected) {
      state_ = ConnectionState::kError;
    }
    RS_LOG_DEBUG("write failed\n");
    return -1;
  }
  return n;
}

event_loop::CallbackStatus Connection::ReadableEventCallback(
    event_loop::Loop* /*loop*/, int /*fd*/, Connection* connection, int mask) {
  if (connection == nullptr || (mask & event_loop::EventFlag::kReadable) == 0) {
    return event_loop::CallbackStatus::kError;
  }
  if (connection->read_callback_) {
    connection->read_callback_(connection);
  }
  return connection->State() == ConnectionState::kClosed ||
                 connection->State() == ConnectionState::kError
             ? event_loop::CallbackStatus::kError
             : event_loop::CallbackStatus::kOk;
}

event_loop::CallbackStatus Connection::WritableEventCallback(
    event_loop::Loop* loop, int fd, Connection* connection, int mask) {
  if (connection == nullptr || (mask & event_loop::EventFlag::kWritable) == 0) {
    return event_loop::CallbackStatus::kError;
  }
  if (connection->State() == ConnectionState::kConnecting &&
      (mask & event_loop::EventFlag::kWritable) != 0) {
    // A nonblocking connect completes through the writable event; SO_ERROR
    // tells whether it succeeded.
    if (tcp::IsSocketError(fd)) {
      RS_LOG_DEBUG("socket error\n");
      connection->SetState(ConnectionState::kError);
      return event_loop::CallbackStatus::kError;
    }
    RS_LOG_DEBUG("connection state set to connected\n");
    connection->SetState(ConnectionState::kConnected);
    if (!connection->write_callback_) {
      loop->DeleteFileEvent(fd, event_loop::EventFlag::kWritable);
      connection->flags_ &= ~event_loop::EventFlag::kWritable;
    }
  }
  if (connection->write_callback_) {
    connection->write_callback_(connection);
  }
  return connection->State() == ConnectionState::kClosed ||
                 connection->State() == ConnectionState::kError
             ? event_loop::CallbackStatus::kError
             : event_loop::CallbackStatus::kOk;
}

int Connection::Wait(event_loop::EventFlag flag, int64_t timeout_ms) const {
  int ready = event_loop::WaitForEvent(fd_, flag, timeout_ms);
  if (ready < 0) {
    RS_LOG_DEBUG("sync %s failed for connection %d\n",
                 flag == event_loop::EventFlag::kReadable ? "read" : "write",
                 fd_);
    return -1;
  }
  if (ready == 0) {
    RS_LOG_DEBUG("event wait timeout\n");
    return -1;
  }
  return ready;
}
}  // namespace redis_simple::connection

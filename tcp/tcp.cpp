#include "tcp/tcp.h"

#include <arpa/inet.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstring>
#include <optional>
#include <string>

#include "logging/logger.h"

namespace redis_simple::tcp {
namespace {
// Redis' default tcp-backlog, so bursts of new connections queue instead of
// timing out. The kernel caps it at net.core.somaxconn.
constexpr int kBacklog = 511;
// Redis' default tcp-keepalive: probe a silent peer after this many seconds.
constexpr int kKeepAliveSeconds = 300;

int SetCloseOnExec(int fd);

int TcpSetReuseAddr(int socket_fd) {
  int yes = 1;
  if (setsockopt(socket_fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes)) ==
      -1) {
    return ToInt(TcpStatusCode::kError);
  }
  return ToInt(TcpStatusCode::kOk);
}

int TcpGenericCreateSocket(int domain, int type, int protocol, bool non_block,
                           bool reuse_addr) {
  // Shared setup for listening and client sockets: close-on-exec, the
  // nonblocking mode, and SO_REUSEADDR where the caller asks for it.
  int socket_fd = socket(domain, type, protocol);
  if (socket_fd < 0) {
    return ToInt(TcpStatusCode::kError);
  }
  if (SetCloseOnExec(socket_fd) == TcpStatusCode::kError ||
      (reuse_addr && TcpSetReuseAddr(socket_fd) < 0)) {
    close(socket_fd);
    return ToInt(TcpStatusCode::kError);
  }
  if (non_block && NonBlock(socket_fd) == TcpStatusCode::kError) {
    close(socket_fd);
    return ToInt(TcpStatusCode::kError);
  }
  return socket_fd;
}

#if defined(__linux__) || defined(__FreeBSD__) || defined(__OpenBSD__) || \
    defined(__NetBSD__) || defined(__DragonFly__)
// accept4 makes the socket nonblocking and close-on-exec in the accepting
// system call, which saves the four fcntl calls that would set those flags
// afterwards on every connection, as Redis' anetGenericAccept does where it
// has accept4 (HAVE_ACCEPT4: Linux and the BSDs, not macOS).
constexpr bool kAcceptSetsSocketFlags = true;

int TcpGenericAccept(int socket_fd, sockaddr* address, socklen_t* length) {
  return accept4(socket_fd, address, length, SOCK_NONBLOCK | SOCK_CLOEXEC);
}
#else
constexpr bool kAcceptSetsSocketFlags = false;

int TcpGenericAccept(int socket_fd, sockaddr* address, socklen_t* length) {
  return accept(socket_fd, address, length);
}
#endif

int SetBlock(int fd, bool block) {
  int flags = fcntl(fd, F_GETFL);
  if (flags < 0) {
    return ToInt(TcpStatusCode::kError);
  }
  bool is_non_block = (flags & O_NONBLOCK) != 0;
  if (is_non_block == !block) {
    return ToInt(TcpStatusCode::kOk);
  }
  if (block) {
    flags &= ~O_NONBLOCK;
  } else {
    flags |= O_NONBLOCK;
  }
  return fcntl(fd, F_SETFL, flags) < 0 ? ToInt(TcpStatusCode::kError)
                                       : ToInt(TcpStatusCode::kOk);
}

bool SetIntOption(int fd, int level, int option, int value) {
  return setsockopt(fd, level, option, &value, sizeof(value)) == 0;
}

// Sends small replies at once instead of holding them back for the peer's
// acknowledgment of the previous one (Nagle's algorithm), as Redis'
// anetEnableTcpNoDelay does.
bool DisableNagle(int fd) {
  return SetIntOption(fd, IPPROTO_TCP, TCP_NODELAY, 1);
}

// Has the kernel probe a peer that has been silent for `seconds`, and close
// the connection if three probes, a third of that apart, go unanswered, as
// Redis' anetKeepAlive does. Without it a client whose machine vanished
// keeps its connection forever.
bool EnableKeepAlive(int fd, int seconds) {
  if (!SetIntOption(fd, SOL_SOCKET, SO_KEEPALIVE, 1)) {
    return false;
  }
  const int interval = std::max(seconds / 3, 1);
#ifdef TCP_KEEPIDLE
  return SetIntOption(fd, IPPROTO_TCP, TCP_KEEPIDLE, seconds) &&
         SetIntOption(fd, IPPROTO_TCP, TCP_KEEPINTVL, interval) &&
         SetIntOption(fd, IPPROTO_TCP, TCP_KEEPCNT, 3);
#elifdef TCP_KEEPALIVE
  // macOS names the idle time TCP_KEEPALIVE.
  static_cast<void>(interval);
  return SetIntOption(fd, IPPROTO_TCP, TCP_KEEPALIVE, seconds);
#else
  static_cast<void>(interval);
  return true;
#endif
}

int SetCloseOnExec(int fd) {
  int flags = fcntl(fd, F_GETFD);
  if (flags < 0) {
    return ToInt(TcpStatusCode::kError);
  }
  if ((flags & FD_CLOEXEC) != 0) {
    return ToInt(TcpStatusCode::kOk);
  }
  flags |= FD_CLOEXEC;
  return fcntl(fd, F_SETFD, flags) < 0 ? ToInt(TcpStatusCode::kError)
                                       : ToInt(TcpStatusCode::kOk);
}
}  // namespace

int TcpCreateSocket(int domain, bool non_block) {
  return TcpGenericCreateSocket(domain, SOCK_STREAM, 0, non_block,
                                /*reuse_addr=*/true);
}

int TcpBindAndConnect(const TcpAddress& remote,
                      const std::optional<TcpAddress>& local, bool non_block) {
  addrinfo hints{};
  addrinfo* info = nullptr;
  hints.ai_family = AF_INET;
  hints.ai_socktype = SOCK_STREAM;
  if (getaddrinfo(remote.ip.c_str(), std::to_string(remote.port).c_str(),
                  &hints, &info) != 0) {
    return ToInt(TcpStatusCode::kError);
  }
  int socket_fd = -1;
  for (const addrinfo* candidate = info; candidate != nullptr;
       candidate = candidate->ai_next) {
    // SO_REUSEADDR only where the caller binds a chosen local port, which
    // is what it is for. Where the kernel picks the port, when it connects
    // or for a bind to port 0, the option lets OpenBSD pick one that a
    // connection to the same peer still holds in TIME_WAIT, and connect()
    // then fails with EADDRINUSE; without it the kernel skips those ports.
    socket_fd = TcpGenericCreateSocket(
        candidate->ai_family, candidate->ai_socktype, candidate->ai_protocol,
        non_block, /*reuse_addr=*/local.has_value() && local->port != 0);
    if (socket_fd < 0) {
      continue;
    }

    if (local.has_value() && TcpBind(socket_fd, *local) < 0) {
      RS_LOG_DEBUG("bind error: %s\n", std::strerror(errno));
      close(socket_fd);
      socket_fd = -1;
      continue;
    }

    if (connect(socket_fd, candidate->ai_addr, candidate->ai_addrlen) < 0) {
      // For nonblocking sockets, EINPROGRESS means the connection attempt is
      // still valid and completion will be reported by the writable event.
      if (!non_block || errno != EINPROGRESS) {
        RS_LOG_WARN("connect to %s:%d failed: %s\n", remote.ip.c_str(),
                    remote.port, std::strerror(errno));
        close(socket_fd);
        socket_fd = -1;
        continue;
      }
      RS_LOG_DEBUG("connect in progress %d\n", socket_fd);
    }
    break;
  }
  freeaddrinfo(info);
  return socket_fd != -1 ? socket_fd : ToInt(TcpStatusCode::kError);
}

int TcpAccept(int socket_fd, TcpAddress* const address) {
  sockaddr_storage storage{};
  socklen_t length = sizeof(storage);
  int remote_fd = -1;
  // accept() may be interrupted by a signal; retry those transient failures.
  while (true) {
    remote_fd = TcpGenericAccept(
        socket_fd, reinterpret_cast<sockaddr*>(&storage), &length);
    if (remote_fd != -1 || errno != EINTR) {
      break;
    }
  }
  if (remote_fd < 0) {
    return ToInt(TcpStatusCode::kError);
  }
  if (!kAcceptSetsSocketFlags &&
      (NonBlock(remote_fd) == TcpStatusCode::kError ||
       SetCloseOnExec(remote_fd) == TcpStatusCode::kError)) {
    close(remote_fd);
    return ToInt(TcpStatusCode::kError);
  }
  // Tuning only: a socket that refuses either still works.
  if (!DisableNagle(remote_fd) ||
      !EnableKeepAlive(remote_fd, kKeepAliveSeconds)) {
    RS_LOG_DEBUG("socket options: %s\n", std::strerror(errno));
  }
  if (address != nullptr) {
    const auto* peer = reinterpret_cast<const sockaddr_in*>(&storage);
    std::array<char, INET_ADDRSTRLEN> ip{};
    if (inet_ntop(AF_INET, &peer->sin_addr, ip.data(), ip.size()) == nullptr) {
      close(remote_fd);
      return ToInt(TcpStatusCode::kError);
    }
    address->ip = ip.data();
    address->port = ntohs(peer->sin_port);
  }
  return remote_fd;
}

int TcpBind(int socket_fd, const TcpAddress& address) {
  addrinfo hints{};
  addrinfo* info = nullptr;
  hints.ai_family = AF_INET;
  hints.ai_socktype = SOCK_STREAM;
  hints.ai_flags = AI_NUMERICSERV;
  const int address_status = getaddrinfo(
      address.ip.c_str(), std::to_string(address.port).c_str(), &hints, &info);
  if (address_status != 0) {
    RS_LOG_DEBUG("getaddrinfo failed: %s\n", gai_strerror(address_status));
    return ToInt(TcpStatusCode::kError);
  }
  int status = ToInt(TcpStatusCode::kError);
  for (const addrinfo* candidate = info; candidate != nullptr;
       candidate = candidate->ai_next) {
    if (bind(socket_fd, candidate->ai_addr, candidate->ai_addrlen) < 0) {
      continue;
    }
    RS_LOG_DEBUG("bind success\n");
    status = ToInt(TcpStatusCode::kOk);
    break;
  }
  freeaddrinfo(info);
  return status;
}

int TcpListen(int socket_fd) {
  if (listen(socket_fd, kBacklog) < 0) {
    return ToInt(TcpStatusCode::kError);
  }
  return ToInt(TcpStatusCode::kOk);
}

int NonBlock(int socket_fd) { return SetBlock(socket_fd, false); }

int Block(int socket_fd) { return SetBlock(socket_fd, true); }

int SocketError(int fd) {
  int socket_error = 0;
  socklen_t error_length = sizeof(socket_error);
  if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &socket_error, &error_length) < 0) {
    return errno;
  }
  return socket_error;
}

bool IsSocketError(int fd) {
  const int socket_error = SocketError(fd);
  RS_LOG_DEBUG("socket error %d\n", socket_error);
  return socket_error != 0;
}
}  // namespace redis_simple::tcp

#ifndef REDIS_SIMPLE_TCP_TCP_H_
#define REDIS_SIMPLE_TCP_TCP_H_

#include <sys/socket.h>

#include <optional>
#include <string>
#include <string_view>

namespace redis_simple::tcp {
enum class TcpStatusCode {
  kError = -1,
  kOk = 0,
};

constexpr int ToInt(TcpStatusCode status) { return static_cast<int>(status); }
// C++20 derives the reversed and != forms from this operator.
constexpr bool operator==(int value, TcpStatusCode status) {
  return value == ToInt(status);
}

struct TcpAddress {
  std::string ip;
  int port{-1};
  TcpAddress() = default;
  TcpAddress(std::string_view ip, int port) : ip(ip), port(port) {}
};

// The functions below return a descriptor or ToInt(TcpStatusCode::kOk) on
// success and ToInt(TcpStatusCode::kError), which is -1, on failure.

// Creates a close-on-exec stream socket with SO_REUSEADDR set, for a
// listener. Clients connect through TcpBindAndConnect: a socket made here
// and then connected could fail on OpenBSD as described there.
int TcpCreateSocket(int domain, bool non_block);
// Connects to `remote` over IPv4, from `local` if given. The socket gets
// SO_REUSEADDR only when `local` names a port: where the kernel picks the
// port, the option would let OpenBSD pick one still in TIME_WAIT with the
// same peer, and connect() would fail with EADDRINUSE. The socket is
// nonblocking, so the connection may still be in progress when the
// descriptor is returned; the socket turns writable when it completes, and
// IsSocketError tells whether it succeeded. A blocking connect() can sleep
// forever on OpenBSD 8.0 after its handshake has ended, so none is offered.
int TcpBindAndConnect(const TcpAddress& remote,
                      const std::optional<TcpAddress>& local);
int TcpBind(int socket_fd, const TcpAddress& address);
int TcpListen(int socket_fd);
// Accepts a connection as a nonblocking, close-on-exec socket with Nagle's
// algorithm off and keepalive probes on, as Redis sets up its clients.
int TcpAccept(int socket_fd, TcpAddress* address);
// Make fd blocking or nonblocking.
int Block(int fd);
int NonBlock(int fd);
// The socket's pending error (SO_ERROR), such as ECONNREFUSED once a
// nonblocking connect fails, or 0 for none; errno if it cannot be asked.
// Reading it clears it.
int SocketError(int fd);
// Whether the socket has a pending error (SO_ERROR), or cannot be asked.
bool IsSocketError(int fd);
}  // namespace redis_simple::tcp

#endif  // REDIS_SIMPLE_TCP_TCP_H_

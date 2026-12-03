#ifndef REDIS_SIMPLE_TCP_TCP_TEST_UTIL_H_
#define REDIS_SIMPLE_TCP_TCP_TEST_UTIL_H_

#include <poll.h>

#include <chrono>

// For the tests that open their own sockets: TcpTest and the TCP
// integration client and server, each its own executable, so it is inline.
namespace redis_simple::tcp::tcp_test {
// How long a test waits for a socket before it fails.
constexpr std::chrono::seconds kTimeout{10};
// How often a waiting test reads the socket's state again.
constexpr int kPollMilliseconds = 10;

// Whether `fd` is ready for `events` within kTimeout. It polls in short
// steps rather than once: poll() reads the socket's state when it starts, so
// a wakeup the kernel misses costs one step instead of the test. A blocking
// connect() can sleep forever on OpenBSD 8.0 after its handshake has ended
// (see CLAUDE.md's Test Layout), which is why the tests connect without
// blocking and wait here.
inline bool BecomesReady(int fd, decltype(pollfd::events) events) {
  const auto deadline = std::chrono::steady_clock::now() + kTimeout;
  while (std::chrono::steady_clock::now() < deadline) {
    pollfd descriptor{.fd = fd, .events = events, .revents = 0};
    if (poll(&descriptor, 1, kPollMilliseconds) > 0) {
      return true;
    }
  }
  return false;
}
}  // namespace redis_simple::tcp::tcp_test

#endif  // REDIS_SIMPLE_TCP_TCP_TEST_UTIL_H_

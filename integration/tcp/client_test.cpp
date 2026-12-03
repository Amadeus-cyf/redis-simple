#include <arpa/inet.h>
#include <poll.h>
#include <unistd.h>

#include <array>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <string>
#include <string_view>
#include <utility>

#include "logging/logger.h"
#include "tcp/tcp.h"

namespace redis_simple {
namespace {
constexpr std::string_view kRequest = "ping";
constexpr std::string_view kResponse = "pong";
// How long the client waits to connect, and then for the reply.
constexpr std::chrono::seconds kTimeout{10};
// How often a waiting client reads the socket's state again.
constexpr int kPollMilliseconds = 10;

// Whether `fd` is ready for `events` within kTimeout. It polls in short
// steps rather than once: poll() reads the socket's state when it starts, so
// a wakeup the kernel misses costs one step instead of the test. A blocking
// connect() can sleep forever on OpenBSD 8.0 after its handshake has ended,
// which is why the client connects without blocking and waits here.
bool BecomesReady(int fd, decltype(pollfd::events) events) {
  const auto deadline = std::chrono::steady_clock::now() + kTimeout;
  while (std::chrono::steady_clock::now() < deadline) {
    pollfd descriptor{.fd = fd, .events = events, .revents = 0};
    if (poll(&descriptor, 1, kPollMilliseconds) > 0) {
      return true;
    }
  }
  return false;
}

ssize_t ReadWithTimeout(int fd, char* buffer, size_t length) {
  if (!BecomesReady(fd, POLLIN)) {
    return -1;
  }
  return read(fd, buffer, length);
}
}  // namespace

int Run(int port) {
  const tcp::TcpAddress remote("localhost", port);
  const int fd = tcp::TcpBindAndConnect(remote, {});
  if (fd < 0) {
    RS_LOG_WARN("failed to connect to tcp integration server\n");
    return EXIT_FAILURE;
  }
  if (!BecomesReady(fd, POLLOUT)) {
    RS_LOG_WARN("connect to port %d did not finish in %d s\n", port,
                static_cast<int>(kTimeout.count()));
    close(fd);
    return EXIT_FAILURE;
  }
  if (const int error = tcp::SocketError(fd); error != 0) {
    RS_LOG_WARN("connect to port %d failed: %s\n", port, std::strerror(error));
    close(fd);
    return EXIT_FAILURE;
  }
  if (write(fd, kRequest.data(), kRequest.size()) !=
      static_cast<ssize_t>(kRequest.size())) {
    RS_LOG_DEBUG("failed to write tcp integration request\n");
    close(fd);
    return EXIT_FAILURE;
  }
  std::array<char, 16> buffer{};
  const ssize_t nread = ReadWithTimeout(fd, buffer.data(), buffer.size());
  close(fd);
  if (std::cmp_not_equal(nread, kResponse.size()) ||
      std::string_view(buffer.data(), nread) != kResponse) {
    RS_LOG_DEBUG("unexpected tcp response: %s\n", buffer.data());
    return EXIT_FAILURE;
  }
  return EXIT_SUCCESS;
}
}  // namespace redis_simple

int main(int argc, char** argv) {
  try {
    return argc == 2 ? redis_simple::Run(std::stoi(argv[1])) : EXIT_FAILURE;
  } catch (...) {
    return EXIT_FAILURE;
  }
}

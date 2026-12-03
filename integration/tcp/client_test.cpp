#include <arpa/inet.h>
#include <poll.h>
#include <unistd.h>

#include <array>
#include <cerrno>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <string>
#include <string_view>
#include <utility>

#include "logging/logger.h"
#include "tcp/tcp.h"
#include "tcp/tcp_test_util.h"

namespace redis_simple {
namespace {
constexpr std::string_view kRequest = "ping";
constexpr std::string_view kResponse = "pong";
using tcp::tcp_test::BecomesReady;
using tcp::tcp_test::kTimeout;
}  // namespace

// Each failure is logged as a warning, with its cause, so a failing run says
// why without a debug log level.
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
  const ssize_t written = write(fd, kRequest.data(), kRequest.size());
  if (std::cmp_not_equal(written, kRequest.size())) {
    // Read before anything else can change errno.
    const char* const cause =
        written < 0 ? std::strerror(errno) : "short write";
    RS_LOG_WARN("failed to write tcp integration request: %s\n", cause);
    close(fd);
    return EXIT_FAILURE;
  }
  if (!BecomesReady(fd, POLLIN)) {
    RS_LOG_WARN("no tcp integration response in %d s\n",
                static_cast<int>(kTimeout.count()));
    close(fd);
    return EXIT_FAILURE;
  }
  std::array<char, 16> buffer{};
  const ssize_t nread = read(fd, buffer.data(), buffer.size());
  if (nread < 0) {
    const char* const cause = std::strerror(errno);
    RS_LOG_WARN("failed to read tcp integration response: %s\n", cause);
    close(fd);
    return EXIT_FAILURE;
  }
  close(fd);
  if (nread == 0) {
    RS_LOG_WARN("tcp integration server closed the connection unanswered\n");
    return EXIT_FAILURE;
  }
  if (const std::string_view response(buffer.data(),
                                      static_cast<size_t>(nread));
      response != kResponse) {
    RS_LOG_WARN("unexpected tcp integration response: \"%.*s\"\n",
                static_cast<int>(response.size()), response.data());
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

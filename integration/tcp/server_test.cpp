#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <array>
#include <cerrno>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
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

int Run(std::string_view port_file) {
  int listen_fd = tcp::TcpCreateSocket(AF_INET, false);
  if (listen_fd < 0) {
    std::cerr << "failed to create TCP integration socket\n";
    RS_LOG_DEBUG("failed to create socket\n");
    return EXIT_FAILURE;
  }
  constexpr int kPort = 0;
  const tcp::TcpAddress local("localhost", kPort);
  if (tcp::TcpBind(listen_fd, local) != tcp::TcpStatusCode::kOk) {
    std::cerr << "failed to bind TCP integration socket: "
              << std::strerror(errno) << '\n';
    RS_LOG_DEBUG("failed to bind tcp integration server\n");
    close(listen_fd);
    return EXIT_FAILURE;
  }
  if (tcp::TcpListen(listen_fd) != tcp::TcpStatusCode::kOk) {
    std::cerr << "failed to listen on TCP integration socket\n";
    RS_LOG_DEBUG("failed to listen on tcp integration server\n");
    close(listen_fd);
    return EXIT_FAILURE;
  }
  sockaddr_in bound_address{};
  socklen_t bound_address_size = sizeof(bound_address);
  if (getsockname(listen_fd, reinterpret_cast<sockaddr*>(&bound_address),
                  &bound_address_size) < 0) {
    std::cerr << "failed to read TCP integration port: " << std::strerror(errno)
              << '\n';
    close(listen_fd);
    return EXIT_FAILURE;
  }
  std::ofstream ready_file{std::string(port_file)};
  ready_file << ntohs(bound_address.sin_port);
  ready_file.close();
  if (!ready_file) {
    std::cerr << "failed to publish TCP integration port\n";
    close(listen_fd);
    return EXIT_FAILURE;
  }

  // It accepts once poll() sees the client and reads once poll() sees the
  // request, polling in short steps (BecomesReady), so neither call waits
  // for a single wakeup.
  if (!BecomesReady(listen_fd, POLLIN)) {
    std::cerr << "no TCP integration client connected in " << kTimeout.count()
              << " s\n";
    close(listen_fd);
    return EXIT_FAILURE;
  }
  tcp::TcpAddress remote_address;
  const int remote_fd = tcp::TcpAccept(listen_fd, &remote_address);
  if (remote_fd < 0) {
    std::cerr << "failed to accept TCP integration client\n";
    RS_LOG_DEBUG("failed to accept tcp integration client\n");
    close(listen_fd);
    return EXIT_FAILURE;
  }
  RS_LOG_DEBUG("accept connection from %s:%d\n", remote_address.ip.c_str(),
               remote_address.port);

  if (!BecomesReady(remote_fd, POLLIN)) {
    std::cerr << "no TCP integration request in " << kTimeout.count() << " s\n";
    close(remote_fd);
    close(listen_fd);
    return EXIT_FAILURE;
  }
  std::array<char, 16> buffer{};
  const ssize_t nread = read(remote_fd, buffer.data(), buffer.size());
  if (nread < 0) {
    // Read before anything else can change errno.
    const char* const cause = std::strerror(errno);
    std::cerr << "failed to read TCP integration request: " << cause << '\n';
    close(remote_fd);
    close(listen_fd);
    return EXIT_FAILURE;
  }
  if (nread == 0) {
    std::cerr
        << "TCP integration client closed the connection without a request\n";
    close(remote_fd);
    close(listen_fd);
    return EXIT_FAILURE;
  }
  if (const std::string_view request(buffer.data(), static_cast<size_t>(nread));
      request != kRequest) {
    std::cerr << "unexpected TCP integration request: \"" << request << "\"\n";
    close(remote_fd);
    close(listen_fd);
    return EXIT_FAILURE;
  }
  const ssize_t written = write(remote_fd, kResponse.data(), kResponse.size());
  if (std::cmp_not_equal(written, kResponse.size())) {
    const char* const cause =
        written < 0 ? std::strerror(errno) : "short write";
    std::cerr << "failed to write TCP integration response: " << cause << '\n';
    close(remote_fd);
    close(listen_fd);
    return EXIT_FAILURE;
  }
  close(remote_fd);
  close(listen_fd);
  return EXIT_SUCCESS;
}
}  // namespace redis_simple

int main(int argc, char** argv) {
  try {
    return argc == 2 ? redis_simple::Run(argv[1]) : EXIT_FAILURE;
  } catch (...) {
    return EXIT_FAILURE;
  }
}

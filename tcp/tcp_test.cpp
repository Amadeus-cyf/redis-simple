#include "tcp/tcp.h"

#include <fcntl.h>
#include <gtest/gtest.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cerrno>
#include <chrono>

namespace redis_simple::tcp {
namespace {
// How long a test waits for a socket before it fails.
constexpr std::chrono::seconds kTimeout{10};
// How often a waiting test reads the socket's state again.
constexpr int kPollMilliseconds = 10;

// Whether `fd` is ready for `events` within kTimeout. It polls in short
// steps rather than once: poll() reads the socket's state when it starts, so
// a wakeup the kernel misses, as OpenBSD 8.0's can (see CLAUDE.md's Test
// Layout), costs one step instead of the test.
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
}  // namespace

TEST(TcpTest, CreatedSocketIsNonblockingAndCloseOnExec) {
  const int fd = TcpCreateSocket(AF_INET, true);
  ASSERT_GE(fd, 0);

  const int status_flags = fcntl(fd, F_GETFL);
  const int descriptor_flags = fcntl(fd, F_GETFD);
  EXPECT_NE(status_flags, -1);
  EXPECT_NE(status_flags & O_NONBLOCK, 0);
  EXPECT_NE(descriptor_flags, -1);
  EXPECT_NE(descriptor_flags & FD_CLOEXEC, 0);

  close(fd);
}

// A connecting socket whose local port the kernel picks gets no
// SO_REUSEADDR, so the kernel never gives it a port still in TIME_WAIT with
// the same peer, which OpenBSD's connect() then refuses with EADDRINUSE; a
// listener and a socket bound to a chosen local port do get it. The clients
// connect without blocking, since only their sockets are checked.
TEST(TcpTest, OnlyListenersAndSocketsOnAChosenPortReuseAddresses) {
  const auto reuses_address = [](int fd) {
    int value = 0;
    socklen_t length = sizeof(value);
    EXPECT_EQ(getsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &value, &length), 0);
    return value != 0;
  };
  const auto local_port = [](int fd) {
    sockaddr_in bound{};
    socklen_t length = sizeof(bound);
    EXPECT_EQ(getsockname(fd, reinterpret_cast<sockaddr*>(&bound), &length), 0);
    return static_cast<int>(ntohs(bound.sin_port));
  };
  const int listener = TcpCreateSocket(AF_INET, false);
  ASSERT_GE(listener, 0);
  ASSERT_EQ(TcpBind(listener, TcpAddress("127.0.0.1", 0)), TcpStatusCode::kOk);
  ASSERT_EQ(TcpListen(listener), TcpStatusCode::kOk);
  EXPECT_TRUE(reuses_address(listener));
  const TcpAddress remote("127.0.0.1", local_port(listener));

  const int unbound = TcpBindAndConnect(remote, std::nullopt);
  ASSERT_GE(unbound, 0);
  EXPECT_FALSE(reuses_address(unbound));
  // Port 0 leaves the choice to the kernel, as connecting unbound does.
  const int any_port = TcpBindAndConnect(remote, TcpAddress("127.0.0.1", 0));
  ASSERT_GE(any_port, 0);
  EXPECT_FALSE(reuses_address(any_port));

  // A free port to choose: one the kernel picked for a socket that never
  // connected, so no connection holds it in TIME_WAIT.
  const int probe = socket(AF_INET, SOCK_STREAM, 0);
  ASSERT_GE(probe, 0);
  ASSERT_EQ(TcpBind(probe, TcpAddress("127.0.0.1", 0)), TcpStatusCode::kOk);
  const int chosen = local_port(probe);
  close(probe);
  const int chosen_port =
      TcpBindAndConnect(remote, TcpAddress("127.0.0.1", chosen));
  ASSERT_GE(chosen_port, 0);
  EXPECT_TRUE(reuses_address(chosen_port));
  EXPECT_EQ(local_port(chosen_port), chosen);

  close(chosen_port);
  close(any_port);
  close(unbound);
  close(listener);
}

TEST(TcpTest, SocketErrorIsZeroForAHealthySocketAndErrnoWhenItCannotAsk) {
  const int fd = TcpCreateSocket(AF_INET, false);
  ASSERT_GE(fd, 0);
  EXPECT_EQ(SocketError(fd), 0);
  EXPECT_FALSE(IsSocketError(fd));
  close(fd);

  EXPECT_EQ(SocketError(-1), EBADF);
  EXPECT_TRUE(IsSocketError(-1));
}

TEST(TcpTest, AcceptedSocketSendsAtOnceAndProbesSilentPeers) {
  const int listener = TcpCreateSocket(AF_INET, false);
  ASSERT_GE(listener, 0);
  // Port 0: the kernel picks a free one.
  ASSERT_EQ(TcpBind(listener, TcpAddress("127.0.0.1", 0)), TcpStatusCode::kOk);
  ASSERT_EQ(TcpListen(listener), TcpStatusCode::kOk);
  sockaddr_in bound{};
  socklen_t bound_length = sizeof(bound);
  ASSERT_EQ(
      getsockname(listener, reinterpret_cast<sockaddr*>(&bound), &bound_length),
      0);
  // The client connects without blocking, and the listener is accepted from
  // once poll() sees the connection, so neither call waits for a wakeup.
  const int client = TcpBindAndConnect(
      TcpAddress("127.0.0.1", ntohs(bound.sin_port)), std::nullopt);
  ASSERT_GE(client, 0);
  ASSERT_TRUE(BecomesReady(listener, POLLIN));

  TcpAddress peer;
  const int accepted = TcpAccept(listener, &peer);
  ASSERT_GE(accepted, 0);
  EXPECT_EQ(peer.ip, "127.0.0.1");
  const auto option = [accepted](int level, int name) {
    int value = 0;
    socklen_t length = sizeof(value);
    EXPECT_EQ(getsockopt(accepted, level, name, &value, &length), 0);
    return value;
  };
  EXPECT_NE(option(IPPROTO_TCP, TCP_NODELAY), 0);
  EXPECT_NE(option(SOL_SOCKET, SO_KEEPALIVE), 0);
  EXPECT_NE(fcntl(accepted, F_GETFL) & O_NONBLOCK, 0);
  EXPECT_NE(fcntl(accepted, F_GETFD) & FD_CLOEXEC, 0);

  close(accepted);
  close(client);
  close(listener);
}
}  // namespace redis_simple::tcp

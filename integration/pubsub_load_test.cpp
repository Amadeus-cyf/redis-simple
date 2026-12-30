// Runs the pub/sub load program (benchmarks/pubsub_load.cpp) against a small
// server that sends every message, where each of its cases must pass, and
// against ones that lose, repeat, delay, damage, or miscount a single
// message, where it must fail and say why.
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <csignal>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <mutex>
#include <optional>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#include "cli/resp_parser.h"
#include "logging/logger.h"
#include "server/reply.h"
#include "tcp/tcp.h"

extern "C" char** environ;  // NOLINT(readability-redundant-declaration)

namespace erukv {
namespace {
// What a server does wrong with one message to the client that subscribed
// last.
enum class Fault : uint8_t {
  kNone,
  kLoses,
  kRepeats,
  // Sends it after the next one.
  kDelays,
  // Names another channel in it.
  kDamages,
  // Ends it with other bytes than a line end.
  kUnterminated,
  // Sends it, but leaves the client out of the reply to its PUBLISH. Without
  // a client, the reply counts one.
  kMiscounts,
  // Closes the client instead.
  kCloses,
};

struct FaultyMessage {
  Fault fault{Fault::kNone};
  // Which message, counted from 0.
  uint64_t index{0};
};

// Enough of a pub/sub server for the load program, on a thread of its own.
class FakeServer {
 public:
  explicit FakeServer(FaultyMessage faulty)
      : faulty_(faulty),
        listener_(tcp::TcpCreateSocket(AF_INET, /*non_block=*/true)) {
    sockaddr_in address{};
    socklen_t length = sizeof(address);
    if (listener_ < 0 || tcp::TcpBind(listener_, {"127.0.0.1", 0}) < 0 ||
        tcp::TcpListen(listener_) < 0 ||
        getsockname(listener_, reinterpret_cast<sockaddr*>(&address),
                    &length) != 0) {
      RS_LOG_WARN("cannot listen: errno %d\n", errno);
      std::abort();
    }
    port_ = ntohs(address.sin_port);
    thread_ = std::thread([this] { Run(); });
  }
  FakeServer(const FakeServer&) = delete;
  FakeServer& operator=(const FakeServer&) = delete;
  FakeServer(FakeServer&&) = delete;
  FakeServer& operator=(FakeServer&&) = delete;
  ~FakeServer() {
    stop_ = true;
    thread_.join();
    for (const Client& client : clients_) {
      close(client.fd);
    }
    close(listener_);
  }

  [[nodiscard]] int Port() const { return port_; }

 private:
  struct Client {
    int fd{-1};
    std::string input;
    std::string output;
    std::vector<std::string> channels;
    // '*' in RESP2 and '>' in RESP3.
    char push_type{'*'};
    bool closing{false};
  };

  void Run() {
    // Short steps, as in tcp/tcp_test_util.h, so that a wakeup the kernel
    // misses costs one of them.
    constexpr int kStepMilliseconds = 10;
    while (!stop_) {
      std::vector<pollfd> descriptors = {
          {.fd = listener_, .events = POLLIN, .revents = 0}};
      descriptors.reserve(clients_.size() + 1);
      for (const Client& client : clients_) {
        const bool writes = !client.output.empty();
        descriptors.push_back({.fd = client.fd,
                               .events = static_cast<decltype(pollfd::events)>(
                                   writes ? POLLIN | POLLOUT : POLLIN),
                               .revents = 0});
      }
      poll(descriptors.data(), static_cast<nfds_t>(descriptors.size()),
           kStepMilliseconds);
      for (Client& client : clients_) {
        Read(&client);
      }
      for (Client& client : clients_) {
        Write(&client);
      }
      std::erase_if(clients_, [](const Client& client) {
        if (client.closing) {
          close(client.fd);
        }
        return client.closing;
      });
      for (int fd = tcp::TcpAccept(listener_, nullptr); fd >= 0;
           fd = tcp::TcpAccept(listener_, nullptr)) {
        clients_.emplace_back().fd = fd;
      }
    }
  }

  void Read(Client* const client) {
    std::array<char, size_t{64} * 1024> buffer{};
    const ssize_t received =
        recv(client->fd, buffer.data(), buffer.size(), MSG_DONTWAIT);
    if (received <= 0) {
      client->closing |=
          received == 0 || (errno != EAGAIN && errno != EWOULDBLOCK);
      return;
    }
    client->input.append(buffer.data(), static_cast<size_t>(received));
    size_t taken = 0;
    while (true) {
      std::vector<std::string> arguments;
      const cli::resp_parser::ParseResult parsed = cli::resp_parser::Parse(
          std::string_view(client->input).substr(taken), arguments);
      if (parsed.status != cli::resp_parser::ParseStatus::kComplete) {
        break;
      }
      taken += parsed.consumed;
      arguments.pop_back();  // The "\n" that ends an array.
      RunCommand(client, arguments);
    }
    client->input.erase(0, taken);
  }

  static void Write(Client* const client) {
    if (client->closing || client->output.empty()) {
      return;
    }
    const ssize_t sent = send(client->fd, client->output.data(),
                              client->output.size(), MSG_DONTWAIT);
    if (sent > 0) {
      client->output.erase(0, static_cast<size_t>(sent));
    }
  }

  void RunCommand(Client* const client,
                  const std::vector<std::string>& arguments) {
    const std::string& name = arguments.front();
    if (name == "PUBLISH") {
      Publish(client, arguments[1], arguments[2]);
    } else if (name.ends_with("SUBSCRIBE")) {
      for (size_t i = 1; i < arguments.size(); ++i) {
        ChangeSubscription(client, name, arguments[i]);
      }
    } else if (name == "PING") {
      client->output += "+PONG\r\n";
    } else if (name == "SET") {
      value_ = arguments[2];
      client->output += "+OK\r\n";
    } else if (name == "GET") {
      reply::AppendBulkString(value_, &client->output);
    } else if (name == "HELLO") {
      client->push_type = '>';
      client->output += "%1\r\n$5\r\nproto\r\n:3\r\n";
    } else {
      client->output += "-ERR unknown command\r\n";
    }
  }

  // Patterns count as names that no message is published to.
  static void ChangeSubscription(Client* const client,
                                 const std::string& command,
                                 const std::string& channel) {
    std::string kind = "subscribe";
    if (command == "UNSUBSCRIBE") {
      kind = "unsubscribe";
      std::erase(client->channels, channel);
    } else {
      kind = command == "PSUBSCRIBE" ? "psubscribe" : kind;
      client->channels.push_back(channel);
    }
    client->output += client->push_type;
    client->output += "3\r\n";
    reply::AppendBulkString(kind, &client->output);
    reply::AppendBulkString(channel, &client->output);
    client->output += ":" + std::to_string(client->channels.size()) + "\r\n";
  }

  static std::string Message(const std::string& channel,
                             const std::string& body) {
    std::string message = reply::FromArrayHeader(3);
    reply::AppendBulkString("message", &message);
    reply::AppendBulkString(channel, &message);
    reply::AppendBulkString(body, &message);
    return message;
  }

  void Publish(Client* const publisher, const std::string& channel,
               const std::string& body) {
    std::vector<Client*> receivers;
    for (Client& client : clients_) {
      if (std::ranges::find(client.channels, channel) !=
          client.channels.end()) {
        receivers.push_back(&client);
      }
    }
    const std::string message = Message(channel, body);
    const Fault fault =
        messages_ == faulty_.index ? faulty_.fault : Fault::kNone;
    size_t counted = receivers.size();
    if (fault == Fault::kMiscounts) {
      counted = receivers.empty() ? 1 : receivers.size() - 1;
    }
    if (!receivers.empty()) {
      Client* const last = receivers.back();
      receivers.pop_back();
      switch (fault) {
        case Fault::kNone:
        case Fault::kMiscounts:
          last->output += message + std::exchange(delayed_, "");
          break;
        case Fault::kLoses:
          break;
        case Fault::kRepeats:
          last->output += message + message;
          break;
        case Fault::kDelays:
          delayed_ = message;
          break;
        case Fault::kDamages:
          last->output += Message(std::string(channel.size(), '?'), body);
          break;
        case Fault::kUnterminated:
          last->output += message.substr(0, message.size() - 2) + "??";
          break;
        case Fault::kCloses:
          last->closing = true;
          last->channels.clear();
          break;
      }
    }
    for (Client* const client : receivers) {
      client->output += message;
    }
    ++messages_;
    publisher->output += ":" + std::to_string(counted) + "\r\n";
  }

  FaultyMessage faulty_;
  int listener_;
  int port_{0};
  std::vector<Client> clients_;
  std::string value_;
  std::string delayed_;
  uint64_t messages_{0};
  std::atomic<bool> stop_{false};
  // Last, as it uses the rest.
  std::thread thread_;
};

struct Outcome {
  // Empty when the program did not run or was killed.
  std::optional<int> exit_code;
  // What it wrote, to stdout and stderr.
  std::string output;
};

// A child inherits every descriptor that is open without close-on-exec, and
// would keep another one's pipe open, so only one is started at a time.
std::optional<pid_t> StartProgram(std::vector<std::string> arguments,
                                  int* const output_fd) {
  static std::mutex& mutex = *new std::mutex;
  const std::scoped_lock lock(mutex);
  std::array<int, 2> pipe_fds{};
  if (pipe(pipe_fds.data()) != 0 ||
      fcntl(pipe_fds[0], F_SETFD, FD_CLOEXEC) != 0 ||
      fcntl(pipe_fds[1], F_SETFD, FD_CLOEXEC) != 0) {
    return std::nullopt;
  }
  std::vector<char*> argv;
  argv.reserve(arguments.size() + 1);
  for (std::string& argument : arguments) {
    argv.push_back(argument.data());
  }
  argv.push_back(nullptr);
  posix_spawn_file_actions_t actions{};
  posix_spawn_file_actions_init(&actions);
  posix_spawn_file_actions_adddup2(&actions, pipe_fds[1], STDOUT_FILENO);
  posix_spawn_file_actions_adddup2(&actions, pipe_fds[1], STDERR_FILENO);
  pid_t pid = -1;
  const int error =
      posix_spawn(&pid, argv.front(), &actions, nullptr, argv.data(), environ);
  posix_spawn_file_actions_destroy(&actions);
  close(pipe_fds[1]);
  *output_fd = pipe_fds[0];
  return error == 0 ? std::optional(pid) : std::nullopt;
}

Outcome RunProgram(std::vector<std::string> arguments) {
  int output_fd = -1;
  const std::optional<pid_t> pid =
      StartProgram(std::move(arguments), &output_fd);
  Outcome outcome;
  if (!pid.has_value()) {
    return outcome;
  }
  std::array<char, 4096> buffer{};
  while (true) {
    const ssize_t received = read(output_fd, buffer.data(), buffer.size());
    if (received > 0) {
      outcome.output.append(buffer.data(), static_cast<size_t>(received));
    } else if (received == 0 || errno != EINTR) {
      break;
    }
  }
  close(output_fd);
  int status = 0;
  while (waitpid(*pid, &status, 0) < 0) {
    if (errno != EINTR) {
      return outcome;
    }
  }
  if (WIFEXITED(status)) {
    outcome.exit_code = WEXITSTATUS(status);
  }
  return outcome;
}

struct Scenario {
  // The program's case and its options.
  std::vector<std::string> arguments;
  int exit_code;
  // A part of what it must print: a measured name, or why it fails.
  std::string_view printed;
  FaultyMessage faulty;
};

std::vector<Scenario> Scenarios() {
  const std::vector<std::string> fan = {"fan", "clients=3", "count=40",
                                        "pipeline=8", "timeout=1"};
  const std::vector<std::string> pairs = {"pairs",        "clients=4",
                                          "publishers=2", "count=16",
                                          "pipeline=8",   "timeout=1"};
  const auto with = [](std::vector<std::string> arguments,
                       const std::vector<std::string>& more) {
    arguments.insert(arguments.end(), more.begin(), more.end());
    return arguments;
  };
  return {
      // Every case, with nothing wrong.
      {{"lone", "count=20", "gap=100"}, EXIT_SUCCESS, "p99_us", {}},
      {fan, EXIT_SUCCESS, "closed 0", {}},
      {with(fan, {"stalled=1"}), EXIT_SUCCESS, "closed 0", {}},
      // Messages that come in pieces: split at every seventh byte, and larger
      // than a read.
      {with(fan, {"read=7"}), EXIT_SUCCESS, "closed 0", {}},
      {with(fan, {"size=300000"}), EXIT_SUCCESS, "closed 0", {}},
      {with(fan, {"size=16"}), EXIT_SUCCESS, "closed 0", {}},
      {{"steady", "clients=3", "milliseconds=200"},
       EXIT_SUCCESS,
       "closed_slow 0",
       {}},
      // Its readers learn only at the end how many messages are due. The
      // short timeout shows that they do not take that wait for a loss.
      {{"arrive", "clients=5", "publishers=3", "milliseconds=200", "timeout=1"},
       EXIT_SUCCESS,
       "p99_ms",
       {}},
      {pairs, EXIT_SUCCESS, "messages_per_second", {}},
      {{"burst", "clients=20", "count=2"}, EXIT_SUCCESS, "longest_ping_ms", {}},
      {{"stalled", "count=40"}, EXIT_SUCCESS, "", {}},
      {{"resubscribe", "clients=3", "count=60"},
       EXIT_SUCCESS,
       "requests_per_second",
       {}},
      {{"get", "clients=3", "count=60"},
       EXIT_SUCCESS,
       "requests_per_second",
       {}},
      {{"patterns", "clients=20", "count=100"},
       EXIT_SUCCESS,
       "messages_per_second",
       {}},
      {{"subscribe", "count=250"}, EXIT_SUCCESS, "longest_ping_ms", {}},
      // One message that goes wrong: in the middle, where the next one shows
      // it, or the last, where only waiting does.
      {fan, EXIT_FAILURE, "one is missing", {Fault::kLoses, 20}},
      {fan,
       EXIT_FAILURE,
       "1 of 3 subscribers miss messages",
       {Fault::kLoses, 39}},
      {fan,
       EXIT_FAILURE,
       "it is repeated or out of order",
       {Fault::kRepeats, 20}},
      {fan, EXIT_FAILURE, "one is missing", {Fault::kDelays, 20}},
      {fan,
       EXIT_FAILURE,
       "not a message of that channel",
       {Fault::kDamages, 20}},
      {fan,
       EXIT_FAILURE,
       "it is repeated or out of order",
       {Fault::kRepeats, 39}},
      {fan,
       EXIT_FAILURE,
       "longer than the size it names",
       {Fault::kUnterminated, 20}},
      {with(fan, {"read=7"}),
       EXIT_FAILURE,
       "longer than the size it names",
       {Fault::kUnterminated, 20}},
      // A server may close a client that falls behind, which is a result of
      // its own, but not one of a case whose clients never do.
      {fan, EXIT_SUCCESS, "closed 1", {Fault::kCloses, 20}},
      {pairs, EXIT_FAILURE, "closed a subscriber", {Fault::kCloses, 20}},
      {pairs, EXIT_FAILURE, "one is missing", {Fault::kLoses, 2}},
      {{"lone", "count=20", "timeout=1"},
       EXIT_FAILURE,
       "sent nothing for the whole timeout",
       {Fault::kLoses, 10}},
      {{"stalled", "count=40", "timeout=1"},
       EXIT_FAILURE,
       "one is missing",
       {Fault::kLoses, 20}},
      {{"steady", "clients=3", "slow=0", "milliseconds=200", "timeout=1"},
       EXIT_FAILURE,
       "one is missing",
       {Fault::kLoses, 20}},
      // Its publishers send for a time and wait for each reply, which takes
      // 0.2 s on a slow machine: so the first message, and time for a next.
      {{"arrive", "clients=5", "milliseconds=1000", "timeout=1"},
       EXIT_FAILURE,
       "one is missing",
       {Fault::kLoses, 0}},
      {{"burst", "clients=20", "count=3", "timeout=1"},
       EXIT_FAILURE,
       "1 of 20 subscribers miss messages",
       {Fault::kLoses, 1}},
      // A reply that counts the wrong number of clients, in every case that
      // publishes.
      {{"lone", "count=20"},
       EXIT_FAILURE,
       "a PUBLISH was counted for 0 to 1 clients, not 1 to 1",
       {Fault::kMiscounts, 10}},
      {fan,
       EXIT_FAILURE,
       "a PUBLISH was counted for 2 to 3 clients, not 3 to 3",
       {Fault::kMiscounts, 20}},
      {{"steady", "clients=3", "slow=0", "milliseconds=200"},
       EXIT_FAILURE,
       "a PUBLISH was counted for 2 to 3 clients, not 3 to 3",
       {Fault::kMiscounts, 20}},
      {{"arrive", "clients=5", "milliseconds=1000"},
       EXIT_FAILURE,
       "a PUBLISH was counted for 4 to 5 clients, not 5 to 5",
       {Fault::kMiscounts, 0}},
      {pairs,
       EXIT_FAILURE,
       "a PUBLISH was counted for 0 to 1 clients, not 1 to 1",
       {Fault::kMiscounts, 2}},
      {{"burst", "clients=20", "count=3"},
       EXIT_FAILURE,
       "a PUBLISH was counted for 19 to 20 clients, not 20 to 20",
       {Fault::kMiscounts, 1}},
      {{"stalled", "count=40"},
       EXIT_FAILURE,
       "a PUBLISH was counted for 0 to 1 clients, not 1 to 1",
       {Fault::kMiscounts, 20}},
      {{"patterns", "clients=20", "count=100"},
       EXIT_FAILURE,
       "a PUBLISH was counted for 0 to 1 clients, not 0 to 0",
       {Fault::kMiscounts, 20}},
      // Options it does not know, so that a typing error measures nothing.
      {{"fan", "client=3"}, EXIT_FAILURE, "fan does not take client=3", {}},
      {{"fun"}, EXIT_FAILURE, "no such case: fun", {}},
      {{"get", "clients=3", "count=10"},
       EXIT_FAILURE,
       "count must be a multiple",
       {}},
  };
}

bool RunScenario(const std::string& program, const Scenario& scenario) {
  const FakeServer server(scenario.faulty);
  std::vector<std::string> arguments = {program, std::to_string(server.Port())};
  arguments.insert(arguments.end(), scenario.arguments.begin(),
                   scenario.arguments.end());
  const Outcome outcome = RunProgram(std::move(arguments));
  if (outcome.exit_code == scenario.exit_code &&
      outcome.output.contains(scenario.printed)) {
    return true;
  }
  std::string command;
  for (const std::string& argument : scenario.arguments) {
    command += argument + " ";
  }
  RS_LOG_WARN(
      "%swith fault %d: expected exit code %d and \"%.*s\", got %d and:\n%s\n",
      command.c_str(), static_cast<int>(scenario.faulty.fault),
      scenario.exit_code, static_cast<int>(scenario.printed.size()),
      scenario.printed.data(), outcome.exit_code.value_or(-1),
      outcome.output.c_str());
  return false;
}
}  // namespace

// The scenarios run at the same time, since many wait for a timeout.
int Run(const std::string& program) {
  const std::vector<Scenario> scenarios = Scenarios();
  std::atomic<int> failures{0};
  std::vector<std::thread> threads;
  threads.reserve(scenarios.size());
  for (const Scenario& scenario : scenarios) {
    threads.emplace_back([&] {
      if (!RunScenario(program, scenario)) {
        ++failures;
      }
    });
  }
  for (std::thread& thread : threads) {
    thread.join();
  }
  return failures == 0 ? EXIT_SUCCESS : EXIT_FAILURE;
}
}  // namespace erukv

int main(int argc, char** argv) {
  // A program that failed closes its connections while its server writes.
  std::signal(SIGPIPE, SIG_IGN);
  try {
    return argc == 2 ? erukv::Run(argv[1]) : EXIT_FAILURE;
  } catch (...) {
    return EXIT_FAILURE;
  }
}

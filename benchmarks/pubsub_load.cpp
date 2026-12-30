// Drives a running server, this one or Redis, through one pub/sub case and
// prints what it measured, a `name value` pair on each line:
//
//   erukv_pubsub_load PORT CASE [name=value ...]
//
// Each message carries its publisher and a number, which every subscriber
// checks, so a message that is missing, repeated, or out of order fails the
// program instead of making the server look fast. `benchmarks/README.md`
// lists the cases, and `compare_pubsub.py` runs them against both servers.
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <functional>
#include <initializer_list>
#include <latch>
#include <limits>
#include <memory>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <system_error>
#include <thread>
#include <type_traits>
#include <utility>
#include <vector>

#include "cli/resp_parser.h"
#include "event_loop/file_event.h"
#include "event_loop/loop.h"
#include "server/reply.h"
#include "tcp/tcp.h"
#include "utils/strings.h"

namespace erukv {
namespace {
using Clock = std::chrono::steady_clock;
using event_loop::EventFlag;
using event_loop::FileEvent;
using event_loop::Loop;

constexpr size_t kReplyBufferBytes = size_t{64} * 1024;
constexpr double kMebibyte = 1024.0 * 1024.0;

// Every option of every case. kCases says which one a case reads, and what
// each is by default.
struct Settings {
  int64_t clients{1};
  int64_t publishers{1};
  int64_t size{100};
  int64_t count{1};
  int64_t pipeline{1};
  int64_t read{int64_t{256} * 1024};
  int64_t gap{0};
  int64_t stalled{0};
  int64_t slow{0};
  int64_t rate{0};
  int64_t milliseconds{0};
  int64_t kind{0};
  int64_t pid{0};
  int64_t timeout{20};
  int port{0};
};

// Any thread may find what fails the run, while the others wait on sockets,
// so this ends the process without running destructors.
[[noreturn]] void Fail(const std::string& reason) {
  std::fprintf(stderr, "failed: %s\n", reason.c_str());
  std::_Exit(EXIT_FAILURE);
}

void Print(const char* name, double value) {
  std::printf("%s %.3f\n", name, value);
}

double MicrosecondsSince(Clock::time_point start) {
  return std::chrono::duration<double, std::micro>(Clock::now() - start)
      .count();
}

double SecondsSince(Clock::time_point start) {
  return MicrosecondsSince(start) / 1e6;
}

int64_t NowInNanoseconds() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             Clock::now().time_since_epoch())
      .count();
}

// Sorts `values`, which must not be empty.
double Percentile(std::vector<double>* const values, double fraction) {
  std::ranges::sort(*values);
  const auto index =
      static_cast<size_t>(fraction * static_cast<double>(values->size()));
  return (*values)[std::min(index, values->size() - 1)];
}

std::string Command(std::initializer_list<std::string_view> arguments) {
  std::string command = reply::FromArrayHeader(arguments.size());
  for (const std::string_view argument : arguments) {
    reply::AppendBulkString(argument, &command);
  }
  return command;
}

// What a client gets for one name it subscribes to or leaves: an array in
// RESP2, a push in RESP3.
std::string Confirmation(char type, std::string_view kind,
                         std::string_view name, size_t subscriptions) {
  std::string confirmation = type + std::string("3\r\n");
  reply::AppendBulkString(kind, &confirmation);
  reply::AppendBulkString(name, &confirmation);
  return confirmation + ":" + std::to_string(subscriptions) + "\r\n";
}

// A connection to the server. Its calls wait for at most the timeout, and
// an error fails the program.
class Socket {
 public:
  explicit Socket(const Settings& settings) {
    fd_ = tcp::TcpBindAndConnect({"127.0.0.1", settings.port}, std::nullopt);
    if (fd_ < 0) {
      Fail(std::string("cannot connect: ") + std::strerror(errno));
    }
    WaitUntilConnected(settings.timeout);
    const int yes = 1;
    const timeval timeout{.tv_sec = static_cast<time_t>(settings.timeout),
                          .tv_usec = 0};
    if (setsockopt(fd_, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes)) != 0 ||
        setsockopt(fd_, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) !=
            0 ||
        setsockopt(fd_, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) !=
            0 ||
        tcp::Block(fd_) < 0) {
      Fail(std::string("cannot set up a socket: ") + std::strerror(errno));
    }
  }
  Socket(Socket&& other) noexcept : fd_(std::exchange(other.fd_, -1)) {}
  Socket(const Socket&) = delete;
  Socket& operator=(const Socket&) = delete;
  Socket& operator=(Socket&&) = delete;
  ~Socket() {
    if (fd_ >= 0) {
      close(fd_);
    }
  }

  [[nodiscard]] int Fd() const { return fd_; }

  void Send(std::string_view bytes) const {
    while (!bytes.empty()) {
      const ssize_t sent = send(fd_, bytes.data(), bytes.size(), 0);
      if (sent < 0 && errno == EINTR) {
        continue;
      }
      if (sent <= 0) {
        Fail(std::string("cannot send a request: ") + std::strerror(errno));
      }
      bytes.remove_prefix(static_cast<size_t>(sent));
    }
  }

  // Waits for bytes and returns them.
  [[nodiscard]] std::string_view Receive(std::span<char> buffer) const {
    const std::optional<std::string_view> received = ReceiveWith(buffer, 0);
    if (!received.has_value()) {
      Fail("the server sent nothing for the whole timeout");
    }
    if (received->empty()) {
      Fail("the server closed a connection");
    }
    return *received;
  }

  // The bytes that are there: none once the server has closed the
  // connection, and nullopt when there is nothing to read yet.
  [[nodiscard]] std::optional<std::string_view> ReceiveNow(
      std::span<char> buffer) const {
    return ReceiveWith(buffer, MSG_DONTWAIT);
  }

  // Waits for exactly these bytes. A reply that differs, such as an error,
  // fails at once rather than after the timeout.
  void Expect(std::string_view expected) const {
    std::vector<char> buffer(std::min(expected.size(), kReplyBufferBytes));
    while (!expected.empty()) {
      const std::string_view received = Receive(
          std::span(buffer).first(std::min(expected.size(), buffer.size())));
      if (!expected.starts_with(received)) {
        Fail("expected \"" + std::string(expected.substr(0, 100)) +
             "\", got \"" + std::string(received.substr(0, 100)) + "\"");
      }
      expected.remove_prefix(received.size());
    }
  }

 private:
  // In short steps, since a poll() that starts before the handshake ends may
  // miss its end on OpenBSD (CLAUDE.md, "Test Layout").
  void WaitUntilConnected(int64_t timeout_seconds) const {
    constexpr int kStepMilliseconds = 10;
    const Clock::time_point start = Clock::now();
    pollfd descriptor{.fd = fd_, .events = POLLOUT, .revents = 0};
    while (poll(&descriptor, 1, kStepMilliseconds) <= 0) {
      if (SecondsSince(start) > static_cast<double>(timeout_seconds)) {
        Fail("a connection was not accepted within the timeout");
      }
    }
    if (const int error = tcp::SocketError(fd_); error != 0) {
      Fail(std::string("cannot connect: ") + std::strerror(error));
    }
  }

  [[nodiscard]] std::optional<std::string_view> ReceiveWith(
      std::span<char> buffer, int flags) const {
    while (true) {
      const ssize_t received = recv(fd_, buffer.data(), buffer.size(), flags);
      if (received >= 0) {
        return std::string_view(buffer.data(), static_cast<size_t>(received));
      }
      if (errno == EAGAIN || errno == EWOULDBLOCK) {
        return std::nullopt;
      }
      if (errno == ECONNRESET) {
        return std::string_view();
      }
      if (errno != EINTR) {
        Fail(std::string("cannot read: ") + std::strerror(errno));
      }
    }
  }

  int fd_{-1};
};

// Calls `read` whenever the socket has bytes, or was closed.
void Watch(Loop* const loop, const Socket& socket, FileEvent::Callback read) {
  if (loop->CreateFileEvent(
          socket.Fd(), FileEvent::Create(std::move(read), FileEvent::Callback(),
                                         ToInt(EventFlag::kReadable))) !=
      event_loop::Status::kOk) {
    Fail("cannot watch a socket");
  }
}

std::unique_ptr<Loop> CreateLoop() {
  std::unique_ptr<Loop> loop = Loop::Create();
  if (loop == nullptr) {
    Fail("cannot create an event loop");
  }
  return loop;
}

// Runs the loop until `is_done()`. Once no socket had anything to read for
// the whole timeout, fails with what `missing()` says.
template <typename IsDone, typename Missing>
void RunLoop(Loop* const loop, const Settings& settings, const IsDone& is_done,
             const Missing& missing) {
  uint64_t events = loop->FileEventsPolled();
  Clock::time_point last_event = Clock::now();
  // Asks `is_done()` between a wait and the timeout: another thread may have
  // said during the wait that nothing more is due.
  while (!is_done()) {
    if (loop->FileEventsPolled() != events) {
      events = loop->FileEventsPolled();
      last_event = Clock::now();
    } else if (SecondsSince(last_event) >
               static_cast<double>(settings.timeout)) {
      Fail("nothing came for the whole timeout, but " + missing());
    }
    loop->ProcessEvents();
  }
}

// The start of each message's body, in this machine's byte order. The rest
// of the body is filler.
struct Stamp {
  uint32_t publisher;
  // Counts this publisher's messages to this channel, from 0.
  uint32_t number;
  int64_t sent_nanoseconds;
};
static_assert(std::has_unique_object_representations_v<Stamp>);

// The bytes of a channel's messages, as a RESP2 subscriber gets them.
class MessageShape {
 public:
  MessageShape(std::string channel, size_t size)
      : channel_(std::move(channel)),
        head_(reply::FromArrayHeader(3)),
        size_(size) {
    reply::AppendBulkString("message", &head_);
    reply::AppendBulkString(channel_, &head_);
    head_ += "$" + std::to_string(size) + "\r\n";
  }

  [[nodiscard]] const std::string& Channel() const { return channel_; }
  // What precedes the body.
  [[nodiscard]] std::string_view Head() const { return head_; }
  // The head and the stamp, which is all of a message that differs.
  [[nodiscard]] size_t FrontBytes() const {
    return head_.size() + sizeof(Stamp);
  }
  [[nodiscard]] size_t BodyEnd() const { return head_.size() + size_; }
  [[nodiscard]] size_t Bytes() const { return BodyEnd() + kLineEnd.size(); }

  static constexpr std::string_view kLineEnd = "\r\n";

 private:
  std::string channel_;
  std::string head_;
  size_t size_;
};

// Checks the bytes one subscriber gets: whole messages of its channel, and
// each publisher's without a gap. The filler is not compared, since reading
// it all would take the reader longer than the server took to send it.
class MessageStream {
 public:
  // `shape` must outlive the stream.
  MessageStream(const MessageShape* const shape, size_t publishers)
      : shape_(shape), next_numbers_(publishers) {}

  [[nodiscard]] uint64_t Messages() const { return messages_; }

  // Calls `visit` with the stamp of each message that `bytes` complete.
  template <typename Visitor>
  void Take(std::string_view bytes, const Visitor& visit) {
    while (!bytes.empty()) {
      if (taken_ == 0 && bytes.size() >= shape_->Bytes()) {
        CheckFront(bytes);
        CheckLineEnd(bytes.substr(shape_->BodyEnd()), 0);
        bytes.remove_prefix(shape_->Bytes());
      } else {
        bytes.remove_prefix(TakePart(bytes));
        if (taken_ < shape_->Bytes()) {
          continue;
        }
        taken_ = 0;
        front_.clear();
      }
      ++messages_;
      visit(stamp_);
    }
  }

 private:
  // Takes what `bytes` hold of one part of a message that comes in pieces:
  // its front, its filler, or its end. Returns how many bytes that is.
  size_t TakePart(std::string_view bytes) {
    size_t part = 0;
    if (taken_ < shape_->FrontBytes()) {
      part = std::min(bytes.size(), shape_->FrontBytes() - taken_);
      front_.append(bytes.substr(0, part));
      if (front_.size() == shape_->FrontBytes()) {
        CheckFront(front_);
      }
    } else if (taken_ < shape_->BodyEnd()) {
      part = std::min(bytes.size(), shape_->BodyEnd() - taken_);
    } else {
      part = std::min(bytes.size(), shape_->Bytes() - taken_);
      CheckLineEnd(bytes.substr(0, part), taken_ - shape_->BodyEnd());
    }
    taken_ += part;
    return part;
  }

  void CheckFront(std::string_view message) {
    const std::string_view head = shape_->Head();
    if (!message.starts_with(head)) {
      Fail("a subscriber to " + shape_->Channel() +
           " got bytes that are not a message of that channel");
    }
    std::memcpy(&stamp_, message.data() + head.size(), sizeof(stamp_));
    if (stamp_.publisher >= next_numbers_.size()) {
      Fail("a subscriber to " + shape_->Channel() +
           " got a message that nobody published");
    }
    uint32_t& next = next_numbers_[stamp_.publisher];
    if (stamp_.number != next) {
      const bool missing = stamp_.number > next;
      Fail("a subscriber to " + shape_->Channel() + " got message " +
           std::to_string(stamp_.number) + " of publisher " +
           std::to_string(stamp_.publisher) + " where message " +
           std::to_string(next) + " was due: " +
           (missing ? "one is missing" : "it is repeated or out of order"));
    }
    ++next;
  }

  static void CheckLineEnd(std::string_view bytes, size_t offset) {
    const std::string_view expected = MessageShape::kLineEnd.substr(offset);
    if (!bytes.starts_with(expected.substr(0, bytes.size()))) {
      Fail("a message is longer than the size it names");
    }
  }

  const MessageShape* shape_;
  std::vector<uint32_t> next_numbers_;
  uint64_t messages_{0};
  Stamp stamp_{};
  // The bytes taken of a message that comes in pieces, and the first of them.
  size_t taken_{0};
  std::string front_;
};

struct Subscriber {
  // Returns once the server has confirmed the subscription.
  Subscriber(const Settings& settings, const MessageShape* const shape,
             size_t publishers)
      : socket(settings), stream(shape, publishers) {
    socket.Send(Command({"SUBSCRIBE", shape->Channel()}));
    socket.Expect(Confirmation('*', "subscribe", shape->Channel(), 1));
  }

  Socket socket;
  MessageStream stream;
  // The server closed it, as it does with one that falls too far behind.
  bool closed{false};
};

std::vector<Subscriber> SubscribeAll(const Settings& settings,
                                     const MessageShape* const shape,
                                     int64_t clients) {
  std::vector<Subscriber> subscribers;
  subscribers.reserve(static_cast<size_t>(clients));
  for (int64_t i = 0; i < clients; ++i) {
    subscribers.emplace_back(settings, shape,
                             static_cast<size_t>(settings.publishers));
  }
  return subscribers;
}

// Reads subscribers on a thread of its own, as fast as it can, until each has
// the messages it is due or was closed.
class Reader {
 public:
  static constexpr uint64_t kNotKnownYet = std::numeric_limits<uint64_t>::max();

  // Returns once the thread watches every subscriber. Each is due `messages`,
  // counted since it subscribed. `settings` and the subscribers must outlive
  // the reader.
  Reader(const Settings& settings, std::span<Subscriber> subscribers,
         uint64_t messages, bool records_delays = false)
      : settings_(settings),
        subscribers_(subscribers),
        messages_(messages),
        records_delays_(records_delays),
        buffer_(static_cast<size_t>(settings.read)),
        thread_([this] { Run(); }) {
    watching_.wait();
  }
  Reader(const Reader&) = delete;
  Reader& operator=(const Reader&) = delete;
  Reader(Reader&&) = delete;
  Reader& operator=(Reader&&) = delete;
  ~Reader() = default;

  // Says how many messages are due once that is known, up to a second before
  // the thread notices.
  void SetDue(uint64_t messages) { messages_ = messages; }

  // Waits for the last message, and fails if more than that came.
  void Join() {
    thread_.join();
    for (Subscriber& subscriber : subscribers_) {
      if (!subscriber.closed) {
        Read(&subscriber);
      }
      if (subscriber.stream.Messages() > due_) {
        Fail("a subscriber got more messages than were sent to it");
      }
    }
  }

  // The rest is for after Join.
  [[nodiscard]] size_t Closed() const {
    return static_cast<size_t>(
        std::ranges::count_if(subscribers_, &Subscriber::closed));
  }
  [[nodiscard]] uint64_t Messages() const {
    uint64_t messages = 0;
    for (const Subscriber& subscriber : subscribers_) {
      messages += subscriber.stream.Messages();
    }
    return messages;
  }
  // How long after its PUBLISH was sent each message came.
  [[nodiscard]] const std::vector<double>& DelaysInMicroseconds() const {
    return delays_;
  }

 private:
  void Run() {
    const std::unique_ptr<Loop> loop = CreateLoop();
    for (Subscriber& subscriber : subscribers_) {
      if (!subscriber.closed) {
        Watch(loop.get(), subscriber.socket,
              [this, &subscriber](Loop* loop, int fd, int) {
                const bool waited = IsWaiting(subscriber);
                Read(&subscriber);
                if (waited && !IsWaiting(subscriber)) {
                  --waiting_;
                }
                return subscriber.closed
                           ? loop->DeleteFileEvent(fd, EventFlag::kReadable)
                           : event_loop::Status::kOk;
              });
      }
    }
    watching_.count_down();
    RunLoop(
        loop.get(), settings_, [this] { return !IsAnyWaiting(); },
        [this] {
          return std::to_string(waiting_) + " of " +
                 std::to_string(subscribers_.size()) +
                 " subscribers miss messages";
        });
  }

  void Read(Subscriber* const subscriber) {
    const std::optional<std::string_view> received =
        subscriber->socket.ReceiveNow(buffer_);
    if (!received.has_value()) {
      return;
    }
    subscriber->closed = received->empty();
    if (!records_delays_) {
      subscriber->stream.Take(*received, [](const Stamp&) {});
      return;
    }
    const int64_t now = NowInNanoseconds();
    subscriber->stream.Take(*received, [this, now](const Stamp& stamp) {
      delays_.push_back(static_cast<double>(now - stamp.sent_nanoseconds) /
                        1000);
    });
  }

  [[nodiscard]] bool IsWaiting(const Subscriber& subscriber) const {
    return !subscriber.closed && subscriber.stream.Messages() < due_;
  }

  bool IsAnyWaiting() {
    if (const uint64_t due = messages_; due != due_) {
      due_ = due;
      waiting_ = static_cast<size_t>(std::ranges::count_if(
          subscribers_, [this](const Subscriber& subscriber) {
            return IsWaiting(subscriber);
          }));
    }
    return waiting_ > 0;
  }

  const Settings& settings_;
  std::span<Subscriber> subscribers_;
  std::atomic<uint64_t> messages_;
  bool records_delays_;
  // The thread's copy of messages_, and how many still wait for that many.
  uint64_t due_{0};
  size_t waiting_{0};
  std::vector<char> buffer_;
  std::vector<double> delays_;
  std::latch watching_{1};
  // Last, as it uses the rest.
  std::thread thread_;
};

// Sends messages in batches of `pipeline`, each to the next of its channels.
class Publisher {
 public:
  // The channels' names must have the same length.
  Publisher(const Settings& settings, uint32_t id,
            std::vector<std::string> channels, size_t first_channel = 0)
      : socket_(settings),
        id_(id),
        pipeline_(static_cast<size_t>(settings.pipeline)),
        channels_(std::move(channels)),
        channel_(first_channel),
        numbers_(channels_.size()),
        buffer_(kReplyBufferBytes) {
    const std::string body(static_cast<size_t>(settings.size), 'x');
    const std::string request = Command({"PUBLISH", channels_.front(), body});
    request_bytes_ = request.size();
    body_offset_ = request.size() - MessageShape::kLineEnd.size() - body.size();
    channel_offset_ = Command({"PUBLISH", ""}).size() -
                      std::string_view("0\r\n\r\n").size() +
                      std::to_string(channels_.front().size()).size() +
                      MessageShape::kLineEnd.size();
    batch_.reserve(pipeline_ * request_bytes_);
    for (size_t i = 0; i < pipeline_; ++i) {
      batch_ += request;
    }
  }

  [[nodiscard]] const Socket& Connection() const { return socket_; }
  [[nodiscard]] uint64_t Sent() const { return sent_; }

  void Send() {
    const int64_t now = NowInNanoseconds();
    for (size_t i = 0; i < pipeline_; ++i) {
      char* const request = batch_.data() + (i * request_bytes_);
      const std::string& channel = channels_[channel_];
      std::ranges::copy(channel, request + channel_offset_);
      const Stamp stamp{.publisher = id_,
                        .number = numbers_[channel_]++,
                        .sent_nanoseconds = now};
      std::memcpy(request + body_offset_, &stamp, sizeof(stamp));
      channel_ = (channel_ + 1) % channels_.size();
    }
    unanswered_ = pipeline_;
    sent_ += pipeline_;
    socket_.Send(batch_);
  }

  void WaitForReplies() {
    while (!TakeReplies(socket_.Receive(buffer_))) {
    }
  }

  // Takes the replies that are there, and returns whether the batch has all.
  bool TakeRepliesNow() {
    const std::optional<std::string_view> received =
        socket_.ReceiveNow(buffer_);
    if (received.has_value() && received->empty()) {
      Fail("the server closed a publisher");
    }
    return TakeReplies(received.value_or(std::string_view()));
  }

  // Fails unless every PUBLISH so far reached this many clients.
  void CheckReceivers(int64_t fewest, int64_t most) const {
    if (fewest_receivers_ < fewest || most_receivers_ > most) {
      Fail("a PUBLISH was counted for " + std::to_string(fewest_receivers_) +
           " to " + std::to_string(most_receivers_) + " clients, not " +
           std::to_string(fewest) + " to " + std::to_string(most));
    }
  }

 private:
  bool TakeReplies(std::string_view received) {
    replies_ += received;
    size_t taken = 0;
    for (size_t end = replies_.find("\r\n"); end != std::string::npos;
         end = replies_.find("\r\n", taken)) {
      const std::string_view line =
          std::string_view(replies_).substr(taken, end - taken);
      const std::optional<int64_t> receivers =
          line.starts_with(':') ? utils::ToInt64(line.substr(1)) : std::nullopt;
      if (!receivers.has_value() || unanswered_ == 0) {
        Fail("PUBLISH got the reply \"" + std::string(line) + "\"");
      }
      fewest_receivers_ = std::min(fewest_receivers_, *receivers);
      most_receivers_ = std::max(most_receivers_, *receivers);
      --unanswered_;
      taken = end + 2;
    }
    replies_.erase(0, taken);
    return unanswered_ == 0;
  }

  Socket socket_;
  uint32_t id_;
  size_t pipeline_;
  std::vector<std::string> channels_;
  // The channel of the next message, and each channel's next number.
  size_t channel_;
  std::vector<uint32_t> numbers_;
  // The batch, whose requests have the same length, and where each request
  // names its channel and starts its body.
  std::string batch_;
  size_t request_bytes_{0};
  size_t channel_offset_{0};
  size_t body_offset_{0};
  uint64_t sent_{0};
  size_t unanswered_{0};
  std::vector<char> buffer_;
  std::string replies_;
  int64_t fewest_receivers_{std::numeric_limits<int64_t>::max()};
  int64_t most_receivers_{0};
};

// The server's CPU time, from Linux's /proc. Prints nothing without a pid or
// on another system.
class ServerCpu {
 public:
  explicit ServerCpu(const Settings& settings)
      : pid_(settings.pid), start_(Read()) {}

  // Prints what the main thread and all threads took since the start, in
  // microseconds for each of `units`. `prefix` starts both names.
  void Print(double units, const std::string& prefix = "") const {
    const std::optional<Times> now = Read();
    if (start_.has_value() && now.has_value()) {
      erukv::Print((prefix + "main_cpu_us").c_str(),
                   (now->main - start_->main) / units);
      erukv::Print((prefix + "cpu_us").c_str(),
                   (now->all - start_->all) / units);
    }
  }

 private:
  struct Times {
    double main{0};
    double all{0};
  };

  [[nodiscard]] std::optional<Times> Read() const {
    if (pid_ == 0) {
      return std::nullopt;
    }
    const std::string pid = std::to_string(pid_);
    std::error_code error;
    std::filesystem::directory_iterator threads("/proc/" + pid + "/task",
                                                error);
    Times times;
    for (; !error && threads != std::filesystem::directory_iterator();
         threads.increment(error)) {
      // The first number is the nanoseconds this thread ran.
      std::ifstream file(threads->path() / "schedstat");
      double nanoseconds = 0;
      if (file >> nanoseconds) {
        times.all += nanoseconds / 1000;
        if (threads->path().filename() == pid) {
          times.main = nanoseconds / 1000;
        }
      }
    }
    return times.all > 0 ? std::optional(times) : std::nullopt;
  }

  int64_t pid_;
  std::optional<Times> start_;
};

// Sends PING and waits for its reply. Returns the microseconds that took.
double Ping(const Socket& socket) {
  const Clock::time_point start = Clock::now();
  socket.Send(Command({"PING"}));
  socket.Expect("+PONG\r\n");
  return MicrosecondsSince(start);
}

// One message at a time to one client: how long until it has the message.
void RunLone(const Settings& settings) {
  const MessageShape shape("news", static_cast<size_t>(settings.size));
  Subscriber subscriber(settings, &shape, 1);
  Publisher publisher(settings, 0, {shape.Channel()});
  std::vector<char> buffer(static_cast<size_t>(settings.read));
  std::vector<double> took;
  took.reserve(static_cast<size_t>(settings.count));
  while (std::cmp_less(publisher.Sent(), settings.count)) {
    if (settings.gap > 0) {
      std::this_thread::sleep_for(std::chrono::microseconds(settings.gap));
    }
    const Clock::time_point start = Clock::now();
    publisher.Send();
    while (subscriber.stream.Messages() < publisher.Sent()) {
      subscriber.stream.Take(subscriber.socket.Receive(buffer),
                             [](const Stamp&) {});
    }
    took.push_back(MicrosecondsSince(start));
    publisher.WaitForReplies();
  }
  publisher.CheckReceivers(1, 1);
  Print("p50_us", Percentile(&took, 0.5));
  Print("p99_us", Percentile(&took, 0.99));
}

// Fails unless every PUBLISH reached the `clients` of `reader`, and at most
// `others` more. The server may close one that falls behind, and then no longer
// counts it.
void CheckCounts(const Publisher& publisher, const Reader& reader,
                 int64_t clients, int64_t others) {
  publisher.CheckReceivers(clients - static_cast<int64_t>(reader.Closed()),
                           clients + others);
}

// `count` messages to `clients`, while `stalled` more read nothing. The
// publisher waits for the replies to one batch before it sends the next.
void RunFan(const Settings& settings) {
  const MessageShape shape("news", static_cast<size_t>(settings.size));
  const std::vector<Subscriber> stalled =
      SubscribeAll(settings, &shape, settings.stalled);
  std::vector<Subscriber> subscribers =
      SubscribeAll(settings, &shape, settings.clients);
  Publisher publisher(settings, 0, {shape.Channel()});
  Reader reader(settings, subscribers, static_cast<uint64_t>(settings.count));
  const ServerCpu cpu(settings);
  const Clock::time_point start = Clock::now();
  while (std::cmp_less(publisher.Sent(), settings.count)) {
    publisher.Send();
    publisher.WaitForReplies();
  }
  const double published = SecondsSince(start);
  reader.Join();
  const double seconds = SecondsSince(start);
  CheckCounts(publisher, reader, settings.clients, settings.stalled);
  const auto deliveries = static_cast<double>(reader.Messages());
  Print("deliveries_per_second", deliveries / seconds);
  Print("messages_per_second", static_cast<double>(settings.count) / published);
  Print("closed", static_cast<double>(reader.Closed()));
  cpu.Print(deliveries);
}

// Reads `subscribers` at `rate` MiB/s each until `stop`. One that finds
// nothing to read does not make up for it later.
void ReadSlowly(const Settings& settings, std::span<Subscriber> subscribers,
                const std::atomic<bool>& stop) {
  // Reads each about 200 times a second.
  const double rate = static_cast<double>(settings.rate) * kMebibyte;
  std::vector<char> buffer(std::min(static_cast<size_t>(settings.read),
                                    static_cast<size_t>(rate / 200) + 1));
  std::vector<double> taken(subscribers.size());
  const Clock::time_point start = Clock::now();
  while (!stop) {
    const double allowed =
        (SecondsSince(start) * rate) - static_cast<double>(buffer.size());
    for (size_t i = 0; i < subscribers.size(); ++i) {
      Subscriber& subscriber = subscribers[i];
      while (!subscriber.closed && taken[i] <= allowed) {
        const std::optional<std::string_view> received =
            subscriber.socket.ReceiveNow(buffer);
        if (!received.has_value()) {
          taken[i] = allowed;
          break;
        }
        subscriber.closed = received->empty();
        subscriber.stream.Take(*received, [](const Stamp&) {});
        taken[i] += static_cast<double>(received->size());
      }
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(1));
  }
}

// Messages for some time to `slow` clients that each read at a steady rate,
// and `clients` that read all they can. The fast ones must get every message.
void RunSteady(const Settings& settings) {
  const MessageShape shape("news", static_cast<size_t>(settings.size));
  std::vector<Subscriber> slow = SubscribeAll(settings, &shape, settings.slow);
  std::vector<Subscriber> fast =
      SubscribeAll(settings, &shape, settings.clients);
  Publisher publisher(settings, 0, {shape.Channel()});
  Reader reader(settings, fast, Reader::kNotKnownYet);
  std::atomic<bool> stop{false};
  std::thread slow_reader([&] { ReadSlowly(settings, slow, stop); });
  const Clock::time_point start = Clock::now();
  const double end = static_cast<double>(settings.milliseconds) / 1000;
  while (SecondsSince(start) < end) {
    publisher.Send();
    publisher.WaitForReplies();
  }
  const double seconds = SecondsSince(start);
  reader.SetDue(publisher.Sent());
  reader.Join();
  stop = true;
  slow_reader.join();
  CheckCounts(publisher, reader, settings.clients, settings.slow);
  Print("messages_per_second", static_cast<double>(publisher.Sent()) / seconds);
  Print("closed", static_cast<double>(reader.Closed()));
  Print("closed_slow",
        static_cast<double>(std::ranges::count_if(slow, &Subscriber::closed)));
}

// `publishers` that wait for each reply send for some time to `clients`: how
// long after it is sent a message arrives at the first and the last of them.
void RunArrive(const Settings& settings) {
  const MessageShape shape("news", static_cast<size_t>(settings.size));
  std::vector<Subscriber> subscribers =
      SubscribeAll(settings, &shape, settings.clients);
  const std::span<Subscriber> all(subscribers);
  Reader first(settings, all.first(1), Reader::kNotKnownYet,
               /*records_delays=*/true);
  Reader middle(settings, all.subspan(1, all.size() - 2), Reader::kNotKnownYet);
  Reader last(settings, all.last(1), Reader::kNotKnownYet,
              /*records_delays=*/true);
  std::vector<Publisher> publishers;
  publishers.reserve(static_cast<size_t>(settings.publishers));
  for (int64_t id = 0; id < settings.publishers; ++id) {
    publishers.emplace_back(settings, static_cast<uint32_t>(id),
                            std::vector{shape.Channel()});
  }
  std::atomic<uint64_t> sent{0};
  const Clock::time_point start = Clock::now();
  const double end = static_cast<double>(settings.milliseconds) / 1000;
  std::vector<std::thread> threads;
  threads.reserve(publishers.size());
  for (Publisher& publisher : publishers) {
    threads.emplace_back([&] {
      while (SecondsSince(start) < end) {
        publisher.Send();
        publisher.WaitForReplies();
      }
      publisher.CheckReceivers(settings.clients, settings.clients);
      sent += publisher.Sent();
    });
  }
  for (std::thread& thread : threads) {
    thread.join();
  }
  const double seconds = SecondsSince(start);
  std::vector<double> delays;
  size_t closed = 0;
  const std::array readers = {&first, &middle, &last};
  // All before the first Join, which may take a second: one that learned it
  // only then could have run into its timeout.
  for (Reader* const reader : readers) {
    reader->SetDue(sent);
  }
  for (Reader* const reader : readers) {
    reader->Join();
    closed += reader->Closed();
    delays.insert(delays.end(), reader->DelaysInMicroseconds().begin(),
                  reader->DelaysInMicroseconds().end());
  }
  if (closed > 0) {
    Fail("the server closed a subscriber that read");
  }
  Print("messages_per_second", static_cast<double>(sent) / seconds);
  Print("p50_ms", Percentile(&delays, 0.5) / 1000);
  Print("p99_ms", Percentile(&delays, 0.99) / 1000);
}

// `publishers` that each send `count` messages, one after the other to each
// of `clients` channels, which have one client each.
void RunPairs(const Settings& settings) {
  const auto channels = static_cast<size_t>(settings.clients);
  std::vector<MessageShape> shapes;
  std::vector<std::string> names;
  shapes.reserve(channels);
  names.reserve(channels);
  for (size_t i = 0; i < channels; ++i) {
    names.push_back("channel:" + std::to_string(100'000 + i));
    shapes.emplace_back(names.back(), static_cast<size_t>(settings.size));
  }
  std::vector<Subscriber> subscribers;
  subscribers.reserve(channels);
  for (const MessageShape& shape : shapes) {
    subscribers.emplace_back(settings, &shape,
                             static_cast<size_t>(settings.publishers));
  }
  std::vector<Publisher> publishers;
  publishers.reserve(static_cast<size_t>(settings.publishers));
  for (int64_t id = 0; id < settings.publishers; ++id) {
    const auto first_channel =
        static_cast<size_t>(id * settings.clients / settings.publishers);
    publishers.emplace_back(settings, static_cast<uint32_t>(id), names,
                            first_channel);
  }
  const int64_t messages = settings.publishers * settings.count;
  const std::unique_ptr<Loop> loop = CreateLoop();
  size_t active = publishers.size();
  for (Publisher& publisher : publishers) {
    Watch(loop.get(), publisher.Connection(), [&](Loop* loop, int fd, int) {
      if (!publisher.TakeRepliesNow()) {
        return event_loop::Status::kOk;
      }
      if (std::cmp_less(publisher.Sent(), settings.count)) {
        publisher.Send();
        return event_loop::Status::kOk;
      }
      --active;
      return loop->DeleteFileEvent(fd, EventFlag::kReadable);
    });
  }
  Reader reader(settings, subscribers,
                static_cast<uint64_t>(messages / settings.clients));
  const Clock::time_point start = Clock::now();
  for (Publisher& publisher : publishers) {
    publisher.Send();
  }
  RunLoop(
      loop.get(), settings, [&] { return active == 0; },
      [&] { return std::to_string(active) + " publishers miss replies"; });
  reader.Join();
  const double seconds = SecondsSince(start);
  if (reader.Closed() > 0) {
    Fail("the server closed a subscriber that read");
  }
  for (const Publisher& publisher : publishers) {
    publisher.CheckReceivers(1, 1);
  }
  Print("messages_per_second", static_cast<double>(messages) / seconds);
}

// `count` times one message to many clients, while another connection sends
// PINGs: how long until all have it, and the longest wait of a PING.
void RunBurst(const Settings& settings) {
  constexpr std::chrono::milliseconds kSettle{20};
  const MessageShape shape("news", static_cast<size_t>(settings.size));
  std::vector<Subscriber> subscribers =
      SubscribeAll(settings, &shape, settings.clients);
  Publisher publisher(settings, 0, {shape.Channel()});
  const Socket other(settings);
  std::vector<double> took;
  std::vector<double> longest_pings;
  const ServerCpu cpu(settings);
  for (int64_t round = 0; round < settings.count; ++round) {
    Reader reader(settings, subscribers, publisher.Sent() + 1);
    std::atomic<bool> stop{false};
    std::atomic<double> longest{0};
    std::thread pinger([&] {
      while (!stop) {
        longest = std::max<double>(longest, Ping(other));
        std::this_thread::sleep_for(std::chrono::microseconds(200));
      }
    });
    std::this_thread::sleep_for(kSettle);
    longest = 0;
    const Clock::time_point start = Clock::now();
    publisher.Send();
    publisher.WaitForReplies();
    reader.Join();
    took.push_back(MicrosecondsSince(start) / 1000);
    stop = true;
    pinger.join();
    longest_pings.push_back(longest / 1000);
    if (reader.Closed() > 0) {
      Fail("the server closed a subscriber that read");
    }
  }
  publisher.CheckReceivers(settings.clients, settings.clients);
  Print("all_have_it_ms", Percentile(&took, 0.5));
  Print("longest_ping_ms", Percentile(&longest_pings, 0.5));
  cpu.Print(static_cast<double>(settings.clients * settings.count));
}

// `count` messages to one client that reads nothing until all are sent. The
// first and the last quarter tell whether a message costs more as more wait.
void RunStalled(const Settings& settings) {
  constexpr uint64_t kParts = 4;
  const MessageShape shape("news", static_cast<size_t>(settings.size));
  std::vector<Subscriber> subscribers = SubscribeAll(settings, &shape, 1);
  Publisher publisher(settings, 0, {shape.Channel()});
  const uint64_t part_messages = static_cast<uint64_t>(settings.count) / kParts;
  for (uint64_t part = 1; part <= kParts; ++part) {
    const ServerCpu cpu(settings);
    while (publisher.Sent() < part * part_messages) {
      publisher.Send();
      publisher.WaitForReplies();
    }
    if (part == 1) {
      cpu.Print(static_cast<double>(part_messages), "first_quarter_");
    } else if (part == kParts) {
      cpu.Print(static_cast<double>(part_messages));
    }
  }
  // A closed client would have made the last messages cheap.
  publisher.CheckReceivers(1, 1);
  Reader reader(settings, subscribers, publisher.Sent());
  reader.Join();
  if (reader.Closed() > 0) {
    Fail("the server closed the client: send fewer bytes than its limit");
  }
}

// Requests of one client that waits for each reply, and what they must get.
struct Conversation {
  explicit Conversation(const Settings& settings) : socket(settings) {}

  Socket socket;
  // Sent in turns.
  std::array<std::string, 2> requests;
  std::array<std::string, 2> replies;
  int64_t sent{0};
  size_t received{0};
};

// Takes what came of the reply to the last request. Returns whether it is
// whole.
bool TakeReply(std::span<char> buffer, Conversation* const client) {
  const std::string_view reply =
      client->replies[static_cast<size_t>(client->sent - 1) % 2];
  const std::optional<std::string_view> received =
      client->socket.ReceiveNow(buffer);
  if (!received.has_value()) {
    return false;
  }
  if (received->empty() ||
      !reply.substr(client->received).starts_with(*received)) {
    Fail("expected \"" + std::string(reply) + "\", got \"" +
         std::string(received->substr(0, 100)) + "\"");
  }
  client->received = (client->received + received->size()) % reply.size();
  return client->received == 0;
}

void SendRequest(Conversation* const client) {
  client->socket.Send(client->requests[static_cast<size_t>(client->sent) % 2]);
  ++client->sent;
}

// Runs the conversations on up to two threads, each request after the reply
// to the last, and prints their rate and cost.
void Converse(const Settings& settings,
              std::vector<Conversation>* const conversations) {
  const int64_t requests_each = settings.count / settings.clients;
  const auto run = [&](size_t first, size_t step) {
    std::vector<char> buffer(kReplyBufferBytes);
    const std::unique_ptr<Loop> loop = CreateLoop();
    size_t active = 0;
    for (size_t i = first; i < conversations->size(); i += step) {
      Conversation* const client = &(*conversations)[i];
      Watch(loop.get(), client->socket, [&, client](Loop* loop, int fd, int) {
        if (!TakeReply(buffer, client)) {
          return event_loop::Status::kOk;
        }
        if (client->sent < requests_each) {
          SendRequest(client);
          return event_loop::Status::kOk;
        }
        --active;
        return loop->DeleteFileEvent(fd, EventFlag::kReadable);
      });
      ++active;
      SendRequest(client);
    }
    RunLoop(
        loop.get(), settings, [&] { return active == 0; },
        [&] { return std::to_string(active) + " clients miss a reply"; });
  };
  const ServerCpu cpu(settings);
  const Clock::time_point start = Clock::now();
  const size_t threads = std::min<size_t>(conversations->size(), 2);
  std::vector<std::thread> running;
  for (size_t first = 1; first < threads; ++first) {
    running.emplace_back([&, first] { run(first, threads); });
  }
  run(0, threads);
  for (std::thread& thread : running) {
    thread.join();
  }
  const auto requests = static_cast<double>(requests_each * settings.clients);
  Print("requests_per_second", requests / SecondsSince(start));
  cpu.Print(requests);
}

// Clients that stay subscribed to one channel each subscribe to a second one
// and leave it, in turns.
void RunResubscribe(const Settings& settings) {
  std::vector<Conversation> conversations;
  conversations.reserve(static_cast<size_t>(settings.clients));
  for (int64_t i = 0; i < settings.clients; ++i) {
    Conversation& client = conversations.emplace_back(settings);
    const std::string base = "base:" + std::to_string(i);
    const std::string name = "other:" + std::to_string(i);
    client.socket.Send(Command({"SUBSCRIBE", base}));
    client.socket.Expect(Confirmation('*', "subscribe", base, 1));
    client.requests = {Command({"SUBSCRIBE", name}),
                       Command({"UNSUBSCRIBE", name})};
    client.replies = {Confirmation('*', "subscribe", name, 2),
                      Confirmation('*', "unsubscribe", name, 1)};
  }
  Converse(settings, &conversations);
}

// Clients that are subscribed in RESP3, where they may send any command, each
// GET a value.
void RunSubscriberGet(const Settings& settings) {
  const std::string value(static_cast<size_t>(settings.size), 'v');
  std::string reply;
  reply::AppendBulkString(value, &reply);
  std::vector<Conversation> conversations;
  conversations.reserve(static_cast<size_t>(settings.clients));
  for (int64_t i = 0; i < settings.clients; ++i) {
    Conversation& client = conversations.emplace_back(settings);
    client.socket.Send(Command({"SET", "key", value}));
    client.socket.Expect("+OK\r\n");
    client.socket.Send(Command({"HELLO", "3"}));
    // Its map names the server, so only its form is checked.
    std::vector<char> buffer(kReplyBufferBytes);
    std::string hello;
    std::vector<std::string> fields;
    cli::resp_parser::ParseResult parsed;
    while (parsed.status == cli::resp_parser::ParseStatus::kIncomplete) {
      hello += client.socket.Receive(buffer);
      parsed = cli::resp_parser::Parse(hello, fields);
    }
    if (parsed.status != cli::resp_parser::ParseStatus::kComplete ||
        !hello.starts_with('%')) {
      Fail("HELLO 3 got the reply \"" + hello.substr(0, 100) + "\"");
    }
    const std::string base = "base:" + std::to_string(i);
    client.socket.Send(Command({"SUBSCRIBE", base}));
    client.socket.Expect(Confirmation('>', "subscribe", base, 1));
    client.requests = {Command({"GET", "key"}), Command({"GET", "key"})};
    client.replies = {reply, reply};
  }
  Converse(settings, &conversations);
}

// `count` messages past `clients` patterns that do not match: with another
// start (kind 0), the same start (1), or a leading * (2).
void RunPatterns(const Settings& settings) {
  const Socket subscriber(settings);
  std::string requests;
  std::string confirmations;
  for (int64_t i = 0; i < settings.clients; ++i) {
    const std::string number = std::to_string(100'000 + i);
    const std::array<std::string, 3> patterns = {"user:" + number + ":*",
                                                 "news:sports:" + number + ":*",
                                                 "*:suffix" + number};
    const std::string& pattern = patterns[static_cast<size_t>(settings.kind)];
    requests += Command({"PSUBSCRIBE", pattern});
    confirmations +=
        Confirmation('*', "psubscribe", pattern, static_cast<size_t>(i) + 1);
  }
  subscriber.Send(requests);
  subscriber.Expect(confirmations);
  Publisher publisher(settings, 0, {"news:sports:football"});
  const ServerCpu cpu(settings);
  const Clock::time_point start = Clock::now();
  while (std::cmp_less(publisher.Sent(), settings.count)) {
    publisher.Send();
    publisher.WaitForReplies();
  }
  const double seconds = SecondsSince(start);
  publisher.CheckReceivers(0, 0);
  Print("messages_per_second", static_cast<double>(settings.count) / seconds);
  cpu.Print(static_cast<double>(settings.count));
}

// One client subscribes to `count` names, a hundred in a request, and goes
// away: what a name costs, and the longest PING of another client meanwhile.
void RunSubscribe(const Settings& settings) {
  constexpr int64_t kNamesPerRequest = 100;
  // Longer than either server takes to drop the names.
  constexpr double kWatchSeconds = 0.7;
  struct Exchange {
    std::string request;
    std::string confirmations;
  };
  std::vector<Exchange> exchanges;
  for (int64_t done = 0; done < settings.count; done += kNamesPerRequest) {
    const int64_t names = std::min(kNamesPerRequest, settings.count - done);
    Exchange exchange;
    exchange.request = reply::FromArrayHeader(static_cast<size_t>(names) + 1);
    reply::AppendBulkString("SUBSCRIBE", &exchange.request);
    for (int64_t i = done; i < done + names; ++i) {
      const std::string name = "channel:" + std::to_string(10'000'000 + i);
      reply::AppendBulkString(name, &exchange.request);
      exchange.confirmations +=
          Confirmation('*', "subscribe", name, static_cast<size_t>(i) + 1);
    }
    exchanges.push_back(std::move(exchange));
  }
  const Socket other(settings);
  std::optional<Socket> subscriber(std::in_place, settings);
  const ServerCpu cpu(settings);
  const Clock::time_point start = Clock::now();
  for (const Exchange& exchange : exchanges) {
    subscriber->Send(exchange.request);
    subscriber->Expect(exchange.confirmations);
  }
  Print("names_per_second",
        static_cast<double>(settings.count) / SecondsSince(start));
  cpu.Print(static_cast<double>(settings.count));
  subscriber.reset();
  double longest = 0;
  for (const Clock::time_point left = Clock::now();
       SecondsSince(left) < kWatchSeconds;) {
    longest = std::max(longest, Ping(other));
  }
  Print("longest_ping_ms", longest / 1000);
}

struct Option {
  std::string_view name;
  int64_t Settings::* value;
  std::string_view meaning;
};

constexpr std::array kOptions = {
    Option{"clients", &Settings::clients, "subscribers that read (or names)"},
    Option{"publishers", &Settings::publishers, "connections that publish"},
    Option{"size", &Settings::size, "bytes of a message, at least 16"},
    Option{"count", &Settings::count, "messages, rounds, requests or names"},
    Option{"pipeline", &Settings::pipeline, "messages before the replies"},
    Option{"read", &Settings::read, "bytes a subscriber reads at once"},
    Option{"gap", &Settings::gap, "microseconds of rest before a message"},
    Option{"stalled", &Settings::stalled, "more subscribers that never read"},
    Option{"slow", &Settings::slow, "more subscribers that read at `rate`"},
    Option{"rate", &Settings::rate, "MiB/s that each slow one reads"},
    Option{"milliseconds", &Settings::milliseconds, "how long to publish"},
    Option{"kind", &Settings::kind, "patterns: other start, same start, *"},
    Option{"pid", &Settings::pid, "the server, for its CPU time (Linux)"},
    Option{"timeout", &Settings::timeout, "seconds without a byte that fail"},
};

struct LoadCase {
  std::string_view name;
  void (*run)(const Settings&);
  // The options it reads beside pid and timeout, with a space after each.
  std::string_view options;
  Settings defaults;
};

constexpr std::array kCases = {
    LoadCase{"lone", RunLone, "size count read gap ", {.count = 4000}},
    LoadCase{"fan",
             RunFan,
             "clients size count pipeline read stalled ",
             {.clients = 100, .count = 32'000, .pipeline = 64}},
    LoadCase{"steady",
             RunSteady,
             "clients size pipeline read slow rate milliseconds ",
             {.clients = 99,
              .pipeline = 64,
              .slow = 1,
              .rate = 1,
              .milliseconds = 3000}},
    LoadCase{"arrive",
             RunArrive,
             "clients publishers size read milliseconds ",
             {.clients = 1000, .publishers = 10, .milliseconds = 1500}},
    LoadCase{"pairs",
             RunPairs,
             "clients publishers size count pipeline read ",
             {.clients = 400, .publishers = 50, .count = 1600, .pipeline = 16}},
    LoadCase{"burst",
             RunBurst,
             "clients size count read ",
             {.clients = 10'000, .count = 5}},
    LoadCase{"stalled",
             RunStalled,
             "size count read ",
             {.size = 1100, .count = 12'000}},
    LoadCase{"resubscribe", RunResubscribe, "clients count ", {.count = 8000}},
    LoadCase{"get", RunSubscriberGet, "clients size count ", {.count = 8000}},
    LoadCase{"patterns",
             RunPatterns,
             "clients size count pipeline kind ",
             {.clients = 1000, .size = 16, .count = 10'000, .pipeline = 50}},
    LoadCase{"subscribe", RunSubscribe, "count ", {.count = 200'000}},
};

bool Reads(const LoadCase& load_case, std::string_view option) {
  return option == "pid" || option == "timeout" ||
         load_case.options.contains(std::string(option) + " ");
}

[[noreturn]] void FailWithUsage(const std::string& reason) {
  std::string usage =
      reason + "\n\nerukv_pubsub_load PORT CASE [name=value ...]\n\nCases:\n";
  for (const LoadCase& load_case : kCases) {
    usage.append("  ").append(load_case.name).append(":");
    for (const Option& option : kOptions) {
      if (Reads(load_case, option.name)) {
        usage.append(" ")
            .append(option.name)
            .append("=")
            .append(std::to_string(load_case.defaults.*option.value));
      }
    }
    usage += '\n';
  }
  usage += "Options:\n";
  for (const Option& option : kOptions) {
    usage.append("  ").append(option.name).append(": ");
    usage.append(option.meaning).append("\n");
  }
  Fail(usage);
}

// Takes one `name=value` that the case reads.
void SetOption(const LoadCase& load_case, std::string_view argument,
               Settings* const settings) {
  const size_t equals = argument.find('=');
  const std::string_view name = argument.substr(0, equals);
  const auto* const option = std::ranges::find(kOptions, name, &Option::name);
  const std::optional<int64_t> value =
      equals == std::string_view::npos
          ? std::nullopt
          : utils::ToInt64(argument.substr(equals + 1));
  if (option == kOptions.end() || !Reads(load_case, name) ||
      !value.has_value() || *value < 0) {
    FailWithUsage(std::string(load_case.name) + " does not take " +
                  std::string(argument));
  }
  settings->*option->value = *value;
}

void CheckSettings(const LoadCase& load_case, const Settings& settings) {
  if (settings.clients < 1 || settings.publishers < 1 || settings.count < 1 ||
      settings.pipeline < 1 || settings.read < 1 || settings.timeout < 1) {
    Fail("clients, publishers, count, pipeline, read and timeout start at 1");
  }
  if (Reads(load_case, "size") && std::cmp_less(settings.size, sizeof(Stamp))) {
    Fail("size must be at least " + std::to_string(sizeof(Stamp)));
  }
  if (settings.count % settings.pipeline != 0 && Reads(load_case, "count")) {
    Fail("count must be a multiple of pipeline");
  }
  if (settings.kind > 2) {
    Fail("kind must be 0, 1 or 2");
  }
  // Each channel is due as many messages, and each client sends as many
  // requests.
  const bool shares_count = load_case.name == "pairs" ||
                            load_case.name == "resubscribe" ||
                            load_case.name == "get";
  if (shares_count && settings.count % settings.clients != 0) {
    Fail("count must be a multiple of clients");
  }
  if (load_case.name == "arrive" && settings.clients < 3) {
    Fail("arrive needs 3 clients");
  }
  if (load_case.name == "stalled" && settings.count % 4 != 0) {
    Fail("count must be a multiple of 4");
  }
  if (Reads(load_case, "slow") && settings.slow > 0 && settings.rate < 1) {
    Fail("rate must be at least 1");
  }
}

// As many descriptors as the system lets this process open. Where that is
// too few, connecting says so.
void RaiseDescriptorLimit() {
  rlimit limit{};
  if (getrlimit(RLIMIT_NOFILE, &limit) == 0) {
    limit.rlim_cur = limit.rlim_max;
    static_cast<void>(setrlimit(RLIMIT_NOFILE, &limit));
  }
}

int Run(std::span<char*> arguments) {
  constexpr int64_t kLargestPort = std::numeric_limits<uint16_t>::max();
  if (arguments.size() < 3) {
    FailWithUsage("a port and a case are needed");
  }
  const auto* const load_case =
      std::ranges::find(kCases, arguments[2], &LoadCase::name);
  if (load_case == kCases.end()) {
    FailWithUsage(std::string("no such case: ") + arguments[2]);
  }
  Settings settings = load_case->defaults;
  const int64_t port = utils::ToInt64(arguments[1]).value_or(0);
  if (port < 1 || port > kLargestPort) {
    FailWithUsage(std::string("no such port: ") + arguments[1]);
  }
  settings.port = static_cast<int>(port);
  for (const char* const argument : arguments.subspan(3)) {
    SetOption(*load_case, argument, &settings);
  }
  CheckSettings(*load_case, settings);
  RaiseDescriptorLimit();
  // A server that closes a connection fails a send instead.
  std::signal(SIGPIPE, SIG_IGN);
  load_case->run(settings);
  return EXIT_SUCCESS;
}
}  // namespace
}  // namespace erukv

int main(int argc, char** argv) {
  return erukv::Run({argv, static_cast<size_t>(argc)});
}

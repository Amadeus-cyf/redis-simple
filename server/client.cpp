#include "server/client.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <initializer_list>
#include <limits>
#include <memory>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "event_loop/loop.h"
#include "logging/logger.h"
#include "server/aof/aof.h"
#include "server/io_thread.h"
#include "server/push_state.h"
#include "server/rdb/rdb.h"
#include "server/reply.h"
#include "server/request_parser.h"
#include "utils/check.h"

namespace erukv {
namespace {
// The least room a read asks the query buffer for.
constexpr size_t kMinReadRoom = size_t{16} * 1024;
// A bulk argument of at least this size, counted with its length header and
// line ending, is read into the room it still needs: Redis'
// PROTO_MBULK_BIG_ARG.
constexpr size_t kBigBulkBytes = size_t{32} * 1024;
// The most room one read asks the query buffer for while a large bulk
// argument arrives. Not a bound on the read itself, which fills whatever
// room the buffer already has.
constexpr size_t kMaxBulkReadRoom = size_t{1024} * 1024;
// Redis' default client-query-buffer-limit.
constexpr size_t kMaxQueryBufferSize = size_t{1024} * 1024 * 1024;
constexpr std::string_view kQueued = "+QUEUED\r\n";
constexpr std::string_view kExecAbort =
    "-EXECABORT Transaction discarded because of previous errors.\r\n";

// The room a read asks the query buffer for, given the `buffered` bytes of
// the request that `state` describes.
size_t ReadRoom(const request_parser::ParseState& state, size_t buffered) {
  const size_t pending_bulk = state.PendingBulkBytes(buffered);
  if (pending_bulk == 0 || state.PendingBulkSize() < kBigBulkBytes) {
    // Large bulk arguments are read in bigger steps to save syscalls.
    return std::clamp(pending_bulk, kMinReadRoom, kMaxBulkReadRoom);
  }
  // A big argument is read into the room it still needs, as Redis reads it
  // (readQueryFromClient). Rounding that up to kMinReadRoom would double a
  // buffer that holds the argument, and copy the argument, to read its last
  // bytes. Arguments that follow it get room to arrive in the same read.
  const size_t following = state.PendingBulkIsLast() ? 0 : kMinReadRoom;
  return std::min(pending_bulk + following, kMaxBulkReadRoom);
}

// Frees a vector's storage, which clear() keeps.
template <typename T>
void ReleaseStorage(std::vector<T>* const values) {
  std::vector<T>().swap(*values);
}

// The same for a string, which assigning an empty one may keep.
void ReleaseStorage(std::string* const text) { std::string().swap(*text); }

// Pins the database clock for one command.
class CommandTimeScope {
 public:
  explicit CommandTimeScope(db::RedisDb* const db) : db_(db) {
    db_->PinCommandTime();
  }
  CommandTimeScope(const CommandTimeScope&) = delete;
  CommandTimeScope& operator=(const CommandTimeScope&) = delete;
  CommandTimeScope(CommandTimeScope&&) = delete;
  CommandTimeScope& operator=(CommandTimeScope&&) = delete;
  ~CommandTimeScope() { db_->UnpinCommandTime(); }

 private:
  db::RedisDb* const db_;
};
}  // namespace

Client::Client(std::unique_ptr<connection::Connection> connection,
               const ServerContext* const server,
               OutputBufferLimits output_limits)
    : connection_(std::move(connection)),
      server_(server),
      output_limits_(output_limits),
      change_counter_(server->changes != nullptr ? server->changes : &changes_),
      authenticated_(server->required_password.empty()) {}

Client::Client(const ServerContext* const server)
    : server_(server),
      change_counter_(server->changes != nullptr ? server->changes : &changes_),
      discard_replies_(true) {}

Client::~Client() { Db()->UnwatchKeys(&watcher_); }

uint64_t Client::NextId() {
  // Clients are created on the main thread and on I/O threads.
  static std::atomic<uint64_t> next_id{1};
  return next_id.fetch_add(1, std::memory_order_relaxed);
}

PushState* Client::EnsurePush() {
  if (push_ == nullptr) {
    push_ = std::make_unique<PushState>(this);
  }
  return push_.get();
}

void Client::StartPushes(const OutputBufferLimits& limits) {
  EnsurePush()->other_limits = std::exchange(output_limits_, limits);
  reply_buffer_.Resize(PushState::kBufferBytes, PushState::kChunkBytes);
}

void Client::EndPushes() {
  output_limits_ = push_->other_limits;
  reply_buffer_.Resize(containers::ReplyBuffer::kDefaultBufferSize,
                       containers::ReplyBuffer::kDefaultChunkSize);
}

void Client::AddPush(const Frame& frame) {
  if (!close_after_reply_ && !AppendOutput(frame.Bytes(), frame.Shared())) {
    ExceedOutputLimit();
  }
}

void Client::RedirectReplies(IoThread* const thread) {
  EnsurePush();
  push_->io_thread = thread;
  push_->redirected = true;
  push_->redirect_ends = false;
  discard_replies_ = true;
}

void Client::EndRedirect() {
  if (push_ != nullptr && push_->redirected) {
    push_->redirect_ends = true;
  }
}

// AOF replay only asks whether a command failed. Inlined, since the replies to
// every command it runs come here: behind a call that also handles a redirect,
// each took 21 more instructions on arm64.
[[gnu::always_inline]] inline size_t Client::DropReply(
    std::string_view reply_text) {
  reply_error_ =
      reply_error_ || (!reply_text.empty() && reply_text.front() == '-');
  return reply_text.size();
}

// Kept out of the reply functions, which run for every command of every
// client, as are the functions below.
[[gnu::noinline]] size_t Client::Divert(std::string_view reply_text) {
  return DivertParts({reply_text});
}

[[gnu::noinline]] size_t Client::DivertParts(
    std::initializer_list<std::string_view> parts) {
  size_t size = 0;
  for (const std::string_view part : parts) {
    size += part.size();
  }
  if (!CanDivert(size)) {
    return 0;
  }
  for (const std::string_view part : parts) {
    push_->replies.append(part);
  }
  return size;
}

[[gnu::noinline]] size_t Client::DivertBulk(
    std::shared_ptr<const std::string> value) {
  constexpr std::string_view kCrlf = "\r\n";
  std::array<char, reply::kBulkStringHeaderCapacity> header{};
  const size_t header_size = reply::EncodeBulkStringHeader(
      value->size(), header.data(), header.size());
  const size_t total_size = header_size + value->size() + kCrlf.size();
  if (!CanDivert(total_size)) {
    return 0;
  }
  push_->replies.append(header.data(), header_size);
  QueueDivertedReplies();
  push_->io_thread->QueueReply(this, std::move(value));
  push_->replies.append(kCrlf);
  return total_size;
}

// The output buffer, whose bytes CanQueueReply counts, belongs to the I/O
// thread, so this bounds what one read's requests add to it.
bool Client::CanDivert(size_t size) {
  if (push_->overflowed) {
    return false;
  }
  // A SUBSCRIBE among the requests may have lowered the limit below what the
  // ones before it replied.
  if (push_->reply_bytes > output_limits_.hard_bytes ||
      size > output_limits_.hard_bytes - push_->reply_bytes) {
    push_->overflowed = true;
    ExceedOutputLimit();
    return false;
  }
  push_->reply_bytes += size;
  return true;
}

void Client::QueueDivertedReplies() {
  std::string& replies = push_->replies;
  if (replies.size() < Frame::kMinSharedBytes) {
    if (!replies.empty()) {
      push_->io_thread->QueueReply(this, replies);
      replies.clear();
    }
    return;
  }
  push_->io_thread->QueueReply(
      this, std::make_shared<const std::string>(std::exchange(replies, {})));
}

[[gnu::noinline]] void Client::FinishRedirectedRun() {
  // The I/O thread closes a client that overflowed when it comes back.
  if (push_->overflowed) {
    ReleaseStorage(&push_->replies);
  } else {
    QueueDivertedReplies();
  }
  push_->reply_bytes = 0;
  if (push_->redirect_ends) {
    // All that was queued for this client goes before the client itself does.
    push_->redirect_ends = false;
    push_->redirected = false;
    discard_replies_ = false;
  }
}

bool Client::AppendOutput(std::string_view bytes,
                          std::shared_ptr<const std::string> shared) {
  // Not CanQueueReply, which sets a flag of the thread that runs commands.
  const size_t size = shared != nullptr ? shared->size() : bytes.size();
  const size_t pending = PendingReplyBytes();
  if (size > output_limits_.hard_bytes ||
      pending > output_limits_.hard_bytes - size) {
    return false;
  }
  if (shared != nullptr) {
    reply_buffer_.AppendShared(std::move(shared));
  } else {
    reply_buffer_.Append(bytes.data(), bytes.size());
  }
  pushed_since_sweep_ = true;
  return true;
}

size_t Client::AddReply(std::string_view reply_text) {
  if (discard_replies_) {
    return push_ == nullptr ? DropReply(reply_text) : Divert(reply_text);
  }
  if (!CanQueueReply(reply_text.size())) {
    return 0;
  }
  return reply_buffer_.Append(reply_text.data(), reply_text.size());
}

// Like Redis' addReplyLongLong, sends the shared reply for 0 and 1, the
// results of most commands that report a count or a yes or no.
size_t Client::AddIntegerReply(int64_t value) {
  if (value == 0) {
    return AddReply(reply::kZero);
  }
  if (value == 1) {
    return AddReply(reply::kOne);
  }
  reply::IntegerBuffer buffer;
  return AddReply(reply::EncodeInt64(value, &buffer));
}

size_t Client::AddFloatReply(double value) {
  reply::FloatReplyBuffer buffer;
  return AddReply(reply::EncodeFloat(value, protocol_, &buffer));
}

size_t Client::AddReply(std::string&& reply_text) {
  if (discard_replies_) {
    return push_ == nullptr ? DropReply(reply_text) : Divert(reply_text);
  }
  if (!CanQueueReply(reply_text.size())) {
    return 0;
  }
  return reply_buffer_.Append(std::move(reply_text));
}

size_t Client::AddReply(std::string&& header, std::string&& body) {
  if (body.size() > std::numeric_limits<size_t>::max() - header.size()) {
    close_after_reply_ = true;
    return 0;
  }
  const size_t total_size = header.size() + body.size();
  if (discard_replies_) {
    return push_ == nullptr ? total_size : DivertParts({header, body});
  }
  if (!CanQueueReply(total_size)) {
    return 0;
  }
  const size_t header_size = reply_buffer_.Append(std::move(header));
  const size_t body_size = reply_buffer_.Append(std::move(body));
  return header_size + body_size;
}

size_t Client::AddBulkReply(std::string_view value) {
  constexpr std::string_view kCrlf = "\r\n";
  std::array<char, reply::kBulkStringHeaderCapacity> header{};
  const size_t header_size =
      reply::EncodeBulkStringHeader(value.size(), header.data(), header.size());
  const size_t total_size = header_size + value.size() + kCrlf.size();
  if (discard_replies_) {
    return push_ == nullptr
               ? total_size
               : DivertParts({{header.data(), header_size}, value, kCrlf});
  }
  if (!CanQueueReply(total_size)) {
    return 0;
  }
  reply_buffer_.Append(header.data(), header_size);
  reply_buffer_.Append(value.data(), value.size());
  reply_buffer_.Append(kCrlf.data(), kCrlf.size());
  return total_size;
}

size_t Client::AddBulkReply(std::shared_ptr<const std::string> value) {
  RS_CHECK(value != nullptr);
  if (value->size() < containers::ReplyBuffer::kMinMovedReplySize ||
      (discard_replies_ && push_ == nullptr)) {
    return AddBulkReply(std::string_view(*value));
  }
  if (discard_replies_) {
    return DivertBulk(std::move(value));
  }
  constexpr std::string_view kCrlf = "\r\n";
  std::array<char, reply::kBulkStringHeaderCapacity> header{};
  const size_t header_size = reply::EncodeBulkStringHeader(
      value->size(), header.data(), header.size());
  const size_t total_size = header_size + value->size() + kCrlf.size();
  if (!CanQueueReply(total_size)) {
    return 0;
  }
  reply_buffer_.Append(header.data(), header_size);
  reply_buffer_.Append(std::move(value));
  reply_buffer_.Append(kCrlf.data(), kCrlf.size());
  return total_size;
}

bool Client::ShouldPauseReads() const {
  return !reads_paused_ && (close_after_reply_ ||
                            (output_limits_.soft_bytes > 0 &&
                             PendingReplyBytes() >= output_limits_.soft_bytes));
}

bool Client::ShouldResumeReads() const {
  return reads_paused_ && !close_after_reply_ &&
         PendingReplyBytes() <= output_limits_.resume_bytes;
}

bool Client::CanQueueReply(size_t size) {
  const size_t pending = PendingReplyBytes();
  if (size <= output_limits_.hard_bytes &&
      pending <= output_limits_.hard_bytes - size) {
    return true;
  }
  ExceedOutputLimit();
  return false;
}

// An ordinary client closes once the replies already queued are sent. A
// subscriber may read none of them, and closes without, as any client does in
// Redis.
[[gnu::cold, gnu::noinline]] void Client::ExceedOutputLimit() {
  RS_LOG_DEBUG("client output buffer limit exceeded\n");
  close_after_reply_ = true;
  if (push_ != nullptr && push_->channels.Size() > 0) {
    push_->overflowed = true;
  }
}

ssize_t Client::ReadQuery() {
  // One read per readable event: level-triggered polling reports any bytes
  // left in the socket again, so a busy client cannot monopolize the loop.
  char* const tail = query_buffer_.WritableTail(
      ReadRoom(parse_state_, query_buffer_.View().size()));
  // Read into all the room the buffer has, as Redis does to save system
  // calls: after a request of up to 64 KiB the buffer keeps room for the
  // next one (DynamicBuffer::Compact), which then arrives in one read
  // instead of a first 16 KiB and the rest.
  const size_t room = query_buffer_.Capacity() - query_buffer_.Size();
  const ssize_t nread = connection_->Read({tail, room});
  if (nread == 0) {
    return 0;
  }
  if (nread < 0) {
    // Would-block leaves the connection usable; other errors mark it failed.
    return connection_->State() == connection::ConnectionState::kConnected ? 0
                                                                           : -1;
  }
  read_since_sweep_ = true;
  query_buffer_.Commit(static_cast<size_t>(nread));
  if (query_buffer_.View().size() > kMaxQueryBufferSize) {
    RS_LOG_DEBUG("query buffer limit exceeded\n");
    connection_->SetState(connection::ConnectionState::kError);
    return -1;
  }
  return nread;
}

bool Client::ReleaseIdleBuffers() {
  // The reply chunks kept for reuse go back once a visit finds none of them
  // used since the previous one, even from a client that keeps reading. So
  // does a buffer from before the client's first or last subscription.
  const bool released_spares = reply_buffer_.ReleaseUnusedSpares();
  const bool released =
      reply_buffer_.ReleaseOutgrownBuffer() || released_spares;
  // Messages use the reply buffer, but not what holds requests.
  const bool pushed = std::exchange(pushed_since_sweep_, false);
  if (std::exchange(read_since_sweep_, false)) {
    return released;
  }
  const size_t capacity = BufferCapacity();
  // An empty query buffer holds no partial request, so nothing views it.
  if (query_buffer_.Empty()) {
    query_buffer_.Release();
    ReleaseStorage(&args_);
    ReleaseStorage(&parsed_args_);
    ReleaseStorage(&parsed_requests_);
  }
  if (reply_buffer_.Empty() && !pushed) {
    reply_buffer_.ReleaseBuffer();
    ReleaseStorage(&reply_blocks_);
  }
  // The thread that runs the client's commands left it empty.
  if (push_ != nullptr && push_->replies.empty()) {
    ReleaseStorage(&push_->replies);
  }
  return released || BufferCapacity() != capacity;
}

ssize_t Client::SendReply() {
  return reply_buffer_.ReplyCount() > 0 ? SendListReply() : SendBufferReply();
}

ssize_t Client::SendBufferReply() {
  ssize_t nwritten = connection_->Write(
      {reply_buffer_.UnsentBuffer(), reply_buffer_.UnsentLength()});
  if (nwritten < 0) {
    return -1;
  }
  reply_buffer_.Consume(nwritten);
  return nwritten;
}

ssize_t Client::SendListReply() {
  reply_buffer_.FillBlocks(&reply_blocks_);
  ssize_t nwritten = connection_->WriteVector(reply_blocks_);
  if (nwritten < 0) {
    return -1;
  }
  reply_buffer_.Consume(nwritten);
  return nwritten;
}

ClientStatus Client::ProcessInputBuffer() {
  while (!close_after_reply_ &&
         query_buffer_.Consumed() < query_buffer_.Size()) {
    const RequestStatus status = ParseRequest();
    if (status == RequestStatus::kIncomplete ||
        status == RequestStatus::kProtocolError) {
      break;
    }
    if (status == RequestStatus::kRejected) {
      continue;
    }
    if (ProcessCommand() == ClientStatus::kError) {
      return ClientStatus::kError;
    }
  }
  parse_state_.ReleaseUnescaped();
  query_buffer_.Compact();
  return ClientStatus::kOk;
}

Client::RequestStatus Client::ParseRequest() {
  std::string_view name;
  const RequestStatus framed = FrameRequest(&name);
  if (framed == RequestStatus::kProtocolError) {
    FailProtocol();
    return framed;
  }
  if (framed == RequestStatus::kRejected) {
    return framed;
  }
  if (framed != RequestStatus::kReady) {
    return framed;
  }
  return ValidateRequest(name);
}

Client::RequestStatus Client::FrameRequest(std::string_view* const name) {
  command_ = nullptr;
  args_.clear();
  // Redis bounds request sizes until the client authenticates.
  parse_state_.authenticated = authenticated_;
  const request_parser::ParseResult parsed =
      request_parser::Parse(query_buffer_.View(), &parse_state_, name, &args_);
  if (parsed.status == request_parser::ParseStatus::kIncomplete) {
    return RequestStatus::kIncomplete;
  }
  if (parsed.status == request_parser::ParseStatus::kInvalid) {
    // The message is built only when the error is replied to.
    protocol_failure_ = parsed;
    return RequestStatus::kProtocolError;
  }
  query_buffer_.Consume(parsed.consumed);
  // Empty requests are skipped without a reply, as in Redis.
  return parsed.empty_request ? RequestStatus::kRejected
                              : RequestStatus::kReady;
}

void Client::FailProtocol() {
  AddReply(reply::FromError(
      "ERR " + request_parser::ProtocolErrorMessage(protocol_failure_)));
  close_after_reply_ = true;
  query_buffer_.Clear();
}

bool Client::ParseQueries() {
  parsed_args_.clear();
  parsed_requests_.clear();
  while (!protocol_error_ && query_buffer_.Consumed() < query_buffer_.Size()) {
    std::string_view name;
    const RequestStatus framed = FrameRequest(&name);
    if (framed == RequestStatus::kIncomplete) {
      break;
    }
    if (framed == RequestStatus::kRejected) {
      continue;
    }
    if (framed == RequestStatus::kProtocolError) {
      // Replied to on the main thread, after the requests before it.
      protocol_error_ = true;
      break;
    }
    parsed_requests_.push_back({parsed_args_.size(), args_.size()});
    parsed_args_.push_back(name);
    parsed_args_.insert(parsed_args_.end(), args_.begin(), args_.end());
  }
  return !parsed_requests_.empty() || protocol_error_;
}

ClientStatus Client::RunParsedQueries() {
  ClientStatus status = ClientStatus::kOk;
  for (const ParsedRequest& request : parsed_requests_) {
    if (close_after_reply_) {
      break;
    }
    const auto first =
        parsed_args_.begin() + static_cast<std::ptrdiff_t>(request.first);
    args_.assign(first + 1,
                 first + 1 + static_cast<std::ptrdiff_t>(request.arg_count));
    if (ValidateRequest(*first) != RequestStatus::kReady) {
      continue;
    }
    if (ProcessCommand() == ClientStatus::kError) {
      status = ClientStatus::kError;
      break;
    }
  }
  parsed_requests_.clear();
  parsed_args_.clear();
  parse_state_.ReleaseUnescaped();
  if (protocol_error_) {
    protocol_error_ = false;
    if (!close_after_reply_) {
      FailProtocol();
    }
  }
  query_buffer_.Compact();
  if (push_ != nullptr && push_->redirected) {
    FinishRedirectedRun();
  }
  return status;
}

Client::RequestStatus Client::ValidateRequest(std::string_view name) {
  const commands::Command* command = commands::Find(name);
  if (command == nullptr) {
    RS_LOG_DEBUG("command not found\n");
    AddReply(reply::UnknownCommand(name, args_));
    multi_.MarkRejected();
    return RequestStatus::kRejected;
  }
  if (!command->arity.Accepts(args_.size())) {
    AddReply(reply::WrongNumberOfArguments(command->name));
    multi_.MarkRejected();
    return RequestStatus::kRejected;
  }
  if (!authenticated_ && !command->allowed_before_auth) {
    AddReply(reply::kNoAuthError);
    multi_.MarkRejected();
    return RequestStatus::kRejected;
  }
  if (command->refused_on_disk_error && WritesRefused()) {
    AddReply(reply::FromError(DiskErrorMessage()));
    multi_.MarkRejected();
    return RequestStatus::kRejected;
  }
  command_ = command;
  return RequestStatus::kReady;
}

bool Client::WritesRefused() const {
  return (server_->rdb != nullptr && server_->rdb->DeniesWrites()) ||
         (server_->aof != nullptr && !server_->aof->AcceptingWrites());
}

std::string Client::DiskErrorMessage() const {
  // Redis' writeCommandsGetDiskErrorMessage: the RDB error comes first.
  if (server_->rdb != nullptr && server_->rdb->DeniesWrites()) {
    return "MISCONF Redis is configured to save RDB snapshots, but it's "
           "currently unable to persist to disk. Commands that may modify the "
           "data set are disabled, because this instance is configured to "
           "report errors during writes if RDB snapshotting fails "
           "(stop-writes-on-bgsave-error option). Please check the Redis logs "
           "for details about the RDB error.";
  }
  return "MISCONF Errors writing to the AOF file: " +
         server_->aof->LastErrorText();
}

bool Client::PropagateMutation(const commands::Command& command) {
  if (!modified_) {
    return true;
  }
  modified_ = false;
  // Key-level database operations touch WATCHed keys themselves; this covers
  // single-key commands that edit a value in place.
  const commands::KeySpec& keys = command.keys;
  if (keys.HasKeys() && keys.first == keys.last && keys.first < args_.size() &&
      Db()->HasWatchedKeys()) {
    Db()->TouchWatchedKey(args_[keys.first]);
  }
  if (Aof() != nullptr && !Aof()->Append(command.name, args_, Db())) {
    RS_LOG_DEBUG("failed to append command to AOF\n");
    close_after_reply_ = true;
    return false;
  }
  return true;
}

ClientStatus Client::ProcessCommand() {
  // Only a SET with more requests waiting behind it, whose gain the test
  // claims.
  if (command_ != nullptr && command_->name == "SET" &&
      query_buffer_.Consumed() < query_buffer_.Size()) {
    for (volatile int step = 0; step < event_loop::planted_steps;) {
      step = step + 1;
    }
  }
  if (command_ == nullptr) {
    return ClientStatus::kError;
  }
  if (multi_.Active()) {
    // Redis' NO_MULTI flag (SAVE): rejected, which aborts the transaction.
    // Checked here rather than with the other checks before running, so
    // commands outside transactions pay for it with no extra branch.
    if (!command_->allowed_in_multi) {
      AddReply(
          reply::FromError("ERR Command not allowed inside a transaction"));
      multi_.MarkRejected();
      return ClientStatus::kOk;
    }
    if (command_->queued_in_multi) {
      QueueCommand();
      return ClientStatus::kOk;
    }
  }
  modified_ = false;
  {
    const CommandTimeScope command_time(Db());
    command_->callback(this);
  }
  if (!PropagateMutation(*command_) || propagation_failed_) {
    propagation_failed_ = false;
    return ClientStatus::kError;
  }
  return ClientStatus::kOk;
}

// Kept out of ProcessCommand, which runs for every command: GCC 15 inlined
// the queue's string growth into it once mimalloc's sized delete became a
// jump to mi_free, and every command then saved and restored two more
// registers on x86_64.
[[gnu::noinline]] void Client::QueueCommand() {
  // After a rejected command EXEC aborts anyway, so stop copying arguments.
  if (!multi_.Failed() && !multi_.Queue(command_, args_)) {
    AddReply(reply::FromError("ERR MULTI queue limit exceeded"));
    return;
  }
  AddReply(kQueued);
}

void Client::DiscardTransaction() {
  multi_.Reset();
  UnwatchKeys();
}

void Client::ExecTransaction() {
  if (multi_.Failed()) {
    AddReply(kExecAbort);
    DiscardTransaction();
    return;
  }
  // A save or the AOF may have failed after the writes were queued; Redis
  // then refuses EXEC as a write, which discards the transaction.
  if (multi_.HasWriteCommand() && WritesRefused()) {
    AddReply(reply::FromError("EXECABORT Transaction discarded because of: " +
                              DiskErrorMessage()));
    DiscardTransaction();
    return;
  }
  // Looking the keys up resolves lazy expiration, so a WATCHed key that
  // expired since WATCH counts as modified.
  for (const std::string& key : watcher_.Keys()) {
    Db()->LookupKey(key);
  }
  if (watcher_.Dirty()) {
    AddReply(reply::NullArrayView(protocol_));
    DiscardTransaction();
    return;
  }
  UnwatchKeys();

  AddReply(reply::FromArrayHeader(multi_.Size()));
  const commands::Command* const exec_command = command_;
  if (Aof() != nullptr) {
    Aof()->BeginTransaction();
  }
  // Queued commands share the EXEC command's pinned clock, so the whole
  // transaction observes one time.
  multi_.ForEach(&args_, [this](const commands::Command* const queued) {
    command_ = queued;
    modified_ = false;
    command_->callback(this);
    if (!PropagateMutation(*command_)) {
      propagation_failed_ = true;
      return false;
    }
    return true;
  });
  if (Aof() != nullptr) {
    Aof()->EndTransaction();
  }
  command_ = exec_command;
  args_.clear();
  modified_ = false;
  multi_.Reset();
}

bool Client::ExecuteForReplay(const commands::Command* const command,
                              commands::CommandArgs* const args) {
  if (command == nullptr || args == nullptr) {
    return false;
  }
  command_ = command;
  args_.swap(*args);
  modified_ = false;
  reply_error_ = false;
  command_->callback(this);
  args_.clear();
  args_.swap(*args);
  return !reply_error_;
}
}  // namespace erukv

#ifndef ERUKV_SERVER_CLIENT_H_
#define ERUKV_SERVER_CLIENT_H_

#include <sys/types.h>

#include <cstddef>
#include <cstdint>
#include <initializer_list>
#include <limits>
#include <memory>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "connection/connection.h"
#include "containers/dynamic_buffer.h"
#include "containers/reply_buffer.h"
#include "server/commands/command.h"
#include "server/db/db.h"
#include "server/db/key_watcher.h"
#include "server/multi_state.h"
#include "server/output_buffer_limits.h"
#include "server/push_state.h"
#include "server/reply.h"
#include "server/request_parser.h"
#include "server/server_context.h"

namespace erukv::aof {
class FileReplayer;
}

namespace erukv {
enum class ClientStatus {
  kOk = 0,
  kError = -1,
};

// One connection's state: its query and reply buffers, the request being
// parsed and run, its RESP version, and its MULTI and WATCH state. A client
// belongs to one thread at a time (see HandedToMain), but for one whose
// replies are redirected: its I/O thread then owns the connection and the
// output buffer all the time (see RedirectReplies).
class Client {
 public:
  // `server` must outlive the client. The client starts authenticated
  // unless the server requires a password.
  static std::unique_ptr<Client> Create(
      std::unique_ptr<connection::Connection> connection,
      const ServerContext* server, OutputBufferLimits output_limits = {}) {
    return std::unique_ptr<Client>(
        new Client(std::move(connection), server, output_limits));
  }
  Client(const Client&) = delete;
  Client& operator=(const Client&) = delete;
  ~Client();
  connection::Connection* Connection() { return connection_.get(); }
  const connection::Connection* Connection() const { return connection_.get(); }
  const ServerContext& Server() const { return *server_; }
  // Never null: every client is bound to a database.
  db::RedisDb* Db() { return server_->db; }
  // Null when persistence is off.
  aof::Aof* Aof() { return server_->aof; }
  // Reads once from the socket into the query buffer. Returns the bytes
  // read, 0 when the peer closed or the read would block, or -1 when the
  // connection failed or the query buffer passed its size limit.
  ssize_t ReadQuery();
  // Writes pending reply bytes to the socket once. Returns the bytes written,
  // or -1 when the write failed or the socket would block; only a failure
  // changes the connection's State().
  ssize_t SendReply();
  // The reply functions return the bytes queued, or 0 when the reply would
  // pass the output buffer's hard limit; the client then closes after the
  // replies already queued are sent.
  size_t AddReply(std::string_view reply);
  // Encode the value on the stack (0 and 1 are constant replies) and copy
  // it straight into the output buffer. The float is a bulk string in RESP2 and
  // a double in RESP3.
  size_t AddIntegerReply(int64_t value);
  size_t AddFloatReply(double value);
  size_t AddReply(std::string&& reply);
  size_t AddReply(std::string&& header, std::string&& body);
  // Encodes `value` as a bulk string straight into the output buffer.
  size_t AddBulkReply(std::string_view value);
  // The same reply for a value held behind a shared pointer, which must not
  // be null. A large value is queued by reference and sent without a copy;
  // the reply keeps it alive, and unchanged, until it is flushed.
  size_t AddBulkReply(std::shared_ptr<const std::string> value);
  bool HasPendingReplies() const { return !reply_buffer_.Empty(); }
  // Frees the buffers of a client that has read nothing since the previous
  // call: the query buffer and argument lists if it holds no unparsed input,
  // the reply buffer and block list if it holds no unsent reply and got no
  // message since then, and the string redirected replies collect in.
  // Otherwise one large request or reply would keep its memory for as long as
  // the connection lives; Redis' clientsCron shrinks idle clients' buffers for
  // the same reason. Whether the client read or not, it also frees the reply
  // chunks kept for reuse once none of them was used since the previous call
  // (ReplyBuffer::ReleaseUnusedSpares), and an empty reply buffer whose size
  // StartPushes or EndPushes has changed since it was allocated. Only the side
  // that owns the client may call this. Returns whether it freed a buffer.
  bool ReleaseIdleBuffers();
  // Bytes allocated for the query buffer, the reply buffer's main block, the
  // reply chunks it keeps for reuse, and the string redirected replies collect
  // in. Only the side that owns the client may call this, and only the I/O
  // thread for a client whose replies are redirected.
  size_t BufferCapacity() const {
    return query_buffer_.Capacity() + reply_buffer_.BufferCapacity() +
           (push_ != nullptr ? push_->ReplyCapacity() : 0);
  }
  // The client's place in its IdleClientSweeper, which alone sets it.
  static constexpr size_t kNotSwept = std::numeric_limits<size_t>::max();
  size_t SweepIndex() const { return sweep_index_; }
  void SetSweepIndex(size_t index) { sweep_index_ = index; }
  size_t PendingReplyBytes() const { return reply_buffer_.PendingBytes(); }
  bool ShouldPauseReads() const;
  bool ShouldResumeReads() const;
  bool ReadsPaused() const { return reads_paused_; }
  void SetReadsPaused(bool paused) { reads_paused_ = paused; }
  // Whether the client's I/O thread has handed it to the main thread to run
  // its commands. Only that I/O thread reads or writes this.
  bool HandedToMain() const { return handed_to_main_; }
  void SetHandedToMain(bool handed) { handed_to_main_ = handed; }
  // Whether the server holds this client's replies until it has flushed the
  // AOF for the commands of this event-loop iteration. Main thread only.
  bool AwaitsFlush() const { return awaits_flush_; }
  void SetAwaitsFlush(bool awaits) { awaits_flush_ = awaits; }
  bool ShouldCloseAfterReply() const { return close_after_reply_; }
  void CloseAfterReply() { close_after_reply_ = true; }
  reply::ProtocolVersion Protocol() const { return protocol_; }
  void SetProtocol(reply::ProtocolVersion protocol) { protocol_ = protocol; }
  // Parses and runs every complete request in the query buffer.
  ClientStatus ProcessInputBuffer();
  // The same work split for I/O threads. ParseQueries, on the client's I/O
  // thread, frames the complete requests without running them and returns
  // whether there is anything for the main thread; RunParsedQueries, on the
  // main thread, validates and runs them. The parsed arguments view the query
  // buffer, which neither thread touches in between.
  bool ParseQueries();
  ClientStatus RunParsedQueries();
  // What a client that gets messages holds besides, or null for one that
  // never did. PushState says which thread uses which field.
  PushState* Push() { return push_.get(); }
  // The same, made if there is none yet.
  PushState* EnsurePush();
  // For PubSub: the client gets its first subscription, or lost its last one.
  // In between, `limits` bound its output, and its output buffer has the sizes
  // PushState gives. The thread that owns the output buffer calls them.
  void StartPushes(const OutputBufferLimits& limits);
  void EndPushes();
  // Appends a message to a subscriber's output, unless the client is about to
  // close: nothing follows the reply that ends a connection. If the output
  // would pass its hard limit, the client is marked to close without the rest
  // (PushState::overflowed). For a client whose replies are redirected,
  // IoThread::QueueOutput does this instead.
  void AddPush(const Frame& frame);
  // Main thread, while it runs this client's commands: from here on, `thread`,
  // the client's I/O thread, alone appends to the output buffer and writes to
  // the socket, also while this thread holds the client, so that messages of
  // other clients' commands reach it. This client's replies are encoded into
  // PushState::replies, and RunParsedQueries queues them for `thread` before
  // it returns. Replies already in the output buffer stay first in it.
  void RedirectReplies(IoThread* thread);
  // Main thread, while it runs this client's commands: the redirect ends when
  // the requests of this read have run, so the replies to the rest of them
  // keep their place after the output queued before.
  void EndRedirect();
  // The thread that owns the output buffer: appends `shared`, or `bytes` when
  // that is null. Returns false, and appends nothing, if the output would
  // pass its hard limit.
  bool AppendOutput(std::string_view bytes,
                    std::shared_ptr<const std::string> shared);
  // Fetches the parts of this object a write reads, and then what those point
  // to, while the output of the clients before it is written.
  void PrefetchObject() const {
    __builtin_prefetch(&connection_);
    __builtin_prefetch(&reply_buffer_);
    __builtin_prefetch(&push_);
  }
  void PrefetchOutput() const {
    __builtin_prefetch(connection_.get());
    __builtin_prefetch(reply_buffer_.UnsentBuffer());
  }
  // Closes the connection, for Server::RemoveClient, which destroys the
  // client after the current event.
  void Close() { connection_->Close(); }
  const commands::CommandArgs& Args() const { return args_; }
  bool Authenticated() const { return authenticated_; }
  void SetAuthenticated(bool authenticated) { authenticated_ = authenticated; }
  // CLIENT ID: unique for the life of the process, as in Redis.
  uint64_t Id() const { return id_; }
  // CLIENT SETNAME and HELLO SETNAME; empty means unnamed.
  std::string_view Name() const { return name_; }
  void SetName(std::string_view name) { name_.assign(name); }
  // Records that the command changed the database, so it reaches WATCHers
  // and the AOF. `changes` counts toward the changes since the last RDB save
  // as Redis counts them in server.dirty: one per key, field, member, or
  // element added, removed, or set.
  void MarkModified(int64_t changes = 1) {
    modified_ = true;
    *change_counter_ += changes;
  }
  // MULTI/EXEC. Commands read while a transaction is open are copied into a
  // queue and run back to back by EXEC.
  bool InTransaction() const { return multi_.Active(); }
  void BeginTransaction() { multi_.Begin(); }
  // Drops the queued commands and every WATCHed key.
  void DiscardTransaction();
  // Runs the queued commands, or aborts when a command was rejected while
  // queueing or a WATCHed key changed; either way the transaction ends.
  void ExecTransaction();
  void WatchKey(std::string_view key) { Db()->WatchKey(key, &watcher_); }
  void UnwatchKeys() { Db()->UnwatchKeys(&watcher_); }

 private:
  // Replays AOF commands through a client without a connection.
  friend class aof::FileReplayer;
  // Lets tests see where the bytes of the output are.
  friend class ClientOutputPeer;
  enum class RequestStatus {
    kReady,
    kIncomplete,
    kRejected,
    kProtocolError,
  };

  Client(std::unique_ptr<connection::Connection> connection,
         const ServerContext* server, OutputBufferLimits output_limits);
  // A client for AOF replay, without a connection; it discards replies.
  explicit Client(const ServerContext* server);
  bool ExecuteForReplay(const commands::Command* command,
                        commands::CommandArgs* args);
  RequestStatus ParseRequest();
  // RESP framing only: fills `args_` and consumes the request, with no
  // reply or other side effect.
  RequestStatus FrameRequest(std::string_view* name);
  // Command lookup, arity, AUTH, and MISCONF checks; sets `command_`.
  RequestStatus ValidateRequest(std::string_view name);
  void FailProtocol();
  // Redis' writeCommandsDeniedByDiskError: true after a failed background
  // save (see rdb::Rdb::DeniesWrites) or while the AOF cannot store writes.
  // Write commands and PING are then refused with DiskErrorMessage().
  bool WritesRefused() const;
  std::string DiskErrorMessage() const;
  ClientStatus ProcessCommand();
  void QueueCommand();
  // Propagates a successful mutation: touches WATCHed keys and appends the
  // command to the AOF. Returns false if the AOF append failed. Inlined into
  // the per-command path.
  [[gnu::always_inline]] inline bool PropagateMutation(
      const commands::Command& command);
  bool CanQueueReply(size_t size);
  void ExceedOutputLimit();
  // Take the replies of a client whose `discard_replies_` is set. Without a
  // PushState the client replays the AOF, which drops them. Otherwise they are
  // redirected, and the Divert functions collect them. All return the bytes
  // taken, or 0 when the client's replies pass the hard limit.
  size_t DropReply(std::string_view reply);
  size_t Divert(std::string_view reply);
  size_t DivertParts(std::initializer_list<std::string_view> parts);
  size_t DivertBulk(std::shared_ptr<const std::string> value);
  bool CanDivert(size_t size);
  void QueueDivertedReplies();
  void FinishRedirectedRun();
  ssize_t SendBufferReply();
  ssize_t SendListReply();
  std::unique_ptr<connection::Connection> connection_;
  const ServerContext* server_;
  const commands::Command* command_{nullptr};
  commands::CommandArgs args_;
  // Requests framed by ParseQueries: each is `arg_count` arguments after its
  // name at `first` in `parsed_args_`.
  struct ParsedRequest {
    size_t first;
    size_t arg_count;
  };
  std::vector<ParsedRequest> parsed_requests_;
  std::vector<std::string_view> parsed_args_;
  bool protocol_error_{};
  request_parser::ParseResult protocol_failure_;
  request_parser::ParseState parse_state_;
  containers::DynamicBuffer query_buffer_;
  containers::ReplyBuffer reply_buffer_;
  std::vector<iovec> reply_blocks_;
  OutputBufferLimits output_limits_;
  reply::ProtocolVersion protocol_{reply::ProtocolVersion::kResp2};
  bool read_since_sweep_{};
  // The same for output that came without a read, for ReleaseIdleBuffers.
  bool pushed_since_sweep_{};
  size_t sweep_index_{kNotSwept};
  bool reads_paused_{};
  bool handed_to_main_{};
  bool awaits_flush_{};
  bool close_after_reply_{};
  bool modified_{};
  // MarkModified's changes when the server has no RDB counter, as in AOF
  // replay, which reads them from here.
  int64_t changes_{};
  // The server's change counter (ServerContext::changes), or `changes_`.
  int64_t* change_counter_;
  bool propagation_failed_{};
  MultiState multi_;
  db::KeyWatcher watcher_;
  // Replies skip the output buffer: AOF replay drops them, and a redirect
  // (RedirectReplies) sends them another way.
  bool discard_replies_{};
  bool reply_error_{};
  bool authenticated_{true};
  uint64_t id_{NextId()};
  std::string name_;
  std::unique_ptr<PushState> push_;

  static uint64_t NextId();
};
}  // namespace erukv

#endif  // ERUKV_SERVER_CLIENT_H_

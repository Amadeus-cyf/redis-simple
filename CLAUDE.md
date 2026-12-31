# CLAUDE.md

Guidance for AI coding agents working in this repository.

## Project Style

- Keep this a modern C++23 project. `.clang-format` stays at `c++20`:
  clang-format 23 also accepts `c++23` and formats this tree the same, but
  clang-format 21 and 22, the pre-PR check's fallbacks, reject that value.
- Follow Google C++ style and the checked-in `.clang-format`. `.clang-tidy`
  enables the `google-*` checks and Google naming: `kName` for constexpr,
  `const` static, and global constants (function-local `static const`
  included), and sized integer types (`int64_t`, `uint32_t`) instead of
  `long` or `unsigned int`, except where a system API defines the type.
- Prefer clear, simple modern C++ over legacy patterns. Use the standard
  library where it fits (`std::span`, `std::source_location`,
  `starts_with`/`ends_with`, `<bit>`, concepts, `std::ranges` algorithms
  with projections, `std::cmp_*` for mixed-sign comparisons), but avoid
  `std::format` and `std::print`, which need newer standard libraries than
  the minimum compilers in `README.md`. CI runs clang-tidy 23, which
  checks more of these than older local versions do.
- Keep naming consistent with nearby code. Name things with whole words, as
  Google style asks: `index`, `length`, `value`, `buffer`, `connection`, not
  `idx`, `len`, `val`, `buf`, `conn`. Universally known short names (`i`, `n`,
  `fd`, `it`) and Redis or POSIX terms (`backlen`, `iov_len`) are fine. In
  listpack code, `offset` is a byte position in the buffer, and `index` or
  `position` is an element's place in the list.
- Use `#define` header guards named `ERUKV_<PATH>_<FILE>_H_`, not
  `#pragma once`.
- Do not use exceptions. Report recoverable failures through return values
  (`bool`, `std::optional`, status enums, or `nullptr`), and guard
  programming errors with `RS_CHECK` / `utils::Unreachable()` from
  `utils/check.h`, which abort and stay enabled in release builds. Test them
  with `EXPECT_DEATH` in suites named `<Suite>DeathTest`, which the macOS leak
  check skips. The only `catch` blocks are where `std::thread` reports a
  failure to start, and the catch-all in each integration test's `main`,
  which turns an escaping standard-library exception into a failing exit
  code.
- Spell project includes from the repository root (`"server/db/db.h"`), and
  include GoogleTest as `<gtest/gtest.h>`.
- Keep objects with static storage duration trivially destructible. When one
  must hold a non-trivial type, leak it (`static T& t = *new T;`).
- Use `Create()` for owning factory functions and return `std::unique_ptr`
  instead of owning raw pointers.
- Prefer concise accessor names such as `Type()`, `Encoding()`, and
  `TotalBytes()` over Java-style `Get...` names for new or renamed APIs.
- Prefer `std::string_view` for read-only string inputs and visitor-style
  traversal for hot paths; keep vector-returning helpers for convenience APIs
  and tests, not command execution paths that can stream replies directly.
- Command handlers should read arguments through `CommandArgs`
  (`std::string_view`s into the client query buffer). Copy arguments only at an
  ownership boundary, such as storing a key/value in the DB or data structure.
- Keep request decoding incremental and zero-copy. Standard RESP arrays are the
  primary wire format; inline commands remain a compatibility path. Frame both
  as Redis' `processMultibulkBuffer` and `processInlineBuffer` do, with its
  limits and `Protocol error` messages. Inline requests and AOF manifest
  lines split with `utils::SplitArgs` (Redis' `sdssplitargs`); only quoted
  inline arguments are copied, into the client's `ParseState`, which
  releases them once the requests have run. Keep the parser's hot path
  inlined: inner helpers return small structs by value (status, error, and
  values together) instead of filling out-parameters, so their fields stay in
  registers; length lines of one or two digits skip the digit loop; and rare
  cases (slow length lines, inline requests, resuming a split request,
  growing the argument vector) stay in out-of-line functions.
- Parse numbers as Redis does: integer arguments with `utils::ToInt64`
  (`string2ll`), floats with `utils::ToDouble` (`string2d`), and score range
  bounds with `utils::ToRangeDouble` (`zslParseRange`). Format doubles with
  `utils::FormatFloat`, which prints them as Redis 8's `d2string` does.
- Keep protocol-sensitive replies based on the client's negotiated RESP
  version. Connections default to RESP2 and may switch through `HELLO`.
- Pass `CommandArgs` by const reference instead of copying its view vector.
  Move completed `std::string` replies into `Client::AddReply`; use the
  `std::string_view` overload only for borrowed reply data. Send a lone
  integer or score with `Client::AddIntegerReply` or `AddFloatReply`, which
  encode on the stack, and call `reply::ReserveBulkStrings` before encoding
  a collection whose element count, or a bound on it, is known.
- Add comments only when they clarify non-obvious behavior. When a comment
  names the Redis function or field the code follows, also say in plain
  words what it does, for readers who do not know Redis.
- Keep command handler declarations grouped in `server/commands/handlers.h`;
  avoid per-command headers unless a handler becomes a broader shared API.
  Implement handlers in one file per command family,
  `server/commands/<family>.cpp`, in the namespace of the same name
  (`commands::key`, `string`, `list`, `set`, `zset`, `hash`, `connection`,
  `transaction`, `persistence`, `info`); do not split a family into a file
  per command.
- Name directories and namespaces for what they hold, and keep the two the
  same: containers that know nothing about Redis live in `containers/`
  (`containers::`), and the Redis types built on them in `data_types/`
  (`data_types::Set`, `List`, `Hash`, `ZSet`). Files under `utils/` are named
  for their subject without repeating the directory (`utils/strings.h`,
  `utils/floats.h`, `utils/integers.h`, `utils/time.h`).
- Keep command names, arity, access mode, and key positions in the sorted
  metadata table in `server/commands/command.cpp`. Preserve its allocation-free,
  case-insensitive lookup path: `Find` hashes the name with branch-free case
  folding and probes a compile-time hash index built from the table, whose
  names must be upper-case letters only and at most 16 bytes.
- When adding or changing supported commands, update the README command
  coverage list and the relevant command-family integration test.
- Mark a libstdc++ call that clang must inline for speed with
  `RS_INLINE_LIBSTDCXX_CALLS` (`utils/inlining.h`), as the reply encoders'
  `resize_and_overwrite` calls are: clang 18 judged libstdc++'s too costly to
  inline and called it once per element, which cost collection replies a
  third more instructions than GCC's build. The macro goes on the statement
  that makes the call, since a library's definition cannot carry an
  attribute, and does nothing with libc++, where forcing the same calls made
  bulk string replies slower. Measure with the compiler and library in
  question before adding one.
  A helper this repository defines that must be inlined takes
  `[[gnu::always_inline]]` on its definition instead.
- Keep reply encoding helpers directly under `server/`, database state and
  Redis object wrappers under `server/db/`, the AOF under `server/aof/`, and
  RDB snapshots under `server/rdb/`.
- Keep production and command integration servers on the shared `Server::Run`
  lifecycle. Signal handlers may only update signal-safe state; cleanup belongs
  on the event-loop thread.
- `docs/design.md` explains how requests flow, threaded I/O, the AOF, and RDB
  snapshots.
  Read the relevant part before changing them, and update it with them.
- The AOF lives in `server/aof/` (see its file table in `docs/design.md`).
  Keep its logic aligned with the latest Redis release's `src/aof.c` (8.12 at
  the time of writing): manifest format and parsing, file naming and sequence
  numbers, startup, upgrade, loading, flushing, fsync errors, rewrite
  scheduling and limiting, and `INFO` fields. Document any deliberate
  difference in `server/aof/README.md` and `docs/design.md`; one exists where
  Redis can lose data, and `INFO` lacks `aof_cmd_duration`, which would need
  commands timed. Check interoperability with a `redis-server` when one is
  available: each must load the other's AOF directory, with the base file
  as RDB (`aof-use-rdb-preamble yes`, the default) and as commands. Detect a
  base's format by its content (`REDIS`), as Redis does, never by its name.
- RDB snapshots live in `server/rdb/` (see `docs/design.md`). Keep the file
  format and `SAVE` aligned with the latest Redis release's `src/rdb.c`:
  values in the RDB types Redis writes for each in-memory encoding, strings
  through `rdbSaveRawString`'s integer and LZF rules, the CRC64, and the
  temporary-file, rename, and directory-sync order. Write RDB version 11, the
  oldest that covers what is written, unless a new type needs more. Check
  interoperability with `scripts/check_rdb_interop.py`. Keep `BGSAVE`, save
  points, the save at shutdown, `stop-writes-on-bgsave-error`, and the `rdb_`
  `INFO` fields aligned with Redis' `src/rdb.c` too. `utils/crc64` folds
  with carry-less multiplies where the CPU has them and uses its tables
  elsewhere; a change to either keeps `Crc64Test` comparing both with the
  bitwise definition, and runs it on x86_64 as well as arm64 (on Apple
  silicon, an `x86_64` build under Rosetta covers PCLMULQDQ; the
  `pre-pr-check` skill has the commands).
- Both snapshot writers (the RDB writer and the AOF's command snapshot)
  sync as they go through `aof::IncrementalSync`, which follows Redis'
  `rioFileWrite`: on Linux `sync_file_range` starts each 4 MiB on its way
  and waits only for the 4 MiB before it, elsewhere it is an `fsync`, and
  on Linux and FreeBSD, where Redis has `posix_fadvise`, the file's written
  pages are dropped from the page cache (not for the save at shutdown, which
  the next start reads). Those calls are optional
  members of `aof::FileOps` that default to "not available" (the page
  cache drop to doing nothing), so a test's
  file operations keep the `fsync` path unless they override them.
- Only one child runs at a time, as in Redis: `Aof::Cron` and `Rdb::Cron`
  take `may_fork`, false while the other side's child runs, and
  `BGREWRITEAOF` and `BGSAVE` schedule or refuse as Redis' commands do.
- Pass Redis' change count to `Client::MarkModified(changes)`: what the
  command adds to `server.dirty` (one per key set or deleted, member or field
  pair given, element pushed, popped, or trimmed). It drives the save points
  and `rdb_changes_since_last_save`. Write commands, and `PING`, are refused
  with `MISCONF` through the command table's `refused_on_disk_error`.
- `Listpack` and `Intset` keep Redis' byte format in memory (little-endian
  headers, lengths, and integers, and Redis' backlen layout), since RDB files
  store them as they are; their tests compare bytes with vectors Redis
  produced. Keep any change to their encoding byte-identical to Redis'.
- `Listpack` and `Intset` have no `realloc`, so each rounds its allocation
  up to a whole allocator size class (`utils::AllocationSizeClass`,
  mimalloc's bins); the rounding costs no memory under mimalloc. `Intset`
  allocates again only when its contents leave the class. `Listpack` grows
  to the class of its new size, never further, so spare capacity is only
  what the allocator reserves anyway (past the largest class, 64 KiB, it
  grows by half), and it shrinks when a quarter full. A new buffer is not
  zero-filled, and the bytes before and after the edit are copied straight
  to their final offsets. A pair (member
  and score, field and value) goes in with one `BatchInsert` or `BatchAppend`,
  never two inserts.
- The RDB loader never trusts the file: it checks every length against the
  bytes left before allocating, validates encoded listpacks and intsets with
  `containers::ListpackReader` and the intset checks, and rejects duplicates and
  NaN scores. Before validating a listpack it widens the one-byte-shorter
  backlens Redis 8.8 to 8.10 and earlier builds of this server wrote
  (`containers::WidenCompactBacklens`), in every RDB version. Like Redis, it
  keeps a set, hash, or sorted set listpack's bytes
  (`CreateFromListpack`), but only after one pass proves it is valid, fits
  this server's limits, holds sorted set pairs in order, and encodes each
  element as `Listpack` would. It keeps an intset's values the same way
  (`Intset::CreateFromRedisBlob`), once the blob's width, its length, and
  the ascending order of its values are checked. Anything else is rebuilt
  through the data types. Values over the listpack limits start in their
  large encoding, sized for their count (`CreateForSize`), as Redis' rdbLoad
  does. Keep new types on that path. A count used only to pre-size
  (`RESIZEDB`) is capped by the bytes left too (`Loader::ReserveKeys`); cap
  any new pre-size hint the same way.
- Write skiplist sorted sets to RDB from the greatest member down
  (`ForEachSkiplistEntryDescending`), as Redis does, so loading inserts at
  the skiplist's head.
- Keep AOF propagation at the successful command-mutation boundary. Preserve
  command order, encode relative TTLs as absolute `PEXPIREAT` records, and do
  not copy argument payloads beyond the owned persistence record.
- `Aof::Append` only encodes into the buffer. `Server::BeforeSleep` calls
  `Aof::Flush` once per event-loop iteration, for every client that ran
  commands in it, before the main thread's own clients get their replies (a
  group commit, as Redis' `beforeSleep` does): the read handler calls
  `Server::HoldReplies`, and a write callback skips a client that
  `AwaitsFlush()`. Clients an I/O thread handed over return to it only after
  the flush under `always`; under `everysec` and `no` they return as their
  commands run, so their replies can leave before the write, as in Redis 8
  (`Server::RepliesWaitForAof`). When the flush fails under `always`,
  the held replies are dropped, never sent;
  call `Flush` before arming test failures that depend on file-write order.
  Only `always` stops the server on a write or fsync error, through `Flush`
  returning false. `BGREWRITEAOF` inside `EXEC` is scheduled for `Aof::Cron`,
  so `Flush` never runs inside a transaction.
- Reply from `Server::BeforeSleep` in the iteration that processed the
  client's input, without waiting for a writable event; install a write
  callback only while output remains unsent. Read once per readable event,
  into all the room the query buffer has, as Redis does: an empty buffer
  keeps up to 64 KiB between requests (`DynamicBuffer::Compact`), so a
  request that fits arrives in one read. A bulk argument of 32 KiB or more
  is read into exactly the room it still needs, plus 16 KiB when more
  arguments follow it (`ReadRoom`), as Redis reads one: rounding that up
  doubles the buffer and copies the argument to read its last bytes. Redis
  keeps a buffer of any size after a large argument, but under mimalloc one
  past 64 KiB costs a span of 64 KiB slices per client until the idle sweep,
  so a larger buffer is freed once it is empty.
- An idle client keeps no buffers: `IdleClientSweeper` calls
  `Client::ReleaseIdleBuffers` on each client once a second, from the server
  cron without threaded I/O and otherwise from the client's I/O thread,
  which skips clients handed to the main thread. Give new per-client
  buffers that grow with a request or reply a release there, and keep
  `DynamicBuffer` and `ReplyBuffer` usable after `Release()` and
  `ReleaseBuffer()`.
- `ReplyBuffer` keeps at most two sent default-sized chunks
  (`kMaxSpareChunks`) for the copied replies that next overflow its main
  buffer, never the chunk that follows a moved or shared reply nor a larger
  one. It counts them in `BufferCapacity()` and frees them in
  `ReleaseBuffer()` and in `ReleaseUnusedSpares()`, which the idle sweep
  calls on every visit, to a client that read or not, and which frees them
  unless one was used since the previous visit. `TakeChunk` and `PopFront`
  link chunks with `LinkInto`, a swap, not a move-assignment. Why, and what
  it costs: `docs/design.md`.
- Threaded I/O (`--io-threads` above 1) works like Redis 8; see
  `docs/design.md`. Keep commands, the database, and the AOF on the main
  thread, and I/O threads to the client's socket, buffers, and parser. A
  client belongs to one side at a time, and is handed over only after the
  current loop iteration. A handoff wakes the other side only while it
  sleeps: each side takes its queue before polling and, if it found
  nothing, clears its running flag and takes the queue again
  (`RunningFlag::SleepAndTake`, from `IoThread::BeforeSleep` and
  `Server::BeforeSleep`). Keep that second look on every path to a poll
  that waits, or a batch sent in between waits for a timer. Connections
  close on their I/O thread; the main thread only frees them. Stop the I/O
  threads before freeing clients at shutdown, and pause them
  (`Server::PauseIoThreads`) around anything that must not race their
  allocations, such as `fork`. Run the threaded integration variants
  (`*_io_threads`) and the `thread-sanitizer` preset's suite after changing
  this path; CI runs that suite too.
- The one exception to a client's single side is a client whose replies are
  redirected (`Client::RedirectReplies`), as a pub/sub subscriber's are to
  be: its I/O thread owns the socket and the output buffer also while the
  main thread runs its commands. The main thread then never touches either,
  nor calls what reads them (`PendingReplyBytes`, `HasPendingReplies`). It
  sends all output through `IoThread::QueueOutput` and `QueueReply`, in
  order, and the I/O thread reads fields of the main thread
  (`ShouldCloseAfterReply`, `PushState::redirected`) only once it has the
  client back. `PushState` (`server/push_state.h`) lists each side's fields.
  Free such a client only after `IoThread::QueueRelease` has brought it
  back, since entries may still name it, and call `SendOutput` only where
  its replies could leave too (with `appendfsync always`, after the flush).
  The I/O thread writes to clients through its `OutputList`, at most 128 or
  4 MiB an iteration, and never tries a socket that has a write callback:
  the last write filled it.
- `PubSub` (`server/pubsub.h`) alone adds to and removes from a channel's
  `Subscribers` and a client's `PushState::channels`, which mirror each other.
  A client leaves through `PubSub::RemoveClient` before it is freed. Publishing
  never removes a client: one over its limit, or about to close, is marked and
  still counted, as in Redis. Encode a message once for each protocol version
  (`MessageFrames`), not for each client.
- Commands reach server-wide state (the database, the AOF, the password, the
  I/O threads) through `Client::Server()`, the `ServerContext` the server
  owns. Add server-wide state there, not to `Client`.
- Rely on the command table for arity in handlers, and use
  `server/commands/lookup.h` for typed lookups instead of re-checking the
  object type and null database in each command.
- Prefer `Dict::FindOrInsert` for upserts so a key is hashed once and copied
  only when it is new.
- A string-keyed `Dict` stores each key's bytes in its entry, as Redis embeds
  keys, so a key has no allocation or `std::string` of its own. Keys are
  read back as `std::string_view` (`Dict::KeyView`), valid until the entry
  is deleted; take them that way in visitors, and insert by view
  (`FindOrInsert`) instead of building a `std::string` first. Entries keep
  the low 32 bits of the hash and a 32-bit key length, so every hash a
  `Dict` computes, and `HashedKey`'s, is truncated to 32 bits; keys stay
  within 512 MiB (the request parser's and the RDB loader's limit).
- Dict-encoded hashes store field values as `containers::CompactString`:
  16 bytes, up to 15 bytes inline and longer values in one heap block of
  exactly their length. Read them with `View()` and replace them with
  `Assign()`, which accepts a view of the string's own bytes.
- `RedisDb` operations hash their key once as a `containers::HashedKey` and
  pass it to the keyspace and WATCH dicts, which share the seeded string
  hash. Keep operations that touch both on that path instead of looking the
  key up by `std::string_view` in each.
- A key's expiration time is stored in its object's header word
  (`RedisObject::Expire()`, 0 for none), as Redis 8 keeps it in the
  kvobj, so finding a key also finds its TTL. Do not add a second lookup for
  it. `RedisDb::expires_` is only an index of the entries that have a TTL,
  for active expiration to sample: a `containers::HandleSet` of
  `Dict::EntryRef`s, one 8-byte slot per member in a table kept at most
  three-quarters full, and no allocation per key. An entry is in it exactly
  while its object's `Expire()` is not 0, so change a TTL only through
  `RedisDb::SetExpire` and `RemoveExpire`, and read one to report it
  through `RedisDb::ExpireOf`: the header has 61 bits for the time, and a
  later one (`PEXPIREAT` accepts any `int64_t`) is held as
  `RedisObject::kMaxExpire` with the exact value in `RedisDb::far_expires_`.
  Take an entry out of the index before it is deleted or extracted
  (`Dict::DeleteWith` hands the entry over just before freeing it). A key
  found through the index is deleted through `DeleteStoredKey`, which
  touches watchers before freeing the entry that holds its name.
- Active expiration is `ActiveExpire` (`server/active_expire.h`), owned by
  `Server`: the slow cycle runs from `ServerCron`, the fast one from the
  loop's before-sleep hook (`Server::BeforeSleep`, before the AOF flush, so
  the deletions it logs share that flush). Its constants follow
  Redis' `activeExpireCycle`; test it with an injected `ActiveExpire::Clock`,
  not with sleeps. The before-sleep hook runs on every loop iteration, so
  whatever is installed there must return quickly when it has nothing to do.
- String-keyed `Dict`s hash with process-seeded SipHash-1-2
  (`utils/siphash.h`), as Redis does, to resist hash flooding. Do not depend
  on iteration or `SCAN` order in tests; it changes between runs.
- `SCAN`, `HSCAN`, `SSCAN`, and `ZSCAN` share `server/commands/scan_options.h`
  (cursor and option parsing in Redis' order, and the reply) and step through
  hash tables with `Dict::ScanStep`, which follows Redis' scanGenericCommand:
  each step visits buckets until it has seen `COUNT` elements or ten times
  `COUNT` buckets. Collections in a compact encoding are returned whole with
  cursor 0, as Redis does. Keep collection encoding limits at Redis 8's
  defaults (hashes 512 entries; sets and sorted sets 128; integer sets 512;
  elements 64 bytes), since they decide reply order.
- `Skiplist` stores keys by value, orders them with a three-way comparison,
  and searches by any probe type its comparator can compare a key against. A
  lookup probe must identify at most one key; a range-bound probe may match
  many. The sorted-set skiplist searches score ranges by a bare `double`
  bound and members by a `(score, string_view)` probe; do not reintroduce
  sentinel entries, member copies for lookups, or min/max member tracking.
  Each member's name is stored once, in the member dict's entry: skiplist
  entries hold a score and an 8-byte `Dict::EntryRef` to that entry
  (`FindOrInsertEntry` returns it), so a member leaves the skiplist before
  its dict entry is freed. `ZSetSkiplist::Delete` does both with one dict
  lookup, as Redis' `zsetDel` does: `Dict::DeleteWith` finds the entry and
  its callback removes the skiplist entry.
  Change stored keys through `Skiplist::Update`, which repositions them.
  A node and its levels are one allocation, the levels above the first
  following the node as the `level[]` array does in Redis'
  `zskiplistNode`; create and free nodes
  through `Node::Create` and `Node::Destroy`. Level 0 is the node's `next`
  pointer and stores no span, since a step there always spans one node; read
  links through `Node::Next` and `Node::Span`, which cover every level. A
  node does not store its level count: `Link` is passed it and `Unlink`
  returns it. Both savings matter because mimalloc's size classes up to 64 bytes
  are 16 bytes apart, so a sorted-set node is 32 bytes plus 16 per extra level;
  do not add a field to `Node` without measuring.
- Sorted-set range commands (`ZRANGE` and its older forms) encode replies
  from `ZSet::ForEachInRankRange`, `ForEachInScoreRange`, and
  `ForEachInLexRange`, which visit members where they are stored. They are
  templates: the skiplist encoding, which holds the large sets, calls the
  visitor directly (`ZSetSkiplist::VisitRankRange` and its siblings), since
  a `std::function` call per member measurably slows a 1,000-member range;
  the listpack encoding goes through the virtual interface. The
  vector-returning `RangeByRank`, `RangeByScore`, and `RangeByLex` copy
  entries and are for tests and tools. Do not bring back a result cache
  inside the storage: a listpack sorted set must stay as small after a range
  read as before it. In the skiplist a `LIMIT` offset of 10 or more is
  reached by rank, as Redis' `zslNthInRange` reaches it
  (`Skiplist::NodeAfter` and `NodeBefore`); a smaller one is stepped over.
  Do not go back to visiting every member an offset skips.
- `Listpack::ForEach`, `ForEachReverse`, and `ForEachPair` decode each
  element once through `DecodeEntry`, which yields its value and the next
  offset together. Prefer them over `Get` plus `Next` loops on read paths.
  Listpack sorted sets read integer-encoded scores directly instead of
  formatting and reparsing them.
- Keep `Quicklist` aligned with Redis' quicklist: each node caches its
  element count, so index seeks walk nodes from the closer end (`Locate`)
  without reading their bytes; an `LSET` that overflows its node splits only
  that node; splitting and merging nodes move the encoded bytes
  (`Listpack::SplitOff`, `AppendEntries`) instead of encoding each element
  again; and `List` converts back to a listpack after pops, `LSET`, `LREM`,
  and `LTRIM` once one node holds at most half the size limit.
  One deliberate difference: after pops, `LSET`, `LREM`, and `LTRIM`,
  `Quicklist` merges neighboring nodes that fit together, where Redis leaves
  them. This server is I/O bound, so fewer, fuller nodes are worth the merge
  cost; keep the merges. Try them only for the nodes the operation changed
  and their neighbors, never for the whole list: an `LREM` with a count
  reads no node past its last match.
- Canonical integer strings are stored as `int64_t`, and other values of at
  most `EmbeddedString::kCapacity` bytes (39 with libstdc++) inside the
  `RedisObject`, like Redis' embstr, so they need no allocation of their own.
  Read string objects through `RedisObject::String()` (a `StringValue` view)
  or `Int()`, and call `MutableString()` only to edit bytes in place, since it
  converts the value back to raw form. Create objects from borrowed bytes with
  `CreateWithStringCopy`, which embeds without a temporary `std::string`.
- `RedisObject` is a hand-written tagged union, not a `std::variant`: the
  value's bytes, then one header word with a 3-bit encoding tag and the
  key's expiration time, where a variant spent a whole word on its index.
  It must stay `sizeof(EmbeddedString) + 8`; a new encoding gets a `Tag`
  and a case in `VisitValue`, and has to fit in the value's bytes. The eight
  encodings use every value of the tag, so one more also needs a fourth tag
  bit, taken from the expiration time.
- Each key's `RedisObject` lives inside its keyspace entry
  (`Dict<std::string, RedisObject>`) and holds the key's expiration time, as
  Redis 8 keeps a key, its value, and its TTL in one block, so a key is one
  allocation. Storing a value move-assigns the object into the entry, which
  replaces the value and keeps the entry's expiration time, so never keep a
  pointer into the object handed to a setter. A command that looks a key up
  and then creates or overwrites it uses `RedisDb::FindOrCreateKey` (or
  `LookupOrCreateTyped` in `server/commands/lookup.h`), which hashes the key
  and probes the keyspace once for both, and stores a string through the
  returned `KeySlot` with `SetStringAt`. A created key holds an empty string
  until the command stores its value, so nothing may return in between. Use
  `FindKeyForWrite` when a missing key must stay missing (`SET ... XX`).
  `RENAME` moves the object into the new key's entry.
- Store whole string values through `RedisDb::SetStringKey`, which overwrites
  an existing string object in place with `RedisObject::AssignString` instead
  of allocating a new object. `AssignString` applies the same encoding rules
  as `CreateWithString`, overwrites embedded values in place, reuses a small
  or well-filled raw buffer, and releases a buffer much larger than the new
  value. It accepts a value that views the object's own bytes.
- A string value of at least `RedisObject::kMinSharedStringBytes` (16 KiB) is
  held through a `std::shared_ptr`, so `GET` queues a reference to it
  (`Client::AddBulkReply(std::shared_ptr<const std::string>)`) instead of
  copying it into the reply buffer. A queued reply keeps the bytes alive and
  unchanged: never write through a buffer another holder shares.
  `AssignString` and `MutableString()` already allocate a new buffer in that
  case. Only the main thread may take a reference
  (`RedisObject::SharedStringBytes()`); I/O threads only release them, and
  move one that comes through `IoThread::QueueReply`.
- Only commands marked `AllowBeforeAuth` in the command table (`AUTH`,
  `HELLO`, and `QUIT`, as in Redis) run before a client authenticates when
  `--requirepass` is set.
- Inside `MULTI`, every command is queued unless the command table marks it
  `RunsImmediatelyInMulti` (`EXEC`, `DISCARD`, `MULTI`, `WATCH`, `QUIT`).
  Queued arguments are copied once into the client's `MultiState`, the
  ownership boundary for arguments that outlive a read. `EXEC` runs the queue
  under the `EXEC` command's pinned clock. The queue grows geometrically (do
  not reserve the exact size per command), and `MultiState::Reset` frees a
  queue that allocated more than 64 KiB so one large transaction does not
  stay allocated for the rest of the connection.
- `UNLINK` frees a value of more than 64 elements, and `FLUSHDB` a keyspace
  of more than 4,096 keys, on the main thread in steps:
  `RedisDb::FreeLazily` runs 10 ms per cron tick through `Dict::ClearSome`,
  `Skiplist::ClearSome`, and the collections' `ClearSome`. Do not move
  that to a background thread, as Redis' lazyfree does: mimalloc keeps
  memory another thread frees until the thread that allocated it collects,
  and collecting costs about as much as freeing, so the server either keeps
  the memory or stalls anyway.
- Read the time in commands through `RedisDb::Now()`, never the system clock
  directly: it is pinned per command (and per `EXEC`), as Redis'
  `commandTimeSnapshot` is, and read lazily, so commands that touch no TTL
  never read the clock.
- `WATCH` invalidation lives in `RedisDb`: its key-level mutations (set,
  delete, unlink, expire, persist, rename, flush, and expiration) touch watched
  keys. Commands that edit a value in place are covered by `Client`, which
  touches a single-key command's key after it calls `MarkModified()`. Keep new
  key-level `RedisDb` mutations touching watchers, and keep
  `TouchWatchedKey` a single branch when nothing is watched.
- Wrap an `EXEC`'s AOF records with `Aof::BeginTransaction` and
  `Aof::EndTransaction`. Replay applies a `MULTI` block only at its `EXEC` and
  truncates a block cut off at the end of the file.
- Change the AOF's base and retired files only through a new manifest,
  replaced in `PersistManifest`'s order (temporary file, sync, rename,
  directory sync), and keep the previous manifest and files until the new one
  is durable. Delete history files only after that, on the background file thread.
  Keep failed rewrites observable through `INFO persistence` without
  disabling a still-healthy AOF.
- No thread may allocate or free memory during a `fork` (the AOF rewrite's
  or `BGSAVE`'s). Pause any new thread that touches the heap through the
  server's fork hooks, which both share, as the I/O threads are.
  `BackgroundJobs` must not allocate, free, or log on its threads; reserve
  what a job needs on the thread that queues it. Keep the
  children free of locks and logging. Before anything can fork, wait until
  each new thread runs its own code, as `BackgroundJobs::Start` does: one
  still starting up can hold libc++abi's guard mutex on OpenBSD, and the
  child then hangs at its first function-local static.
- `BackgroundJobs` keeps one thread and queue per job class, as Redis'
  `bio.c` does: syncs on the sync thread, closes and deletions on the file
  thread. Do not put a job that can be slow on the sync thread, and call
  `close` and `unlink` there through `FileOps` so tests can slow them down.
  Delete a file that can be large (a stopped save's temporary file, AOF
  history) through `QueueDeletion`, not inline on the main thread.
- `Dict` follows a process-wide resize policy (`SetDictResizePolicy`), as
  Redis' `dict_can_resize` does, so tables do not move entries across
  memory a child shares: the fork hooks forbid resizing in the child and set
  "avoid" in the parent, and the server cron restores it once no child
  runs. Keep new forks on those hooks.
- Commands advance a rehash one bucket per operation. The server cron
  finishes it on an idle server: `RedisDb::RehashIncrementally` runs 1 ms
  per tick (`Dict::RehashSome`), as Redis' `incrementallyRehash` does, and
  retries a shrink held back by the resize policy. It is skipped while a
  child runs; keep table upkeep added to the cron behind that check.
- Keep rewrite snapshots visitor-based, and bound snapshot memory and replay
  command sizes together (`Limits`): split large strings into replay-safe
  commands and batch collections by encoded bytes, not only element count.
- Replay the base, then the incremental files in manifest order; a listed
  file that is missing is fatal, and only the last file may end in a torn
  record. Accept `SELECT 0` and `#` annotations, as Redis writes them.
  Restarts keep appending to the last incremental file; only a rewrite starts
  a new one.

## Build And Test

Use CMake presets:

```sh
cmake --preset debug
cmake --build --preset debug
```

Run unit and integration tests separately:

```sh
ctest --preset debug -L unit --output-on-failure
ctest --preset debug -L integration --output-on-failure
```

When changing behavior shared with Redis, run the following against the
latest stable Redis release, as the `redis-differential-check` skill
describes (the last two check that each server loads the other's AOF
directory and RDB file). `scripts/build_latest_redis.sh` builds that release
without installing it, and CI's compatibility job runs the same checks with
it:

```sh
PATH="$(scripts/build_latest_redis.sh build/reference-redis):${PATH}"
scripts/run_redis_compatibility_check.sh build/debug/erukv
scripts/compare_with_redis.py build/debug/erukv
scripts/compare_side_effects.py build/debug/erukv
scripts/check_aof_interop.sh build/debug/erukv
scripts/check_rdb_interop.py build/debug/erukv
```

`compare_with_redis.py` compares every supported command's replies, edge
cases and random operations included; add cases when adding commands or
options. `compare_side_effects.py` compares what replies do not show: each
command's change count, whether it fails another client's `WATCH`, and the
keyspace left behind; add a case for every new write command, including ones
that change nothing and ones that fail on a missing or wrong-type key. `check_rdb_interop.py` checks that each server loads the other's RDB
file.

Run release and sanitizer checks after changes to ownership, memory layout,
assertions, or low-level data structures:

```sh
cmake --preset release
cmake --build --preset release
ctest --preset release --output-on-failure
cmake --preset sanitizer
cmake --build --preset sanitizer
ctest --preset sanitizer --output-on-failure
scripts/run_leak_check.sh
```

Run the whole suite under ThreadSanitizer after changes to threads, the
AOF's background work or `fork`, or anything they share with the main
thread. Run it serially, as CI does: parallel runs have not been checked
under it.

```sh
cmake --preset thread-sanitizer
cmake --build --preset thread-sanitizer
ctest --preset thread-sanitizer --output-on-failure
```

The integration runners stop the server with `SIGTERM` and fail when it exits
nonzero, so sanitizer reports from the server (ThreadSanitizer races and
LeakSanitizer leaks, reported at exit) fail the test. Keep graceful shutdown
exiting 0. The runners say on stderr how a stopped server exited
(`report_server_exit`) and which client failed (`run_client`), and a client
that cannot connect logs why as a warning, so check those lines first when
an integration test fails with only the server's log.

Build and run the bounded Clang libFuzzer smoke tests after changes to request
parsing, Redis data types, core containers, buffers, expiration, persistence,
or event-loop behavior:

```sh
cmake --preset fuzz
cmake --build --preset fuzz --target erukv_fuzzers
ctest --preset fuzz -L fuzz --output-on-failure
```

On macOS, configure the fuzz preset with Homebrew LLVM on `PATH`; Apple Clang
does not include the libFuzzer runtime. On Linux, configure it with the Clang
CI uses: `PATH="$(scripts/install_llvm.sh build/llvm):${PATH}" cmake --preset
fuzz`.

The leak-check script uses Apple `leaks` for the macOS unit-test binary and
explicit LeakSanitizer options for the complete Linux sanitizer test suite.
Forked children stall `leaks`, so the macOS run skips death tests,
`AofTest`, whose rewrites fork, `RdbBackgroundSaveTest`, and
`BackgroundJobsForkTest`, which forks right after its threads start; keep
other forking tests out of it the same way.

Use Docker for a local Linux build and test check from macOS:

```sh
scripts/run_linux_docker_check.sh
```

The helper prepares its cached Ubuntu toolchain without mounting the
repository. Its build and test container has networking disabled and mounts the
repository read-only. It builds with one job per CPU.

For the `sanitizer` preset in such a container on an arm64 host (Apple
silicon), set `ASAN_OPTIONS=detect_stack_use_after_return=0`. Ubuntu 24.04's
GCC 13 on arm64 never frees a function's fake stack frame when it returns, so
once the fake stack fills, every call scans all of it: `FloatsTest` took over
400 s there against 6 s in CI, and tests with timeouts fail. CI's GCC 15
keeps the check on both x86_64 and arm64, where `FloatsTest` takes 6 s.

Before committing, run the relevant build and tests.

## Test Layout

- Unit tests stay colocated with implementation files as `*_test.cpp`.
- Register unit tests in CTest by GoogleTest suite through
  `erukv_add_gtest_suite`, so failures identify the affected suite while
  preserving same-suite fixture behavior. ctest and CI skip a suite that is
  not registered; the `pre-pr-check` skill has a command that lists them.
- Every CTest entry times out after 300 s unless it sets its own `TIMEOUT`
  (the end of `CMakeLists.txt`), so a hang fails as the test that hung
  instead of holding its CI job until the job's limit.
- A test that holds the server in an injected write or sync must release
  every hold in `TearDown`, including one armed for the next call, as
  `ServerTest`'s `GatedFileOps::ReleaseAll` does. A failed `ASSERT_*` returns
  before the test releases it, and the server's next write or sync, such as
  the AOF's at shutdown, would then wait forever, and the test with it.
  When the held object is a local of the test, `TearDown` runs too late:
  the local's destructor, which waits for the held job, runs first. Release
  through a guard declared after the object instead, as
  `BackgroundJobsTest`'s `SlowFileOps::Hold` returns one.
- A test never calls a blocking `connect()`: one can sleep forever on
  OpenBSD 8.0 after its handshake has ended, refused or connected.
  `tcp::TcpBindAndConnect` always connects without blocking (`TcpTest`
  checks that its socket is nonblocking), and a test then waits with
  `poll()`, which reads the socket's state when it starts. `TcpTest` and
  both sides of `integration/tcp/` wait in short `poll()` steps
  (`tcp/tcp_test_util.h`'s `BecomesReady`) to connect, accept, and read, so
  a missed wakeup costs one step. `ServerTest`'s `TestClient`, against a
  server that may not be listening yet, reads its connecting socket's state
  in short steps, gives up on an attempt that has not connected in a
  second, and tries again; its reads then wait once, for up to 10 s,
  through `SO_RCVTIMEO`. `cli::RedisCli`, which the other integration
  clients use, polls once to connect, for at most a second, and whenever a
  read or write must wait, for at most 10 s: on a slow runner the server's
  main thread can wait on the disk or `fork` for over a second (a rewrite's
  manifest syncs, `SAVE`), as Redis' does. A missed wakeup in those last
  two fails the test rather than hanging it.
- In tests, compare a time with one read of the clock: pin it
  (`RedisDb::PinCommandTime`) or allow a tolerance. Sanitizer builds in CI
  are slow enough that two reads can differ.
- Integration tests live under `integration/`. Helpers more than one of
  them needs (`Case`, `ExpectReply`, `NonEmptyLines`, `ScanAll`) live in
  `integration/client_helpers.h`; add shared ones there instead of copying
  them into each test.
- Stateful libFuzzer fuzzers live under `fuzz/`, compare operations against
  simple reference models where practical, and use bounded CTest smoke runs
  for CI.
- Current integration coverage should stay focused:
  - `integration/commands/`
  - `integration/aof_client_test.cpp`
  - `integration/rdb_client_test.cpp`
  - `integration/io_threads_client_test.cpp`
  - `integration/tcp/`
  - `integration/pubsub_load_test.cpp`, which tests the pub/sub load program
    and not the server, against a stand-in that loses messages
- Keep server option and graceful shutdown coverage in the lifecycle integration
  test rather than introducing a separate command-test server implementation.
- Keep `SAVE`, `BGSAVE`, `LASTSAVE`, save points, the save at shutdown,
  `MISCONF` after a failed save, loading at restart, the RDB options, and
  refusing a damaged file in the dedicated RDB integration test.
- Servers save an RDB file at shutdown and load it at startup by default, as
  Redis does, so test runners give each server its own `--dir`, and
  benchmark scripts pass `--save ""`.
- Keep AOF restart, manual and automatic rewrite compaction, shutdown flush,
  expiration, and cross-data-type recovery in the dedicated AOF integration
  test. Use injected file operations for deterministic write, sync, rename, and
  directory-sync failure unit tests.
- Keep command-family integration tests split by area, including key, string,
  set, list, zset, hash, connection, and transaction commands.
- Register integration command tests as separate CTest entries by command
  family, so failures identify the affected area without log digging.
- Keep exact ordering assertions for ordered command results such as sorted-set
  ranges; do not sort actual output in compatibility tests.
- Project runner scripts live under `scripts/`.
- Do not add manual log-inspection tests. Tests should assert behavior and
  return nonzero on failure.

## Project Management

- Run clang-format 23 on changed C/C++ files before committing or pushing. The
  format script rejects other major versions to keep local and CI output equal.
  CI takes clang-format, clang-tidy, and the fuzzers' clang from the LLVM
  release `scripts/install_llvm.sh` pins (23.1.8); on Linux,
  `scripts/install_llvm.sh build/llvm` installs the same tools, which the
  format and clang-tidy scripts look for first, and on macOS
  `brew install llvm` does.
- Use `scripts/format.sh --check` and `scripts/run_clang_tidy.sh` for local
  quality checks; clang-tidy warnings are treated as errors.
- Never put required side effects inside `assert`; release builds must preserve
  behavior when assertions are disabled.
- Always update relevant docs, including the READMEs and this `CLAUDE.md`,
  when changing build, test, workflow, or project conventions. The root
  `README.md` stays short: requirements, build, run, the command coverage
  list, and links. Details live next to what they describe:
  `server/README.md` (protocol, threaded I/O, transactions),
  `server/aof/README.md`, `server/rdb/README.md`, `containers/README.md`
  and `data_types/README.md` (what each structure is, its Redis
  counterpart, and its encodings), `integration/README.md`,
  `fuzz/README.md`, `benchmarks/README.md`, `scripts/README.md` (test
  runners and checks), `scripts/measure/README.md` (measurement scripts,
  which CTest and `ci.yml` do not use), `autoloop/README.md`
  (shared automation and links to each loop's guide), and
  `docs/development.md` (tooling, style, CI). `AGENTS.md` only
  points here, so keep the guidance in this file.
- Keep READMEs scannable: overviews in headings, tables, and short bullets,
  with no paragraph or list item over 8 lines (`scripts/check_docs.py`,
  which CI's Quality job runs). A change adds a table row or a one-line
  bullet, not a sentence to an existing paragraph; the rules' fine print
  belongs next to the code (docstrings, the agents' definitions, the
  routine's prompt). Keep section names other files cite.
- Agent skills live in `.claude/skills/<name>/SKILL.md`, and `.agents/skills`
  is a symlink to that folder, so keep one copy. Use the `pre-pr-check` skill
  before committing or opening a pull request, and update it when the checks
  in this file change. `benchmark-against-baseline` and
  `redis-differential-check` cover performance and Redis comparisons,
  `add-command` lists every place a new or changed command touches, and
  `track-redis-release` covers a new Redis release that fails CI.
- The automation's code is in `autoloop/`. `engine/` works for any
  repository, and its scripts never name Redis or this one. What only this
  project knows is in `redis/`, and the engine imports `redis/project.py`
  alone (`boundary_test.py`). Put a new fact, limit, agent text, build step or
  evaluation task on the side it belongs to.
- Use `evaluate-autoresearch` to screen optimization ideas before coding
  and to evaluate the agent across PRs. Keep forecasts, independent
  judgments of proposals and measured gains separate. A local experiment
  that misses the target can complete as `rejected` with its selected idea,
  measured values and ledger entry once GitHub confirms no PR was opened.
  A rejection counts as completed work and never as a published gain.
  `autoloop/engine/eval_agent.py` is read-only. Keep independent
  assessments tied to the measured head and report missing coverage.
  Evaluation scores have no effect on the coordinator or the merge gate.
- Keep `latency-calibration.yml` independent of the benchmark verdict. Use
  `autoloop/redis/calibrate_latency.py` for Linux same-build controls.
  Repeat on independent runners before changing placement or tolerances.
- GitHub starts the auto-research routine (next point) between its
  scheduled runs: `.github/workflows/rerun.yml` for a `ci` or `benchmark`
  run that fails (a job that ran out of time included, though its run ends
  "cancelled"), or that completes the gate of a pull request the
  automation drives, and `.github/workflows/routine-fire.yml` for a review,
  a comment, the `auto-loop` label, or a change to ready for review on one,
  or for a push to main that
  leaves one needing a merge (its `main-moved` job, which fires once per
  push; `rerun.yml` fires for the next one as each merge's CI run ends),
  once the owner sets the `ROUTINE_FIRE_ENABLED` variable.
  Keep each job's `if:` dropping only what `routine_fire.py` drops too: it
  needs no runner. Both run main's
  `autoloop/engine/review-fix/routine_fire.py`, never the run's or the pull
  request's code, with `persist-credentials: false`, read permissions
  (`rerun.yml` may also rerun jobs), a guard against forks' runs and other
  people's comments, and the routine's token only in the step that starts
  it; keep them that way. The automation drives its `auto/` pull requests
  and open ones from this repository's branches labeled `auto-loop`, which
  `auto-loop.yml` gives every such pull request once it is ready for review
  (the owner removes it to keep one out, and it is never added back), and
  `benchmark.yml` measures them all; it answers them on their own branch,
  never force-pushing, rebasing, or merging. A pull request it drives that
  names `Benchmark-Targets` is closed on a full run's first `no-gain` verdict
  on them, a labeled one too
  (`next_step.py`'s `close`; a Linux-only run's gets a full run), with no
  investigation; only a gain an earlier head had is won back, by dropping
  (or, on a labeled one, reverting) the commit that lost it, unless that
  commit fixes a bug; keep `auto-fix.md`'s `close` and `fix` in step
  with it. Merges are found by `next_step.py` from GitHub (a conflict from
  `mergeable`, drafts too, a base branch whose pull request merged, or a
  definition that main and an improvement both changed) and come before
  every other pull request's step, but for one the owner released with
  `auto-research-retry` (`coordinator.released_first`), whose own merge
  still waits for main's `fix-ci`. An improvement that waits
  for its proofs gets merges and nothing else from it
  (`review_step.proving_drafts`). The fix agent merges the
  base and the reviewer checks only the resolution. Keep `auto-fix.md`'s
  and `auto-review.md`'s merge steps in step with its `fix` reasons. Keep
  `routine_fire.py`'s payloads and `ci_failures.py`'s CI fix rules in step
  with the prompt's steps 0, 2 and 3 and `auto-fix.md`.
- `.github/workflows/auto-research.yml` only starts new research PRs, and
  `self-improve.yml` the week's improvement and the evaluations that prove
  it. `auto-review-fix.yml` handles reviews, repairs and retries. Its
  `AUTO_REVIEW_MODE` defaults to `AUTO_RESEARCH_MODE`, which the other two
  follow. All three call `automation.yml` and share one quota and writer.
  Restrict the planners to the caller's loop. The end of
  a run that a workflow's own token started wakes no workflow, so its last
  job, `wake`, starts the loops (`ci.yml` and the evaluations;
  `restart.py`). Test the rules in code,
  as `next_step.py`'s are. Every trigger runs main's workflow file, and
  every job but `second-review` checks out `main`. `auto-loop.yml` is the
  one a pull request runs from its own copy, so its dispatch starts nothing,
  and passes, while the workflow it names is not on `main` yet
  (`RelayTest`): only the pull request that adds or renames that workflow
  meets this, and `main`'s runs still find it. Only the Agent jobs and
  `second-review` hold Claude credentials, in the `agents` environment,
  which only `main` may use.
  `second-review` checks out the pull request's commit, so its agent runs
  only in the sandbox (`eval_sandbox.sh`), with a read-only token, and the
  scripts outside it are `main`'s (`second_review_test.py`). An Agent job's
  checkout keeps no token (`persist-credentials: false`), so git pushes
  with the Claude GitHub App's, whose pushes start CI; with the workflow's
  own token a push's runs wait for approval (`coordinator_test.py`'s
  `WorkflowTest`, and the smoke run, check it). A called workflow reads
  only the secrets its caller passes, so each caller passes every secret
  `automation.yml` reads, by name, and it declares them: one left out
  is empty there, with no error, even in a job that names the
  environment (the same `WorkflowTest`). Never pass them with
  `secrets: inherit`. Only the
  Record job writes the `auto-research-state` branch (the run log). An
  `auto/` pull request never changes what decides, runs, or judges the
  automation (`coordinator.PROTECTED`): keep that list and the brief's hard
  rules in step with `routine-prompt.md` while both exist.
- A rejected Claude quota pauses Claude until the reported reset
  (`autoloop/engine/model_quota.py`, 30 minutes if unknown). Keep
  benchmark dispatches available. A successful job needs evidence of
  progress before it clears the coordinator alert.
- GitHub's schedule is hours late, so a step that waits for the quota has
  `restart.py` start `resume.yml`, which sleeps until the reset and starts
  the loop again. It never calls Claude. No run passes work on in a message,
  which red CI or a replaced run would lose: research and self-improve find
  what they owe on every wake (`owed.py`). A usage limit leaves the agent's
  job green; any other failure must still fail it. After such a failure the
  same wait starts the loop again, 10 minutes later and then an hour
  (`coordinator.RETRY_AFTER`), within the limits on tries.
- A fix, design or research agent (`unfinished.AGENTS`) that stops before
  it is done loses no work. The job keeps what it had not pushed, committed
  or not, and a record of what it ran, as the artifact `unfinished`. The
  next run of the same step gets it back with a note in its brief
  (`coordinator.unfinished`), unless a review ran since or its pull request
  is open. When that fails, it starts over. The review agents always start
  over: a review judges the change as it is now. So does the improve agent.
- An agent that is cut off loses at most the minutes since its last
  checkpoint. Its step has a shorter time limit than its job, so that the
  job still keeps the work, with Claude Code's own log as the record. On a
  lost runner nothing runs afterwards, so a hook pushes the same work every
  5 minutes while the agent goes on, to `refs/checkpoints/<run>/`, which is
  no branch and starts no workflow. Record finds it there (`saved` is
  `checkpoint` in the log line) and deletes those that no run needs. The
  hook needs the agent's token, so nothing is pushed after its hour. Anyone
  can read a checkpoint, so its record hides credentials
  (`unfinished.without_credentials`). A run that was lost before it saved
  anything counts in `stops` too, and the next one gets the work that it
  had gone on from.
- Such a run keeps its turn: the next research turn has the same focus,
  phase or design. When the agent said so itself (`done: false`, outcome
  `unfinished`), the next run starts at once and the day's failures do not
  grow. The third stop in a row on the same work (`stops` in its log line)
  is `no-progress` and ends the turn (`coordinator.STOPS`). An agent with
  nothing to go on from reports `done: true`, or it is started again for
  nothing. The owner's release of a pull request starts the count again.
- An agent's GitHub token expires after an hour, so every brief tells it to
  push and post within 50 minutes (`TOKEN_RULE`). When GitHub refuses the
  token or the push of an agent whose work is saved (outcome `refused`), the
  next run starts at once, ahead of the week's pace and of the steps that
  wait for it, and it is no failed attempt. Every further one in a row is
  (on the same commit, for a pull request), also under the
  `auto-research-retry` label, which a refusal leaves on (`since_retry`).
  The priority ends once another agent has worked on the pull request.
- The week's quota is paced (`model_quota.pace`). While its last reading
  runs ahead of an even pace, every Claude agent step waits, as after a
  limit, except on a pull request the owner released (`retry`), for a
  design they asked for by name, and for what an approved design needs
  (`coordinator.ahead_of_pace`): its phases up to `APPROVED_SHARE` of the
  week, their pull requests' reviews and fixes, and `main`'s CI repair. Decide
  reads it from the newest agent transcript, only when an agent or a
  model judge's grading would start. A missing reading holds nothing.
- A change to the benchmark judge (`scripts/measure/`) is scored on recorded
  runs with known answers (`autoloop/redis/eval_judge.py`, records in
  `autoloop/redis/eval/`), with `main`'s records and script against
  `main`'s judge, in CI's Quality job. Add a record only by a pull request
  the owner merges: a run of a commit against itself, or a slowdown planted
  on a throwaway branch, dispatched from that branch, with the tools it
  shows in and the no-change runs measured alongside it as controls, or
  that slowdown reversed as a gain (base the plant, head its parent), with
  the targets its pull request would declare and whether the gain meets
  them, also dispatched from a throwaway branch, never `main`. Count
  a planted record only once its expected rows are shown to be the
  slowdown's (until then it is exploratory). Never edit a record to make a
  judge pass.
- Research opens `auto/` PRs titled `[autoresearch] Area: what changes`,
  with at most two open. The review loop can review one PR while it
  fixes a different one. The definitions in `.claude/agents/`
  separate responsibilities. `auto-research.md` owns `implement` and
  `upgrade` through initial handoff. `auto-review.md` owns `review` and
  `final-check`. `auto-fix.md` owns repairs, CI fixes, `ready` and `close`.
  `auto-improve.md` owns `improve`, the week's improvement (below).
  A Redis feature too large for one pull request starts as a design in
  `docs/designs/`: `auto-design.md` owns `design` and answers its reviews,
  `auto-design-review.md` reviews it, and the owner sees it only once they
  agree. Its `Performance` section and each phase's `Speed` hold measured
  costs and targets against Redis. It gets three rounds at any length
  (`designs.ROUNDS`), one more when the final check leaves at most two
  must-fix points (`EXTRA_POINTS`), and is closed when they end without an
  LGTM, unless the owner comments: each comment gives one more final check
  (`review_step.owner_goes_on`). Merging it approves all of its phases, and
  `auto-research.md` then builds one a pull request (`designs.py`), without
  another request and before the loop's own ideas. CI fails one that changes the approved list of
  phases, `Needs`, `Speed` or `## Performance` (`designs.kept`).
  `merge_phase.py` merges one at its LGTM with every check passed (once a
  later full benchmark run on the commit passed, an older run's jobs do not
  count, except one, its `Report` aside, that failed at a step or ran out of
  time), then starts `main`'s CI, and nothing else merges without the owner.
  It leaves to them a phase that changes what decides CI's result (`project.CI_GATE`: add
  a new gate file there) or what agents load (`merge_phase.AGENT_FILES`:
  `.claude/`, `.mcp.json`), one with a point the reviewer left for them, and
  one they commented on without an LGTM after the answer. A phase that misses
  its `Speed` after two more tries opens a correction of the design in place
  of its code.
  Keep the existing `🛠️ **Implementation agent**` tag for fix replies.
  A title's tag and kind label name the loop that opened the pull request:
  the review loop's fix agent opens a CI or flaky-test fix as
  `[auto-fix] Area: what changes`, labeled `auto-fix: ci fix`
  (`coordinator.KIND_LABELS`). Once a week it also fixes the nits that came
  with an LGTM, on an `auto/nits-` branch labeled `auto-fix: nits`
  (`review-fix/nits.py`). That one may change the automation, within the same
  limits as an `improve/` pull request (`improve_step.forbidden`). Tests
  check both against the definitions. `[autoresearch]` is for the server
  alone. A change to the agents themselves is `[self-improve: <kinds>]`, with
  a label for each kind (`coordinator.IMPROVE_LABELS`): `run issue`,
  `agent knowledge`, `model`. Each commit's `Kind:` line gives it, and Record
  keeps the title and the labels in step with the commits left
  (`improve_names`).
  The Claude agents run on Opus at `xhigh` effort and refer to this file
  and the skills. The design agents never run on less (`designs_test.py`
  checks it). Research implementation turns alternate between a command the
  latest Redis has and this server lacks (`autoloop/redis/redis_gaps.py`,
  in the command families the server covers, newest first) and a
  performance idea. `autoloop/engine/next_step.py` decides each run's step
  from GitHub; keep the review tags it counts rounds from (in
  `auto-review.md`), its judge-changed paths (benchmark.yml's), the
  name it knows a dispatched benchmark run by (benchmark.yml's `run-name`),
  and the name of the Report job's last step, which fails on a verdict
  against the change (`ci_failures.VERDICT_STEPS`, old name included), in
  step.
  The draft state is the turn. Whoever implements a pull request opens it as a
  draft and marks it ready for review as soon as the initial
  implementation is done: pushed, the `pre-pr-check` checks passed, and
  the body complete, never waiting for CI, and never leaving finished work
  a draft for the owner to mark unless the owner asked for one. An
  `improve/` pull request stays a draft until its proofs are in (below). The
  fix agent marks it ready again after each fix (`ready`,
  `mark_ready`, which every draft before its first review gets, an
  opted-in one's too). The review agent reviews only ready pull requests
  and changes one back to draft after a review with points, and an LGTM
  leaves it ready; a draft the owner made after an LGTM or a round that
  raised no points is not reviewed until they mark it ready. Every pull
  request it drives, but for a design (above), gets N rounds by size
  (`ROUNDS_BY_SIZE`: 3, 5, 7), never fewer than the largest N a round was
  tagged with, with at most N+1 counted reviews and N counted fixes; keep
  `auto-review.md`,
  `auto-fix.md` and the counting rules in
  `autoloop/engine/review-fix/README.md` in step with `review_step.py`.
  `autoloop/routine-prompt.md` is the routine's prompt: the
  routine's own text is only a bootstrap ("Owner setup" in
  `autoloop/operations.md`) that makes each run follow the file
  from `main`. Change the file by pull request and update the routine's text
  only when the bootstrap changes. Keep the file in step with
  `next_step.py`'s actions and how it reports a failure, the agents' names,
  model, effort and schedule. Keep `autoloop/README.md` a short
  overview with links to `engine/auto-research/README.md` for new experiments,
  `engine/review-fix/README.md` for PR follow-up and `operations.md` for setup,
  shared limits, recovery and the optional cloud routine. Keep detailed
  rules with the scripts, agents and prompt.
  `autoloop/engine/review-fix/review_loop.py`, which the review agent runs after
  each round and the fix agent after each answer, keeps a pull
  request's review loop table from the same tags; its tests check that it
  reads them as `next_step.py` does. How a review body lists and checks
  points is `autoloop/engine/review-fix/review_body.py`'s, which `review_step.py`
  imports rather than copies. The tags are first lines: the review
  agent's LGTM review and comment, and a not-ready final check, also end with
  a `**Conclusion: …**` line, since its posts from the owner's account can
  comment but never approve.
- Compare changes to `auto-fix.md` or `auto-research.md` against main
  with `edit-eval.yml`. It uses the assigned role, a fixed task and
  literal edits. Keep the fixture inputs and grader on main. Run
  `python3 autoloop/engine/eval_edits.py check` offline. Report missing
  attempts separately. These tasks cover editing a bounded snapshot.
  Review real PRs for workflow behavior and full test coverage.
- A model grades a change to what decides, briefs, runs, or judges the
  automation (`eval_change.SUBJECT`) with `change-eval.yml`, by pull
  request number: it reads the change against
  `autoloop/redis/eval/change-rubric.md` and flags dimensions. A flag
  counts only with a quote the scorer finds in the change. The review loop
  starts it (`change_judge.py`, from a live Decide on `main`, and the
  worker's `judge` job, which may only start workflows) for each new
  version of those files on an open pull request the loop drives: at most
  two a day and three per pull request, never while Claude waits, and never
  when the variable `CHANGE_JUDGE` is `off`. `change-eval.yml` only plans
  the runs. `change-judge.yml`, which it and `rubric-eval.yml` (below) call,
  does the rest in three jobs: `judge` runs the model, `score` checks its
  answers, and `publish`, which holds no model token and checks out nothing,
  keeps one comment with the scorecard on the pull request. The flags give
  the fix agent a step (`review_step.open_flags`): it checks each one, and
  fixes it or says why it is wrong in a comment that names the graded head.
  No gate reads them. They give no step once the pull request had every
  review it gets, or on a draft that is not the fix agent's to mark ready.
  The review agent judges without them: `auto-review.md` says not to act on
  the scorecard or the fix agent's answer. A review that runs when they come
  is still posted (`review_step.without_flags`).
  Both definitions say the same of the evaluations' comments: keep that
  line in both, with every comment marker a `publish` job writes.
  `change-judge.yml`'s `judge`, the job that holds the model's token,
  only reads, and only its checkout (`--restricted`, and no allow rule,
  which would cover every path on the runner). That checkout is the
  change's base, and the rubric, tasks, and scorer are `main`'s. No judge
  grades its own rules: a change to the rubric or its tasks
  (`eval_change.OWN`) is not shown to it. Score a change to the rubric
  before merging it, with `rubric-eval.yml` (`eval_rubric.py`): it grades
  the changes with known answers (`autoloop/redis/eval/change-tasks/`) by
  the changed rubric, and with `baseline` by `main`'s too. The review loop
  starts it on some of them (`rule_evals.py`), and scripts compare. Add a
  known change only through a pull request the owner merges, with the
  evidence for its answer, and never edit one, or its allowed flags, so
  that a run passes. Keep the rubric's sections and
  `eval_change.DIMENSIONS` in step.
- Once a week the self-improve loop (`self-improve.yml`) improves the
  automation's agents; research is for the server. The improve agent gets two
  turns (`improve_step.TRACKS`), side by side in one run: `fixes` for what
  went wrong, `ideas` for the labs' latest posts and a newer model. Neither
  waits for the other. Each has its own branch (`improve/fixes-…`,
  `improve/ideas-…`), pull request and proofs, and up to three fixes or two
  ideas (`CHANGES`). A turn is due from Sunday 01:00 in Tokyo until an agent
  takes it, on whatever day that is, or when the owner starts the workflow.
  It starts once `autoloop/engine/self-improve/improve_step.py` finds room
  for it: no pull request of that track open or opened in the last six days,
  and green CI on main. An open one that nothing moved for 72 hours (a push,
  a post of the agents or the owner, an agent's run, the owner's release),
  without the loop's LGTM, is stuck: the improve agent closes it and takes
  its causes again. Hours in which Claude waited do not count. Its evidence
  is what went wrong in the last two weeks (failed or held runs, repeated
  usage limits, the owner's posts on driven pull requests, and driven ones
  closed unmerged), with the agents' notes for the owner and the pull
  requests merged by hand that changed the automation. A turn changes any
  loop's agents or what drives them (definitions, briefs, skills, the scripts
  that plan and check their steps, and for ideas the model in
  `autoloop/engine/models.json`), a commit for each change. An idea cites its
  post, from the labs' own pages (`improve_step.GUIDANCE`). One for the
  improve agent's own definition comes alone, on an `improve-own/` branch
  with the label `self-improve: own rules`: no evaluation covers it, so only
  the owner merges it. One that no task can prove becomes an issue for the
  owner (`coordinator.proposals`).
- When both turns' pull requests change one definition, the second takes main
  in once the first is merged (`review_step.outdated`), and its evaluations
  run again: they compare its copy with main's.
- A change to the automation's agents that the improve agent proposes
  stays only if it passes its own test in real runs, which does not make
  it good: the review and the owner judge that (`improve_evals.py`, from a live
  Decide on `main`, and the worker's `evals` job, which starts the
  evaluations and keeps one comment with the verdicts). Any other pull
  request that changes an agent's rules gets a small set instead
  (`rule_evals.py`, `eval/small-sets.json`): a few tasks, once by its rules
  and once by `main`'s, for each version, at most twice an evaluation. Its
  scorecard decides nothing.
  - Proof: the commit's `Proof:` line names the evaluation task it
    fixes. That task runs three times on the branch and three on main:
    it passes with 3 of 3 on the branch and at most 1 of 3 on main. A
    script change names a unit test instead, which CI's `Improve proofs`
    job runs on the commit and on main (`improve_units.py`). Text (a
    brief, a skill, a doc) is "not measured", and stays unless it adopts
    guidance (`Kind: agent knowledge`), which always needs a proof. A
    regex and an f-string in a script are code, not text.
  - The improve agent writes its own tests, so `eval_tasks.problem`
    refuses the cheap ways to rig one, and in a proof any must-fix counts
    for main (`eval_review.results`). A refused task is failed for the
    branch. Never refuse a name that main has: a refused task is in no
    check for harm, so main's runs and the branch's file is left out
    (`eval_tasks.added`). Raise `improve_evals.RULES` when a result starts
    to count differently.
  - Harm: at the head the review loop gave an LGTM, every task of each
    changed definition runs against main's. A task that did worse runs
    three times more, and two passes fewer than main's counts as worse:
    one fewer is often luck.
  - A newer model runs every evaluation against main's model, and a tie
    keeps it.
  - Hidden check, with the variable `HIDDEN_CHECK` at `on`: once no public
    task did worse, the changed definitions also run on tasks in the
    owner's private repository (`eval_hidden.py`). An agent writes them
    there (`eval_hidden_write.py`), and no session may see them, or a
    change could be fitted to them. A rewrite keeps, for each agent, up to
    five tasks that caught a bad change (`stays`). The check's answer is
    the commit status `hidden-check` by the owner's account, one verdict
    for each agent and no counts. "fail" counts as worse, and after 72
    hours without an answer a comment tells the owner. A pull request that
    only switches the model has none. The improve agent may not change the
    design review agent's rules, so for that agent the check runs on every
    pull request that does (`ANY_PULL`): once there are hidden designs, merge
    none without its answer. One design read costs $13 to $20, so there are
    at most three, read twice by main's rules, as soon as the pull request is
    open and no draft, and once by the change's, at its LGTM. Each of their
    flaws counts (`SIZES`). The status `error` with "no result" means that the
    rounds are used up, not that they run. Raise `eval_hidden.GRADING` when an
    answer starts to be graded differently. The scripts that read those
    tasks come from the commit that the private repository names
    (`job.workflow_sha` in `hidden-check.yml` and `hidden-write.yml`), so a
    change to them waits for the owner to look at it and name a newer one:
    say so in its pull request.
  - What is not shown or worse is reverted by the fix agent (`settle`),
    commit by commit. When nothing is left, it closes the pull request.
    The owner merges what remains.
  - A run without a full result runs again after five hours (a usage
    limit's window), up to three runs. Before the review a change still
    without a result is reverted as "not judged", which a later turn takes
    again; after the LGTM it stays, and a comment tells the owner which
    check did not run. The label `auto-research-retry` counts the tries
    from zero. Nothing starts while Claude waits, while that evaluation
    has a run queued or running (a new one would cancel the waiting one),
    or when the variable `IMPROVE_EVALS` is `off`.
  - A branch supplies data only: definitions, a model's name and new
    task files (`eval_tasks.py`). Main's workflows and scorers run them.
- Each later turn for fixes gets the improve pull requests merged in the
  last two weeks (`improve_step.merged_improvements`), with how each step
  ran since (only the runs whose agent did its work), and gives each of
  their causes a verdict from the runs: held, recurred (a cause again,
  first in line), or too early. When nothing is left to change, the turn
  completes as `rejected` with a
  ledger line per cause and per verdict, or per page read and one for the
  models, which the next turn's brief carries. An improve pull
  request changes only `.claude/agents/`, `autoloop/`,
  `.claude/skills/` and docs outside `.github/` and `scripts/measure/`,
  and never `REVIEW.md`, the step's own files, rules that no evaluation
  proves (the design agents', `case-check.md`), an evaluation's scorer,
  sandbox or existing inputs, or the coordinator's caps, guardrails,
  check of it and brief for it (`improve_step.forbidden`, which
  `coordinator.pull_facts` applies at every step: one that does goes to
  the owner). The variable `AUTO_IMPROVE` set to `off` proposes
  no new improvement. Keep
  `improve_step.ALLOWED`, `FORBIDDEN` and `GUARDS`,
  `coordinator.improve_brief`, and `auto-improve.md` in step.
- Score a change to the review agent's instructions before merging it:
  `review-eval.yml` runs it on changes with known answers
  (`autoloop/redis/review-fix/eval/review-tasks/`), always with `main`'s tasks and
  scorer, and the agent there only reads. Add a task only through a pull
  request the owner merges, with the evidence for its answer (a planted bug
  shown against a running server or failing tests), whether CI catches it
  (unit, integration, and the Redis comparison scripts), and the words that
  explain it (`signs`). Never edit one so a review passes.
- `real-cases.yml` adds tasks from this repository's own pull requests each
  week (`eval_cases.py`): for the review agent bugs that reached `main` or
  that a review found, and clean changes, at most 12; for the fix agent
  repairs, for the research agent commands that were added, and for the
  design review agent designs that were merged (`MOST`, `eval_designs.py`).
  A clean change or a sound design goes once `main` has corrected it. No run
  starts while a `cases/` pull request is open: its tasks are not counted on
  `main` yet. CI compares each task with its pull request (`real`). Three
  agents stay apart: one writes the answers, one tries to prove them wrong,
  and the review agent checks the pull request by its rules for cases. Only
  the owner merges it. No automatic merge may take a `cases/` branch or the
  label `self-improve: cases`.
- `design-review-eval.yml` scores the design review agent, and
  `case-check-eval.yml` the agent that tries to prove new tasks wrong
  (`case-check.md`), on known cases and only when their rules change: one
  design read once costs $13 to $20. They are two evaluations because they
  measure two things, each with a script (`eval_design_review.py`,
  `eval_case_check.py`). What they share is in `verdict-eval.yml` and
  `eval_verdicts.py`. Scripts alone judge the case checker. For the design
  review agent, a model without tools only says which point names which
  flaw. It is asked two known ones for each flaw first, and a review where
  it gets one wrong does not count.
  - No agent grades its own work. A flaw is one that the design's author
    confirmed and corrected, or one that was planted, never the design
    review agent's word alone. A design is sound once the owner merged it.
    The checker's cases never go through the checker.
  - Every public task that a wrong case is made from stays right, and each
    case passes the scripts that a new task passes, or it would never reach
    the checker (`eval_case_check.py check`). What the format asks for and the
    public task lacks goes in the case's `add`.
  - `eval_design_review.py check` fails on a design that is called sound
    once `main` has corrected it.
- `review-compare.yml` compares Claude Code's own `/code-review`, which
  follows `REVIEW.md`, with the review agent, while the variable
  `REVIEW_COMPARE` is `on` (`eval_compare.py`). It reads the commit of a
  pull request's first review, and its title and text of that time. Never
  tell the agent that proves the points who raised one. Keep `main`'s files
  off the disk while an agent runs, and run no script of the reviewed
  commit outside the sandbox. The sandbox (`eval_sandbox.sh`) hides the
  event that started the run, which holds `main`'s last commit message:
  the runner writes its file again before each step, so a step cannot edit
  it. The workflow writes to one issue and changes nothing in the loop. It
  compares a review only when `/code-review` did not run beside it (next
  point).
- `/code-review` also runs beside the review agent on a pull request's first
  review (`second_review.py`, `automation.yml`'s `second-review` job). Keep it
  from ever blocking a review: the review agent stops waiting for it in time
  to post (`GIVE_UP`, against `TOKEN_RULE`'s 50 minutes). Keep its points from
  the review agent until that agent's own list is done.
- Score a change to the research agent's instructions before merging
  it: `implementation-eval.yml` runs it on slowdowns planted in the server
  (`autoloop/redis/auto-research/eval/implement-tasks/`), in a snapshot without
  history or the evaluation's files, and counts with callgrind how much of
  each plant its change recovers. Add a plant only through a pull request
  the owner merges, with its benchmark run as the evidence of its cost.
  An evaluation never publishes anything itself: a real gain it finds goes
  to the live loop's next implementation run as a find (`finds.py`), which
  re-measures it on main and opens the pull request through every gate.
- Measure a newer model on the evaluations before the agents switch to it:
  `autoloop/engine/models.json` names the one model every agent and
  evaluation runs, and each evaluation takes a newer one in its `model`
  input. A switch changes that file, and the agents are smoke-tested after
  it merges (`operations.md`, "Switching the model"). Every job pins one
  build of the action (`coordinator_test.py`'s `ModelTest`, which finds
  them by the action they use).
- Keep CMake target-based. Source files are discovered by scoped directory
  globs in `CMakeLists.txt`; exclude generated, test, or entry-point sources
  explicitly when they do not belong in a library target.
- The `release` preset builds with link-time optimization
  (`CMAKE_INTERPROCEDURAL_OPTIMIZATION`), as Redis' release build does. Keep
  it on for that preset only, so debug, sanitizer, and fuzz builds stay fast
  to link. With LTO, GCC shares one inlining budget across the program
  (`--param inline-unit-growth`) and, once it runs out, stops inlining small
  hot helpers it inlines within a single file, which made list edits 27%
  slower; `-fopt-info-inline-missed` at link time names them. Mark such a
  helper `[[gnu::always_inline]]` (the request parser's, `SeededHash`,
  `Listpack::DecodeEntry` and `MatchEntry`, the RDB encoder's `Length` and
  `Raw`, the commands' `LookupTyped` and `MutableLookupTyped`), and compare
  an LTO build with one without it when adding hot-path code. Such a
  decision can also flip with code elsewhere: the measurement builds' seed
  code alone made GCC stop inlining `LookupTyped` on arm64. The attribute
  goes on a function this repository defines, and what it inlines must not
  itself call a small helper out of line. The lookups are the exception:
  they may still call `HashedKey`'s constructor out of line, since forcing
  it inline too made GCC leave `RedisDb::MutableLookupKey` (which
  `LookupKey` forwards to) out of line instead, and `GET` took 2% more
  instructions in the arm64 measurement build. A standard library call
  that a compiler leaves out of line is a different problem: the library's
  definition cannot carry the attribute. For clang that takes an attribute
  on the statement that makes the call. GCC has no inlining attribute for a
  statement, so there the code avoids the call: string-keyed Dicts compare
  keys with `dict_internal::SameBytes`, not `==`, whose
  `std::string_view::compare` call GCC left out of line in every lookup.
  The opposite also happens: GCC inlines a rare growth path (a vector's
  `reserve`, a string's reallocation) into a function that runs for every
  request, which then saves more registers or a larger frame on each call.
  Moving mimalloc's sized `delete` to a plain jump to `mi_free` did that on
  x86_64 and cost every request eight instructions, so such paths sit in
  `[[gnu::cold, gnu::noinline]]` or `[[gnu::noinline]]` functions
  (`request_parser`'s `ReserveArgs`, `Client::QueueCommand`).
  Loops have a cost that moves as well: GCC pads the code before one with
  no-ops to align it, how many depends on where the function lands, and they
  run each time the code falls into the loop. A function called for every
  element therefore handles its common short case without a loop, as
  `reply_internal::WriteDigits` does.
- Keep event-loop pollers platform-selected in `CMakeLists.txt`: `epoll` for
  Linux, and `kqueue` for macOS, FreeBSD, OpenBSD, NetBSD, and DragonFly BSD,
  as Redis' `ae.c` chooses. Code that differs by platform names each system
  it covers, as Redis' `config.h` does (`HAVE_ACCEPT4`, `HAVE_FADVISE`),
  instead of treating every system that is not Linux as macOS. CI's `bsd`
  job builds and tests the debug and release presets on each BSD in a
  virtual machine.
- Set `SO_REUSEADDR` only on listeners and on connecting sockets bound to
  a chosen local port (`TcpBindAndConnect` with a `local` port other than
  0). Where the kernel picks a connecting socket's port, at `connect()` or
  for a bind to port 0, the option lets OpenBSD pick one a connection to the
  same peer still holds in `TIME_WAIT`, and `connect()` fails with
  `EADDRINUSE`, which made the integration clients fail on OpenBSD now and
  then.
- The `erukv` executable links the bundled mimalloc submodule and
  replaces global `operator new`/`delete` through `mimalloc-new-delete.h`. Its
  only include sites are `server/main.cpp` and
  `benchmarks/mimalloc_new_delete.cpp`, which `erukv_benchmarks` builds
  only with `ERUKV_BENCHMARK_WITH_MIMALLOC`. Each executable includes it
  at most once. On macOS, such an executable calls
  `erukv_export_new_and_delete` in `CMakeLists.txt`: with LTO, Apple's
  linker may inline and drop a replacement `operator delete`, and libc++ then
  frees mimalloc's memory with the system `free`, as with mimalloc 3.7.1
  before that. Keep libc `malloc` unoverridden, keep sanitizer builds on the
  default allocator, and keep `ERUKV_USE_MIMALLOC=OFF` building. Allocate
  with `new` (containers, `std::make_unique`), never `malloc`, so allocations go
  through mimalloc.
  `CMakeLists.txt` sets two of mimalloc 3's page-header layout definitions
  back through `MI_EXTRA_CPPDEFS`: with `MI_PAGE_META_IDX_MUL=5`, 3,000 idle
  clients kept 0.3 MiB more than under mimalloc 2, and with
  `MI_PAGE_META_SMALL_IS_ALIGNED=1` every page of 1, 2, 4, or 8 KiB blocks
  held one block fewer (a 4 KiB value took 6.6% more memory). Keep
  `MI_PAGE_LARGE_CACHE_OFFSET` at its default: 0 saves another 0.1 to 0.3%
  of a loaded server's memory, but doubled the first-level cache misses of
  the `list-edits` workload in callgrind's cache simulation.
  `CMakeLists.txt` also sets `MI_DEFAULT_PAGE_FULL_RETAIN=0`: mimalloc 3
  leaves two full pages of each class up to 10 KiB (more while other
  threads' frees revive them) in the queue that every search of the class
  visits, and abandons the others to any thread; 0 leaves none, so a
  search abandons each full page it finds and the next search skips it.
  The `large-values` workload's 4 KiB values search on nearly every
  allocation, since mimalloc 3 adds one 5 KiB block at a time to a page
  where mimalloc 2 added four, and 0 took 0.50% off its instructions on
  Linux arm64, as -1 did there (-1 took 0.62% off on x86_64). Those steps
  (`MI_MIN_EXTEND` and `MI_MAX_EXTEND_SIZE` in `src/alloc/page.c`) are most
  of what that workload still costs over mimalloc 2; no definition reaches
  them, and the submodule stays unpatched. Never set the retain to -1: it
  also turns abandonment off, so full pages wait in their thread's full
  queue, which mimalloc scans 8 pages at a time, until a scan finds the
  blocks other threads freed in them (mimalloc 2 kept full pages there
  too, but another thread's free into one told the owner, which moved the
  page back). With `--io-threads 4`, whose threads free the replies the
  main thread allocates, a GET load of a 12,000-byte value took a server
  holding 2M keys from 397 to 772 MiB. When updating mimalloc, measure
  idle clients and values of 4 KiB as well as the benchmark's rows, whose
  values stop at 100 bytes, and that threaded GET load, which the
  benchmark's memory rows, run without I/O threads, do not cover.
  mimalloc keeps its default purge delay, so a busy server reuses freed
  pages instead of returning each one with a system call (with a delay of
  0, a 64 KiB `SET` cost 3.5 times the CPU). mimalloc returns a page only
  when its thread allocates or frees near it again, so `main` passes
  `Server::Create` a function that collects the calling thread's heap, and
  each thread's `MemoryPurger` calls it once a second while any thread did
  work since its last purge (events, freed client buffers, expired or
  lazily freed keys, a rehash the cron moved along), through a count every
  thread's purger shares, since the threads free each other's memory.
  Memory then returns to the OS within about a second, busy or idle, as
  Redis' allocator returns it from its background thread. Work that frees
  memory without events must count as work there, up to and including the
  tick that frees the last of it: `RedisDb::FreeLazily` and
  `RehashIncrementally` return whether the call had work, not whether any
  remains.
- Measure performance changes to the server with `scripts/measure/profile_server.sh`
  (callgrind instruction counts per workload) and memory changes with
  `scripts/measure/measure_server_memory.sh` (RSS per key), passing the previous build
  as the baseline, as the `benchmark-against-baseline` skill describes;
  `scripts/measure/compare_callgrind.py` shows which functions a regression comes from.
  Use `erukv_benchmarks` for changes to one component. Report instruction
  counts, not `redis-benchmark` throughput from a small or shared machine, which
  varies more than the effects being measured. Those counts miss work outside
  the request path, so also measure, against the baseline and `redis-server`:
  pauses and expiry speed with `scripts/measure/measure_pauses.py` (freeing, flushing,
  forking, active expiry), system calls with `scripts/measure/count_syscalls.py`
  (connection setup, the event loop, I/O threads), and snapshot disk writes
  with `scripts/measure/measure_snapshot_io.py` (the RDB writer and rewrites).
  `scripts/measure/compare_builds.py` summarizes throughput, latency, server CPU,
  and memory for two builds as tables for a pull request, and
  `scripts/measure/measure_server_cpu.sh` measures server CPU for one workload;
  both run on macOS, where callgrind does not. The benchmark workflow
  (`.github/workflows/benchmark.yml`) measures Linux x86_64 and arm64,
  macOS arm64, and macOS x86_64 while GitHub offers Intel runners; it does
  not measure the BSDs yet. It runs for `auto/` pull requests and, by
  `workflow_dispatch`, for any pull request or for `main` against Redis,
  through `scripts/measure/benchmark_rounds.py`: base, head, and the base
  again alternate for five rounds (ten for macOS's server CPU, where only
  runners with CPU counters count instructions), and the tables give
  medians (for p50 and p99 latency, the percentile of every round's
  requests together, `latency_distribution.py`), ranges, and the base
  against itself (A/A). A change counts only
  when it is larger than both its own A/A change and that platform's noise
  band, which `scripts/measure/README.md` lists, and the base's and head's
  ranges do not overlap: one run's A/A change does not bound a row's noise.
  Finding no regression is not enough: every row must show it is within
  its platform's tolerance (`scripts/measure/tolerances.json`), which the
  worse end of a 90% interval of its per-round changes (each round's head
  against the base runs around it; for latency widened to hold the pooled
  percentile's change) must not pass. A row that does not is
  unclear, and its measure job measures that workload again (the Confirm
  step); on both measurements' rounds together it is cleared within its
  tolerance, a `regression` with a change that counts or the median round's
  whole interval (never the widened one) beyond it, and otherwise, unless
  its workload's server CPU corroborates a throughput or latency row
  (`scripts/measure/README.md`, step 6), leaves the verdict `unclear`, which
  fails, and `next_step.py` dispatches a full run. After a `regression`, or
  an `unclear` that this run gave too, in whose change the fix agent shows no
  slowdown, it dispatches one more, and a verdict that is no better is then
  the owner's. The verdict's "Guarantee" lines state each platform's
  tolerances.
  `scripts/measure/judge_benchmark.py` applies those rules to every metric
  the workflow measures (instructions, server CPU, throughput, p50 and p99
  latency, bytes per key, and memory; throughput is better when it grows,
  the rest when they shrink, and each throughput and latency row has its own
  band in `noise_bands.json`) and gives the verdict, which the workflow's
  Report job posts as a `Benchmark verdict` check on the head. The job
  fails only on a verdict against the change (`no-gain`, `regression`,
  `unclear`, `error`); on `incomplete`, rows a slow runner left out, and on
  `judge-changed`, a change to what measures or judges it, which a person
  judges, it passes with a warning and a neutral check, so
  read the verdict, never the run's result, and the automation's gate
  (`routine_fire.py`'s `GATE_VERDICTS`) still waits for a full run. Keep
  the scripts that measure and judge checked out from `main` in that
  workflow, so no pull request is judged by its own version of them, and
  keep `ERUKV_HASH_SEED_FROM_ENVIRONMENT` off in every build that is
  not a measurement.
  A server CPU, throughput or latency row that would fail the verdict is
  measured on three other machines first, and fails it only when two of
  them show the slowdown (`scripts/measure/README.md`, step 7). They also
  decide each gain claimed in one, whatever the first machine says
  ("Targets").
- Compare pub/sub with Redis through `benchmarks/compare_pubsub.py`, which
  runs `erukv_pubsub_load` against both servers and judges the rows by the
  targets of `docs/designs/pub-sub.md`. The load program numbers its messages
  and fails when a subscriber misses one, or when a `PUBLISH` counts the wrong
  number of clients: keep both checks in every case added to it that
  publishes, each with a scenario in `integration/pubsub_load_test.cpp`.
- Keep `CMakeLists.txt`, `CMakePresets.json`, `.github/workflows/ci.yml`,
  `.clang-format`, `.clang-tidy`, and `.editorconfig` aligned with project
  conventions.
- Keep CI branch pushes limited to `main`; validate feature branches through
  pull requests targeting `main`, and cancel superseded runs for the same ref.
- Keep both NetBSD builds on the same pkgsrc mirrors over HTTPS. Check the
  package index for the VM's architecture and release when changing mirrors.
- CI's macOS jobs run on Intel (`macos-26-intel`) unless the repository
  variable `CI_MACOS` says otherwise: `arm64` (or `on`) for `macos-latest`,
  `off` for none. Intel since 2026-12-03, when GitHub ran short of arm64
  macOS runners and `macos-latest` jobs waited hours. The account runs at
  most five macOS jobs at once and a benchmark run asks for four, so a pull
  request runs only Build & Test on macOS; Release and Sanitizers add it on
  pushes to `main`. The `changes` job picks the runners. A pull request's CI
  therefore builds only the debug preset on macOS: a pull request that
  changes Apple-specific release or sanitizer behavior (LTO with Apple's
  linker, the `APPLE` branches in `CMakeLists.txt`, the mimalloc pin) says
  so, and that change is checked on a Mac or waits for `main`'s run. While
  `CI_MACOS` is `off`, the same goes for every macOS-only change (the leak
  check's `leaks` path too). The benchmark workflow measures macOS arm64
  whatever `CI_MACOS` says, so its runs still wait on that queue. For
  a pull request outside the automation, whose run is only for its numbers,
  `gh workflow run benchmark.yml -f pr=<n> -f platforms=linux` measures
  Linux alone (verdict `pass-partial` at best). Never dispatch that for an
  `auto/` pull request, or while another benchmark run for the same pull
  request is queued or running: it shares that run's concurrency group
  (`benchmark-<n>`, `cancel-in-progress`) and cancels it, and the gate needs
  the full run (see "CI" and "Benchmarks" in `docs/development.md`).
- The benchmark workflow measures nothing for a pull request that cannot
  change the server or how it is measured (`scripts/server_unchanged.sh`,
  which `next_step.py` asks too): measuring identical servers only shows
  runner noise. Keep a path that can change the server binary, its build,
  or the measurement out of that script's "unchanged" list.
- CI runs only its Quality job for a pull request whose paths nothing
  builds: Markdown, `LICENSE`, `.claude/` and
  `autoloop/`, all "docs" to `scripts/only_docs_changed.sh` and
  `next_step.py`'s `docs_only`. Quality runs for every change and runs the
  automation's unit tests, so those tests are all that checks a change to
  `autoloop/`. Keep anything a build, test, or other CI job reads
  out of these two folders, and keep every path outside them that
  `next_step.py`'s `BUILT_CODE` matches counted as code by the script.
- Avoid unrelated refactors while making focused changes.
- Do not reintroduce stale mock targets that are not part of CTest or normal
  project workflows.

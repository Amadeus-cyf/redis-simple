# Design: Pub/sub

Clients subscribe to channels, or to patterns of channel names, and the server
sends them every message published there. Nothing is stored. Many client
frameworks need it (Socket.IO's Redis adapter, Celery, Django Channels).

## Goal

- `SUBSCRIBE`, `UNSUBSCRIBE`, `PUBLISH`, `PSUBSCRIBE`, `PUNSUBSCRIBE`,
  `SSUBSCRIBE`, `SUNSUBSCRIBE`, `SPUBLISH`, `PUBSUB` and `RESET` reply byte for
  byte as Redis does, in RESP2 and RESP3, with and without `--io-threads`.
- A subscriber that stops reading is closed, by Redis' `pubsub` output buffer
  limits and defaults. One that reads is not closed where Redis keeps it.
- Every path is at least as fast as on Redis 8.12.2 on the same machine, but for
  the four that [Performance](#performance) names.
- A server without subscribers runs commands as fast as today.

## Left out

- **Keyspace notifications, client tracking and `MONITOR`**, which build on it.
- **ACL and cluster rules, replicating `PUBLISH`**: all three are missing here.
- **`CONFIG SET` of the limits, new limits for other clients,
  `maxmemory-clients`**, and `pubsub_clients`, whose section `INFO` lacks here.

## How Redis does it

| Behavior | Where in Redis 8.12.2 |
| --- | --- |
| Two maps, channel → clients and pattern → clients, and the same sets per client | `pubsub.c`: `pubsubSubscribeChannel`, `pubsubSubscribePattern` |
| One confirmation per name, with the client's channels + patterns; a repeated name confirms again with the same count | `pubsub.c`: `subscribeCommand`, `addReplyPubsubSubscribed` |
| `UNSUBSCRIBE` confirms names that were not subscribed; without names it leaves all, and with none left confirms once with a null name | `pubsub.c`: `pubsubUnsubscribeChannel`, `pubsubUnsubscribeAllChannelsInternal` |
| `PUBLISH` sends to the channel's clients, then to each matching pattern's (`util.c`: `stringmatchlen_impl`), and returns the number of deliveries, so a client on the channel and two patterns counts three times | `pubsub.c`: `pubsubPublishMessageInternal` |
| Messages and confirmations are arrays in RESP2 and pushes (`>`) in RESP3 | `pubsub.c`: `addReplyPubsubMessage`, `addReplyPubsubPatMessage` |
| A client's own message follows the reply to its `PUBLISH`; inside `MULTI` it follows the whole `EXEC` reply, so also the confirmation of an `UNSUBSCRIBE` in it. Confirmations stay in place | `networking.c`: `_addReplySegmentsToBufferOrList`, `cmdHasPushAsReply`; `server.c`: `afterCommandEx` |
| A RESP2 subscriber may only send the subscribe family, `PING`, `QUIT` and `RESET`. Unknown commands and subcommands, arity, `NOAUTH` and `MISCONF` are checked first. The refusal names a subcommand in full (`'client\|setname'`), and for `EXEC` it is an `-EXECABORT` that ends the transaction. `EXEC` runs queued commands without this check | `server.c`: `processCommand`, `rejectCommandFormat` |
| `PING` of a RESP2 subscriber replies `["pong", <argument or "">]` | `server.c`: `pingCommand` |
| `PUBLISH` is never written to the AOF, alone or in `MULTI` | `pubsub.c`: `publishCommand` (propagates to replicas only) |
| Limits 32 MiB at once, or 8 MiB for more than 60 s. Checked when output passes the client's 16 KiB buffer, so during a `PUBLISH`, which still counts the client, and once a second, so also without a further message. The client closes and its unsent output is dropped | `config.c`: `clientBufferLimitsDefaults`; `networking.c`: `_addReplyPayloadToList`, `closeClientOnOutputBufferLimitReached`; `server.c`: `clientsCronRunClient` |
| Nothing is queued after the reply that ends a connection (`QUIT`, a protocol error). Until the client closes, `PUBLISH` still counts it | `networking.c`: `_addReplySegmentsToBufferOrList` |
| Every subscriber is written to once before the next requests are read, so after the rest of a pipeline. After that, a client whose socket is full waits for the socket | `networking.c`: `handleClientsWithPendingWrites`, `_prepareClientToWrite` |
| Stopped with `SIGTERM` right after the reply to a `PUBLISH` to 10,000 clients, it had sent the message to all of them. Stopped during a pipeline of 1,700, it had sent the publisher every reply and a subscriber nothing | seen on the running server |
| A closing or reset client leaves its channels without confirmations | `networking.c`: `clearClientPubSubState`, `resetCommand` |
| With I/O threads, a subscriber moves to the main thread for as long as it is subscribed, and then goes back to one | `iothread.c`: `isClientMustHandledByMainThread`, `keepClientInMainThread`, `assignClientToIOThread` |
| Shard channels are a separate set of names with a count of their own, and patterns ignore them. `SSUBSCRIBE` is refused inside `MULTI` | `pubsub.c`: `ssubscribeCommand`, `spublishCommand` |

## How this server does it

### The registry

A new class `PubSub` (`server/pubsub.h`, `server/pubsub.cpp`) belongs to
`Server`, declared before the clients so that it outlives them. `ServerContext`
points to it, but not in AOF replay. Only the main thread uses it.

- A channel's clients: `Dict<std::string, Subscribers>`. `Subscribers` is one
  word: the client itself while there is one, and a `HandleSet<Client*>` from
  the second on. Patterns and shard channels each get such a map.
- A client's channels: a `HandleSet` of the dict's entry handles, in a
  `PushState` the client holds by `std::unique_ptr`. Other clients pay one null
  pointer. It stays until the client is freed, as a message can wait in it.
- Dropped: a vector per channel, as finding each client takes quadratic time
  when many disconnect. A publish only marks clients to close, so the sets stay.

### Sending a message

`PubSub::Publish` encodes a message at most once for each protocol. A frame
below 1 KiB is copied to each subscriber. A larger one becomes a shared string
that every `ReplyBuffer` refers to, so 1,000 subscribers of a 1 MiB message hold
one copy. A subscriber's buffer is 1 KiB and the chunks after it 4 KiB, not 16
each. A message counts as use for the idle sweep, which then leaves them alone.

Each subscriber has one **output side**, which alone appends to its buffer and
writes to its socket: the main thread, or the client's I/O thread. Its rules:

- **A list.** A client with a new message goes on the side's list once. Links in
  the `PushState`s form it, so it takes no storage. `BeforeSleep` takes clients
  off its front and writes to them, prefetching the next, until it has served
  128 or written 4 MiB, and then polls without waiting, so others go on.
- **A full socket waits for itself.** A client whose last write left output
  behind has a write callback, so a new message is only appended: each try would
  walk the whole backlog. `ReplyBuffer::FillBlocks` stops at the 1,024 blocks of
  a `writev`.
- **Leaving** needs no search. An ordinary client again leaves the list. A freed
  one leaves, in `Server::RemoveClient`, all that names or counts it: channels,
  list, untried output, the count of lagging clients, and waiting publishers.
- **After the flush.** With `appendfsync always`, the list is served only after
  a flush, so no message leaves before the writes of its transaction are synced.
  A write callback that finds its client listed only marks it as writable.

A client's own message waits in its `PushState`. The `PUBLISH` handler queues it
after its integer reply, and `Client::ExecTransaction` after its last command,
also for a client that left its last channel in the transaction.

**Stopping.** On a stop request, `Server::ServerCron` first runs what waiting
publishers have left, without a wait, then makes the final save, then stops the
loop, which ends in that iteration. So **no command runs after the save**, and
every write that gets a reply is in the file. What was not read or handed over
by then never runs. When the save fails, the server goes on, as today: these
replies leave, and publishers wait again.

After the loop, `Server::Run` only sends: it flushes the AOF, gives the I/O
threads all output and clients, and writes once to every listed client. A
stopping I/O thread takes its queue a last time and does the same. So all that
`PUBLISH` counted is sent, unlike in Redis also when the signal interrupts a
pipeline. After a failed flush, nothing is.

### Subscribers stay on their I/O threads

Redis moves a subscriber to the main thread, which then makes every write. Here
messages reach its thread through the queue that returns clients today.

1. **Queueing.** A new `IoThread::QueueOutput(client, frame)` adds an entry to
   the batch for that thread, which holds the frame once for all its clients. It
   enters the queue under one lock, with at most one wakeup, before any client
   of the handoff goes back: after the flush with `always`, else also at 1 MiB
   or 65,536 entries. So a `PUBLISH` reply can leave before its messages, as in
   Redis.
2. **Who owns what.** While a client is subscribed, its I/O thread is its output
   side, also while the main thread runs its commands: `HandToMain` leaves its
   write callback in place. All else belongs, as today, to the side that holds
   the client. The main thread encodes its replies into a string in `PushState`.
   A value that `GET` shares becomes a frame of its own.
3. **Order.** Those replies are queued as an entry whenever the main thread
   stops running the client's commands. So no message overtakes a confirmation.
4. **Start.** The first `SUBSCRIBE` runs while the main thread holds the client,
   and redirects its replies from there on, behind the flag that `AddReply`
   tests today for AOF replay. The queue's lock hands the buffer over.
5. **End.** When the requests of the read that left the last channel have run,
   the redirect ends and the client goes back. The I/O thread, which has then
   handled every entry for it, takes it off its list.
6. **The reply that ends a connection.** The main thread alone sets
   `close_after_reply_`, for `QUIT`, a protocol error or a failed AOF append.
   The I/O thread reads it once the client is back, so after the `+OK` before
   it. From then on `PubSub` counts the client but queues nothing.
7. **Closing.** The thread closes a subscriber whose socket failed or whose
   output passed its limit, or if the main thread holds it, when it comes back.
   At once, the client leaves the thread's list, untried output and lag count,
   and later entries for it are skipped. The main thread unsubscribes it, queues
   one last entry, and frees it when that is back.

### Publishers wait, the main thread never does

Redis writes every message to every client before it reads the next request.
Here a publisher could run ahead of clients that read, until the limit closes
them. So **a client whose command sent messages runs its next command only when
it may go on**, with and without I/O threads. `ProcessCommand` tests this after
the command, or the whole `EXEC` it was in, so a long pipeline stops between two
commands. The first two rules must hold, the second only until the pace is over:

- **No side is behind** with output it has not yet tried to write: more than 64
  MiB for the main thread, or that divided equally among the I/O threads, but at
  least 8 MiB each. Listing a client adds the memory of the copy, or 80 bytes
  for a shared frame, and with I/O threads the 16-byte entry. Writing takes that
  off. An I/O thread with over 2 *L* of frames in its queue is behind too.
- **No subscriber lags** with more than *L* unsent: the smallest of 4 MiB, an
  eighth of the hard limit and half of the soft limit, without those that are
  off. This holds back only a client whose own command sent to a subscriber that
  lagged at that moment. Two messages larger than *L* could pass the limit, so
  after one its publisher waits until all output was tried and none lags.
- **The pace** is 100 ns for each delivery of the command and 0.5 ns for each of
  its bytes, about what they cost Redis on two machines (110 to 220 ns, and 0.32
  to 0.57). Both are constants, so stalled clients cannot stop publishers. One
  clock, with 5 ms of credit for late timers, adds up the time of all that wait
  like this. So 100 clients that read 20 MiB/s each stay.
- **A slow subscriber** keeps its publishers at the pace until it catches up or
  its limit closes it. That slows its whole channel, which it does not in Redis.
- **A stalled subscriber stops counting.** The sweep marks one that lags and
  took nothing since its last visit, a second ago, until it takes something
  again. So it holds publishers up for two seconds at most.

**What ends a wait.** Before the main thread polls, it asks each I/O thread for
a wakeup at the total of tried output that ends the wait, and when its last
lagging subscriber catches up. Then it looks once more, since either may just
have happened. A timer of 1 ms, for the pace, runs while publishers wait.
Meanwhile the client is not read from. Its replies leave after the flush, as
always, or with I/O threads when it goes back, once it may go on. The rest of a
pipeline runs in a later iteration, after the flush.

**A publisher that goes away while it waits** still has the rest of its pipeline
run, as Redis runs all it has read before it writes. With I/O threads the main
thread holds the client until then. Without them, a failed write or a passed
limit calls a new `Server::CloseClient`, which frees the client if no request is
left. Else it closes the socket, drops the client's output from the list and the
counts, and queues no more. `RemoveClient` frees it after its last request.

### Slow subscribers

While a client is subscribed, the `pubsub` limits apply, and its reads never
pause, or it could not unsubscribe. Its output side checks the limits as it
appends. Over the hard limit, nothing more is queued and the client closes: when
the list reaches it, or with I/O threads as in step 7. The main thread stops
encoding a client's own replies at the limit and marks it. An append also starts
and clears the clock of the soft limit. The sweep once a second
(`IdleClientSweeper::Sweep`) compares again, so a client also closes when no
message follows, up to a second late, as in Redis.

The option is `--client-output-buffer-limit "pubsub <hard> <soft> <seconds>"`,
in bytes, where 0 turns a limit off. Other classes are refused at startup.
`INFO` gains `client_output_buffer_limit_disconnections`. Two small differences
from Redis stay: output within the first 16 KiB is checked too, and unused
buffer space is not counted.

### Commands and patterns

The handlers go to `server/commands/pubsub.cpp`, with rows in `kCommandTable` as
`ConnectionCommand`: the AOF never gets them, and its replay refuses them.

**What a RESP2 subscriber may send.** The test of `authenticated_` that
`Client::ValidateRequest` makes for every command becomes one of `restricted_`:
not authenticated, or subscribed in RESP2. `AUTH`, `HELLO`, `RESET` and the
subscribe family update it. Only a restricted client reaches the function that
decides, out of line: `NOAUTH`, `MISCONF`, then the subscriber's refusal, for
which it reads `CLIENT`'s subcommand and discards the transaction of an `EXEC`.

Patterns also stand in a vector, each with the first 8 bytes of its literal
start (what comes before `*`, `?`, `[` or `\`) and their mask. A `PUBLISH`
compares those with the channel's first 8 bytes, and calls `utils::MatchesGlob`
only if they fit. A pattern's dict entry holds its place in the vector, so
leaving needs no search. `MatchesGlob` is rewritten:

- It looks for the whole literal that follows a `*`, or compares only the name's
  end when nothing follows that. Of nine shapes, all are faster than today, and
  only `*a?b*` on a run of `a` is slower than in Redis (181 ns; 111, today 523).
- Today's differs for 152,520 of 20 million random patterns, the new one for
  none: a class without its `]` (`[ab`), an empty name against a pattern such as
  `*`, and a range or an escape at the end of a class (`*[b-]]`, `c[\--b]`).

## Performance

The numbers are of a throwaway prototype against Redis 8.12.2 on Linux x86_64
with four CPUs (AMD EPYC 9V45, or as named), which also ran the load: medians of
three alternating rounds, and one to three runs for the choices. Instructions
are callgrind's, with GCC 15 and LTO. The pull request has the programs.

### What each path costs

| Path | Here | Redis 8.12.2 | Grows with |
| --- | --- | --- | --- |
| `PUBLISH` itself | one lookup, one encoded frame per protocol, no allocation below 1 KiB | one lookup, an object for each argument | patterns |
| One delivery, small | one copy, at most one `write`: 395 instructions with everything | eight appends (`addReplyPubsubMessage`), one `write`: 1,522 | subscribers |
| One delivery, 1 KiB or more | one 80-byte node, no copy, one `writev` | a copy: pushes may not share the message (`isCopyAvoidPreferred`) | subscribers |
| One delivery, main thread, with I/O threads | a 16-byte entry: 170 instructions of 640 | the same as without them | subscribers |
| One pattern | 8 bytes compared, then the matcher if they fit | the matcher | distinct patterns |
| `SUBSCRIBE` to a new name | one hash, one allocation, two table slots: 1,222 instructions | two hashes, five allocations: 4,008 | names given |
| Disconnect | one slot freed per subscription, no hash: 195 instructions | two or three hashes: 2,538 | the client's subscriptions |
| Subscriber on an I/O thread | nothing moves | the thread is paused and the socket moved (`keepClientInMainThread`), then back | clients that subscribe |

### Measured against Redis

| Case | Redis, 1 thread | Here, 1 thread | Redis, 4 threads | Here, 4 threads |
| --- | --- | --- | --- | --- |
| 100 bytes to one idle client, until it has them (p50) | 29.5 µs | 28.4 µs | 36.1 µs | **41.4 µs** |
| 50 publishers, 400 channels with one client each, 16 in a pipeline | 274k/s | 624k/s | 320k/s | 516k/s |
| 100 bytes to 100 clients, 64 in a pipeline, deliveries | 7.5M/s | 9.1M/s | 7.7M/s | 18.2M/s |
| 3,000 bytes to 100 clients, 32 in a pipeline | 0.50M/s | 1.12M/s | 0.96M/s | 2.62M/s |
| 1 MiB to 100 clients, 30 in a pipeline | 2.9k/s | 8.0k/s | 3.6k/s | 7.6k/s |
| 1 MiB to 100 clients, one at a time | 2.5k/s | 7.8k/s | 4.4k/s | 7.7k/s |
| The same, 16 KiB a read | 2.5k/s | 5.0k/s | 4.5k/s | 5.1k/s |
| 100 bytes to 10,000 clients, until all have them | 109 ms | 111 ms, a tie | 111 ms | 44 ms |
| Longest `PING` of another client meanwhile | 105 ms | 2.7 ms | 104 ms | 3.2 ms |
| 10 publishers that wait for their replies, 1,000 clients: messages a second; 99% are there after | 1,754; 18 ms | 8,732; 13 ms | 1,677; 19 ms | 7,512; 5 ms |
| Main thread for each delivery, 1,000 clients (all threads) | 5.1 µs | 1.0 µs | 5.0 (5.1) µs | 0.025 (2.4) µs |
| 1,100 bytes to a client that stopped reading, server CPU | 12.7 µs | 11.9 µs | 28.9 µs | **36.0 µs** |
| Past one that stopped reading: 100 bytes to 99 others, deliveries (EPYC 9V74) | 6.2M/s | 8.8M/s | 6.2M/s | 10.5M/s |
| Past one that reads 1 MiB/s: 100 bytes to 99 others, messages (EPYC 9V74) | 57.0k/s | 64.1k/s | 57.0k/s | 69.7k/s |
| Past one that reads 15 MiB/s: 1 MiB to 99 others, messages (EPYC 9V74) | 25.4/s | **20.8/s** | 32.0/s | **20.8/s** |
| `SUBSCRIBE` or `UNSUBSCRIBE` of a subscriber, or `GET` of a RESP3 one, one at a time; server CPU | 41k, 44k/s; 13 µs | 44k, 45k/s; 12 µs | 42k, 42k/s; 13 µs | **26k, 26k/s; 27 µs** |
| `SUBSCRIBE` or `UNSUBSCRIBE` of 50 subscribers at once | 131k/s | 143k/s | 127k/s | 223k/s |
| 1,000 patterns that do not match: other start, same start, leading `*` | 6.6, 22, 58 µs | 0.7, 10, 11 µs | | |
| `SUBSCRIBE` of one client to 200,000 names, each | 0.62 µs | 0.22 µs | | |
| Pause when that client disconnects | 74 ms | 3.9 ms | | |

Here, no client that read was closed. With one thread, messages to 1,000 clients
join before a write, hence 1.0 µs. The first `SUBSCRIBE` of an idle client costs
17 to 18 µs of CPU on both servers. Four paths are below Redis:

- **A lone message with I/O threads** takes 15% longer, as it wakes one more
  thread, and 14% after 2 ms of rest. The main thread is left to others.
- **A message to a stalled client, with I/O threads,** costs 25% more CPU.
- **A subscriber's own requests with I/O threads,** one at a time, reach 62% of
  Redis' rate: each goes to the main thread and back, where Redis keeps it.
- **Publishing past a client that reads slowly** runs at the pace while it lags:
  to 100 clients, 60,000 messages of 100 bytes a second, or 19 of 1 MiB. The
  large ones are 18% or, with I/O threads, 35% below Redis, the small ones above
  it, but on the EPYC 9V45, where Redis sent 75,000, they would be 20% below. A
  faster pace would close readers that Redis keeps.

### Choices measured both ways

| Choice | Measured | Taken |
| --- | --- | --- |
| Publishers that outrun readers: go on, or wait | 1 MiB, one at a time, to 100 clients that read a steady 40 MiB/s: 100 of them closed after 0.15 s, or none in 5 s (Redis: 100 after 4.2 s) | wait |
| How long, for a lagging client: a multiple of the measured time of a write (1, 2, 3, 4), or a fixed pace | at 31 MiB/s, 100, 100, 100 (after 3 s) and 0 closed; the measured time was 0.09 to 0.39 ns a byte, depending on the load; fixed: 0 closed | the fixed pace |
| Its pace: 256 ns and 1 ns a byte, or 100 and 0.5 | 100 bytes past one that reads 1 MiB/s: 37.6k or 65.5k messages a second (Redis: 57.0k), 4 threads 43.0k or 69.7k (57.2k). Readers at 20, 31 and 40 MiB/s: 0 closed at 100 and 0.5 too (EPYC 9V74) | 100 and 0.5 |
| A client that takes nothing: counts until it closes, or not after a second visit | 34 or 40 messages of 1 MiB a second past it (Redis: 25; EPYC 9V74) | not after the second |
| Output not tried yet that makes a side behind: 16, 32, 48 or 64 MiB; for one of three I/O threads 8, 16 or 32 | to 10,000 clients: 2.6, 3.8, 4.7 or 5.7M deliveries a second (Redis: 5.5M); 6.1, 8.9 or 11.7M (4.5M) | 64 MiB, or that divided |
| Chunks after a subscriber's first 1 KiB: 1, 2, 4 or 16 KiB | 8.7, 9.0, 9.2 or 9.3M deliveries a second; ten messages at a time take 2.1, 3.1, 5.1 or 18 KiB a client | 4 KiB |
| Try a full socket for each message, or leave it to its write callback | 27 to 35 or 19 to 24 µs a message, 1 thread; 67 to 73 or 59 to 63, 4 threads (EPYC 7763) | leave it |
| Clients written to in one iteration, of 10,000: 64, 128, 256 or all | others wait 4, 4, 6 or 143 ms; all have it after 149 to 167, 149, 142 to 149 or 148 to 154 (EPYC 7763) | 128, reading ahead |
| Copy a frame, or share it | 700 bytes: no difference; 1,500: 3.25 or 3.14 µs; 4,000: 3.8 or 3.5 µs (EPYC 7763) | share from 1 KiB, not the 4 KiB replies use |
| A set for every channel, or a lone client in the entry | 320 or 94 bytes for a name of 16; 55 or 16 ms to disconnect from 200,000 (EPYC 7763) | in the entry |

### Memory

- **A subscription:** 94 bytes with a 16-byte name when the channel has one
  client (Redis: 208). A second one adds a set of 200 bytes, and each further
  one up to 42. As in Redis, nothing limits a client's names.
- **A subscriber:** 1.0 KiB more than a quiet one while messages of 100 bytes
  come one at a time, 5.1 to 5.6 while ten at a time (Redis: 0.1, 1.0). The
  sweep frees both.
- **Unsent output:** at most the hard limit for each subscriber, 32 MiB, or 8
  MiB for longer than 60 s, plus 8% for nodes at 1 KiB a message. So 1,000 that
  stop reading can hold 31 GiB, as in Redis, unless the option lowers it.
- **A publisher that goes on,** waiting only for its replies, keeps up to 64 MiB
  that waits for a first try. 700 bytes to 10,000 clients that read took 107 MiB
  over idle ones, 105 with I/O threads (Redis: 0 and 6), and no more over time.

### Targets

- **Against Redis**, the median of three alternating rounds on the same machine
  is at least as fast, or the ranges overlap. For the four paths above: a lone
  message within 20%, CPU for a stalled client within 30%, a subscriber's own
  requests at 55% or more, and faster with 50 clients, publishing past a slow
  reader at 75% or more with 100 bytes and 45% or more with 1 MiB. **No client
  that reads is closed** where Redis closes none.
- **Without subscribers**, the benchmark's tolerances (1% for instructions). The
  prototype took from 1.3% fewer to 1.6% more, for single requests, where a
  function lost its inlining. `EXEC`, `PING`, a read and `BeforeSleep` gain a
  branch. A client grows by 24 bytes, within its allocator class.

## Risks

- **A subscriber's memory has two owners**, by field: the main thread runs its
  requests while its I/O thread writes. A mistake is a data race or a use after
  free, so this is phase 1, alone. The prototype delivered 22 million messages
  in order under both sanitizers, to clients that also wait, leave and vanish.
- **A client that reads can still be closed** when it falls 32 MiB behind, as in
  Redis. The pace is a constant: where Redis is slower, a client between the two
  speeds is closed only here. Phases 4 and 5 compare that.

## Phases

Each phase updates `docs/design.md`, the README of what it changes and the rules
of `CLAUDE.md` it touches. "Scenarios" compare several connections with Redis in
`scripts/compare_with_redis.py`, which CI runs.

### Phase 1: Output for a client its I/O thread owns

- **Status:** planned
- **Needs:** none
- **Adds:** `IoThread::QueueOutput`, `PushState` with redirected replies, the
  list, the cap in `FillBlocks`, the counts of untried output and of clients
  that lag with their wakeups, the last entry before a client is freed, and the
  last pass before a thread stops. `CLAUDE.md`'s rule that a client belongs to
  one side gains the exception. Only tests call it.
- **Checks:** `IoThreadTest` queues numbered frames for 16 clients that start
  and end being subscribers while their peers send numbered `ECHO` pipelines:
  all come once and in order. 300 clients of one thread unsubscribe, go on or
  disconnect while listed. A peer closes at each step, a reply ends the
  connection between frames, a socket is full, `Pause` and `Stop` find entries.
- **Speed:** a new benchmark `IoThreadOutput` queues 100 bytes for 1,000 clients
  on three threads: at most 80 instructions of the main thread for each, and 560
  of the I/O thread (prototype: 70, and 450 to 510). To a client with a full
  socket, the 20,000th message costs no more than the 1,000th. `SET` and `GET`
  with `--io-threads 4` stay as fast as on `main`.

### Phase 2: The registry of channels

- **Status:** planned
- **Needs:** 1
- **Adds:** `PubSub` with subscribing, unsubscribing and publishing to channels,
  `Client::AddPush`, the encoded messages, a subscriber's buffer and chunks and
  their sweep, and the hard limit. No command uses it yet.
- **Checks:** `PubSubTest` compares random operations, counts and receivers with
  a `std::map` model, and the bytes with ones captured from Redis in both
  protocols. A large message is held once, a client over the limit is marked
  while others get the message, and one about to close is counted and gets
  nothing. In `ClientTest`, the sweep keeps the buffer while messages arrive.
- **Speed:** new benchmarks `PubSub*`, in instructions: at most 380 a delivery
  for a `PUBLISH` of 100 bytes to 1,000 clients in memory (prototype: 345),
  1,350 for a new name of 16 bytes (1,222; Redis: 4,008), and 215 to drop one at
  a disconnect (195; Redis: 2,538). A name takes at most 110 bytes (Redis: 208).

### Phase 3: A load program, and pushes in the client library

- **Status:** planned
- **Needs:** none
- **Adds:** `benchmarks/pubsub_load.cpp`, which drives either server through the
  rows of [Performance](#measured-against-redis), a script that alternates them,
  and the `>` type in the CLI's `resp_parser::Parse`.
- **Checks:** `RespParserTest` covers pushes: whole, split at every byte,
  nested, and between replies. The program fails on a missing message.
- **Speed:** no hot path: the server does not change.

### Phase 4: SUBSCRIBE, UNSUBSCRIBE and PUBLISH

- **Status:** planned
- **Needs:** 2, 3
- **Adds:** the three commands, with an error for `--io-threads` until phase 5:
  `Server`'s list, publishers that wait or stop (*L* is 4 MiB until phase 6),
  `restricted_` with its refusals, `PING` for subscribers, the order of own
  messages, reads without a pause, the graceful stop.
- **Checks:** a new integration test: subscribers read, stall, half-close and
  reset, and `PUBLISH`'s count proves that closed ones are gone. One with over 8
  MiB unsent can unsubscribe. The scenarios compare raw bytes in both protocols:
  own messages, `EXEC`, refusals with `EXECABORT` and subcommands, `QUIT` and a
  malformed request during a stream. The rest, also of phase 5:
  - **Readers.** A scenario sends 1 MiB and 100 KiB messages, one at a time, for
    five seconds to 100 clients that read 16 KiB at a time, at full speed or a
    steady 20 or 40 MiB/s: no more close than in Redis. In `ServerTest`, with
    its own clock, a publisher goes on once its pace has passed and not before,
    or when the client that lags took nothing between two sweeps.
  - **A pipeline stops.** 1,176 pairs of `INCR n` and `PUBLISH` to 10,000
    clients come in one read, after a request of 64 KiB on that connection.
    Another client's `GET n` sees numbers in between; without the stop, none.
  - **The graceful stop.** `ServerTest` holds the AOF's sync, with `always`,
    after a `PUBLISH` to 1,000 clients, asks for the stop, and lets go: nobody
    has the message before that, all have it after it (128 without the last
    pass), and nobody when the sync fails. With save points and no AOF,
    `SIGTERM` comes while a publisher waits, with 1,700 messages to 4,000
    clients and then `SET k v` in its pipeline: no message or reply is lost, and
    `k` is there after the restart. When that save fails, the server goes on,
    and a second `SIGTERM` saves `k`.
  - **A publisher goes away,** also under the sanitizers. In one write it sends
    1,000 pairs of `INCR n` and `PUBLISH` to 4,000 clients and `SET done 1`, and
    resets its connection while it waits, once as a RESP3 subscriber too. As in
    Redis, `n` is 1,000 and `done` is set. Then another publisher's pipeline
    ends.
  - **Memory,** without sanitizers: a publisher that sends to 1,000 clients for
    ten seconds adds at most 24 MiB (prototype: 4 to 16, still flat after 75 s).
- **Speed:** every row without patterns meets the [targets](#targets) with one
  thread, also past a slow reader. Another client's `PING` waits at most 10 ms
  during a `PUBLISH` to 10,000 clients (prototype: 2.7, Redis: 105). Ten
  messages of 100 bytes at a time take at most 6 KiB a subscriber (5.1).

### Phase 5: The same with I/O threads

- **Status:** planned
- **Needs:** 4
- **Adds:** `PubSub` on top of phase 1, with the waits and the graceful stop.
- **Checks:** all of phase 4's also run with `--io-threads 4`, and under
  ThreadSanitizer. Once subscribers disconnect, `INFO threads` counts as many
  clients as before. With only stalled clients a publisher still ends. A RESP3
  client sends `SUBSCRIBE a`, `PUBLISH`es that make it stop, and `PING` at once,
  while another publishes to `a`: the confirmation is first.
- **Speed:** every row without patterns meets the targets with 4 threads, also
  past a slow reader, and a delivery phase 1's instructions.

### Phase 6: Limits for slow subscribers

- **Status:** planned
- **Needs:** 5
- **Adds:** the soft limit in the append and the sweep, *L* by the limits that
  are on, `--client-output-buffer-limit`, and the `INFO` counter, also of other
  clients past their hard limit.
- **Checks:** `PubSubTest` drives the clock: a client over the soft limit closes
  after its time and not before, also when no message follows, and one that
  catches up does not. `ServerOptionsTest` covers the option. The scenarios give
  both servers the same limits, with and without I/O threads: 100 clients that
  read 1 MiB and 100 KiB messages at full speed stay with a hard limit of 2, 3,
  4 or 8 MiB or a soft one of 3 MiB for 2 s, and one that stalls closes.
- **Speed:** a delivery in `PubSub*` takes at most 2% more instructions.

### Phase 7: Patterns

- **Status:** planned
- **Needs:** 4
- **Adds:** `PSUBSCRIBE` and `PUNSUBSCRIBE`, which before phase 5 reply phase
  4's error with `--io-threads`, the vector of literal starts,
  `utils::MatchesGlob`, and a command index of 512 slots, as two collide in 256.
- **Checks:** `StringsTest` takes a table of patterns and results captured from
  Redis, with all three differences. `compare_with_redis.py` sends `SCAN` 20,000
  seeded random patterns of `*?[]^-\` and letters. `PubSubTest`'s model and the
  scenarios gain clients on a channel and several patterns.
- **Speed:** a `PUBLISH` past 1,000 patterns is faster than in Redis for the
  table's three kinds. In a new benchmark `MatchesGlob`, none of the nine shapes
  is slower than on `main`, and only `*a?b*` slower than in Redis.

### Phase 8: PUBSUB, INFO and RESET

- **Status:** planned
- **Needs:** 7
- **Adds:** `PUBSUB CHANNELS`, `NUMSUB`, `NUMPAT` and `HELP`; the fields
  `pubsub_channels` and `pubsub_patterns` in `INFO stats`; and `RESET`, which
  leaves all channels, drops a transaction and its watched keys, clears the
  name, and goes back to RESP2 and to the state before `AUTH`.
- **Checks:** the scenarios compare each subcommand, its errors, and `RESET`
  from a subscriber, in `MULTI`, after `WATCH`, before `AUTH`.
- **Speed:** no hot path: these are for operators and connection pools.

### Phase 9: Shard channels

- **Status:** planned
- **Needs:** 8
- **Adds:** `SSUBSCRIBE`, `SUNSUBSCRIBE`, `SPUBLISH`, `PUBSUB SHARDCHANNELS` and
  `SHARDNUMSUB`, and `pubsubshard_channels` in `INFO stats`.
- **Checks:** `PubSubTest`'s model gains the third map. The scenarios compare
  the separate counts, both kinds with one name, patterns, the refusal of
  `SSUBSCRIBE` in `MULTI`, and a RESP2 client with only shard channels.
- **Speed:** `SPUBLISH` meets the targets of `PUBLISH` in the load program, and
  `PUBLISH` takes no more instructions than before in the `PubSub*` benchmarks.

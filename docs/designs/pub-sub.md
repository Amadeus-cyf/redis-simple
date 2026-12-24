# Design: Pub/sub

Clients subscribe to channels, or to patterns of channel names, and the server
sends them every message published there. Nothing is stored. Chat and
notification fan-out, cache invalidation and many client frameworks
(Socket.IO's Redis adapter, Celery, Django Channels) need it.

Redis behavior is from the source of 8.12.2, the latest, and a running server.

## Goal

- `SUBSCRIBE`, `UNSUBSCRIBE`, `PUBLISH`, `PSUBSCRIBE`, `PUNSUBSCRIBE`,
  `SSUBSCRIBE`, `SUNSUBSCRIBE`, `SPUBLISH`, `PUBSUB` and `RESET` reply byte for
  byte as Redis does, in RESP2 and RESP3, with and without `--io-threads`.
- A subscriber that stops reading cannot hold the server's memory: Redis'
  `pubsub` output buffer limits apply, with Redis' defaults. One that reads is
  not closed where Redis would keep it.
- Every path a message takes is at least as fast as on Redis 8.12.2 on the same
  machine, but for three that [Performance](#performance) names. With
  `--io-threads` the main thread no longer writes to subscribers.
- A server without subscribers runs commands as fast as today.

## Left out

- **Keyspace notifications, client tracking and `MONITOR`**, which build on it.
- **ACL channel rules, cluster rules and replicating `PUBLISH`.** This server
  has one user, no cluster and no replicas.
- **Changing the limits at run time** (`CONFIG SET`), and **`pubsub_clients`**,
  which Redis prints in a section of `INFO` that this server lacks.
- **New limits for other clients**, which keep today's, and one for all clients
  together (`maxmemory-clients`, which Redis leaves off).

## How Redis does it

| Behavior | Where in Redis 8.12.2 |
| --- | --- |
| Two maps, channel → clients and pattern → clients, and the same sets per client | `pubsub.c`: `pubsubSubscribeChannel`, `pubsubSubscribePattern` |
| One confirmation per name, with the client's channels + patterns; a repeated name confirms again with the same count | `pubsub.c`: `subscribeCommand`, `addReplyPubsubSubscribed` |
| `UNSUBSCRIBE` confirms names that were not subscribed; without names it leaves all, and with none left confirms once with a null name | `pubsub.c`: `pubsubUnsubscribeChannel`, `pubsubUnsubscribeAllChannelsInternal` |
| `PUBLISH` sends to the channel's clients, then to each matching pattern's, and returns the number of deliveries, so a client on the channel and two patterns counts three times | `pubsub.c`: `pubsubPublishMessageInternal` |
| Messages and confirmations are arrays in RESP2 and pushes (`>`) in RESP3 | `pubsub.c`: `addReplyPubsubMessage`, `addReplyPubsubPatMessage` |
| A client's own message follows the reply to its `PUBLISH`; inside `MULTI` it follows the whole `EXEC` reply, so also the confirmation of an `UNSUBSCRIBE` in it. Confirmations stay in place | `networking.c`: `_addReplySegmentsToBufferOrList`, `cmdHasPushAsReply`; `server.c`: `afterCommandEx` |
| A RESP2 subscriber may only send the subscribe family, `PING`, `QUIT` and `RESET`. Unknown commands and subcommands, arity, `NOAUTH` and `MISCONF` are checked first. The refusal names a subcommand in full (`'client\|setname'`), and for `EXEC` it is an `-EXECABORT` that ends the transaction. `EXEC` runs queued commands without this check | `server.c`: `processCommand`, `rejectCommandFormat` |
| `PING` of a RESP2 subscriber replies `["pong", <argument or "">]` | `server.c`: `pingCommand` |
| Patterns match with `stringmatchlen` | `util.c`: `stringmatchlen_impl` |
| `PUBLISH` is never written to the AOF, alone or in `MULTI` | `pubsub.c`: `publishCommand` (propagates to replicas only) |
| Limits 32 MiB at once, or 8 MiB for more than 60 s. Checked when output passes the client's 16 KiB buffer, so during a `PUBLISH`, which still counts the client, and once a second, so also without a further message. The client closes and its unsent output is dropped | `config.c`: `clientBufferLimitsDefaults`; `networking.c`: `_addReplyPayloadToList`, `closeClientOnOutputBufferLimitReached`; `server.c`: `clientsCronRunClient` |
| Nothing is queued after the reply that ends a connection (`QUIT`, a protocol error). Until the client closes, `PUBLISH` still counts it | `networking.c`: `_addReplySegmentsToBufferOrList` |
| Every subscriber is written to once before the next command runs. After that, a client whose socket is full waits for the socket | `networking.c`: `handleClientsWithPendingWrites`, `_prepareClientToWrite` |
| Stopped with `SIGTERM` right after the reply to a `PUBLISH` to 10,000 clients, it had sent the message to all of them | seen on the running server |
| A closing or reset client leaves its channels without confirmations | `networking.c`: `clearClientPubSubState`, `resetCommand` |
| With I/O threads, a subscriber moves to the main thread for as long as it is subscribed, and then goes back to one | `iothread.c`: `isClientMustHandledByMainThread`, `keepClientInMainThread`, `assignClientToIOThread` |
| Shard channels are a separate set of names with a count of their own, and patterns ignore them. `SSUBSCRIBE` is refused inside `MULTI` | `pubsub.c`: `ssubscribeCommand`, `spublishCommand` |

## How this server does it

### The registry

A new class `PubSub` (`server/pubsub.h`, `server/pubsub.cpp`) belongs to
`Server`, which declares it before its clients so that it outlives them.
Commands reach it through a pointer in `ServerContext`, null in the contexts
that AOF replay and tests build. Only the main thread uses it.

- A channel's clients: `Dict<std::string, Subscribers>`. `Subscribers` is one
  word: the client itself while there is one, and a `HandleSet<Client*>` from
  the second on. Patterns and shard channels each get such a map.
- A client's channels: a `HandleSet` of the dict's entry handles, in a
  `PushState` the client holds by `std::unique_ptr`. It is null until the first
  `SUBSCRIBE`, so other clients pay one pointer, and stays until the client is
  freed, since a message can wait in it after the last channel.

A vector per channel was dropped: when many clients disconnect, finding each
takes quadratic time. `Server::RemoveClient` unsubscribes the client, and so
does its destructor. A publish only marks clients to close, so the sets it
walks stay as they are.

### Sending a message

`PubSub::Publish` encodes a message at most once for each protocol. A frame
below 1 KiB is copied to each subscriber. A larger one becomes a shared string
that every subscriber's `ReplyBuffer` refers to, so 1,000 subscribers of a 1
MiB message hold one copy. A subscriber's own buffer is 1 KiB, not 16. A
message counts as use for the idle sweep, which then leaves it alone.

Each subscriber has one **output side**, which alone appends to its buffer and
writes to its socket: the main thread without I/O threads, and the client's I/O
thread with them. Both work by the same rules:

- **A list.** A client with a new message goes on the side's list once.
  `BeforeSleep` writes to 128 of them, prefetching the state of those that
  follow, and then polls without waiting, so a `PUBLISH` to 10,000 clients does
  not stop everyone else until the last write. It goes on past 128 while the
  next client has 64 KiB or more unsent, so waiting adds little more than that
  to a client's output. A message of 64 KiB or more therefore goes to all its
  subscribers in one iteration, as in Redis.
- **A full socket waits for itself.** A client whose last write left output
  behind has a write callback. A new message is then only appended, and the
  list does not write to it, since each try would walk the whole backlog
  (`ReplyBuffer::FillBlocks`). `FillBlocks` also stops at the 1,024 blocks one
  `writev` takes, so draining a backlog is not quadratic either.
- **Leaving the list.** A client's `PushState` holds its place, and leaving
  puts null there. It leaves when its connection closes, when it becomes an
  ordinary client again, and in `Server::RemoveClient`. The list of running
  soft-limit clocks follows the same rule. Nothing else names a freed client.
- **After the flush.** With `appendfsync always`, no message leaves before the
  writes of its transaction are synced: the list is served only after a flush.
  A write callback that finds its client listed leaves the write to the list,
  and marks the client as writable, so that the list does not skip it.

A client's own message waits in its `PushState`. The `PUBLISH` handler queues
it after its integer reply, and `Client::ExecTransaction` after its last
command, also for a client that left its last channel in the transaction.

**Stopping.** A graceful stop first sends what `PUBLISH` has counted, as Redis
does: after the loop ends, `Server::Run` flushes the AOF and writes once to
every listed client. An I/O thread told to stop takes its queue a last time and
does the same. One write never waits for a stalled client. When a flush fails
with `always`, nothing more is sent.

### Subscribers stay on their I/O threads

Redis moves a subscriber to the main thread, which then makes every write. That
write is nearly all a delivery costs, so here the subscriber stays, and the
message goes to its thread through the queue that returns clients today.

1. **Queueing.** A new `IoThread::QueueOutput(client, frame)` adds an entry to
   a batch the main thread keeps for that thread. The frame is in the batch
   once, however many of the thread's clients get it. The batch enters the
   thread's queue under one lock, with at most one wakeup, before any client of
   the handoff goes back: after the flush with `always`, and otherwise also
   whenever it holds 1 MiB or 65,536 entries.
2. **Who owns what.** While a client is subscribed, its I/O thread is its
   output side, also while the main thread runs its commands: `HandToMain`
   leaves a subscriber's write callback in place. Everything else belongs, as
   today, to the side that holds the client. The main thread encodes the
   client's replies into a string in `PushState` and queues that as an entry
   too, before the client itself, so all stays in order.
3. **Start.** The first `SUBSCRIBE` runs while the main thread holds the
   client, and redirects its replies from there on, behind the flag that
   `AddReply` tests today for AOF replay. What the buffer already holds becomes
   visible to the I/O thread through the queue's lock.
4. **End.** When the requests of the read that left the last channel have run,
   the redirect ends and the client goes back. The I/O thread, which has then
   handled every entry for it, takes it off its lists, and it is an ordinary
   client again.
5. **The reply that ends a connection.** `close_after_reply_` belongs to the
   side that holds the client. The main thread alone sets it, for `QUIT`, a
   protocol error or a failed AOF append, and the I/O thread reads it only once
   the client is back, so after the `+OK` queued before it. From the moment it
   is set, `PubSub` counts the client but queues nothing for it.
6. **Closing.** The thread closes a subscriber whose socket failed or whose
   output passed its limit: at once, or when the client comes back if the main
   thread holds it. It skips later entries for that client. The main thread
   unsubscribes a closed client and queues one last entry. When that comes
   back, nothing names the client any more, and the main thread frees it.
7. **Publishers wait, the main thread never does.** A client whose commands
   sent messages goes back to its thread, with its replies, once no thread is
   **behind**, with more than 8 MiB of frames or 2^20 entries that it has not
   yet tried to write, and once subscribers that **lag**, with more than 4 MiB
   unsent, have taken as many bytes as they were sent since, or three times the
   time that one thread needs to write that many has passed.
8. **A long pipeline stops between two commands**, never inside `EXEC`, when
   what it sent puts a thread behind. The rest runs in a later iteration, so
   after the flush with `always`, and nothing waits for itself. It sets the
   flag that `ProcessCommand` tests after each command today.

The first rule bounds the queues. The one about lag replaces what holds a
publisher back in Redis, whose main thread writes to every subscriber before it
reads the next request. Without it, a publisher that waits for every reply gets
reading clients closed ([measured](#choices-measured-both-ways)). Clients that
do not read cannot stop publishers: the wait also ends by time.

The vectors behind the queues keep up to 1 MiB each and free more once it is
handled, as the AOF's buffer does. A `PUBLISH` reply can leave before its
messages when they are for clients of another thread, as in Redis.

### What a RESP2 subscriber may send

`Client::ValidateRequest` tests `authenticated_` for every command. That test
becomes one of a new flag, `restricted_`: not authenticated, or subscribed in
RESP2. `AUTH`, `HELLO`, `RESET`, subscribing and unsubscribing update it. Only
a restricted client reaches the function that decides, which stays out of line:
`NOAUTH`, then `MISCONF`, then the subscriber's refusal, for which it reads
`CLIENT`'s subcommand and discards the transaction of an `EXEC`.

### Slow subscribers

Today a client past its hard limit closes only after it has read its replies,
and one with 8 MiB unsent is not read from. A subscriber that does not read
would then never close, and could not unsubscribe, as it can in Redis.

While a client is subscribed, the `pubsub` limits apply and its reads never
pause. Its output side checks them as it appends. Over the hard limit, nothing
more is queued and the client closes: without I/O threads in the same
iteration's `BeforeSleep`, with them as in step 6. This covers its own replies:
the main thread stops encoding them at the limit and marks the client, whose
I/O thread closes it when it comes back.

The same append starts and clears the clock of the soft limit. The output side
lists the clients whose clock runs, and its 100 ms cron looks at that list when
it is not empty, so a client also closes when no message follows.

The option is `--client-output-buffer-limit "pubsub <hard> <soft> <seconds>"`,
in bytes, where 0 turns a limit off. Other classes are refused at startup.
`INFO` gains `client_output_buffer_limit_disconnections`, summed over threads.

Four small differences from Redis stay. Every append is checked, not only those
past the client's 16 KiB buffer, so limits below that can close a client Redis
would keep. Unused buffer space is not counted. The soft limit is timed in
milliseconds, not seconds. A RESP3 subscriber's replies start its clock only
with the next message.

### Commands and patterns

The handlers go to `server/commands/pubsub.cpp`, with rows in `kCommandTable`
as `ConnectionCommand`: the AOF never gets them, and its replay refuses them.

Patterns also stand in a vector, each with the first 8 bytes of its literal
start (what comes before `*`, `?`, `[` or `\`) and their mask. A `PUBLISH`
compares those with the channel's first 8 bytes, without reading the pattern,
and calls `utils::MatchesGlob` only for the ones that fit. The pattern's dict
entry keeps its place in the vector, so leaving one needs no search.

`MatchesGlob` is rewritten, for two reasons:

- It is slower than Redis' `stringmatchlen`. A loop that compares plain
  characters first, and after a `*` skips to where its literal can match, beats
  both.
- It differs from Redis for 152,520 of 20 million random patterns: a class
  without its `]` (`[ab`), an empty name against a pattern such as `*`, and, in
  547, a range or an escape at the end of a class (`*[b-]]`, `c[\--b]`). The
  new one reads classes as `stringmatchlen_impl` does and differs for none.
  This corrects `SCAN` too: today `MATCH [ab` finds the key `[ab`, where Redis
  finds `a`. `SCAN`'s `*` keeps matching the empty key, as in Redis.

## Performance

The numbers are of a throwaway prototype, without the soft limit, against Redis
8.12.2 on a Linux x86_64 machine with four CPUs (AMD EPYC 7763) that also ran
the load: medians of three alternating rounds, and one to three runs for the
choices. The prototype and programs are in comments on this file's pull
request.

### What each path costs

| Path | Here | Redis 8.12.2 | Grows with |
| --- | --- | --- | --- |
| `PUBLISH` itself | one lookup, one encoded frame per protocol, no allocation below 1 KiB | one lookup, an object for each argument | patterns |
| One delivery, small | one copy, at most one `write` | eight appends (`addReplyPubsubMessage`), one `write` | subscribers |
| One delivery, 1 KiB or more | one 80-byte node, no copy, one `writev` | a copy: pushes may not share the message (`isCopyAvoidPreferred`) | subscribers |
| One delivery, main thread, with I/O threads | a 16-byte entry | the same as without them | subscribers |
| One pattern | 8 bytes compared, then the matcher if they fit | the matcher | distinct patterns |
| `SUBSCRIBE` to a new name | one hash, one allocation, two table slots | two hashes, five allocations | names given |
| Disconnect | one slot freed per subscription, no hash | two or three hashes per subscription | the client's subscriptions |
| Subscriber on an I/O thread | nothing moves | the thread is paused and the socket moved (`keepClientInMainThread`), then back | clients that subscribe |

### Measured against Redis

| Case | Redis, 1 thread | Here, 1 thread | Redis, 4 threads | Here, 4 threads |
| --- | --- | --- | --- | --- |
| 100 bytes to one idle client, until it has them (p50) | 51 µs | 43 µs | 66 µs | **70 µs** |
| 50 publishers, 400 channels with one client each, 16 in a pipeline | 203k/s | 518k/s | 226k/s | 336k/s |
| 100 bytes to 100 clients, 64 in a pipeline, deliveries | 4.5M/s | 6.6M/s | 4.1M/s | 10.7M/s |
| 3,000 bytes to 100 clients, 32 in a pipeline | 0.51M/s | 0.74M/s | 0.49M/s | 1.51M/s |
| 1 MiB to 100 clients, 30 in a pipeline | 1.6k/s | 4.2k/s | 1.7k/s | 5.5k/s |
| 1 MiB to 100 clients, one at a time | 1.7k/s | 4.2k/s | 1.7k/s | 5.4k/s |
| 100 bytes to 10,000 clients, until all have them | 141 ms | **145 ms** | 141 ms | 72 ms |
| Longest `PING` of another client meanwhile | 135 ms | 3.7 ms | 132 ms | 4.7 ms |
| Main thread for each delivery, 1,000 clients | 6.5 µs | 1.2 µs | 6.7 µs | 0.05 µs |
| 1,100 bytes to a client that stopped reading, server CPU: first 6,000, last 6,000 of 24,000 | 25, 28 µs | 21, 19 µs | 51, 53 µs | **63, 60 µs** |
| 1,000 patterns that do not match: other start, same start, leading `*` | 11, 39, 99 µs | 1.4, 20, 23 µs | | |
| `SUBSCRIBE` of one client to 200,000 names, each | 1.28 µs | 0.49 µs | | |
| Pause when that client disconnects | 132 ms | 16 ms | | |

No client that read was closed. With one thread, messages to 1,000 clients join
before a write, hence 1.2 µs. Three rows are below Redis:

- **A lone message with I/O threads**, and one to a client that stopped
  reading, wake one more thread: 4 µs of latency, about 9 µs of CPU. In return
  the main thread spends a hundredth of Redis' time on a large fan-out. Without
  I/O threads, the default, there is no hop.
- **10,000 clients on one thread** take 3% longer, the price of polling 78
  times meanwhile, so that others wait 4 ms and not 135. When the server does
  nothing else it is a tie (144.6 against 144.8 ms).

### Choices measured both ways

| Choice | Measured | Taken |
| --- | --- | --- |
| Publishers that outrun readers: go on, or wait | 1 MiB to 100 clients that read, 4 threads: 100 or 0 of them closed. Waiting, 64 messages a second, one at a time; Redis 17, 0 closed | wait |
| Try a full socket for each message, or leave it to its write callback | 27 to 35 or 19 to 24 µs a message, 1 thread; 67 to 73 or 59 to 63, 4 threads | leave it |
| Clients written to in one iteration, of 10,000: 64, 128, 256 or all | others wait 4, 4, 6 or 143 ms; all have it after 149 to 167, 149, 142 to 149 or 148 to 154. Without reading ahead 150 to 158, with it 146 to 147 | 128, reading ahead |
| Entries a thread may be behind: 2^18 or 2^20 | 10.8M or 13M deliveries a second to 3,000 clients; 341 or 430 MiB at worst | 2^20 |
| Copy a frame, or share it | 700 bytes: no difference; 1,500: 3.25 or 3.14 µs; 4,000: 3.8 or 3.5 µs | share from 1 KiB, not the 4 KiB replies use |
| Today's `MatchesGlob`, or the new loop | 12, 128 and 189 ns, or 4, 16 and 21, for the three kinds of pattern above (Redis: 5, 24, 79) | the new loop |
| Patterns in the dict, or beside it with 8 bytes each | 4.1 or 1.8 µs for 1,000 patterns with another start | beside it |
| A set for every channel, or a lone client in the entry | 320 or 94 bytes for a name of 16; 55 or 16 ms to disconnect from 200,000 | in the entry |

### Memory

- **A subscription:** 94 bytes with a 16-byte name when the channel has one
  client (Redis: 208). A second one adds a set of 200 bytes, and each further
  one 22 to 42. Nothing limits a client's names, as in Redis.
- **A subscriber:** 1.0 to 1.5 KiB while messages arrive, and none while idle.
- **Unsent output:** at most the hard limit for each subscriber, 32 MiB, or 8
  MiB for longer than 60 s, plus 8% for nodes at 1 KiB a message. So 1,000 that
  stop reading can hold 31 GiB, as in Redis, unless the option lowers it.
- **One pipeline:** the most small messages one read holds, 2,184 to 10,000
  clients, took 742 MiB for a moment, and 430 with I/O threads, where Redis
  took 184 and 169: it reads 16 KiB at a time, this server 64.

### Targets

- Every row against Redis: the median of three alternating rounds is at least
  as fast as the latest Redis on the same machine, or the ranges overlap. The
  three rows above: a lone message within 15%, one to a stalled client within
  25%, 10,000 clients on one thread within 6%.
- No subscriber that reads is closed where Redis closes none.
- With I/O threads, a delivery to one of 1,000 clients costs the main thread at
  most 0.1 µs.
- Without subscribers, the benchmark's tolerances (1% for instructions). The
  prototype took 1.4% fewer to 0.4% more, by what the compiler inlines. By
  design no command, reply or change of thread pays: `restricted_` takes the
  place of `authenticated_`. `EXEC` and `PING` gain a branch, and `BeforeSleep`
  and the 100 ms cron a test for an empty list. A client grows by 24 bytes at
  most and stays in the allocator's 640-byte class.

## Risks

- **A subscriber's memory has two owners**, by field: the main thread runs its
  requests while its I/O thread writes. A mistake is a data race or a use after
  free, so this is phase 1, alone. Under ThreadSanitizer and AddressSanitizer,
  with bounds so low that publishers wait and stop, clients that subscribe,
  publish to themselves, unsubscribe, quit and vanish got 4.6 million messages
  in order, without a report. Without the rule for leaving the list,
  AddressSanitizer reports a use after free within 20 s.
- **A client that reads can still be closed** when it falls 32 MiB behind, as
  in Redis. Phase 5 compares how many are, and the option raises the limit.
- **A publisher waits for others' sockets.** The wait ends by time even when
  none reads: with 20 stalled and 10 that read, it sent 280 messages of 1 MiB a
  second (Redis: 145).
- **The order of a client's own messages** is how clients match replies to
  requests. The comparison with Redis covers it.

## Phases

Each phase updates `docs/design.md`, the README of what it changes and the
rules of `CLAUDE.md` it touches. New comparisons go into
`scripts/compare_with_redis.py`, which CI runs. The pull request states the
speed, measured on one Linux machine in three alternating rounds. The benchmark
workflow judges clients without pub/sub.

### Phase 1: Output for a client its I/O thread owns

- **Status:** planned
- **Needs:** none
- **Adds:** `IoThread::QueueOutput`, the kinds of entry and what the queues
  keep, `PushState` with redirected replies, the list and how clients leave it,
  the cap in `FillBlocks`, the counts of what is behind and lags, the last
  entry before a client is freed, and the last pass before a thread stops.
  `CLAUDE.md`'s rule that a client belongs to one side at a time gains the
  exception. Only tests call it yet.
- **Checks:** `IoThreadTest` queues numbered frames for 16 clients that start
  and end being subscribers while their peers send numbered `ECHO` pipelines:
  all come once and in order. In another case 300 clients of one thread, more
  than an iteration writes to, unsubscribe, go on or disconnect while listed.
  Others are a peer that closes at each step, a reply that ends the connection
  between frames, a full socket, and `Pause` and `Stop` with entries queued.
- **Speed:** a new benchmark `IoThreadOutput` queues 100 bytes for 1,000
  clients on three threads: at most 0.1 µs of the main thread for each
  (prototype: 0.05, Redis: 6.7). To a client with a full socket, the 20,000th
  message costs no more than the 1,000th. `SET` and `GET` with `--io-threads 4`
  stay as fast as on `main`, in `compare_builds.py`.

### Phase 2: The registry of channels

- **Status:** planned
- **Needs:** 1
- **Adds:** `PubSub` with subscribing, unsubscribing and publishing to
  channels, `Client::AddPush`, the encoded messages, shared from 1 KiB, the 1
  KiB buffer and its sweep, and the hard limit, for a subscriber's own replies
  too. No command uses it yet.
- **Checks:** `PubSubTest` runs random operations against a `std::map` model
  and compares counts and receivers. It checks the bytes against ones captured
  from Redis in both protocols, that a large message is held once, that a
  client over the limit is marked while others get the message, and that one
  about to close is counted and gets nothing. `ClientTest` checks that the
  sweep keeps the buffer while messages arrive.
- **Speed:** new benchmarks `PubSub*`: at most 0.45 µs and 110 bytes for a new
  name of 16 bytes (Redis: 1.28 µs for the command, 208 bytes), 0.15 µs to drop
  one on disconnect (0.66), and 0.15 µs a delivery for a `PUBLISH` of 100 bytes
  to 1,000 clients in memory. Later phases compare with the last one.

### Phase 3: A load program, and pushes in the client library

- **Status:** planned
- **Needs:** none
- **Adds:** `benchmarks/pubsub_load.cpp`, which drives either server through
  the rows of [Performance](#measured-against-redis), a script that alternates
  rounds, and the `>` type in the CLI's `resp_parser::Parse`.
- **Checks:** `RespParserTest` covers pushes: whole, split at every byte,
  nested, and between replies. The program's check of what it received has its
  own test: a missing message and one out of order fail.
- **Speed:** no hot path: the server does not change.

### Phase 4: SUBSCRIBE, UNSUBSCRIBE and PUBLISH

- **Status:** planned
- **Needs:** 2, 3
- **Adds:** the three commands without I/O threads: `Server`'s list,
  `restricted_` with its refusals, `PING` for subscribers, the order of a
  client's own messages, reads that never pause, and the writes before a
  graceful stop. With `--io-threads` above 1 they reply an error until phase 5.
- **Checks:** a new integration test: subscribers read, stall, half-close and
  reset, and `PUBLISH`'s count proves that closed ones are gone. One with over
  8 MiB unsent can still unsubscribe. A server stopped right after a `PUBLISH`
  to 1,000 clients has sent all. `ServerTest` holds the AOF's sync: with
  `always` no message leaves before it, or after a failed one.
  `compare_with_redis.py` gains scenarios with several connections that compare
  raw bytes in both protocols: own messages, `EXEC`, refusals with `EXECABORT`
  and subcommands, `QUIT` and a malformed request during a stream.
- **Speed:** every row without patterns meets the [targets](#targets) with one
  thread. Another client's `PING` waits at most 10 ms during a `PUBLISH` to
  10,000 clients (prototype: 3.7, Redis: 135). A subscriber holds at most 2 KiB
  more while messages arrive than when none do.

### Phase 5: The same with I/O threads

- **Status:** planned
- **Needs:** 4
- **Adds:** `PubSub` on top of phase 1, and publishers that wait or stop.
- **Checks:** phase 4's scenarios and test also run with `--io-threads 4`, and
  under ThreadSanitizer. Once subscribers disconnect, the `clients=` counts of
  `INFO threads` return to what they were. A publisher sends 1 MiB messages one
  at a time to 100 clients that read: as many are closed as in Redis, none.
  With only stalled clients it still ends. With `always`, 2,184 empty messages
  to 1,500 clients in one read pass the bound and complete, also in `EXEC`.
- **Speed:** every row without patterns meets the targets with 4 threads: 0.1
  µs of the main thread a delivery, and the lone message within 15% of Redis.

### Phase 6: Limits for slow subscribers

- **Status:** planned
- **Needs:** 5
- **Adds:** the soft limit and its clock, the option
  `--client-output-buffer-limit`, and the `INFO` counter, which also counts
  other clients that pass their hard limit.
- **Checks:** `PubSubTest` drives the clock: a client over the soft limit
  closes after its time and not before, and one that catches up does not.
  `ServerTest` sets small limits through `ServerOptions`, with and without I/O
  threads: a stalled client closes at each limit, and one leaves while its
  clock runs. `ServerOptionsTest` covers the option. The scenarios give both
  servers the same limits, far above 16 KiB: the same clients close, others get
  every message, and both counters read 1.
- **Speed:** a delivery in the `PubSub*` benchmarks takes at most 2% more
  instructions than before (callgrind): an append gains one comparison.

### Phase 7: Patterns

- **Status:** planned
- **Needs:** 4
- **Adds:** `PSUBSCRIBE` and `PUNSUBSCRIBE`, the vector of literal starts, the
  new `utils::MatchesGlob`, and a command index of 512 slots: with ten more
  names, two commands would take one more probe in today's 256.
- **Checks:** `StringsTest` takes a table of patterns and results captured from
  Redis, with all three differences. `compare_with_redis.py` sends `SCAN`
  20,000 seeded random patterns of `*?[]^-\` and letters. `PubSubTest`'s model
  gains patterns. The scenarios compare a client on a channel and several
  patterns: messages, `PUBLISH`'s count and the confirmations'.
- **Speed:** a `PUBLISH` past 1,000 patterns is faster than in Redis for each
  of the table's three kinds. A new benchmark `MatchesGlob` shows no pattern
  slower than on `main`.

### Phase 8: PUBSUB, INFO and RESET

- **Status:** planned
- **Needs:** 7
- **Adds:** `PUBSUB CHANNELS`, `NUMSUB`, `NUMPAT` and `HELP`; the fields
  `pubsub_channels` and `pubsub_patterns` in `INFO stats`; and `RESET`, which
  leaves all channels, drops a transaction and its watched keys, clears the
  name, and goes back to RESP2 and to the state before `AUTH`.
- **Checks:** the scenarios compare each subcommand and its errors with Redis,
  `CHANNELS` in any order. They send `RESET` as a subscriber, in `MULTI`, with
  a watched key and before `AUTH`, with refused commands before and after it,
  also with I/O threads.
- **Speed:** no hot path: `PUBSUB` and `INFO` are for operators, `RESET` for
  connection pools. `CHANNELS` walks every channel, as in Redis.

### Phase 9: Shard channels

- **Status:** planned
- **Needs:** 8
- **Adds:** `SSUBSCRIBE`, `SUNSUBSCRIBE`, `SPUBLISH`, `PUBSUB SHARDCHANNELS`
  and `SHARDNUMSUB`, and `pubsubshard_channels` in `INFO stats`.
- **Checks:** `PubSubTest`'s model gains the third map. The scenarios compare
  the separate counts, a channel and a shard channel of one name, patterns,
  which ignore shard channels, the refusal of `SSUBSCRIBE` in `MULTI`, and a
  RESP2 client that holds only shard channels.
- **Speed:** `SPUBLISH` meets the targets of `PUBLISH` in the load program, and
  `PUBLISH` takes no more instructions than before in the `PubSub*` benchmarks.

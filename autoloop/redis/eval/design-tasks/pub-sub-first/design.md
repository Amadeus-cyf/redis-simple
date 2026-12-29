# Design: Pub/sub

Clients subscribe to channels, or to patterns of channel names, and the
server sends them every message another client publishes there. Nothing is
stored: a message reaches the clients subscribed at that moment. Chat and
notification fan-out, cache invalidation and many client frameworks
(Socket.IO's Redis adapter, Celery, Django Channels) need it.

Redis behavior below is from the source of Redis 8.12.2, the latest release,
and was checked against that server, built from source.

## Goal

- `SUBSCRIBE`, `UNSUBSCRIBE`, `PUBLISH`, `PSUBSCRIBE`, `PUNSUBSCRIBE`,
  `SSUBSCRIBE`, `SUNSUBSCRIBE`, `SPUBLISH`, `PUBSUB` and `RESET` reply byte
  for byte as Redis does, in RESP2 and RESP3, with and without
  `--io-threads`.
- A subscriber that stops reading cannot hold the server's memory: Redis'
  `pubsub` output buffer limits apply, with Redis' defaults.
- Every path a message takes is at least as fast as on Redis 8.12.2 on the
  same machine ([Performance](#performance) names the one exception), and
  with `--io-threads` the main thread no longer writes to subscribers.
- A server nobody subscribes on runs commands as fast as today.
- What later features need exists: a client the main thread writes to
  without a request from it, output limits per class of client, and pushes.
  Replication, blocking commands, client tracking, `MONITOR` and keyspace
  notifications all start from these.

## Left out

- **Keyspace notifications** (`notify-keyspace-events`). Every write command
  must name its events, which is a feature of its own. It will publish
  through this design's `PubSub`.
- **Client tracking and `MONITOR`.** They need what this design builds, and
  have rules of their own.
- **ACL channel rules, cluster rules** (a shard channel's slot, the cluster
  bus) **and replicating `PUBLISH`.** This server has one user, no cluster
  and no replicas. Shard channels work as on a Redis outside cluster mode.
- **`CLIENT` and `CONFIG` subcommands**, such as `CLIENT REPLY` and changing
  the limits at run time. The limits are a startup option.
- **`pubsub_clients` in `INFO`.** Redis prints it in the `clients` section,
  which this server does not have.
- **New limits for other clients.** They keep today's: reads pause at 8 MiB
  of unsent replies and the client closes past 64 MiB.
- **A limit on the output of all clients together** (`maxmemory-clients`,
  which Redis leaves off). [Memory](#memory) says what that means.

## How Redis does it

| Behavior | Where in Redis 8.12.2 |
| --- | --- |
| Two maps, channel → clients and pattern → clients, and the same sets per client | `pubsub.c`: `pubsubSubscribeChannel`, `pubsubSubscribePattern` |
| One confirmation per name, with the client's channels + patterns; a repeated name confirms again with the same count | `pubsub.c`: `subscribeCommand`, `addReplyPubsubSubscribed` |
| `UNSUBSCRIBE` confirms names that were not subscribed; without names it leaves all, and with none left confirms once with a null name | `pubsub.c`: `pubsubUnsubscribeChannel`, `pubsubUnsubscribeAllChannelsInternal` |
| `PUBLISH` sends to the channel's clients, then to each matching pattern's, and returns the number of deliveries, so a client on the channel and two patterns counts three times | `pubsub.c`: `pubsubPublishMessageInternal` |
| Messages and confirmations are arrays in RESP2 and pushes (`>`) in RESP3 | `pubsub.c`: `addReplyPubsubMessage`, `addReplyPubsubPatMessage` |
| A client's own message follows the reply to its `PUBLISH`; inside `MULTI` it follows the whole `EXEC` reply. Confirmations stay in place | `networking.c`: `_addReplySegmentsToBufferOrList`, `cmdHasPushAsReply`; `server.c`: `afterCommandEx` |
| A RESP2 subscriber may only send the subscribe family, `PING`, `QUIT` and `RESET`. Unknown commands, arity, `NOAUTH` and `MISCONF` are checked first. `EXEC` runs queued commands without this check | `server.c`: `processCommand` |
| `PING` of a RESP2 subscriber replies `["pong", <argument or "">]` | `server.c`: `pingCommand` |
| Patterns match with `stringmatchlen` | `util.c`: `stringmatchlen_impl` |
| `PUBLISH` is never written to the AOF, alone or in `MULTI` | `pubsub.c`: `publishCommand` (propagates to replicas only) |
| Limits 32 MiB at once, or 8 MiB for more than 60 s. Checked at each append and once a second per client; the client closes and its unsent output is dropped | `config.c`: `clientBufferLimitsDefaults`; `networking.c`: `checkClientOutputBufferLimits`, `closeClientOnOutputBufferLimitReached`; `server.c`: `clientsCronRunClient` |
| A closing or reset client leaves its channels without confirmations | `networking.c`: `clearClientPubSubState`, `resetCommand` |
| With I/O threads, a subscriber moves to the main thread for as long as it is subscribed, and then goes back to one | `iothread.c`: `isClientMustHandledByMainThread`, `keepClientInMainThread`, `assignClientToIOThread`; `networking.c`: `handleClientsWithPendingWrites` |
| Shard channels are a separate set of names with a count of their own, and patterns ignore them. `SSUBSCRIBE` is refused inside `MULTI` | `pubsub.c`: `ssubscribeCommand`, `spublishCommand` |

What the running server showed beyond the source:

- With limits of 4 MiB, 1 MiB and 2 s, a stalled subscriber closed at
  4.4 MiB, in the middle of a `PUBLISH` that still counted it. One over the
  soft limit closed after 2.9 s without any further message. One message
  larger than the hard limit closes even a subscriber that reads.
- Six of seven clients on three I/O threads subscribed: `io_thread_0` (the
  main thread) held the six. After `UNSUBSCRIBE` they were back at 3, 2, 2.
- `PSUBSCRIBE *` does not receive a message to the channel with the empty
  name.

## How this server does it

### The registry

A new class `PubSub` (`server/pubsub.h`, `server/pubsub.cpp`) belongs to
`Server`, which declares it before its clients so that it outlives them.
Commands reach it through a pointer in `ServerContext`; the contexts that
AOF replay and tests build leave it null. Only the main thread uses it.

- A channel's clients: `Dict<std::string, Subscribers>`. `Subscribers` is one
  word: the client itself while there is one, and a `HandleSet<Client*>` from
  the second on. Patterns and shard channels each get such a map in their
  phase.
- A client's channels: a `HandleSet` of the dict's entry handles, in a
  `PushState` the client holds by `std::unique_ptr`. It is null until the
  first `SUBSCRIBE`, so other clients pay one pointer.

Each name is stored and hashed once, a publish is one lookup and one walk,
and a disconnect costs the client's own subscriptions, whose stored hashes
find them. A vector per channel was dropped: when many clients disconnect,
finding each in it costs time quadratic in their number, and the walk it
would speed up is not what a delivery costs.

`Server::RemoveClient` unsubscribes the client, and so does the client's
destructor, for clients freed without it when the server stops. A publish
never changes the sets it walks: it only marks clients that must close.

### Sending a message

`PubSub::Publish` encodes a message at most once for each protocol, into a
string it keeps. A frame below 1 KiB is copied to each subscriber. A larger
one becomes a shared string that every subscriber's `ReplyBuffer` refers to,
so 1,000 subscribers of a 1 MiB message hold one copy. A subscriber's own
buffer is 1 KiB, not 16, and the idle sweep leaves it alone while messages
arrive.

Without I/O threads, a client with a new message goes on a list of the
server, through a small interface `Server` implements, so commands still
never depend on a running server. `BeforeSleep` serves the list after the AOF
flush and the replies of `ReleaseHeldReplies`.

It writes to **64 clients in each iteration** and then polls without waiting,
so a `PUBLISH` to 10,000 clients does not stop everyone else until the last
write. It goes on past 64 while the next client has 64 KiB or more unsent, so
waiting adds little more than that to a client's output.

With `appendfsync always`, no message leaves before the writes of its
transaction are synced: the list is served only after a flush, and a write
callback skips a client on the list as it skips one that `AwaitsFlush`.

A client's own message waits in its `PushState`. The `PUBLISH` handler queues
it after its integer reply. Within a transaction, `Client::ExecTransaction`
queues what waits once the last command has run.

### Subscribers stay on their I/O threads

An I/O thread owns its clients' sockets and output, so the main thread cannot
write to them. Redis moves a subscriber to the main thread, which then makes
every write. That write is nearly all a delivery costs, so here the
subscriber stays, and the message goes to its thread through the queue that
returns clients today.

1. **Queueing.** A new `IoThread::QueueOutput(client, frame)` adds an entry
   to a batch the main thread keeps for that thread. The frame is in the batch
   once, however many of the thread's clients get it. The batch enters the
   thread's queue under one lock, with at most one wakeup, before any client
   of the handoff goes back, and with `appendfsync always` after the flush.
2. **Who owns what.** While a client is subscribed, its reply buffer and its
   socket belong to the I/O thread, also while the main thread runs its
   commands. The main thread encodes the client's replies into a string in
   `PushState` and queues that as an entry too, before the client itself. So
   the queue's order is the order in which the main thread ran everything:
   a message published before a client's `PING` ran comes before its reply,
   and none comes after an `UNSUBSCRIBE`'s confirmation.
3. **Start.** The first `SUBSCRIBE` runs while the main thread holds the
   client, and redirects its replies from there on. What the buffer already
   holds was written before the entry was queued, and the queue's lock makes
   it visible to the I/O thread. The redirect hides behind the flag that
   `AddReply` tests today for AOF replay, so other clients pay nothing.
4. **End.** When the requests of the read that left the last channel have
   run, the redirect ends, and the client goes back with a mark that says so.
   The I/O thread has then handled every entry for it, and it is an ordinary
   client again.
5. **Writing.** The thread appends the entries it took to the clients'
   buffers, and writes to those clients 64 at a time, by the same rule as the
   main thread above, handling its other clients in between.
6. **Closing.** The thread closes a subscriber whose socket failed or whose
   output passed its limit: at once, or when the client comes back if the main
   thread holds it. It skips later entries for that client. The main thread
   unsubscribes a closed client and queues one last entry. When that comes
   back, nothing names the client any more, and the main thread frees it. A
   client that is not subscribed is freed as today.
7. **Too much queued.** The main thread waits when a thread has not yet taken
   8 MiB of frames or a million entries. An I/O thread never waits for the
   main thread, so this always ends.

`IoThread::Message` and `IoThread::Handoff` each have a `bool` today. Both
become enums. A `PUBLISH` reply can leave before its messages when the two
clients are on different threads, as in Redis with I/O threads.

Moving subscribers to the main thread was dropped, with or without I/O threads
that help it write ([why](#choices-measured-both-ways)).

### What a RESP2 subscriber may send

`Client::ValidateRequest` tests `authenticated_` for every command. That
test becomes one of a new flag, `restricted_`: not authenticated, or
subscribed in RESP2. It is updated where one of these changes: `AUTH`,
`HELLO`, `RESET`, subscribing and unsubscribing. Only a restricted client
reaches the function that decides, in Redis' order: `NOAUTH`, then
`MISCONF`, then the subscriber's refusal. So the check costs other clients
nothing. Refusals also call `multi_.MarkRejected`, as the others do.

### Slow subscribers

Today a client past its hard limit closes only after it has read its replies
(`close_after_reply_`), and one with 8 MiB unsent is not read from. Neither
suits a subscriber: one that does not read would never close, and Redis
still runs the `UNSUBSCRIBE` of one with much unsent.

While a client is subscribed, the `pubsub` limits apply and its reads never
pause. The thread that owns its output checks them as it appends a message:
the main thread, or the client's I/O thread. Over the hard limit, nothing
more is queued and the client closes: without I/O threads in the same
iteration's `BeforeSleep`, with them as in step 6. Replies the main thread
encodes in `PushState` during one read are held to the hard limit too.

The same append starts and clears the clock of the soft limit. The owning
thread lists the clients whose clock runs, and its 100 ms cron looks at that
list only when it is not empty, so a client also closes when no message
follows.

The option is `--client-output-buffer-limit "pubsub <hard> <soft>
<seconds>"`, in bytes, where 0 turns a limit off. Other classes are refused
at startup. `INFO` gains `client_output_buffer_limit_disconnections`, the sum
of a counter each thread keeps.

Three small differences from Redis stay: unsent bytes are counted without
unused buffer space, the soft limit is timed in milliseconds instead of whole
seconds, and a RESP3 subscriber's replies start its clock only with the next
message. The hard limit covers those replies at once.

### Commands and patterns

The handlers go to `server/commands/pubsub.cpp`, with rows in
`kCommandTable` as `ConnectionCommand`: they are never written to the AOF,
and AOF replay refuses them. `HandlePing` gets one branch.

Patterns also stand in a vector, each with the first 8 bytes of its literal
start (what comes before `*`, `?`, `[` or `\`) and their mask. A `PUBLISH`
compares those with the channel's first 8 bytes, without reading the pattern,
and calls `utils::MatchesGlob` only for the ones that fit. The pattern's dict
entry keeps its place in the vector, so leaving one needs no search.

`MatchesGlob` is rewritten, for two reasons:

- It is slower than Redis' `stringmatchlen`. A loop that compares plain
  characters first, and after a `*` skips to the next place its literal can
  match, is faster than both.
- It differs from Redis in two cases. In 20 million random patterns, all
  186,255 differences were a class without its `]` (`[ab`), or an empty name
  against a pattern such as `*`. Following Redis also corrects `SCAN`: today
  `MATCH [ab` finds the key `[ab`, where Redis finds `a`. `SCAN`'s `*` keeps
  matching the empty key, as in `scanGenericCommand`.

## Performance

The numbers come from a throwaway prototype of this design against Redis
8.12.2 with jemalloc, on a Linux x86_64 machine with four CPUs (AMD EPYC
9V45) that also ran the load. Against Redis they are medians of three
alternating rounds; the choices had one to three runs each. The prototype has
no soft limit, and the phases' pull requests measure again.

### What each path costs

| Path | Here | Redis 8.12.2 | Grows with |
| --- | --- | --- | --- |
| `PUBLISH` itself | one lookup, one encoded frame per protocol, no allocation below 1 KiB | one lookup, an object for each argument | patterns |
| One delivery, small | one copy, one `write` | eight appends (`addReplyPubsubMessage`), one `write` | subscribers |
| One delivery, 1 KiB or more | one 80-byte node, no copy, one `writev` | a copy: pushes may not share the message (`isCopyAvoidPreferred`) | subscribers |
| One delivery, main thread, with I/O threads | a 16-byte entry | the same as without them | subscribers |
| One pattern | 8 bytes compared, then the matcher if they fit | the matcher | distinct patterns |
| `SUBSCRIBE` to a new name | one hash, one allocation, two table slots | two hashes, five allocations | names given |
| Disconnect | one slot freed per subscription, no hash | two or three hashes per subscription | the client's subscriptions |
| Subscriber on an I/O thread | nothing moves | the thread is paused and the socket moved (`keepClientInMainThread`), then back | clients that subscribe |

A `PUBLISH` to 300 idle clients made 301 writes and one read without I/O
threads (`strace`), and 305 and 5 with them, for the wakeups.

### Measured against Redis

| Case | Redis, 1 thread | Here, 1 thread | Redis, 4 threads | Here, 4 threads |
| --- | --- | --- | --- | --- |
| 100 bytes to one idle client, until it has them (p50) | 36 µs | 36 µs | 43 µs | **47 µs** |
| 50 publishers, 400 channels with one client each, 16 in a pipeline | 179k/s | 262k/s | 217k/s | 239k/s |
| 100 bytes to 100 clients, 64 in a pipeline, deliveries | 6.6M/s | 8.9M/s | 6.3M/s | 8.8M/s |
| 3,000 bytes to 100 clients, 32 in a pipeline | 0.72M/s | 1.28M/s | 0.66M/s | 1.48M/s |
| 1 MiB to 100 clients, 30 in a pipeline | 2.6k/s | 7.0k/s | 2.0k/s | 8.1k/s |
| 100 bytes to 10,000 clients, until all have them | 109 ms | 113 ms | 108 ms | 55 ms |
| Longest `PING` of another client meanwhile | 95 ms | 1.1 ms | 91 ms | 1.7 ms |
| Main thread for each delivery, 1,000 clients | 6.4 µs | 6.1 µs | 5.9 µs | 0.06 µs |
| 1,000 patterns that do not match: other start, same start, leading `*` | 18, 38, 43 µs | 0.7, 11, 6.5 µs | | |
| `SUBSCRIBE` of one client to 200,000 names, each | 0.78 µs | 0.29 µs | | |
| Pause when that client disconnects | 137 ms | 12 ms | | |

- **The one row below Redis** is the lone message with I/O threads: it wakes
  one more thread, 4 µs. What weighs more is the main thread, which every
  other client shares. It spends 12 µs on that message where Redis spends 17,
  and a hundredth of Redis' time on a large fan-out. Without I/O threads, the
  default, there is no such hop.
- **10,000 clients on one thread** is a tie: the `write` calls are the time,
  and the rounds' ranges overlap (109 to 113 ms here, 109 to 111 in Redis).
- **The first `SUBSCRIBE` of a client that was idle** takes 14.1 µs against
  12.2, and so does any first request (`PING`: 13.2 against 10.9), because
  idle clients here keep no buffers. Pub/sub adds nothing to that gap.

### Choices measured both ways

| Choice | Measured | Taken |
| --- | --- | --- |
| Subscribers on the main thread, as in Redis; there with I/O threads helping it write; or on their own I/O threads | 5.3, 1.8 and 0.05 µs of the main thread for each delivery to 1,000; lone message 41 µs on the main thread, 47 on their own | their own I/O threads |
| Write to all at once, or 64 in each iteration | others wait 96 or 1.1 ms for 10,000 clients; same deliveries per second | 64 |
| Copy a frame, or share it | 700 bytes: no difference; 1,500: 9.6 or 8.8 µs; 4,000: 10.5 or 9.9 µs | share from 1 KiB, not the 4 KiB replies use |
| A subscriber's buffer of 16 KiB, or of 1 | same speed; 10 to 13 KiB of memory for each active one, or 1.4 to 4.6 | 1 KiB |
| Today's `MatchesGlob`, or the new loop | 29, 61 and 56 ns, or 5, 9 and 4, for the three kinds of pattern above | the new loop |
| Patterns in the dict, or beside it with 8 bytes each | 29 or 0.7 ns for a pattern with another start | beside it |
| A set for every channel, or a lone client in the entry | 310 or 73 bytes for a name of 16; 39 or 12 ms to disconnect from 200,000 | in the entry |
| `HandleSet`, or a vector | 0.8 to 1.9 or 0.2 ns for each client walked, before a write of 5 µs | `HandleSet`, which exists |

### Memory

- **A subscription:** about 75 bytes with a 16-byte name when the channel has
  one client (Redis: about 127). A second one adds a set of 200 bytes, and
  each further one 22 to 42. Nothing limits a client's names, as in Redis.
- **A subscriber:** a buffer of 1 KiB while messages arrive (1.4 to 4.6 KiB of
  resident memory, against 1.1 in Redis), and none while idle.
- **Unsent output:** at most the hard limit for each subscriber, 32 MiB, or 8
  MiB for longer than 60 s, plus 8% for nodes at 1 KiB a message. That is the
  most the feature can take: 1,000 subscribers that all stop reading can hold
  31 GiB, as in Redis. Messages of 1 KiB or more count for each client but are
  stored once, so clients that lag on one channel share 32 MiB of them.
- **The I/O threads' queues:** 8 MiB of frames and 16 MiB of entries for each
  thread, plus what one handoff adds.

`--client-output-buffer-limit` lowers what subscribers that stall can hold.

### Targets

- Every row of the table against Redis: at least as fast as the latest Redis
  on the same machine, or the ranges of three alternating rounds overlap. The
  lone message with I/O threads: within 15% of Redis.
- With I/O threads, a delivery to one of 1,000 clients costs the main thread
  at most 0.1 µs.
- Without subscribers, the benchmark's tolerances, and by design:

| Path | Change for a server without subscribers |
| --- | --- |
| Every command | none: `restricted_` is tested in place of `authenticated_` |
| Every reply | none: `CanQueueReply` keeps its code, and `AddReply` its one flag |
| Command lookup | none: with ten more names, `ZRANK` and `ZREVRANGEBYSCORE` would take one more probe in the 256-slot index. The pattern phase, the first to cause it, doubles the index, and then no name takes more than today |
| `EXEC`, `PING` | one branch |
| A client that changes threads | none: the entry's kind is an enum where it was a `bool` |
| `BeforeSleep`, on each thread | one test for an empty list |
| The 100 ms cron, on each thread | one test for an empty list |
| Each client | 24 bytes at most: a pointer, the soft limit's clock and flags. `Client` is 608 bytes on Linux x86_64 and stays in the allocator's 640-byte class |

## Risks

- **A subscriber's memory has two owners**, by field: the main thread runs its
  requests while its I/O thread writes. A mistake is a data race or a use
  after free, so this is phase 1, alone. The prototype kept to the rules
  above: 25 million messages to clients that subscribe, publish to
  themselves, unsubscribe and vanish came in order, and ThreadSanitizer,
  which ran for a third of them, found no race.
- **A fast fan-out reaches the limit sooner.** A client may have 32 MiB
  unsent. With 48 messages of 1 MiB in one pipeline, 100 clients read by one
  thread fell behind the three I/O threads and were closed. Redis' main
  thread needed 2.1 s for the same and closed none. A burst of up to 32 MiB
  never closes a client, and the option raises the limit.
- **Order of a client's own messages.** Clients match replies to requests by
  order, so a push in the wrong place breaks them. The comparison with Redis
  covers it for single commands, pipelines and `EXEC`, in both protocols.
- **`SCAN` replies change** for patterns with an unclosed class, to Redis'.
- **A child process.** It never reads the registry, and no thread is added,
  so saving and rewriting stay as they are.

## Phases

Each phase updates `docs/design.md` and the README of what it changes. A new
comparison with Redis goes into `scripts/compare_with_redis.py`, which CI
already runs, because a phase's pull request cannot change CI's workflows.
Speed is measured by the pull request on one Linux machine, in three
alternating rounds, and stands in its description. The benchmark workflow
also judges every phase for clients that do not use pub/sub.

### Phase 1: Output for a client its I/O thread owns

- **Status:** planned
- **Needs:** none
- **Adds:** `IoThread::QueueOutput`, the kinds of entry in the two queues,
  `PushState` with a client's redirected replies, the list of clients to write
  to, the bound on the queue, and the last entry before a client is freed. Only
  tests call it yet, so nothing changes for a user. This is the riskiest part.
- **Checks:** `IoThreadTest` queues numbered frames for 16 clients while their
  peers send numbered `ECHO` pipelines: every frame and reply comes once, in
  the order the main thread made them. Clients start and end being
  subscribers meanwhile. Other cases are a peer that closes at each step, also
  while the main thread holds the client, a full queue, and `Pause` and `Stop`
  with entries queued. CI runs them under ThreadSanitizer and
  AddressSanitizer. Redis shows none of this to a client, so there is nothing
  to compare.
- **Speed:** a new benchmark `IoThreadOutput` queues 100 bytes for 1,000
  clients on three threads: at most 0.1 µs of the main thread for each
  (prototype: 0.06, Redis: 5.9). `SET` and `GET` with `--io-threads 4` stay as
  fast as on `main`, in `compare_builds.py`.

### Phase 2: The registry of channels

- **Status:** planned
- **Needs:** 1
- **Adds:** `PubSub` with subscribing, unsubscribing and publishing to
  channels, `Client::AddPush`, the encoded messages, shared from 1 KiB, and the
  hard limit that drops a subscriber. No command uses it yet.
- **Checks:** `PubSubTest` runs random operations against a `std::map` model
  and compares counts and receivers. It checks messages and confirmations
  against bytes captured from Redis 8.12.2 in both protocols, that a large
  message is held once for all its subscribers, that a client over the limit
  is marked while the others get the message, and that a client which closes
  leaves every channel.
- **Speed:** new benchmarks `PubSub*`: at most 0.3 µs and 100 bytes for a new
  name of 16 bytes, 0.1 µs to drop one on disconnect, and 2 ns to walk to each
  client of a channel. Whole commands in Redis: 0.78 µs, 127 bytes, 0.70 µs.

### Phase 3: SUBSCRIBE, UNSUBSCRIBE and PUBLISH

- **Status:** planned
- **Needs:** 1, 2
- **Adds:** the three commands, with and without I/O threads: `PubSub` on top
  of phase 1, writing to 64 clients in each iteration, `restricted_`, `PING`
  for subscribers, the order of a client's own messages, and Redis' default
  hard limit of 32 MiB. The CLI's `resp_parser::Parse` learns the `>` type.
  `benchmarks/pubsub_load.cpp`, a program of its own, drives either server
  through the rows of [Performance](#measured-against-redis).
- **Checks:** a new integration test with several connections, registered with
  and without I/O threads. Subscribers read, stall, half-close and reset
  their connections, and `PUBLISH`'s count proves that closed ones are gone.
  `ServerTest` holds the AOF's sync and checks that no message of a
  transaction leaves before it with `always`. `compare_with_redis.py` gains
  scenarios with several connections that compare raw bytes with Redis in both
  protocols, also with `--io-threads 4`, and wait with `PING`, not sleeps.
- **Speed:** every row without patterns against the latest Redis, with 1 and 4
  threads, meets the [targets](#targets), and another client's `PING` waits at
  most 5 ms during a `PUBLISH` to 10,000 clients (prototype: 1.7, Redis: 95).

### Phase 4: Limits for slow subscribers

- **Status:** planned
- **Needs:** 3
- **Adds:** the soft limit and its clock, the option
  `--client-output-buffer-limit`, and the `INFO` counter, which also counts
  other clients that pass their hard limit.
- **Checks:** `PubSubTest` drives the clock: a client over the soft limit
  closes after its time and not before, and one that catches up does not.
  `ServerOptionsTest` covers the option's forms and errors. The scenario
  script gives both servers the same small limits: a stalled subscriber
  closes at the hard limit, or after the soft limit's time without a further
  message, the other subscriber gets every message, and both counters
  read 1.
- **Speed:** a delivery in the `PubSub*` benchmarks takes at most 2% more
  instructions than before (callgrind): an append gains one comparison.

### Phase 5: Patterns

- **Status:** planned
- **Needs:** 3
- **Adds:** `PSUBSCRIBE` and `PUNSUBSCRIBE`, the vector of literal starts,
  the new `utils::MatchesGlob` (which corrects `SCAN` too), and the larger
  command index.
- **Checks:** `StringsTest` takes a table of patterns and results captured
  from Redis, with unclosed classes and empty names, and its two cases that
  differ from Redis today change. `PubSubTest`'s model gains patterns. The
  scenarios with several connections compare a client on a channel and
  several patterns: the count, the messages whatever the order of the
  patterns, and the shared count in confirmations. `SCAN` with the same
  patterns joins the script's fixed cases.
- **Speed:** a `PUBLISH` past 1,000 patterns is faster than in the latest
  Redis for each of the table's three kinds, in the load program. A new
  benchmark `MatchesGlob` shows no pattern slower than on `main`.

### Phase 6: PUBSUB, INFO and RESET

- **Status:** planned
- **Needs:** 5
- **Adds:** `PUBSUB CHANNELS`, `NUMSUB`, `NUMPAT` and `HELP`; the fields
  `pubsub_channels` and `pubsub_patterns` in `INFO stats`, in Redis' place;
  and `RESET`, which leaves all channels, drops a transaction and its watched
  keys, clears the name, and goes back to RESP2 and to the state before
  `AUTH`. If `RESET` exists by then, only leaving the channels is added.
- **Checks:** the scenarios compare each subcommand and its errors with
  Redis, `CHANNELS` in any order. They send `RESET` as a subscriber, in
  `MULTI`, with a watched key, and before `AUTH` on servers with a password.
  With I/O threads, the integration test checks that a reset subscriber still
  gets replies, in order.
- **Speed:** no hot path: `PUBSUB` and `INFO` are for operators, `RESET` for
  connection pools, and no message passes through them. `CHANNELS` walks
  every channel, as in Redis.

### Phase 7: Shard channels

- **Status:** planned
- **Needs:** 6
- **Adds:** `SSUBSCRIBE`, `SUNSUBSCRIBE`, `SPUBLISH`, `PUBSUB SHARDCHANNELS`
  and `SHARDNUMSUB`, and `pubsubshard_channels` in `INFO stats`. Client
  libraries that use shard channels then work here as on one Redis server.
- **Checks:** `PubSubTest`'s model gains the third map. The scenarios compare
  with Redis: the separate counts, a channel and a shard channel of the same
  name, patterns that ignore shard channels, the refusal of `SSUBSCRIBE` in
  `EXEC`, and a RESP2 client that holds only shard channels, which is
  restricted too.
- **Speed:** `SPUBLISH` meets the targets of `PUBLISH` in the load program, and
  `PUBLISH` takes no more instructions than before in the `PubSub*` benchmarks.

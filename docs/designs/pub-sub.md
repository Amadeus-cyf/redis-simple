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
- **Sending messages from the I/O threads.** Redis sends them from the main
  thread too.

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
AOF replay and tests build leave it null.

- A channel's clients: `Dict<std::string, HandleSet<Client*>>`. Patterns and
  shard channels each get such a map in their phase.
- A client's channels: a `HandleSet` of the dict's entry handles, in a
  subscription object the client holds by `std::unique_ptr`. It is null
  until the first `SUBSCRIBE`, so other clients pay one pointer.

Each name is stored once, a publish is one lookup and one walk, and a
disconnect costs the client's own subscriptions. A vector per channel was
dropped: when many clients of one channel disconnect, finding each in it
costs time quadratic in their number. The two containers were tried in this
shape: 3 million random operations against a model, with 57 million clients
walked, gave no difference.

`Client::Close`, which `Server::RemoveClient` calls, unsubscribes the
client. The client's destructor does so too, for clients freed without it
when the server stops. A publish never changes the sets it walks: it only
marks clients that must close.

### Sending a message

`PubSub::Publish` encodes a message at most once for each protocol and
queues it on each subscriber with a new `Client::AddPush`. A frame of 4 KiB
or more is shared (`ReplyBuffer::Append` of a `shared_ptr`), so 1,000
subscribers of a 1 MiB message hold one copy. A smaller one is copied, as
replies are today.

`PubSub` then tells the server that the client has output, through a small
interface `Server` implements, so commands still never depend on a running
server. `Server` calls its `HoldReplies`: the message leaves in
`ReleaseHeldReplies`, after the AOF flush, in one write with whatever else
the client has waiting. With `appendfsync always`, a message published in a
transaction therefore never leaves before the transaction's writes are
synced.

A client's own message waits in its subscription object. The `PUBLISH`
handler queues it after its integer reply. Within a transaction,
`Client::ExecTransaction` queues what waits once the last command has run.

### Subscribers live on the main thread

An I/O thread owns its clients' sockets and output, so the main thread
cannot write to them. As in Redis, a subscriber moves to the main thread,
which then reads its requests and sends its output, and it moves back after
its last unsubscribe. Clients that never subscribe do not move.

Redis pauses the I/O thread for each client it takes
(`unbindClientFromIOThreadEventLoop`). Here the two queues that carry
clients today carry the move:

1. A client runs `SUBSCRIBE` while the main thread holds it
   (`HandedToMain`). After `RunParsedQueries`, `Server::RunHandedOverClients`
   sees that it is subscribed and calls a new `IoThread::Release` with it
   instead of `Return`.
2. The I/O thread removes the socket from its loop and the client from its
   `IdleClientSweeper`, and hands the client over as moved.
3. The main thread calls `ClientFreed` on the I/O thread's count, moves the
   connection to its own loop with a new `Connection::MoveTo`, clears
   `HandedToMain`, adds the client to its own sweeper, starts reading, and
   calls `HoldReplies` for what is queued.

On the way back, `BeforeSleep` collects the clients whose subscriptions
ended, after their replies were released, in the part that runs only with
I/O threads. It skips one that subscribed again or is closing, takes the
socket out of the main loop, and passes the client to `NextIoThread` with a
new `IoThread::Adopt`. That thread treats it as a returned client that is
new to its sweeper: it sends what is unsent, then reads.

Between steps 1 and 3 the main thread owns the client's memory and may queue
messages on it, and the I/O thread touches only its connection. A main-only
field of the client says where it is: on its I/O thread, moving, or on the
main thread. While it is moving, `HoldReplies` is not called, because step 3
does it. The I/O thread cannot close the client meanwhile, as it does not
read or write a client that is handed over. If it cannot remove the socket
from its loop, it closes the connection and hands the client over as closed.

No complete request is lost on the way: `Client::ParseQueries` frames all
the requests it has read, so only a partial one stays in the query buffer,
and the rest is still in the socket, which the main loop reports as
readable. `IoThread::Handoff` and `IoThread::Message` each have a `bool`
today. Both become enums of the same size.

Sending each message through the I/O thread's queue was dropped. The main
thread could not see how much output is unsent, which the limits need, and a
client could be freed while a message for it is queued.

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

While a client is subscribed, its `output_limits_` are the `pubsub` ones and
its reads never pause. `CanQueueReply`, which already checks every append,
does not change. Its rare path for a full buffer marks a subscriber to be
dropped: no more of its commands run, nothing more is queued, and its
connection state becomes an error. `ReplyToQueries`, which already checks
that state, removes it in the same iteration's `BeforeSleep`. If the client
is moving, the state is set when it arrives, since the I/O thread still owns
the connection. Reaching the limit closes the client, as in Redis.

`AddPush` starts and clears the clock of the soft limit, and `PubSub` lists
the clients whose clock runs. `ServerCron` looks at that list only when it is
not empty, so a client also closes when no message follows.

The option is `--client-output-buffer-limit "pubsub <hard> <soft>
<seconds>"`, in bytes, where 0 turns a limit off. Other classes are refused
at startup. `INFO` gains `client_output_buffer_limit_disconnections`.

Three small differences from Redis stay: unsent bytes are counted without
unused buffer space, the soft limit is timed in milliseconds instead of whole
seconds, and a RESP3 subscriber's replies start its clock only with the next
message. The hard limit covers those replies at once.

### Commands and patterns

The handlers go to `server/commands/pubsub.cpp`, with rows in
`kCommandTable` as `ConnectionCommand`: they are never written to the AOF,
and AOF replay refuses them. `HandlePing` gets one branch.

`utils::MatchesGlob` differs from Redis' `stringmatchlen` in two cases. In
20 million random patterns, all 186,255 differences were a class without its
`]` (`[ab`), or an empty name against a pattern such as `*`. The pattern
phase makes it follow Redis, which also corrects `SCAN`'s `MATCH`: today
`MATCH [ab` finds the key `[ab`, where Redis finds `a`. `SCAN`'s `*` keeps
matching the empty key, as Redis special-cases it in `scanGenericCommand`.

### What it costs a server without subscribers

| Path | Change |
| --- | --- |
| Every command | none: `restricted_` is tested in place of `authenticated_` |
| Every reply | none: `CanQueueReply` keeps its code and compares other limits only for subscribers |
| Command lookup | none: with ten more names, `ZRANK` and `ZREVRANGEBYSCORE` would take one more probe in the 256-slot index. The pattern phase, the first to cause it, doubles the index, and then no name takes more than today |
| `EXEC`, `PING` | one branch |
| A client handed over by an I/O thread | one branch |
| `BeforeSleep` | without I/O threads none, with them one test for an empty list |
| `ServerCron`, ten times a second | one test for an empty list |
| Each client | one pointer and two bytes. `Client` is 592 bytes on macOS arm64 and stays in the allocator's 640-byte class |

The benchmark judges each phase's pull request, including the memory of idle
connections on Linux.

## Risks

- **A client on two threads at once.** A mistake in a move is a data race or
  a use after free. So the move is phase 1, alone, with a test that moves
  clients under load, which CI runs under ThreadSanitizer and
  AddressSanitizer.
- **Order of a client's own messages.** Clients match replies to requests by
  order, so a push in the wrong place breaks them. The comparison with Redis
  covers it for single commands, pipelines and `EXEC`, in both protocols.
- **A large fan-out stops the main thread.** `PUBLISH` to 10,000 clients
  makes one write for each in that iteration, as in Redis. Messages of one
  iteration share a write.
- **Memory of a burst.** Each subscriber that gets a message allocates its
  16 KiB reply buffer, and the idle sweep frees it within about two seconds.
  Redis also has 16 KiB for each client. Unsent output is bounded by the
  limits for each client, not for all of them together, as in Redis.
- **Many patterns.** Every `PUBLISH` tests every distinct pattern, as in
  Redis. A server without patterns pays one test.
- **`SCAN` replies change** for patterns with an unclosed class. The new
  replies are Redis'.
- **A child process.** It never reads the registry, and no thread is added,
  so saving and rewriting stay as they are.

## Phases

Each phase updates `docs/design.md` and the README of what it changes. A new
comparison with Redis goes into `scripts/compare_with_redis.py`, which CI
already runs, because a phase's pull request cannot change CI's workflows.

### Phase 1: A client can leave its I/O thread and come back

- **Status:** planned
- **Needs:** none
- **Adds:** `Connection::MoveTo`, `IoThread::Release`, `IoThread::Adopt` and
  the enums in the two queues. Nothing in the server calls them yet, so
  nothing changes for a user. This is the riskiest part.
- **Checks:** `ConnectionTest` moves a connection between two loops with
  input waiting in its socket. `IoThreadTest` moves 16 clients 100 times each
  while their peers send numbered `ECHO` pipelines: every reply comes once
  and in order. Other cases are a peer that closes during a move, a move
  requested while the thread is paused, `Stop` with clients in both queues,
  and which sweeper holds the client. CI runs them under ThreadSanitizer and
  AddressSanitizer. Redis shows none of this to a client, so there is nothing
  to compare.

### Phase 2: The registry of channels

- **Status:** planned
- **Needs:** none
- **Adds:** `PubSub` with subscribing, unsubscribing and publishing to
  channels, the client's subscription object, `Client::AddPush`, the encoded
  messages, and the hard limit that drops a subscriber. No command uses it
  yet.
- **Checks:** `PubSubTest` runs random operations against a `std::map` model
  and compares counts and receivers. It checks messages and confirmations
  against bytes captured from Redis 8.12.2 in both protocols, that a large
  message is held once for all its subscribers, that a client over the limit
  is marked while the others get the message, and that a client which closes
  leaves every channel.

### Phase 3: SUBSCRIBE, UNSUBSCRIBE and PUBLISH

- **Status:** planned
- **Needs:** 1, 2
- **Adds:** the three commands, on the main thread and with I/O threads: the
  server's side of the moves, `restricted_`, `PING` for subscribers, the
  order of a client's own messages, and Redis' default hard limit of 32 MiB.
  The CLI's `resp_parser::Parse` learns the `>` type.
- **Checks:** a new integration test with several connections, registered with
  and without I/O threads. Subscribers read, stall, half-close and reset
  their connections, and `PUBLISH`'s count proves that closed ones are gone.
  With I/O threads, `INFO threads` shows clients leave a thread and return.
  `ServerTest` holds the AOF's sync and checks that no message of a
  transaction leaves before it with `always`. `compare_with_redis.py` gains
  scenarios with several connections that compare raw bytes with Redis in both
  protocols, also with `--io-threads 4`, and wait with `PING`, not sleeps.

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

### Phase 5: Patterns

- **Status:** planned
- **Needs:** 3
- **Adds:** `PSUBSCRIBE` and `PUNSUBSCRIBE`, `utils::MatchesGlob` as Redis'
  `stringmatchlen` (which corrects `SCAN` too), and the larger command index.
- **Checks:** `StringsTest` takes a table of patterns and results captured
  from Redis, with unclosed classes and empty names, and its two cases that
  differ from Redis today change. `PubSubTest`'s model gains patterns. The
  scenarios with several connections compare a client on a channel and
  several patterns: the count, the messages whatever the order of the
  patterns, and the shared count in confirmations. `SCAN` with the same
  patterns joins the script's fixed cases.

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
  With I/O threads, the integration test checks that a reset subscriber
  returns to a thread and still gets replies.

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

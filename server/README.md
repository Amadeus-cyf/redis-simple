# Server

How the server behaves. Persistence has its own pages,
[`aof/README.md`](aof/README.md) and [`rdb/README.md`](rdb/README.md), and
[`docs/design.md`](../docs/design.md) explains how a request flows through the
code.

## Protected mode and authentication

Like Redis, the server starts in protected mode:

- With no password set, it accepts only clients on loopback and answers
  others with a `DENIED` error.
- `--requirepass` sets a password. Clients then send `AUTH <password>`,
  `AUTH default <password>`, or `HELLO <protover> AUTH default <password>`
  before other commands.
- `--protected-mode no` turns the check off, for a trusted network.

## Client sockets

Set up as Redis sets up its own:

- `TCP_NODELAY`: Nagle's algorithm is off, so a reply is not held back for
  the acknowledgment of the one before it.
- Keepalive: the kernel probes a peer silent for 300 seconds (Redis' default
  `tcp-keepalive`, not configurable here), so a client whose machine vanished
  does not keep its connection forever.

## Protocol

- **Requests:** RESP arrays of bulk strings, or the legacy inline syntax,
  quoted and escaped as in `redis-cli`, both framed as Redis frames them.
  Empty lines and empty arrays are skipped. A malformed request gets Redis'
  `Protocol error` reply before the connection closes.
- **Replies:** RESP2 by default. `HELLO 3` switches a connection to RESP3,
  with native null, map, set, and double replies.
- **Limits,** as in Redis:

  | Limit | Value | Redis setting |
  | --- | --- | --- |
  | A bulk string | 512 MiB | `proto-max-bulk-len` |
  | The request buffer | 1 GiB | `client-query-buffer-limit` |
  | A client not yet authenticated | 10 arguments of 16 KiB each | |
  | Pending output | reads pause at 8 MiB and resume below 4 MiB; the connection closes before 64 MiB | |

## Threaded I/O

Off by default, like Redis 8's `io-threads`:

```sh
./build/release/erukv --io-threads 4
```

The count includes the main thread, from 1 (the default) to 128, so
`--io-threads 4` starts three I/O threads. Each runs its own event loop, and
each new connection goes to the I/O thread with the fewest clients and stays
there. For its clients, an I/O thread:

1. Reads the socket and frames the complete requests, without running them.
2. Hands the client to the main thread, which runs the commands in order, so
   commands and data structures stay single-threaded. It flushes the AOF once
   for all the clients that ran in the same event-loop iteration.
3. Gets the client back, writes the replies, and resumes reading. Under
   `appendfsync always` the client comes back after that flush; otherwise as
   its commands run, as in Redis 8, so a reply can leave before the AOF write.

- **Handoffs:** a client belongs to one side at a time. Mutex-guarded queues
  with pipe wakeups carry a whole batch of clients under one lock, and skip
  the wakeup while the receiving thread is awake, as Redis 8 does.
- **Messages to other clients:** the same queues can carry output for clients
  whose socket stays with their I/O thread, for pub/sub, which no command
  uses yet ([the design](../docs/designs/pub-sub.md)).
- **Closing:** a connection is closed on its I/O thread and freed on the main
  thread.
- **Stats:** `INFO stats` reports `io_threads_active`,
  `io_threaded_reads_processed`, and `io_threaded_writes_processed`, and
  `INFO threads` lists each I/O thread's clients, reads, and writes.
- **When it helps:** only when the main thread is the bottleneck, as with
  heavily pipelined traffic on a machine with spare cores. Without pipelining,
  round trips limit throughput, and the default of 1 is as fast.

## Numbers

As in Redis 8:

- Integer arguments must be canonical: no `+`, leading zeros, or `-0`.
- Scores and other floats parse like `strtod`, so `inf` and hex work; range
  bounds also take overflow.
- Scores print as Redis 8 prints them: integers up to 2^62 in full, otherwise
  the shortest digits in `fpconv_dtoa`'s layout, such as `0.00001`, `1e-7`, or
  `6.948674738744653e+5`.

## SCAN and collection encodings

Both follow Redis 8, so `HGETALL`, the other whole-collection replies, and
`*SCAN` return elements in Redis' order while a collection is compact:

- Each step of a hash-table scan visits buckets until it has seen `COUNT`
  elements, or ten times `COUNT` buckets, before filtering by `MATCH` or
  `TYPE`.
- A collection still in a compact encoding (a listpack or an intset) comes
  back whole in one step, with cursor 0.
- The encoding limits are Redis 8's defaults:

  | Collection | Stays compact up to |
  | --- | --- |
  | Hash | 512 entries |
  | Set, sorted set | 128 members; a set of integers stays an intset up to 512 |
  | Any element | 64 bytes |

## Transactions

Redis semantics:

- After `MULTI`, commands are queued and answered with `QUEUED`. `EXEC` runs
  them back to back, with no other client's command in between, and returns
  their replies as one array.
- A command that fails at runtime reports its error in that array; the rest
  still run. A command rejected while queueing (unknown name, wrong arity, or
  `NOAUTH`) makes `EXEC` fail with `EXECABORT`.
- `WATCH` locks optimistically: if a watched key is written, deleted,
  renamed, flushed, or expires before `EXEC`, `EXEC` returns a null reply and
  runs nothing. `EXEC` and `DISCARD` unwatch every key.
- One transaction may queue at most 64 MiB of arguments.

## Freeing memory

- `UNLINK` removes keys at once, and frees a value of more than 64 elements
  later.
- `FLUSHDB`, in both modes, empties the database at once, and frees a
  keyspace of more than 4,096 keys later.
- Redis frees both on a background thread. Here the main thread frees them
  in steps of at most 10 ms per 100 ms cron tick, so freeing millions of
  elements does not hold up other clients, and the memory goes back to the
  system (mimalloc returns only memory the thread that allocated it frees).
- Redis 8 replies to `FLUSHDB SYNC` only once the database is freed; here
  the reply comes at once.

## Code layout

| Where | What |
| --- | --- |
| `server/commands/handlers.h` | every command handler's declaration; each family's `.cpp` keeps its details local |
| `server/commands/command.cpp` | the command table (names, arity, access mode, key positions), with an allocation-free, case-insensitive lookup that dispatches and checks arguments early |
| `server/commands/lookup.h` | typed key lookups, which report `WRONGTYPE` |
| `server/` | reply encoding |
| `server/db/` | database state and Redis object wrappers |
| `server/aof/`, `server/rdb/` | the append-only file, and RDB snapshots |

Commands reach server-wide state (the database, the AOF, the password, the I/O
threads) through the client's `ServerContext`.

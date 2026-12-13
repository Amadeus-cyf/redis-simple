# Append-only file

How the server writes, rewrites, and loads its append-only file (AOF). It
follows Redis 8.12's multi-part AOF (`src/aof.c`), and each server loads the
other's files, with the base in either of Redis' formats. `docs/design.md`
covers the code, and `redis_simple --help` lists the options.

## Enabling

Off by default. Enable it with Redis' options:

```sh
./build/debug/redis_simple --appendonly yes \
  --appenddirname appendonlydir --appendfilename appendonly.aof \
  --appendfsync everysec \
  --auto-aof-rewrite-min-size 67108864 \
  --auto-aof-rewrite-percentage 100
```

## Files

The AOF is a directory (`--appenddirname`, default `appendonlydir`):

| File | Holds |
| --- | --- |
| `appendonly.aof.<n>.base.rdb`, or `.base.aof` | the snapshot of the last rewrite |
| `appendonly.aof.<n>.incr.aof` | the mutations since |
| `appendonly.aof.manifest` | the list of both, in Redis' format |

```
file appendonly.aof.2.base.rdb seq 2 type b
file appendonly.aof.2.incr.aof seq 2 type i
```

- **The base's format:** an RDB snapshot by default (`--aof-use-rdb-preamble
  yes`, following `--rdbcompression` and `--rdbchecksum`), or commands with
  `--aof-use-rdb-preamble no`. On 770,900 keys of every type, the RDB base was
  2.6 times smaller (46 MB against 120 MB), written 1.8 times as fast, and
  loaded about twice as fast.
- **Reading a base** goes by its content, never its name, as in Redis. A file
  that starts with `REDIS` is RDB, whose keys stay until loading ends even when
  their time has passed, as the commands after it expect; then any commands
  after it are replayed, so an old single-file AOF with an RDB preamble loads.
- **Names:** `--appendfilename` (default `appendonly.aof`) is the files' prefix,
  a name without a directory as in Redis, and the manifest quotes names that
  need it. Base and incremental files are numbered separately.
  `--appenddirname` is relative to `--dir`, and unlike Redis takes a path too.
- **First start:** an AOF with no files starts with a base file of the current
  dataset. An existing single-file AOF of that name is upgraded as Redis does:
  listed as the base in a new manifest, then moved into the directory.
- **The manifest** is replaced atomically: written to a temporary file,
  synced, renamed, and the directory synced.

## What is recorded

- Successful mutations, as canonical RESP commands, which are replayed before
  the server accepts clients.
- An `EXEC` with more than one record is written between `MULTI` and `EXEC`
  records, so replay applies the transaction whole; one cut off at the end of
  the file is dropped.
- Relative expirations, as absolute times in milliseconds.

## Writing and syncing

Mutations are encoded into a buffer that is written once per event-loop
iteration, before the replies the main thread sends itself, as in Redis.

| `--appendfsync` | Syncs | An operating-system crash can lose | A crash of the process alone (`kill -9`) can lose |
| --- | --- | --- | --- |
| `always` | each batch of writes (group commit) | nothing acknowledged | nothing acknowledged |
| `everysec` (default) | once a second, on a background thread | about the last two seconds | the writes still waiting for a sync (up to two seconds), and with threaded I/O the current event-loop iteration's |
| `no` | when the operating system does | what it has not written yet | with threaded I/O, the current event-loop iteration's |

- Under `everysec` a write waits up to two seconds while the previous sync
  still runs, as in Redis; `aof_delayed_fsync` counts the times it stopped
  waiting.
- With threaded I/O, a client's replies wait for the write only under
  `always`. Under `everysec` and `no` its I/O thread can send them first, as
  Redis 8's I/O threads do.
- Graceful shutdown writes and syncs everything pending.
- `--no-appendfsync-on-rewrite yes` skips syncs while a rewrite or a
  background save runs. `--aof-timestamp-enabled yes` writes Redis' `#TS:`
  annotations, which loading skips.

## Rewriting

`BGREWRITEAOF` compacts the history while the server keeps serving:

1. Appends switch to a new incremental file, which a new manifest lists.
2. A forked child writes a snapshot of the database, read from its
   copy-on-write view of memory through borrowed views of the values, as
   `temp-rewriteaof-bg-<pid>.aof`. It pushes every 4 MiB written to the disk
   (`--aof-rewrite-incremental-fsync`: `sync_file_range` on Linux, as Redis
   does, and `fsync` elsewhere).
3. The child's file becomes the next base, and a new manifest lists it with
   the incremental file from step 1. The writes made meanwhile are already in
   that file, so nothing is buffered or copied at the end.
4. The old base and incremental files are deleted on a background thread, as
   Redis' bio threads do. Syncs run on a thread of their own, so a slow close
   or deletion never delays them.

- In the command format, large strings are split into replay-safe commands,
  and collections are batched by encoded bytes.
- A rewrite that fails before its manifest is in place keeps the previous
  manifest and files.
- Inside `MULTI`, `BGREWRITEAOF` is scheduled, and the cron starts it after
  `EXEC`. Shutdown kills a rewrite not installed yet; the previous files stay
  listed.

## Automatic rewrites

- They start once the AOF is larger than 64 MiB and has grown by 100% since
  the last rewrite (or since its base file's size at startup). The two
  `--auto-aof-rewrite-*` options change these, and a percentage of `0` turns
  automatic rewrites off.
- After three failed rewrites in a row, automatic and scheduled rewrites wait
  one minute, then two, four, and so on up to an hour, as Redis does.
  `BGREWRITEAOF` still starts one at once.
- `INFO persistence` reports Redis' AOF fields.

## Loading

- The base, then each incremental file in the manifest's order. A listed file
  that is missing stops startup.
- Only the last file may end in a torn record, which is cut off unless
  `--aof-load-truncated no`. Corruption before the last record stops startup.
- `--aof-load-corrupt-tail-max-size` (default 0, off) also cuts off a format
  error with fewer than that many bytes after the last complete command.

## Write errors

- When the file cannot be written, as on a full disk, the server cuts the
  partial write back off, keeps the buffer, and retries it. Until a write
  succeeds, write commands and `PING` get Redis' `-MISCONF Errors writing to
  the AOF file`, reads keep working, and `EXEC` with queued writes fails with
  `-EXECABORT`.
- A failed background fsync rejects writes the same way until the next fsync
  succeeds.
- Under `always`, which promises that every acknowledged write is synced, a
  failed write or sync stops the server instead.
- A rewrite does not start while a failed write is pending: the snapshot and
  the next incremental file would both hold those commands, and replay would
  apply them twice. It counts as a failed rewrite, as in Redis 8.12.

## Differences from Redis

- **A failed directory sync,** where Redis can lose data. When a new manifest
  is renamed into place but syncing the directory fails, Redis deletes the
  new files the live manifest lists. This server keeps them, rejects writes,
  and keeps the replaced files until a later manifest persists safely.
- **No `aof_cmd_duration`** in `INFO persistence`. Redis 8.12 estimates how
  long replaying the AOF would take from each command's measured run time;
  this server does not time commands, which would take two clock reads per
  write command.

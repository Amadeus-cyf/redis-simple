# Benchmarks

Benchmarks use Google Benchmark and build into one `erukv_benchmarks`
executable. Build it with the release preset, since debug timings are not
representative:

```sh
cmake --preset release
cmake --build --preset release --target erukv_benchmarks
./build/release/erukv_benchmarks
```

A program of its own [compares pub/sub with Redis](#pubsub-against-redis).

Run one group with `--benchmark_filter`, for example
`--benchmark_filter=ListIndex`. The groups cover:

- `Dict*`, `DynamicBuffer*`, `ReplyBuffer*`: core containers and buffers.
  The `Dict*WhileRehashing` ones run on a table that is moving to a larger
  one, where each operation also moves a bucket.
- `ZSet*`: skiplist sorted-set inserts, updates, deletes, ranks, counts, and
  ranges by score and by name. `ZSetRangeByScoreWithOffset` reads 10 members
  after a `LIMIT` offset of 5, 100, and 10,000, forward and in reverse.
- `IntsetInsert*`, `Listpack*`, `ZSetListpackInsert`, `HashListpackSet`:
  inserts into the compact encodings (and deletes, for
  `ListpackDeleteFirst`), which reallocate and move the value's bytes.
- `ListIndex`, `ListRange`: quicklist `LINDEX` and `LRANGE` at the head,
  middle, and tail of a 300,000-element list whose items vary in length. The
  middle reads step through about two quicklist nodes' worth of positions.
- `ListRemove*`: `LREM` that deletes every tenth element, that matches
  nothing, and, for `ListRemoveFirst`, that deletes the head element with
  count 1. The last reads one quicklist node, so it should cost the same for
  10,000 and 300,000 elements.
- `ParseCompleteRequest`, `ParseSplitRequest`, `FindCommand`: request
  decoding and command lookup.
- `AppendBulkStrings`, `FormatScore`, `AppendScores`: collection reply and
  score encoding.
- `ZSetListpackRangeByRank`: ten members by rank from a 128-member listpack
  sorted set, as `ZRANGE` and `ZREVRANGE` read them, starting at rank 0, 59,
  and 118, with scores stored as text and as integers.
- `SetIntersect`: set intersection with and without reusing stored hashes.
- `SetIntersectThree`, `SetDifference`: `SINTER` with the large set named
  before or after the one that rules members out, and `SDIFF` by probing,
  by subtracting, and by the algorithm its estimate picks.
- `RdbLoadIntsets`, `RdbSaveIntsets`: loading and saving an RDB file of
  65,536 integers in sets of 16 and of 512, the most an intset holds. A load
  includes creating and destroying the database, and a save drops the bytes
  it writes.
- `DbLookup`, `DbOverwriteString`: keyspace lookups with no TTL, with a TTL
  on one key, and with a TTL on every key, and `SET` overwrites in place or
  with a new object.
- `DbSetString`: `SET` of 3-, 36-, and 100-byte values, as new keys and as
  overwrites. The sizes fall inside `std::string`'s inline buffer, inside the
  embedded-string range, and beyond both.
- `DbSetCommand`: the `SET` command's keyspace work, a lookup followed by
  the store, on new and existing keys, with and without a TTL in the
  database.
- `ActiveExpireSlowCycleNothingExpired`, `ActiveExpireReclaimExpiredKeys`:
  one active-expiration cycle over 100,000 keys none of which has expired,
  and back-to-back cycles until 100,000 expired keys are gone.
- `MultiQueue`: queueing 10 and 10,000 commands inside `MULTI`, with the
  bytes the queue holds before and after the transaction ends.
- `ClientReadLargeSet`: a client reading and running one `SET` of a 48 KiB,
  256 KiB, or 1 MiB value that reaches its socket 16 KiB at a time, with the
  value as the last argument and with an option after it.
- `IoThreadOutput`: one message to 1,000 clients on three I/O threads, and
  `IoThreadOutputFullSocket`: messages to a client that reads nothing. Count
  their instructions, as below.
- `PubSubPublish`: one message to the clients of a channel, and its way out to
  `/dev/null`. `PubSubSubscribeAndDisconnect`: one client that subscribes to
  names nobody has, and leaves. Count their instructions, as below.
- `AofLoad`: loading an AOF at startup. `AofLoadLargeCommand` loads one
  `RPUSH` of 1,000 to 1,000,000 values, which the loader reads in 1 to 214
  parts; `AofLoadSmallCommands` loads 100,000 short `SET` commands.

The `IoThread*` benchmarks wait for other threads, so their times say little.
Callgrind counts each thread's instructions, and two iteration counts tell
the setup from the work. `setarch -R` keeps Google Benchmark from starting
itself again without address randomization, where callgrind would not follow:

```sh
for n in 200 600; do
  setarch -R valgrind --tool=callgrind --separate-threads=yes \
    --callgrind-out-file="/tmp/io_thread.${n}" \
    ./build/release/erukv_benchmarks --benchmark_min_time="${n}x" \
    --benchmark_filter='^IoThreadOutput/bytes:100/'
done
```

The main thread's cost is `Publish` in the first thread's file, inclusive.

For the `PubSub*` benchmarks, build with mimalloc (see the end of this page),
as most of a new name's cost is its allocation. `PublishAndSend`,
`SubscribeToAll` and `Disconnect` are the inclusive costs:

```sh
setarch -R valgrind --tool=callgrind --callgrind-out-file=/tmp/pubsub \
  ./build/benchmark-mimalloc/erukv_benchmarks --benchmark_min_time=1x \
  --benchmark_filter='^PubSubSubscribeAndDisconnect/names:100000$'
callgrind_annotate --inclusive=yes /tmp/pubsub | grep PubSub
```

`bytes_per_name` is what a name adds to resident memory. Measure it on an idle
machine, since beside other work some runs hold up to 1.5 MiB more, at any
count. Turn huge pages off, as `measure_server_memory.sh` does, since they
round memory up. Give the range of several runs, each a process of its own.
Include a count just after the client's set has grown, such as 196,700, when
both of the set's tables are allocated:

```sh
for run in {1..20}; do
  MIMALLOC_ALLOW_THP=0 ./build/benchmark-mimalloc/erukv_benchmarks \
    --benchmark_min_time=1x \
    --benchmark_filter='^PubSubSubscribeAndDisconnect/names:196700$'
done
```

Benchmarks that take a 0 or 1 argument compare two ways of doing the same
work in one run. They are not part of CTest or CI, because timings vary
between machines. Google Benchmark's own tests are disabled in this project.

`erukv_benchmarks` uses the system allocator by default. To compare it
with mimalloc, which the server uses, build a second copy with
`ERUKV_BENCHMARK_WITH_MIMALLOC` and run the same filter in both:

```sh
cmake -S . -B build/benchmark-mimalloc -DCMAKE_BUILD_TYPE=Release \
  -DERUKV_BENCHMARK_WITH_MIMALLOC=ON
cmake --build build/benchmark-mimalloc --target erukv_benchmarks
./build/benchmark-mimalloc/erukv_benchmarks --benchmark_filter=DbSetString
```

## Pub/sub against Redis

`compare_pubsub.py` runs the rows of the
[pub/sub design](../docs/designs/pub-sub.md#measured-against-redis) against
Redis and this server in turn, and prints a table that says which rows meet the
design's targets. It needs a `redis-server`
(`scripts/build_latest_redis.sh` builds one) and a server with the commands,
which come with phase 4 of the design:

```sh
cmake --build --preset release --target erukv erukv_pubsub_load
benchmarks/compare_pubsub.py build/release/erukv
benchmarks/compare_pubsub.py build/release/erukv --rows '1 MiB' --io-threads 4
```

- Three rounds of every row take five to six minutes. Run nothing else
  meanwhile.
- It exits with 1 when a row misses its target, and at once when a message is
  missing.
- CPU times come from Linux's `/proc`. Elsewhere those rows are not measured.

Each row is one case of `erukv_pubsub_load` (`pubsub_load.cpp`), which also runs
alone against any server. It prints a `name value` pair on each line, and
without arguments its cases with their options:

```sh
./build/release/erukv_pubsub_load 6379 fan clients=1000 count=300 pipeline=1
```

| Case | Measures |
| --- | --- |
| `lone` | how long one message takes to an idle client |
| `fan` | messages to many clients, also past `stalled` ones that never read |
| `steady` | the same past `slow` clients that read at a steady rate |
| `arrive` | many publishers that wait for their replies, and how late messages come |
| `pairs` | many publishers and channels with one client each |
| `burst` | one message to 10,000 clients, and the longest `PING` of another |
| `stalled` | the server's CPU for a client that stopped reading |
| `resubscribe`, `get` | a subscriber's own requests |
| `patterns` | `PUBLISH` past patterns that do not match |
| `subscribe` | one client that takes 200,000 names, and disconnects |

Every message carries its publisher and a number, and every subscriber checks
both. So the program exits with 1 when a message is missing, repeated, late, or
sent to the wrong channel, when a `PUBLISH` counts the wrong number of clients,
or when nothing comes for `timeout` seconds. A client that the server closes for
falling behind is counted as `closed` in `fan` and `steady`, and fails the
others.

# Containers

Data structures that know nothing about Redis types, in the `containers::`
namespace. The Redis types in [`data_types/`](../data_types/README.md) are
built on them, and so are the keyspace (`server/db/`) and the client's
buffers.

- **How they fit together:** [`docs/design.md`](../docs/design.md).
- **The rules a change must keep:** `CLAUDE.md`, such as byte formats,
  allocation sizes, and the resize policy.
- **How each one works:** its header's comments.

## Collections

| Header | What it is | Redis counterpart | Worth knowing |
| --- | --- | --- | --- |
| `dict.h` | hash table with incremental rehashing | `dict` | a string key's bytes live in its entry; SipHash with a process seed; follows the process-wide resize policy while a forked child runs |
| `listpack.h` | compact sequence of strings and integers | `listpack` | byte-identical to Redis' format, since RDB files store it as it is; allocations round up to a size class |
| `listpack_reader.h` | validates a listpack from untrusted bytes | `lpValidateIntegrity` | what the RDB loader checks before it keeps a listpack |
| `intset.h` | sorted set of integers with one width | `intset` | byte-identical to Redis'; widens and never narrows |
| `quicklist.h` | linked list of listpack nodes, 8 KiB each by default | `quicklist` | merges neighbors that fit together after removals, where Redis leaves them |
| `skiplist.h` | ordered skiplist with ranks | `zskiplist` | searched by any probe its comparator accepts; a node and its levels are one allocation |
| `handle_set.h` | open-addressed set of 8-byte handles | `expires` dict | the TTL index, and who is subscribed to what: no allocation per member |
| `compact_string.h` | 16-byte string, up to 15 bytes inline | the `sds` values of a hash's dict | holds a dict-encoded hash's values |

## Buffers

| Header | What it is | Redis counterpart |
| --- | --- | --- |
| `dynamic_buffer.h` | growable buffer, written at the end and read from the front | the client's query buffer |
| `reply_buffer.h` | a client's unsent replies: a main buffer, then chunks | the client's `buf` and `reply` list |
| `reply_chunk.h` | one chunk: copied bytes, a moved string, or a shared one | the `reply` list's nodes |

## Tests, fuzzers, and benchmarks

- **Unit tests:** `<name>_test.cpp` next to each header. `ListpackTest`,
  `ListpackReaderTest`, and `IntsetTest` compare bytes with vectors Redis
  produced. The `*_test_util.h` files hold their helpers.
- **Fuzzers:** `fuzz/<name>_fuzzer.cpp` for `dict`, `listpack`, `intset`,
  `quicklist`, `skiplist`, `handle_set`, `dynamic_buffer`, and
  `reply_buffer`, most checked against a simple model
  ([`fuzz/README.md`](../fuzz/README.md)).
- **Benchmarks:** `benchmarks/dict_benchmark.cpp`,
  `dynamic_buffer_benchmark.cpp`, `reply_buffer_benchmark.cpp`, and
  `compact_encoding_benchmark.cpp`
  ([`benchmarks/README.md`](../benchmarks/README.md)).

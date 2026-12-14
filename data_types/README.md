# Redis data types

The collection types a key can hold, in the `data_types::` namespace. Each
one is built on [`containers/`](../containers/README.md) and changes encoding
at the limits Redis 8 uses by default. Those limits decide reply order:
while a collection is compact, `HGETALL`, the other whole-collection replies,
and the `*SCAN` commands return elements in Redis' order.

- **How a command reaches them:** [`docs/design.md`](../docs/design.md).
- **The rules a change must keep:** `CLAUDE.md`, such as the encoding limits
  and the RDB loader's checks.
- **The details:** each header's comments.

| Type | Small encoding | Large encoding | Switches when | Converts back |
| --- | --- | --- | --- | --- |
| `hash/` (`Hash`) | listpack of field and value pairs | `Dict` of `CompactString` values | more than 512 pairs, or an element over 64 bytes | never |
| `list/` (`List`) | one listpack | `Quicklist` | it outgrows 8 KiB | once one node holds at most half that |
| `set/` (`Set`) | intset of up to 512 integers, then a listpack of up to 128 members | `Dict` | a member that is not an integer leaves the intset; one past either limit, or over 64 bytes, makes it a `Dict` | never |
| `zset/` (`ZSet`) | listpack of member and score pairs | `Skiplist` plus a member `Dict` | more than 128 members, or a member over 64 bytes | never |

- **Set operations:** `set/set_algebra.h` intersects as Redis'
  `sinterGenericCommand` does, smallest set first.
- **Sorted sets:** the skiplist's entries hold a score and a handle to the
  member's dict entry, so each name is stored once. Range commands visit
  members where they are stored (`ForEachInRankRange` and its siblings).
- **Tests:** `<name>_test.cpp` in each folder; fuzzers in
  `fuzz/{hash,list,set,zset}_fuzzer.cpp`; benchmarks in
  `benchmarks/{list,set,zset}_benchmark.cpp`.

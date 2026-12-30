# Integration tests

End-to-end checks that start the real server. Run them with
`ctest --preset debug -L integration --output-on-failure`.

`ctest --preset debug` runs:

- `erukv_unit_<SuiteName>`: unit tests compiled into
  `erukv_tests` and registered in CTest by GoogleTest suite.
- `erukv_integration_tcp`: TCP client/server integration check.
- `erukv_integration_pubsub_load`: the pub/sub load program
  ([benchmarks/README.md](../benchmarks/README.md#pubsub-against-redis))
  against a small server of the test's own. Each case must pass, and must fail
  when a message is lost, repeated, late, damaged, or miscounted.
- `erukv_integration_server_lifecycle`: command-line option, nondefault
  bind, and graceful shutdown checks.
- `erukv_integration_aof`: production-server append, background rewrite,
  compaction, shutdown, restart, expiration, and cross-data-type recovery checks.
- `erukv_integration_aof_io_threads`: the same against a server with
  `--io-threads 4`, so rewrites fork while I/O threads run.
- `erukv_integration_aof_command_base`: the same with
  `--aof-use-rdb-preamble no`, so the base file holds commands.
- `erukv_integration_rdb`: `SAVE`, `BGSAVE` (also inside `EXEC`),
  `LASTSAVE`, save point, save at shutdown, restart loading, `MISCONF` after
  a failed save, and truncated-file refusal checks, covering the RDB options
  (`--dir`, `--dbfilename`, `--save`, `--rdbcompression`, `--rdbchecksum`,
  `--stop-writes-on-bgsave-error`) and the `rdb_` `INFO` fields.
- `erukv_integration_rdb_io_threads`: the same against a server with
  `--io-threads 4`, so saves fork while I/O threads run.
- `erukv_integration_command_connection`: connection command integration
  checks.
- `erukv_integration_command_key`: generic key command integration
  checks.
- `erukv_integration_command_string`: string command integration checks.
- `erukv_integration_command_set`: set command integration checks.
- `erukv_integration_command_list`: list command integration checks.
- `erukv_integration_command_zset`: sorted-set command integration
  checks.
- `erukv_integration_command_hash`: hash command integration checks.
- `erukv_integration_command_transaction`: `MULTI`/`EXEC` and `WATCH`
  integration checks across two connections.
- `erukv_integration_command_*_io_threads`: each command family again,
  against a server started with `--io-threads 4`.
- `erukv_integration_concurrent_clients_plain` and
  `erukv_integration_concurrent_clients_io_threads`: 32 concurrent
  pipelined clients, with replies, totals, and `INFO stats` checked. The
  threaded variant requires batches shared across the I/O threads.

For debugging a single executable directly:

```sh
./build/debug/erukv_tests
./build/debug/erukv_integration_set_client
```

For debugging one unit-test suite directly:

```sh
./build/debug/erukv_tests --gtest_filter=ListpackTest.*
```

The integration clients return nonzero on failed expectations, so they are safe
to run in CI instead of relying on manual log inspection.

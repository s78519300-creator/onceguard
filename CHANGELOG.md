# Changelog

## 0.3.0

- `onceguard dashboard`: a web page that lists operations with an unknown outcome and lets a person settle them. JSON endpoints for stats and operations. Local-only by default, token required for any other address.
- `AUDIT.md`: the paid audit offer.

## 0.2.0

- `async def` tools are supported, with sync or async verify lookups. A task cancelled mid-call is recorded as unknown.
- `PostgresLedger` for workers on several machines: `Guard("postgresql://...")`. Install with `pip install "onceguard[postgres]"`.
- `open_ledger` picks the backend from a file path or a `postgresql://` address; the command line accepts both.
- Tables are now named `onceguard_operations` and `onceguard_events`. A 0.1.0 SQLite file is not migrated; start a new one.
- The whole test suite runs against both backends when `ONCEGUARD_TEST_DSN` is set.

## 0.1.0

- `Guard.effect` decorator: one execution per business operation, replay of the first result, `InFlight` and `EffectUnknown` messages written for the model.
- SQLite ledger that is safe across threads and processes, with crash detection by lease.
- Verify lookups, settle window, provider idempotency keys, scopes and re-run windows.
- `onceguard` command line: list, show, stats, resolve, export to Agent Flight Recorder.
- Fake payment provider with fault injection and an end-to-end simulation.

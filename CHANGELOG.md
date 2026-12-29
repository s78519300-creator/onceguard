# Changelog

## 0.4.0

- `group=[...]` on `Guard.effect`: while one operation in a group is running or unconfirmed, a different operation in the same group is refused with `GroupBlocked`. Covers the handoff case raised by the Basira team: an unconfirmed $42.50 refund, then a second agent sending $40 on the same order.
- The blocked call runs the earlier operation's lookup. If it finds the record, the earlier operation is settled and the caller is told it was just confirmed.
- `examples/handoff.py` shows the case end to end against the fake provider.
- Ledgers created by earlier versions are upgraded in place (one new column).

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

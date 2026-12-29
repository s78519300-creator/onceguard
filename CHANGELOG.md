# Changelog

## 0.1.0

- `Guard.effect` decorator: one execution per business operation, replay of the first result, `InFlight` and `EffectUnknown` messages written for the model.
- SQLite ledger that is safe across threads and processes, with crash detection by lease.
- Verify lookups, settle window, provider idempotency keys, scopes and re-run windows.
- `onceguard` command line: list, show, stats, resolve, export to Agent Flight Recorder.
- Fake payment provider with fault injection and an end-to-end simulation.

<div align="center">

# 🔒 onceguard

### Your AI agent retried the refund. The customer got paid twice. onceguard stops that.

[![CI](https://github.com/s78519300-creator/onceguard/actions/workflows/ci.yml/badge.svg)](https://github.com/s78519300-creator/onceguard/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-0-34d399)
![License](https://img.shields.io/badge/license-MIT-a78bfa)

</div>

An agent calls `issue_refund`. The payment provider applies the refund, but the answer is lost in a timeout. The agent sees an error and does what every framework tells it to do: it tries again. Now the customer has two refunds, and nothing in the logs looks wrong.

onceguard is a small Python library that wraps the tools that change something (refunds, emails, orders, tickets, database writes). Each business operation is executed once. A retry gets the first result back from a ledger, or a clear "outcome unknown, do not call again" message for the model, instead of a second execution.

No dependencies for the default SQLite ledger. No API key. One decorator. Works with normal and `async def` tools, on one machine or on many with Postgres.

> **Want your own agent checked?** I do a fixed-price audit of its write paths: a 10-scenario pilot for €450 or a 40-scenario audit for €1,350, on test accounts only. Details are in [AUDIT.md](AUDIT.md).

## The numbers

`python examples/simulate.py` starts a fake payment provider that fails the way real ones do (lost answers, 500 after commit, late commits, dropped requests) and sends 300 refunds through a stubborn agent that retries up to 4 times, even when told not to.

| 300 refund requests of $42.50 | Unguarded | With onceguard | onceguard + provider keys |
|---|---|---|---|
| Refunded exactly once | 221 | 279 | 295 |
| **Refunded twice or more** | **78** | **0** | **0** |
| **Extra money paid out** | **$4,547.50** | **$0** | **$0** |
| Duplicate calls stopped | – | 202 | 199 |
| Outcome unknown, handed to a person | – | 21 | 4 |
| Agent said "refunded" when it was not | 0 | 0 | 0 |

One run with the default seed and the SQLite ledger. The timing is real, so the unguarded column moves between runs: 77 to 87 double refunds across five runs, one of them on the Postgres ledger. Both guarded columns had zero double refunds in every run. The agent's retry policy is scripted, so no language model is involved in these numbers.

The trade is visible in the table: without a guard every order "succeeds" and a quarter of them are paid twice. With the guard nothing is paid twice, and the cases nobody can confirm are listed for a person instead of being guessed.

## Quickstart

```bash
git clone https://github.com/s78519300-creator/onceguard
cd onceguard
pip install -e ".[dev]"
python examples/quickstart.py
```

```python
from onceguard import Guard

guard = Guard("ledger.db")

@guard.effect(identity=["order_id", "amount"], verify=find_refund)
def issue_refund(order_id, amount):
    return payments.refund(order_id, amount)
```

Async tools work the same way, and `verify` may be async too:

```python
@guard.effect(identity=["order_id", "amount"], verify=find_refund)
async def issue_refund(order_id, amount):
    return await payments.refund(order_id, amount)
```

`identity` names the arguments that make two calls the same business operation. `verify` is a read-only lookup that returns the record if the effect exists. Give `issue_refund` to your agent as a tool exactly as before.

## What happens on each call

```mermaid
flowchart TD
    A[Agent calls the tool] --> B{Seen this operation before?}
    B -->|No| C[Record 'started', then execute]
    B -->|Succeeded| D[Return the first result. Nothing is executed]
    B -->|Running in another worker| E[InFlight: wait, do not call again]
    B -->|Outcome unknown| F[Run the verify lookup]
    C -->|Answer arrived| G[Record 'succeeded']
    C -->|Definite error| H[Record 'failed'. A retry is allowed]
    C -->|Timeout or lost answer| F
    F -->|Record found| G
    F -->|Nothing found| I[EffectUnknown: tell the user, escalate, do not retry]
```

| State | Meaning | Next call |
|---|---|---|
| `succeeded` | The effect happened | Gets the stored result |
| `failed` | The effect definitely did not happen | Executes again |
| `started` | A worker is executing it now | `InFlight` |
| `unknown` | The request went out and no answer came back | Lookup, then result or `EffectUnknown` |

The text of `EffectUnknown` and `InFlight` is written for the model. Return `str(error)` as the tool result and the agent is told not to call again and not to claim success or failure.

## Handoffs: when a second agent picks a different amount

The key is "order and amount", so a retry of the same refund is caught. But suppose a $42.50 refund is still unconfirmed, and the next agent on the same customer decides on $40 after a small fee. That is a different key, so both could go out.

Add a `group`. While one operation in a group is running or unconfirmed, a different one in the same group is refused:

```python
@guard.effect(identity=["order_id", "amount"], group=["order_id"], verify=find_refund)
def issue_refund(order_id, amount): ...
```

The second agent gets `GroupBlocked`, with a message written for the model:

- `unconfirmed`: an earlier refund for this order was sent and is not confirmed. Do not send a new one.
- `just_confirmed`: this call's lookup found the earlier refund. Nothing new was sent; decide again knowing that.
- `confirmed`: the earlier refund was unconfirmed for a while and has since been settled as done, by a lookup or by a person. The next different request on that order is refused once with that record, so clearing the hold never sends anything by itself.
- `running`: another worker is sending one right now.

Being told is not enough to send it. An agent that restarts and replays the same $40 request is refused again, every time. The request goes through only with an explicit acknowledgement that names the confirmed refund:

```python
try:
    issue_refund("ORD-7", 40)
except GroupBlocked as told:              # told.phase == "confirmed"
    if still_wanted(told.operation.result):
        issue_refund("ORD-7", 40, acknowledge=told.operation.key)
```

For a model, add an optional `acknowledge` parameter to the tool schema; the refusal message tells it which value to pass. An acknowledgement covers one request, does nothing while the earlier refund is still open, and a wrong value unlocks nothing. An earlier refund that was never in doubt, or that was settled as failed, needs none. `python examples/handoff.py` runs this against the fake provider:

```text
order+amount key: customer received $40.00 + $42.50 = $82.50
order group:      customer received $42.50 = $42.50
order group, settled by a person: customer received $42.50 = $42.50
```

## Options

```python
@guard.effect(
    identity=["order_id", "amount"],   # default: every argument
    verify=find_refund,                # lookup that settles an unknown outcome
    is_unknown=response_was_lost,      # which errors mean "may have happened"
    settle_seconds=60,                 # "not found" is too early to trust before this
    provider_idempotent=True,          # provider deduplicates on the key: retry with the same key
    group=["order_id"],                # refuse a different operation on this order while one is open
    window_seconds=86400,              # the same operation may run again after a day
    scope=lambda order_id, tenant: tenant,  # keep tenants apart
    lease_seconds=120,                 # a worker silent for this long is treated as crashed
)
def issue_refund(order_id, amount, idempotency_key=None): ...
```

If the tool has an `idempotency_key` parameter, onceguard passes the operation key in, so the provider can deduplicate as well. The key is the same on every attempt, which fixes retry-key drift.

By default a timeout, a dropped connection, and any exception whose class name contains "Timeout" count as "may have happened". Every other exception is a definite failure. HTTP status codes differ by provider, so pass `is_unknown` to say which ones leave the outcome open. `examples/refund_tool.py` shows one.

## Several machines: Postgres

The default ledger is one SQLite file, which covers threads and processes on one machine. When workers run on several machines, point them at one Postgres database:

```bash
pip install "onceguard[postgres]"
```

```python
guard = Guard("postgresql://user@db-host:5432/agents")
```

The tables (`onceguard_operations`, `onceguard_events`) are created on first use. A claim locks the operation's row, so two workers on different machines cannot both execute it. The command line takes the same address: `onceguard --db postgresql://... list`.

## When nobody can tell

Some outcomes can't be settled by code: the request was sent, no answer came, and the lookup finds nothing. That does not prove failure, so onceguard won't send it again unless the provider deduplicates. A person checks the real system and settles it:

```bash
onceguard --db ledger.db list --state unknown
onceguard --db ledger.db show og_3f9c...
onceguard --db ledger.db resolve og_3f9c... succeeded --result '{"refund_id": "RF-88"}'
onceguard --db ledger.db resolve og_3f9c... failed --note "not in the dashboard"
onceguard --db ledger.db stats
```

Or use the web page:

```bash
onceguard --db ledger.db dashboard
```

![onceguard dashboard](docs/dashboard.png)

It shows what is waiting for a person, with one button for "it happened" and one for "it did not happen". The next call from the agent gets that answer. It listens on this machine only by default; to open it to your team, pass `--host 0.0.0.0 --token <secret>` and put it behind HTTPS. `GET /api/stats` and `GET /api/operations?state=unknown` return the same data as JSON for alerts.

`onceguard export trace.jsonl` writes the ledger history as [Agent Flight Recorder](https://github.com/s78519300-creator/agent-flight-recorder) events, so the same calls can be audited after the fact.

## How it was tested

`pytest` runs 57 tests on SQLite. With `ONCEGUARD_TEST_DSN` set to a Postgres address, every ledger test runs on both backends: 110 tests, run here against a real PostgreSQL 16 server. The end-to-end ones use real HTTP calls to the fake provider with real timeouts, and separate operating-system processes sharing one ledger:

| Scenario | Checked |
|---|---|
| Provider applies the refund, the answer times out, the agent retries | One refund, one request sent |
| Provider returns 500 after it committed, three attempts | One refund |
| Request dropped, three attempts | Reported unknown each time, never sent again |
| Provider returns 503 (not applied) | Treated as a failure, retry succeeds, one refund |
| Worker process is killed with `SIGKILL` after sending the request | Next worker is told "in flight", then after the lease finds the refund by lookup. One refund |
| Eight processes send the same refund at the same moment | One request reaches the provider |
| Refund lands after the timeout (late commit) | Stays pending inside the settle window, then found by lookup |
| 50 asyncio tasks call the same async tool at once | One execution |
| An asyncio task is cancelled while the request is on the wire | Recorded as unknown, later calls are not allowed to resend |
| 60-order simulation, guarded and unguarded | Duplicates only without the guard |
| A $42.50 refund is unconfirmed and a second agent sends $40 on the same order | Refused; after the first one lands, the second agent is told it is confirmed. One refund |
| A person confirms the first refund before the second agent arrives | The second agent is told first and nothing is sent |
| The second agent restarts and replays the same request five times | Refused every time until it acknowledges the confirmed refund |
| Six agents send different amounts on one order at the same moment | One request sent |
| A person settles an unknown refund on the dashboard | The agent's next call gets that result; a forged form and a missing token are rejected |

## Limits

- **It needs the right identity.** With `identity=["order_id", "amount"]`, two real partial refunds of $20 on one order share a key, so the second gets the first result back and the customer is $20 short. When the same amount can legitimately repeat, put the business request in the key, for example `identity=["order_id", "amount", "refund_request_id"]`: two requests both go out, and a retry of either one is still stopped. `scope` and `window_seconds` are coarser ways to do the same.
- **Groups only stop what goes through the guard.** A refund made by a person in the provider's dashboard, or by a system that does not use the same ledger, is invisible to it.
- **"Not found" is not "failed".** Without `provider_idempotent`, a dropped request stays unknown until a person resolves it. That is on purpose.
- **A lookup result is trusted as given.** onceguard does not compare the record with the request, so `verify` must look up the right thing. A lookup by order alone can pick up an older, separate refund on that order. If the provider stores the idempotency key, give `verify` an `idempotency_key` parameter and look the record up by it; where no such reference exists, the honest result is "unknown".
- **Postgres leases use the workers' clocks.** Keep machines time-synced and `lease_seconds` far larger than any clock difference. Other databases (MySQL, Redis) are not supported.
- **Sync tools block while they wait for the ledger.** In async tools the ledger calls run in a worker thread.
- **Tool results must be JSON-serialisable**, because they are stored and replayed.
- **The dashboard is a single-process page with one shared token.** It has no user accounts or roles; run it behind your own HTTPS and access control.
- **Tested with a scripted agent and a fake provider.** It has not been run against a real payment provider or in a production agent.

## Paid audit

If your agent refunds, emails, books or writes to a CRM, I offer a fixed-price audit of its write paths: a 10-scenario pilot for €450 or a 40-scenario audit for €1,350. Details are in [AUDIT.md](AUDIT.md).

## Development

```bash
pytest
ONCEGUARD_TEST_DSN=postgresql://postgres@127.0.0.1:5432/postgres pytest   # also run on Postgres
ruff check .
python examples/simulate.py --orders 300
```

## License

MIT

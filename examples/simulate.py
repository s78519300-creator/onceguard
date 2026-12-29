"""End-to-end simulation: a retrying agent against a flaky payment provider.

    python examples/simulate.py --orders 300

It starts the fake provider on a local port, then refunds the same orders
three ways and counts what the provider really applied:

  1. unguarded   the tool is called directly; the agent retries on any error
  2. guarded     the same agent and tool, wrapped with onceguard
  3. guarded, provider deduplicates on the idempotency key

The agent is deliberately stubborn: it retries up to 4 times even when the
tool result tells it not to. No model is called; the retry policy is scripted
so the run is repeatable. All data is fictional.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_provider import Provider, serve  # noqa: E402
from refund_tool import find_refund, issue_refund, response_was_lost  # noqa: E402

from onceguard import EffectUnknown, Guard, GuardError  # noqa: E402

ATTEMPTS = 4
AMOUNT = 42.5
SETTLE = 1.0


def stubborn_agent(tool, order_id: str) -> str:
    """Call the tool until it returns, like a framework with retry-on-error."""
    for _ in range(ATTEMPTS):
        try:
            tool(order_id=order_id, amount=AMOUNT)
            return "told the user: refunded"
        except GuardError:
            time.sleep(0.02)
        except Exception:
            time.sleep(0.02)
    return "told the user: could not confirm"


def run(mode: str, orders: int, seed: int, ledger: str | None = None) -> dict:
    honor = mode == "guarded+provider-keys"
    provider = Provider(hang=0.6, late=0.5, honor_keys=honor, seed=seed)
    server = serve(provider)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    order_ids = [f"ORD-{n:04d}" for n in range(orders)]
    guard = None

    if mode == "unguarded":
        def tool(order_id, amount):
            return issue_refund(base, order_id, amount)
    else:
        guard = Guard(ledger or Path(tempfile.mkdtemp()) / "ledger.db")

        @guard.effect(
            identity=["order_id", "amount"],
            verify=lambda order_id: find_refund(base, order_id),
            is_unknown=response_was_lost,
            settle_seconds=SETTLE,
            provider_idempotent=honor,
            name="issue_refund",
        )
        def tool(order_id, amount, idempotency_key=None):
            return issue_refund(base, order_id, amount, idempotency_key=idempotency_key)

    started = time.time()
    with ThreadPoolExecutor(max_workers=16) as pool:
        said = list(pool.map(lambda order_id: stubborn_agent(tool, order_id), order_ids))

    recovered = 0
    if guard:
        # Later, a scheduled job (or the agent's next turn) asks again for
        # everything still open. This is the reconciliation pass.
        time.sleep(SETTLE + 0.7)
        for operation in guard.ledger.list("unknown"):
            try:
                tool(**operation.identity)
                recovered += 1
            except EffectUnknown:
                pass
            except Exception:
                pass

    time.sleep(0.7)  # let late refunds land before counting
    applied = {order_id: len(provider.find(order_id)) for order_id in order_ids}
    lied = sum(1 for order_id, line in zip(order_ids, said, strict=True) if line.endswith("refunded") and applied[order_id] == 0)
    result = {
        "mode": mode,
        "orders": orders,
        "refunded_once": sum(1 for count in applied.values() if count == 1),
        "refunded_twice_or_more": sum(1 for count in applied.values() if count > 1),
        "extra_refunds": sum(count - 1 for count in applied.values() if count > 1),
        "extra_money": sum(count - 1 for count in applied.values() if count > 1) * AMOUNT,
        "not_refunded": sum(1 for count in applied.values() if count == 0),
        "said_refunded_but_was_not": lied,
        "provider_requests": provider.requests,
        "seconds": round(time.time() - started, 1),
    }
    if guard:
        operations = guard.ledger.list()
        result["duplicate_calls_stopped"] = sum(operation.blocked for operation in operations)
        result["settled_by_lookup_later"] = recovered
        result["left_for_a_person"] = sum(1 for operation in operations if operation.state == "unknown")
        result["failed_safe_to_retry"] = sum(1 for operation in operations if operation.state == "failed")
    server.shutdown()
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--orders", type=int, default=300)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--ledger", help="postgresql:// address of an EMPTY database or schema (default: a temporary SQLite file)")
    options = parser.parse_args()
    modes = ("unguarded", "guarded") if options.ledger else ("unguarded", "guarded", "guarded+provider-keys")
    results = [run(mode, options.orders, options.seed, options.ledger) for mode in modes]
    rows = [
        ("orders", "orders"),
        ("refunded exactly once", "refunded_once"),
        ("refunded twice or more", "refunded_twice_or_more"),
        ("extra refunds paid out", "extra_refunds"),
        ("extra money paid out ($)", "extra_money"),
        ("not refunded", "not_refunded"),
        ("agent said 'refunded' but it was not", "said_refunded_but_was_not"),
        ("duplicate calls stopped", "duplicate_calls_stopped"),
        ("settled on the later pass", "settled_by_lookup_later"),
        ("outcome unknown, left for a person", "left_for_a_person"),
        ("definitely failed, safe to retry", "failed_safe_to_retry"),
        ("requests that reached the provider", "provider_requests"),
    ]
    print(f"{'':<40}" + "".join(f"{result['mode']:>24}" for result in results))
    for label, field in rows:
        print(f"{label:<40}" + "".join(f"{str(result.get(field, '-')):>24}" for result in results))
    guarded_ok = all(result["refunded_twice_or_more"] == 0 for result in results[1:])
    return 0 if guarded_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

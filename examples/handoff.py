"""The handoff case: one agent's refund is unconfirmed, another agent refunds a different amount.

    python examples/handoff.py

Agent A refunds $42.50 on ORD-7. The provider applies it a second later, but A
only sees a timeout, and a lookup right away finds nothing. Agent B then takes
over the customer and decides on $40 after a small fee. With order and amount
as the key, B's refund is a new operation. All data is fictional.
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_provider import Provider, serve  # noqa: E402
from refund_tool import find_refund, issue_refund, response_was_lost  # noqa: E402

from onceguard import Guard, GuardError  # noqa: E402

ORDER = "ORD-7"


def run(mode: str) -> dict:
    provider = Provider(hang=0.6, late=1.0)
    server = serve(provider)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    log: list[str] = []

    if mode == "unguarded":
        def tool(order_id, amount, fault=None):
            return issue_refund(base, order_id, amount, fault=fault)
    else:
        guard = Guard(Path(tempfile.mkdtemp()) / "ledger.db")

        @guard.effect(
            identity=["order_id", "amount"],
            group=["order_id"] if mode == "order group" else None,
            verify=lambda order_id: find_refund(base, order_id),
            is_unknown=response_was_lost,
            name="issue_refund",
        )
        def tool(order_id, amount, fault=None, idempotency_key=None):
            return issue_refund(base, order_id, amount, idempotency_key=idempotency_key, fault=fault)

    def attempt(who: str, amount: float, fault: str | None = None) -> None:
        try:
            tool(order_id=ORDER, amount=amount, fault=fault)
            log.append(f"{who}: refund of ${amount:.2f} sent and confirmed")
        except GuardError as stopped:
            log.append(f"{who}: stopped ({type(stopped).__name__}, {getattr(stopped, 'phase', '')})")
        except Exception as error:
            log.append(f"{who}: saw {type(error).__name__}")

    attempt("agent A", 42.5, fault="late_apply")  # lands in 1 second; A sees a timeout
    attempt("agent B", 40.0)  # takes over straight away
    time.sleep(1.3)  # the first refund has landed by now
    if any("stopped" in line and line.startswith("agent B") for line in log):
        attempt("agent B", 40.0)  # B asks again later
    time.sleep(0.2)
    applied = [refund["amount"] for refund in provider.find(ORDER)]
    server.shutdown()
    return {"mode": mode, "applied": applied, "total": sum(applied), "log": log}


def main() -> int:
    results = [run(mode) for mode in ("unguarded", "order+amount key", "order group")]
    for result in results:
        paid = " + ".join(f"${amount:.2f}" for amount in result["applied"]) or "nothing"
        print(f"\n{result['mode']}: customer received {paid} = ${result['total']:.2f}")
        for line in result["log"]:
            print(f"  {line}")
    return 0 if results[-1]["applied"] == [42.5] else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Helper process for the end-to-end tests: one guarded refund call, then exit."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "examples"))

from refund_tool import find_refund, issue_refund, response_was_lost  # noqa: E402

from onceguard import Guard, GuardError  # noqa: E402

db, base, order_id, fault, lease = sys.argv[1:6]
guard = Guard(db)


@guard.effect(
    identity=["order_id", "amount"],
    verify=lambda order_id: find_refund(base, order_id),
    is_unknown=response_was_lost,
    lease_seconds=float(lease),
    name="issue_refund",
)
def refund(order_id, amount, idempotency_key=None):
    if fault == "die":
        # Send the request, then get killed before any answer is recorded.
        import os
        import signal
        import threading

        threading.Timer(0.15, lambda: os.kill(os.getpid(), signal.SIGKILL)).start()
        return issue_refund(base, order_id, amount, idempotency_key, fault="apply_then_hang")
    return issue_refund(base, order_id, amount, idempotency_key, fault=fault or None)


try:
    print(json.dumps({"result": refund(order_id=order_id, amount=42.5)}))
except GuardError as exc:
    print(json.dumps({"guard": type(exc).__name__, "message": str(exc)}))
except Exception as exc:
    print(json.dumps({"error": type(exc).__name__}))

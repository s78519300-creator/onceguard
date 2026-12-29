"""Smallest possible demo. No network, no API key:  python examples/quickstart.py"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from onceguard import Guard  # noqa: E402

guard = Guard(Path(tempfile.mkdtemp()) / "ledger.db")
bank = []  # stands in for the payment provider


def find_refund(order_id):
    return next((refund for refund in bank if refund["order_id"] == order_id), None)


@guard.effect(identity=["order_id", "amount"], verify=find_refund)
def issue_refund(order_id, amount):
    bank.append({"refund_id": f"RF-{len(bank) + 1}", "order_id": order_id, "amount": amount})
    if len(bank) == 1:
        raise TimeoutError("the provider applied the refund but the answer never arrived")
    return bank[-1]


print("call 1:", issue_refund("ORD-1042", 42.5))  # times out inside, settled by lookup
print("call 2:", issue_refund("ORD-1042", 42.5))  # the agent retries: answered from the ledger
print("refunds really made:", len(bank))

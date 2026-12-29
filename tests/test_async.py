import asyncio

import pytest

from onceguard import EffectUnknown, Guard, InFlight


class Bank:
    def __init__(self):
        self.refunds = []
        self.script = []

    async def refund(self, order_id, amount):
        step = self.script.pop(0) if self.script else "ok"
        await asyncio.sleep(0.01)
        if step in ("ok", "apply_then_timeout"):
            self.refunds.append({"refund_id": f"RF-{len(self.refunds) + 1}", "order_id": order_id, "amount": amount})
        if step in ("apply_then_timeout", "timeout"):
            raise asyncio.TimeoutError()
        return self.refunds[-1]

    async def find(self, order_id):
        return next((refund for refund in self.refunds if refund["order_id"] == order_id), None)


def make_tool(guard, bank, **options):
    @guard.effect(identity=["order_id", "amount"], name="issue_refund", **options)
    async def issue_refund(order_id, amount):
        return await bank.refund(order_id, amount)

    return issue_refund


def test_async_tool_replays_instead_of_running_twice(ledger_target):
    bank = Bank()
    tool = make_tool(Guard(ledger_target), bank)

    async def scenario():
        first = await tool("A", 5)
        assert await tool("A", 5) == first

    asyncio.run(scenario())
    assert len(bank.refunds) == 1


def test_async_lost_response_is_settled_by_async_lookup(ledger_target):
    bank = Bank()
    bank.script = ["apply_then_timeout"]
    tool = make_tool(Guard(ledger_target), bank, verify=bank.find)
    assert asyncio.run(tool("A", 5))["refund_id"] == "RF-1"
    assert len(bank.refunds) == 1


def test_async_unknown_blocks_retries(ledger_target):
    bank = Bank()
    bank.script = ["timeout"]
    tool = make_tool(Guard(ledger_target), bank)

    async def scenario():
        for _ in range(3):
            with pytest.raises(EffectUnknown):
                await tool("A", 5)

    asyncio.run(scenario())
    assert bank.refunds == []


def test_fifty_concurrent_tasks_execute_one_refund(ledger_target):
    bank = Bank()
    tool = make_tool(Guard(ledger_target), bank)

    async def scenario():
        return await asyncio.gather(*(tool("A", 5) for _ in range(50)), return_exceptions=True)

    answers = asyncio.run(scenario())
    assert len(bank.refunds) == 1
    assert all(isinstance(answer, InFlight) or answer == bank.refunds[0] for answer in answers)


def test_cancelled_task_leaves_the_operation_unknown_not_retryable(ledger_target):
    guard = Guard(ledger_target)
    sent = []

    @guard.effect(identity=["order_id"])
    async def refund(order_id):
        sent.append(order_id)  # the request is on the wire
        await asyncio.sleep(5)

    async def scenario():
        task = asyncio.create_task(refund("A"))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(EffectUnknown):
            await refund("A")

    asyncio.run(scenario())
    assert sent == ["A"] and guard.ledger.list()[0].state == "unknown"


def test_sync_tool_with_async_lookup_is_rejected_clearly(ledger_target):
    guard = Guard(ledger_target)

    async def find(order_id):
        return None

    @guard.effect(identity=["order_id"], verify=find)
    def refund(order_id):
        raise TimeoutError

    with pytest.raises(TypeError, match="async"):
        refund("A")

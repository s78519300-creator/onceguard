"""The handoff case: an unconfirmed refund, then a different refund on the same order."""

import asyncio
import threading

import pytest

from onceguard import EffectUnknown, GroupBlocked, Guard, open_ledger


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Bank:
    def __init__(self):
        self.refunds = []
        self.lose_next = False

    def refund(self, order_id, amount, apply=True):
        if apply:
            self.refunds.append({"refund_id": f"RF-{len(self.refunds) + 1}", "order_id": order_id, "amount": amount})
        if self.lose_next:
            self.lose_next = False
            raise TimeoutError("no answer")
        return self.refunds[-1]

    def find(self, order_id):
        return next((refund for refund in self.refunds if refund["order_id"] == order_id), None)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def guard(ledger_target, clock):
    return Guard(open_ledger(ledger_target, clock=clock))


def make_tool(guard, bank, group=("order_id",), **options):
    @guard.effect(identity=["order_id", "amount"], group=group, name="issue_refund", **options)
    def issue_refund(order_id, amount, apply=True):
        return bank.refund(order_id, amount, apply)

    return issue_refund


def test_without_a_group_the_second_amount_goes_out(guard):
    bank = Bank()
    tool = make_tool(guard, bank, group=None)
    bank.lose_next = True
    with pytest.raises(EffectUnknown):
        tool("ORD-7", 42.5)
    tool("ORD-7", 40)
    assert [refund["amount"] for refund in bank.refunds] == [42.5, 40]


def test_second_amount_is_refused_while_the_first_is_unconfirmed(guard):
    bank = Bank()
    tool = make_tool(guard, bank)
    bank.lose_next = True
    with pytest.raises(EffectUnknown):
        tool("ORD-7", 42.5)
    with pytest.raises(GroupBlocked) as caught:
        tool("ORD-7", 40)
    assert caught.value.phase == "unconfirmed" and "sent and is not confirmed" in str(caught.value)
    assert caught.value.operation.identity == {"order_id": "ORD-7", "amount": 42.5}
    assert [refund["amount"] for refund in bank.refunds] == [42.5]


def test_other_orders_are_not_affected(guard):
    bank = Bank()
    tool = make_tool(guard, bank)
    bank.lose_next = True
    with pytest.raises(EffectUnknown):
        tool("ORD-7", 42.5)
    assert tool("ORD-8", 40)["order_id"] == "ORD-8"


def test_lookup_settles_the_first_and_tells_the_second_agent(guard, clock):
    bank = Bank()
    tool = make_tool(guard, bank, verify=bank.find, settle_seconds=60)
    bank.lose_next = True
    with pytest.raises(EffectUnknown):
        tool("ORD-7", 42.5, apply=False)  # nothing visible yet
    bank.refunds.append({"refund_id": "RF-LATE", "order_id": "ORD-7", "amount": 42.5})  # it lands overnight
    clock.now += 3600
    with pytest.raises(GroupBlocked) as caught:
        tool("ORD-7", 40)
    assert caught.value.phase == "just_confirmed" and "RF-LATE" in str(caught.value)
    assert len(bank.refunds) == 1
    # Replaying the same request is not a decision: it is refused again.
    with pytest.raises(GroupBlocked) as again:
        tool("ORD-7", 40)
    assert again.value.phase == "confirmed" and len(bank.refunds) == 1
    # Saying "I have seen RF-LATE and still want this" is a decision.
    assert tool("ORD-7", 40, acknowledge=caught.value.operation.key)["amount"] == 40


def test_lookup_that_finds_nothing_keeps_the_order_blocked(guard, clock):
    bank = Bank()
    tool = make_tool(guard, bank, verify=bank.find)
    bank.lose_next = True
    with pytest.raises(EffectUnknown):
        tool("ORD-7", 42.5, apply=False)
    for _ in range(2):
        with pytest.raises(GroupBlocked) as caught:
            tool("ORD-7", 40)
        assert caught.value.phase == "unconfirmed"
    assert bank.refunds == []


def test_person_settling_the_first_unblocks_the_order(guard):
    bank = Bank()
    tool = make_tool(guard, bank)
    bank.lose_next = True
    with pytest.raises(EffectUnknown) as first:
        tool("ORD-7", 42.5, apply=False)
    with pytest.raises(GroupBlocked):
        tool("ORD-7", 40)
    guard.resolve(first.value.operation.key, "failed", note="not in the provider dashboard")
    assert tool("ORD-7", 40)["amount"] == 40


def test_completed_refund_does_not_block_a_later_one(guard):
    bank = Bank()
    tool = make_tool(guard, bank)
    tool("ORD-7", 42.5)
    tool("ORD-7", 10)
    assert len(bank.refunds) == 2


def test_retry_of_the_same_refund_is_not_treated_as_a_group_conflict(guard):
    bank = Bank()
    tool = make_tool(guard, bank, verify=bank.find)
    bank.lose_next = True
    assert tool("ORD-7", 42.5)["refund_id"] == "RF-1"  # settled by lookup in the same call
    assert tool("ORD-7", 42.5)["refund_id"] == "RF-1"
    assert len(bank.refunds) == 1


def test_two_agents_sending_different_amounts_at_once_send_one(ledger_target):
    guard = Guard(ledger_target)
    sent, outcomes, gate = [], [], threading.Event()

    @guard.effect(identity=["order_id", "amount"], group=["order_id"])
    def refund(order_id, amount):
        sent.append(amount)
        gate.wait(3)
        return {"amount": amount}

    def agent(amount):
        try:
            outcomes.append(refund("ORD-7", amount))
        except GroupBlocked as blocked:
            outcomes.append(blocked.phase)

    agents = [threading.Thread(target=agent, args=(amount,)) for amount in (42.5, 40, 39, 38, 37, 36)]
    for thread in agents:
        thread.start()
    for thread in agents:
        thread.join(0.5)
    gate.set()
    for thread in agents:
        thread.join()
    assert len(sent) == 1 and outcomes.count("running") == 5


def test_groups_work_for_async_tools(ledger_target):
    guard = Guard(ledger_target)
    sent = []

    @guard.effect(identity=["order_id", "amount"], group=["order_id"])
    async def refund(order_id, amount, lose=False):
        sent.append(amount)
        if lose:
            raise TimeoutError("lost")
        return {"amount": amount}

    async def scenario():
        with pytest.raises(EffectUnknown):
            await refund("ORD-7", 42.5, lose=True)
        with pytest.raises(GroupBlocked):
            await refund("ORD-7", 40)

    asyncio.run(scenario())
    assert sent == [42.5]


def test_ledger_file_from_an_older_version_is_upgraded(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE onceguard_operations (key TEXT PRIMARY KEY, tool TEXT NOT NULL, identity TEXT NOT NULL,"
        " scope TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, result TEXT, error TEXT, attempts INTEGER NOT NULL DEFAULT 0,"
        " blocked INTEGER NOT NULL DEFAULT 0, verified_empty INTEGER NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,"
        " created_at REAL NOT NULL, updated_at REAL NOT NULL);"
    )
    old.execute(
        "INSERT INTO onceguard_operations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("og_old", "issue_refund", '{"order_id": "A"}', "", "succeeded", '{"ok": true}', None, 1, 0, 0, 0, 1.0, 1.0),
    )
    old.commit()
    old.close()
    ledger = open_ledger(path)
    assert ledger.get("og_old").result == {"ok": True} and ledger.get("og_old").grp == ""


def test_hold_cleared_by_a_person_does_not_send_the_second_refund_unseen(guard):
    """Confirming the first refund must reach the next agent before it decides."""
    bank = Bank()
    tool = make_tool(guard, bank)
    bank.lose_next = True
    with pytest.raises(EffectUnknown) as first:
        tool("ORD-7", 42.5)
    with pytest.raises(GroupBlocked):
        tool("ORD-7", 40)
    guard.resolve(first.value.operation.key, "succeeded", result={"refund_id": "RF-1", "amount": 42.5})
    with pytest.raises(GroupBlocked) as told:
        tool("ORD-7", 40)
    assert told.value.phase == "confirmed" and "RF-1" in str(told.value)
    assert [refund["amount"] for refund in bank.refunds] == [42.5]
    # Having been told, the agent may still decide the $40 is wanted.
    guard.acknowledge(told.value)
    assert tool("ORD-7", 40)["amount"] == 40


def test_hold_cleared_by_the_first_agents_own_lookup_is_also_announced(guard, clock):
    bank = Bank()
    tool = make_tool(guard, bank, verify=bank.find, settle_seconds=60)
    bank.lose_next = True
    with pytest.raises(EffectUnknown):
        tool("ORD-7", 42.5, apply=False)
    bank.refunds.append({"refund_id": "RF-LATE", "order_id": "ORD-7", "amount": 42.5})
    clock.now += 3600
    assert tool("ORD-7", 42.5)["refund_id"] == "RF-LATE"  # agent A checks again and confirms it
    with pytest.raises(GroupBlocked) as told:
        tool("ORD-7", 40)  # agent B arrives after the hold is gone
    assert told.value.phase == "confirmed" and len(bank.refunds) == 1


def test_automatic_replay_is_refused_until_the_caller_acknowledges(guard):
    """A restarted agent that replays the same request has not made a decision."""
    bank = Bank()
    tool = make_tool(guard, bank)
    bank.lose_next = True
    with pytest.raises(EffectUnknown) as first:
        tool("ORD-7", 42.5)
    earlier = first.value.operation.key
    guard.resolve(earlier, "succeeded", result={"refund_id": "RF-1"})
    for _ in range(5):
        with pytest.raises(GroupBlocked) as told:
            tool("ORD-7", 40)
        assert told.value.phase == "confirmed" and f"acknowledge='{earlier}'" in str(told.value)
    assert [refund["amount"] for refund in bank.refunds] == [42.5]
    # An acknowledgement for one request does not cover a different one.
    assert tool("ORD-7", 40, acknowledge=earlier)["amount"] == 40
    with pytest.raises(GroupBlocked):
        tool("ORD-7", 39)
    # A wrong reference does not unlock anything.
    with pytest.raises(GroupBlocked):
        tool("ORD-7", 39, acknowledge="og_not_the_right_one")
    assert tool("ORD-7", 39, acknowledge=earlier)["amount"] == 39


def test_acknowledge_is_refused_while_the_earlier_refund_is_still_open(guard):
    bank = Bank()
    tool = make_tool(guard, bank)
    bank.lose_next = True
    with pytest.raises(EffectUnknown) as first:
        tool("ORD-7", 42.5)
    with pytest.raises(GroupBlocked) as blocked:
        tool("ORD-7", 40, acknowledge=first.value.operation.key)  # cannot skip an open question
    assert blocked.value.phase == "unconfirmed"
    with pytest.raises(ValueError):
        guard.acknowledge(blocked.value)
    assert [refund["amount"] for refund in bank.refunds] == [42.5]
    # The early acknowledgement must not count once the refund is confirmed.
    guard.resolve(first.value.operation.key, "succeeded", result={"refund_id": "RF-1"})
    with pytest.raises(GroupBlocked) as told:
        tool("ORD-7", 40)
    assert told.value.phase == "confirmed" and len(bank.refunds) == 1


def test_refund_that_was_never_in_doubt_needs_no_announcement(guard):
    bank = Bank()
    tool = make_tool(guard, bank)
    tool("ORD-7", 42.5)
    assert tool("ORD-7", 40)["amount"] == 40


def test_first_refund_settled_as_failed_needs_no_announcement(guard):
    bank = Bank()
    tool = make_tool(guard, bank)
    bank.lose_next = True
    with pytest.raises(EffectUnknown) as first:
        tool("ORD-7", 42.5, apply=False)
    guard.resolve(first.value.operation.key, "failed")
    assert tool("ORD-7", 40)["amount"] == 40

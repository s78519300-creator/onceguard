import threading

import pytest

from onceguard import EffectUnknown, Guard, InFlight, open_ledger, operation_key


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Bank:
    """A stand-in provider: counts real effects and can lose the answer."""

    def __init__(self):
        self.refunds = []
        self.script = []

    def refund(self, order_id, amount):
        step = self.script.pop(0) if self.script else "ok"
        if step in ("ok", "apply_then_timeout"):
            self.refunds.append({"refund_id": f"RF-{len(self.refunds) + 1}", "order_id": order_id, "amount": amount})
        if step in ("apply_then_timeout", "timeout"):
            raise TimeoutError("no answer after 30s")
        if step == "reject":
            raise ValueError("card closed")
        return self.refunds[-1]

    def find(self, order_id):
        return next((refund for refund in self.refunds if refund["order_id"] == order_id), None)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def guard(ledger_target, clock):
    return Guard(open_ledger(ledger_target, clock=clock))


def make_tool(guard, bank, **options):
    @guard.effect(identity=["order_id", "amount"], name="issue_refund", **options)
    def issue_refund(order_id, amount, note=""):
        return bank.refund(order_id, amount)

    return issue_refund


def test_second_call_replays_the_first_result(guard):
    bank = Bank()
    tool = make_tool(guard, bank)
    first = tool("A", 5)
    assert tool("A", 5) == first and tool(order_id="A", amount=5, note="again") == first
    assert len(bank.refunds) == 1


def test_different_amount_is_a_different_operation(guard):
    bank = Bank()
    tool = make_tool(guard, bank)
    tool("A", 5)
    tool("A", 6)
    assert len(bank.refunds) == 2


def test_lost_response_is_settled_by_lookup(guard):
    bank = Bank()
    bank.script = ["apply_then_timeout"]
    tool = make_tool(guard, bank, verify=bank.find)
    assert tool("A", 5)["refund_id"] == "RF-1"
    assert tool("A", 5)["refund_id"] == "RF-1"
    assert len(bank.refunds) == 1


def test_lost_response_without_lookup_blocks_every_retry(guard):
    bank = Bank()
    bank.script = ["apply_then_timeout"]
    tool = make_tool(guard, bank)
    for _ in range(3):
        with pytest.raises(EffectUnknown) as caught:
            tool("A", 5)
        assert "Do not call it again" in str(caught.value)
    assert len(bank.refunds) == 1


def test_empty_lookup_is_unresolved_not_failed(guard):
    bank = Bank()
    bank.script = ["timeout"]
    tool = make_tool(guard, bank, verify=bank.find)
    with pytest.raises(EffectUnknown) as caught:
        tool("A", 5)
    assert caught.value.phase == "unresolved"
    with pytest.raises(EffectUnknown):
        tool("A", 5)
    assert bank.refunds == [] and guard.ledger.list("unknown")[0].verified_empty


def test_settle_window_keeps_it_pending_then_finds_the_late_effect(guard, clock):
    bank = Bank()
    bank.script = ["timeout"]
    tool = make_tool(guard, bank, verify=bank.find, settle_seconds=60)
    with pytest.raises(EffectUnknown) as caught:
        tool("A", 5)
    assert caught.value.phase == "pending" and caught.value.retry_after == 60
    bank.refunds.append({"refund_id": "RF-9", "order_id": "A", "amount": 5})  # it landed late
    clock.now += 61
    assert tool("A", 5)["refund_id"] == "RF-9"
    assert len(bank.refunds) == 1


def test_definite_failure_can_be_tried_again(guard):
    bank = Bank()
    bank.script = ["reject"]
    tool = make_tool(guard, bank)
    with pytest.raises(ValueError):
        tool("A", 5)
    assert tool("A", 5)["refund_id"] == "RF-1"


def test_provider_idempotent_retries_with_the_same_key(guard):
    seen = []

    @guard.effect(identity=["order_id"], provider_idempotent=True)
    def charge(order_id, idempotency_key=None):
        seen.append(idempotency_key)
        if len(seen) == 1:
            raise TimeoutError("lost")
        return {"ok": True}

    with pytest.raises(EffectUnknown):
        charge("A")
    assert charge("A") == {"ok": True}
    assert len(seen) == 2 and seen[0] == seen[1] == operation_key("charge", {"order_id": "A"})


def test_person_can_resolve_an_unknown_operation(guard):
    bank = Bank()
    bank.script = ["timeout"]
    tool = make_tool(guard, bank)
    with pytest.raises(EffectUnknown) as caught:
        tool("A", 5)
    guard.resolve(caught.value.operation.key, "succeeded", result={"refund_id": "RF-MANUAL"})
    assert tool("A", 5) == {"refund_id": "RF-MANUAL"}
    assert bank.refunds == []


def test_resolve_as_failed_allows_a_new_attempt(guard):
    bank = Bank()
    bank.script = ["timeout"]
    tool = make_tool(guard, bank)
    with pytest.raises(EffectUnknown) as caught:
        tool("A", 5)
    guard.resolve(caught.value.operation.key, "failed", note="checked in dashboard")
    assert tool("A", 5)["refund_id"] == "RF-1"


def test_crashed_worker_becomes_unknown_after_the_lease(ledger_target, clock):
    ledger = open_ledger(ledger_target, clock=clock)
    key = operation_key("issue_refund", {"order_id": "A", "amount": 5})
    assert ledger.claim(key, "issue_refund", {"order_id": "A", "amount": 5}, "", lease=30)[0]
    # The worker dies here without recording an outcome.
    bank = Bank()
    tool = make_tool(Guard(ledger), bank)
    with pytest.raises(InFlight):
        tool("A", 5)
    clock.now += 31
    with pytest.raises(EffectUnknown):
        tool("A", 5)
    assert bank.refunds == []


def test_window_lets_the_same_operation_run_again_later(guard, clock):
    bank = Bank()
    tool = make_tool(guard, bank, window_seconds=3600)
    tool("A", 5)
    tool("A", 5)
    clock.now += 3601
    tool("A", 5)
    assert len(bank.refunds) == 2


def test_scope_separates_tenants(guard):
    bank = Bank()

    @guard.effect(identity=["order_id"], scope=lambda order_id, tenant: tenant)
    def refund(order_id, tenant):
        return bank.refund(order_id, 1)

    refund("A", "shop-1")
    refund("A", "shop-2")
    refund("A", "shop-1")
    assert len(bank.refunds) == 2


def test_threads_racing_for_one_operation_execute_it_once(ledger_target):
    guard = Guard(ledger_target)
    executions, outcomes, gate = [], [], threading.Event()

    @guard.effect(identity=["order_id"])
    def refund(order_id):
        executions.append(1)
        gate.wait(2)
        return {"refund_id": "RF-1"}

    def worker():
        try:
            outcomes.append(refund("A"))
        except InFlight:
            outcomes.append("in flight")

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for thread in threads:
        thread.start()
    gate.set()
    for thread in threads:
        thread.join()
    assert len(executions) == 1
    assert outcomes.count("in flight") + outcomes.count({"refund_id": "RF-1"}) == 12


def test_events_are_reported(ledger_target):
    seen = []
    guard = Guard(ledger_target, on_event=lambda kind, operation: seen.append(kind))
    bank = Bank()
    bank.script = ["apply_then_timeout"]
    tool = make_tool(guard, bank, verify=bank.find)
    tool("A", 5)
    tool("A", 5)
    assert seen == ["unknown", "reconciled", "replayed"]


def test_lookup_by_operation_key_ignores_an_older_refund_on_the_same_order(guard):
    """An earlier, separate refund for the order must not be mistaken for this one."""
    records = [{"refund_id": "RF-OLD", "order_id": "A", "amount": 5, "idempotency_key": "someone-else"}]

    def by_order(order_id):
        return next((r for r in records if r["order_id"] == order_id), None)

    def by_key(order_id, idempotency_key):
        return next((r for r in records if r["idempotency_key"] == idempotency_key), None)

    def make(verify, name):
        @guard.effect(identity=["order_id", "amount"], verify=verify, name=name)
        def refund(order_id, amount, idempotency_key=None):
            raise TimeoutError("request dropped, nothing applied")

        return refund

    assert make(by_order, "loose")("A", 5)["refund_id"] == "RF-OLD"  # wrong: adopts the old refund
    with pytest.raises(EffectUnknown):
        make(by_key, "strict")("A", 5)  # right: no record carries this operation's key


def test_two_partial_refunds_of_the_same_amount_collapse_without_a_request_id(guard):
    """The opposite mistake: a real second refund that looks like a retry."""
    bank = Bank()
    tool = make_tool(guard, bank)
    tool("A", 20)
    assert tool("A", 20)["refund_id"] == "RF-1"  # second partial refund never sent
    assert len(bank.refunds) == 1


def test_request_id_in_the_identity_separates_partial_refunds_and_still_stops_retries(guard):
    bank = Bank()

    @guard.effect(identity=["order_id", "amount", "refund_request_id"], verify=None, name="issue_refund")
    def issue_refund(order_id, amount, refund_request_id):
        return bank.refund(order_id, amount)

    first = issue_refund("A", 20, "REQ-1")
    second = issue_refund("A", 20, "REQ-2")  # a different customer request: goes out
    again = issue_refund("A", 20, "REQ-2")  # the agent retries REQ-2: answered from the ledger
    assert first["refund_id"] != second["refund_id"] and again == second
    assert len(bank.refunds) == 2

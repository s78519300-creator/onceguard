"""End-to-end: real HTTP, real timeouts, real processes, one SQLite ledger."""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fake_provider import Provider, serve
from simulate import run

from onceguard import open_ledger
from onceguard.cli import export_afr, main

WORKER = str(Path(__file__).with_name("worker.py"))


@pytest.fixture
def provider():
    provider = Provider(hang=0.6, late=0.5)
    server = serve(provider)
    provider.base = f"http://127.0.0.1:{server.server_address[1]}"
    yield provider
    server.shutdown()


def spawn(db, provider, order_id, fault="", lease=120):
    command = [sys.executable, WORKER, str(db), provider.base, order_id, fault, str(lease)]
    return subprocess.Popen(command, stdout=subprocess.PIPE, text=True)


def finish(process):
    out, _ = process.communicate(timeout=30)
    return json.loads(out) if out.strip() else None


def test_retry_after_a_lost_response_does_not_refund_twice(ledger_target, provider):
    db = ledger_target
    first = finish(spawn(db, provider, "ORD-1", "apply_then_hang"))
    second = finish(spawn(db, provider, "ORD-1"))
    assert first["result"]["refund_id"] == second["result"]["refund_id"]
    assert len(provider.find("ORD-1")) == 1 and provider.requests == 1


def test_500_after_commit_does_not_refund_twice(ledger_target, provider):
    db = ledger_target
    for _ in range(3):
        assert "result" in finish(spawn(db, provider, "ORD-2", "apply_then_500"))
    assert len(provider.find("ORD-2")) == 1


def test_dropped_request_is_reported_unknown_and_never_resent(ledger_target, provider):
    db = ledger_target
    answers = [finish(spawn(db, provider, "ORD-3", "drop")) for _ in range(3)]
    assert all(answer["guard"] == "EffectUnknown" for answer in answers)
    assert provider.find("ORD-3") == [] and provider.requests == 1


def test_503_is_a_definite_failure_and_may_be_retried(ledger_target, provider):
    db = ledger_target
    assert finish(spawn(db, provider, "ORD-4", "reject")) == {"error": "HTTPError"}
    assert "result" in finish(spawn(db, provider, "ORD-4"))
    assert len(provider.find("ORD-4")) == 1


def test_worker_killed_mid_call_is_recovered_by_the_next_worker(ledger_target, provider):
    db = ledger_target
    killed = spawn(db, provider, "ORD-5", "die", lease=1)
    assert finish(killed) is None and killed.returncode == -9
    assert len(provider.find("ORD-5")) == 1  # the refund went out before the crash
    assert finish(spawn(db, provider, "ORD-5", lease=1))["guard"] == "InFlight"
    time.sleep(1.1)
    recovered = finish(spawn(db, provider, "ORD-5", lease=1))
    assert recovered["result"]["order_id"] == "ORD-5"
    assert len(provider.find("ORD-5")) == 1


def test_processes_racing_for_one_refund_send_one_request(ledger_target, provider):
    db = ledger_target
    open_ledger(db).close()
    workers = [spawn(db, provider, "ORD-6") for _ in range(8)]
    answers = [finish(worker) for worker in workers]
    assert provider.requests == 1 and len(provider.find("ORD-6")) == 1
    assert all("result" in answer or answer.get("guard") == "InFlight" for answer in answers)


def test_simulation_has_duplicates_only_without_the_guard():
    unguarded = run("unguarded", 60, seed=7)
    guarded = run("guarded", 60, seed=7)
    assert unguarded["refunded_twice_or_more"] > 0
    assert guarded["refunded_twice_or_more"] == 0 and guarded["said_refunded_but_was_not"] == 0
    assert guarded["refunded_once"] + guarded["not_refunded"] == 60


def test_cli_and_export(tmp_path, ledger_target, provider, capsys):
    db = ledger_target
    finish(spawn(db, provider, "ORD-7", "apply_then_hang"))
    answer = finish(spawn(db, provider, "ORD-8", "drop"))
    key = answer["message"].split("operation ")[1].rstrip(").")
    assert main(["--db", str(db), "list", "--state", "unknown"]) == 0
    assert key in capsys.readouterr().out
    assert main(["--db", str(db), "resolve", key, "failed", "--note", "checked"]) == 0
    assert main(["--db", str(db), "resolve", key, "failed"]) == 2
    assert main(["--db", str(db), "stats"]) == 0
    events = export_afr(open_ledger(db))
    assert [event["type"] for event in events].count("tool_call") == 2
    assert {event.get("status") for event in events if event["type"] == "tool_result"} == {"unknown", "ok", "error"}
    out = tmp_path / "trace.jsonl"
    assert main(["--db", str(db), "export", str(out)]) == 0 and out.read_text().count("\n") == len(events)


def test_handoff_to_a_second_agent_pays_once_only_with_an_order_group():
    from handoff import run as handoff

    assert handoff("order+amount key")["applied"] == [40.0, 42.5]
    grouped = handoff("order group")
    assert grouped["applied"] == [42.5]
    assert grouped["log"][-2] == "agent B: stopped (GroupBlocked, just_confirmed)"
    assert grouped["log"][-1] == "agent B (automatic replay): stopped (GroupBlocked, confirmed)"
    by_person = handoff("order group, settled by a person")
    assert by_person["applied"] == [42.5]
    assert by_person["log"][-2:] == [
        "agent B: stopped (GroupBlocked, confirmed)",
        "agent B (automatic replay): stopped (GroupBlocked, confirmed)",
    ]


def test_provider_lookup_by_key_tells_two_refunds_on_one_order_apart(provider):
    from refund_tool import find_refund, issue_refund

    first = issue_refund(provider.base, "ORD-9", 10, idempotency_key="key-1")
    second = issue_refund(provider.base, "ORD-9", 10, idempotency_key="key-2")
    assert find_refund(provider.base, "ORD-9", "key-2")["refund_id"] == second["refund_id"] != first["refund_id"]
    assert find_refund(provider.base, "ORD-9", "key-3") is None

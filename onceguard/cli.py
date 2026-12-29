"""Command line: inspect the ledger and settle operations nobody could confirm."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter

from .guard import Guard
from .ledger import STATES, BaseLedger, open_ledger


def _when(stamp: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(stamp))


def export_afr(ledger: BaseLedger) -> list[dict]:
    """Ledger history as Agent Flight Recorder events (one run per scope)."""
    operations = {operation.key: operation for operation in ledger.list()}
    steps: Counter[str] = Counter()
    lines = []
    for event in ledger.events():
        operation = operations.get(event["key"])
        if operation is None or event["kind"] not in ("started", "retry_same_key", "succeeded", "failed", "unknown"):
            continue
        run_id = operation.scope or "onceguard"
        steps[run_id] += 1
        base = {"run_id": run_id, "step": steps[run_id], "name": operation.tool, "request_id": operation.key}
        if event["kind"] in ("started", "retry_same_key"):
            lines.append({**base, "type": "tool_call", "args": operation.identity})
        else:
            status = {"succeeded": "ok", "failed": "error", "unknown": "unknown"}[event["kind"]]
            line = {**base, "type": "tool_result", "status": status}
            error = (event["detail"] or {}).get("error")
            if status == "ok":
                line["output"] = operation.result
            elif error:
                line["error"] = error
            lines.append(line)
    return lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="onceguard", description="Inspect and settle guarded agent actions.")
    parser.add_argument("--db", default="onceguard.db", help="ledger file or postgresql:// address (default: onceguard.db)")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="list operations")
    listing.add_argument("--state", choices=STATES)
    commands.add_parser("stats", help="count operations by state")
    show = commands.add_parser("show", help="show one operation and its history")
    show.add_argument("key")
    resolve = commands.add_parser("resolve", help="settle an unknown operation after checking the real system")
    resolve.add_argument("key")
    resolve.add_argument("outcome", choices=("succeeded", "failed"))
    resolve.add_argument("--result", help="JSON result to replay to later callers")
    resolve.add_argument("--note")
    board = commands.add_parser("dashboard", help="web page for settling unknown operations")
    board.add_argument("--host", default="127.0.0.1")
    board.add_argument("--port", type=int, default=8787)
    board.add_argument("--token", help="required to listen on anything but this machine")
    export = commands.add_parser("export", help="write history as Agent Flight Recorder JSONL")
    export.add_argument("path")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ledger = open_ledger(args.db)
    if args.command == "list":
        for operation in ledger.list(args.state):
            identity = json.dumps(operation.identity)
            counts = f"attempts={operation.attempts} blocked={operation.blocked}"
            print(f"{operation.state:<9} {operation.key}  {operation.tool}  {identity}  {counts}")
        return 0
    if args.command == "stats":
        operations = ledger.list()
        counts = Counter(operation.state for operation in operations)
        for state in STATES:
            print(f"{state:<9} {counts.get(state, 0)}")
        print(f"duplicate calls stopped: {sum(operation.blocked for operation in operations)}")
        return 0
    if args.command == "show":
        operation = ledger.get(args.key)
        if operation is None:
            print(f"error: no operation {args.key}", file=sys.stderr)
            return 2
        print(f"{operation.tool} {json.dumps(operation.identity)}")
        print(f"state: {operation.state}   attempts: {operation.attempts}   duplicate calls stopped: {operation.blocked}")
        if operation.result is not None:
            print(f"result: {json.dumps(operation.result)}")
        if operation.error:
            print(f"error: {operation.error}")
        for event in ledger.events(args.key):
            detail = f"  {json.dumps(event['detail'])}" if event["detail"] else ""
            print(f"  {_when(event['at'])}  {event['kind']}{detail}")
        return 0
    if args.command == "resolve":
        try:
            result = json.loads(args.result) if args.result else None
            operation = Guard(ledger).resolve(args.key, args.outcome, result=result, note=args.note)
        except (KeyError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"{operation.key} is now {operation.state}")
        return 0
    if args.command == "dashboard":
        from .dashboard import run

        try:
            run(ledger, args.host, args.port, args.token)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return 0
    lines = export_afr(ledger)
    with open(args.path, "w", encoding="utf-8") as handle:
        for line in lines:
            handle.write(json.dumps(line, default=str) + "\n")
    print(f"wrote {len(lines)} events to {args.path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

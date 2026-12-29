"""A small web page for the people who settle what the agent could not confirm.

    onceguard --db ledger.db dashboard

It lists operations whose outcome is unknown and lets a person mark each one
as succeeded or failed after checking the real system. Standard library only.
"""

from __future__ import annotations

import hmac
import html
import json
import secrets
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .guard import Guard
from .ledger import STATES, BaseLedger, Operation

LOOPBACK = ("127.0.0.1", "localhost", "::1")

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>onceguard</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root {{ color-scheme: dark; --bg:#0b1020; --card:#131a2e; --line:#243049; --text:#e6ebf5; --dim:#8b97b0;
        --ok:#34d399; --bad:#f87171; --warn:#fbbf24; --info:#60a5fa; }}
* {{ box-sizing: border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text); font:14px/1.5 system-ui, sans-serif; }}
main {{ max-width:1100px; margin:0 auto; padding:28px 20px 60px; }}
h1 {{ font-size:20px; margin:0 0 4px; }} h2 {{ font-size:15px; margin:34px 0 10px; }}
.sub {{ color:var(--dim); margin:0 0 22px; }}
.tiles {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px; }}
.tile {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
.tile b {{ display:block; font-size:26px; }} .tile span {{ color:var(--dim); font-size:12px; }}
table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
th, td {{ text-align:left; padding:10px 12px; border-bottom:1px solid var(--line); vertical-align:top; }}
th {{ color:var(--dim); font-weight:500; font-size:12px; }} tr:last-child td {{ border-bottom:0; }}
code {{ font:12px ui-monospace, monospace; color:#c7d2fe; word-break:break-all; }}
.pill {{ display:inline-block; padding:1px 8px; border-radius:99px; font-size:12px; border:1px solid; }}
.succeeded {{ color:var(--ok); }} .failed {{ color:var(--bad); }} .unknown {{ color:var(--warn); }} .started {{ color:var(--info); }}
form {{ display:flex; gap:6px; flex-wrap:wrap; align-items:center; margin:0; }}
input[type=text] {{ background:#0b1020; color:var(--text); border:1px solid var(--line); border-radius:6px; padding:5px 8px; width:190px; }}
button {{ border:1px solid var(--line); background:#1b2540; color:var(--text); border-radius:6px; padding:5px 10px; cursor:pointer; }}
button.ok {{ border-color:var(--ok); color:var(--ok); }} button.bad {{ border-color:var(--bad); color:var(--bad); }}
.empty {{ color:var(--dim); padding:18px; background:var(--card); border:1px solid var(--line); border-radius:10px; }}
.note {{ color:var(--dim); font-size:12px; }}
</style></head><body><main>
<h1>onceguard</h1>
<p class="sub">Actions your agent tried to take, and the ones nobody could confirm.</p>
<div class="tiles">{tiles}</div>
<h2>Outcome unknown: check the real system, then settle</h2>
{unknown}
<h2>Latest operations</h2>
{recent}
</main></body></html>"""


def _ago(seconds: float) -> str:
    seconds = max(int(seconds), 0)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{seconds}s ago"


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def stats(operations: list[Operation]) -> dict[str, int]:
    counts = {state: 0 for state in STATES}
    for operation in operations:
        counts[operation.state] += 1
    counts["duplicate_calls_stopped"] = sum(operation.blocked for operation in operations)
    return counts


def render(ledger: BaseLedger, csrf: str) -> str:
    operations = ledger.list()
    now = ledger.clock()
    counts = stats(operations)
    labels = (
        ("succeeded", "done once"), ("unknown", "outcome unknown"), ("failed", "failed, safe to retry"),
        ("started", "running now"), ("duplicate_calls_stopped", "duplicate calls stopped"),
    )  # fmt: skip
    tiles = "".join(f'<div class="tile"><b>{counts[key]}</b><span>{_e(label)}</span></div>' for key, label in labels)

    waiting = [operation for operation in operations if operation.state == "unknown"]
    if waiting:
        rows = []
        for operation in waiting:
            checked = "lookup found no record" if operation.verified_empty else "no lookup result yet"
            rows.append(
                f"<tr><td><b>{_e(operation.tool)}</b><br><code>{_e(json.dumps(operation.identity))}</code>"
                f'<br><span class="note">{_e(operation.key)}</span></td>'
                f'<td>{_e(_ago(now - operation.updated_at))}<br><span class="note">{_e(checked)}</span></td>'
                f'<td>{operation.attempts} sent<br><span class="note">{operation.blocked} retries stopped</span></td>'
                f'<td><form method="post" action="/resolve"><input type="hidden" name="csrf" value="{_e(csrf)}">'
                f'<input type="hidden" name="key" value="{_e(operation.key)}">'
                f'<input type="text" name="detail" placeholder="result JSON or note (optional)">'
                f'<button class="ok" name="outcome" value="succeeded">It happened</button>'
                f'<button class="bad" name="outcome" value="failed">It did not happen</button></form></td></tr>'
            )
        unknown = "<table><tr><th>Operation</th><th>Since</th><th>Attempts</th><th>Settle</th></tr>" + "".join(rows) + "</table>"
    else:
        unknown = '<div class="empty">Nothing is waiting for a person.</div>'

    latest = sorted(operations, key=lambda operation: operation.updated_at, reverse=True)[:50]
    if latest:
        rows = [
            f'<tr><td><span class="pill {_e(operation.state)}">{_e(operation.state)}</span></td>'
            f"<td><b>{_e(operation.tool)}</b> <code>{_e(json.dumps(operation.identity))}</code></td>"
            f"<td>{_e(_ago(now - operation.updated_at))}</td><td>{operation.attempts}</td><td>{operation.blocked}</td></tr>"
            for operation in latest
        ]
        head = "<tr><th>State</th><th>Operation</th><th>Updated</th><th>Sent</th><th>Retries stopped</th></tr>"
        recent = f"<table>{head}{''.join(rows)}</table>"
    else:
        recent = '<div class="empty">No operations recorded yet.</div>'
    return PAGE.format(tiles=tiles, unknown=unknown, recent=recent)


def make_handler(ledger: BaseLedger, token: str | None) -> type[BaseHTTPRequestHandler]:
    csrf = secrets.token_urlsafe(24)
    guard = Guard(ledger)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            pass

        def _send(self, status: int, body: str, kind: str = "text/html; charset=utf-8", headers: dict | None = None) -> None:
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def _allowed(self) -> bool:
            if token is None:
                return True
            jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
            given = jar["onceguard"].value if "onceguard" in jar else ""
            bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
            return hmac.compare_digest(given, token) or hmac.compare_digest(bearer, token)

        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path == "/login":
                given = parse_qs(url.query).get("token", [""])[0]
                if token is not None and hmac.compare_digest(given, token):
                    cookie = f"onceguard={token}; HttpOnly; SameSite=Strict; Path=/"
                    return self._send(303, "", headers={"Location": "/", "Set-Cookie": cookie})
                return self._send(403, "wrong token", "text/plain")
            if not self._allowed():
                return self._send(401, "open /login?token=YOUR_TOKEN first", "text/plain")
            if url.path == "/":
                return self._send(200, render(ledger, csrf))
            if url.path == "/api/stats":
                return self._send(200, json.dumps(stats(ledger.list())), "application/json")
            if url.path == "/api/operations":
                state = parse_qs(url.query).get("state", [None])[0]
                if state is not None and state not in STATES:
                    return self._send(400, json.dumps({"error": "unknown state"}), "application/json")
                body = [
                    {"key": o.key, "tool": o.tool, "identity": o.identity, "state": o.state, "attempts": o.attempts,
                     "blocked": o.blocked, "verified_empty": o.verified_empty, "updated_at": o.updated_at}
                    for o in ledger.list(state)
                ]  # fmt: skip
                return self._send(200, json.dumps(body, default=str), "application/json")
            self._send(404, "not found", "text/plain")

        def do_POST(self) -> None:
            if not self._allowed():
                return self._send(401, "not signed in", "text/plain")
            if urlparse(self.path).path != "/resolve":
                return self._send(404, "not found", "text/plain")
            length = min(int(self.headers.get("Content-Length", 0) or 0), 65536)
            form = {name: values[0] for name, values in parse_qs(self.rfile.read(length).decode()).items()}
            if not hmac.compare_digest(form.get("csrf", ""), csrf):
                return self._send(403, "form expired: reload the page and try again", "text/plain")
            detail = form.get("detail", "").strip()
            outcome = form.get("outcome", "")
            result, note = None, None
            if outcome == "succeeded" and detail:
                try:
                    result = json.loads(detail)
                except json.JSONDecodeError:
                    result = {"note": detail}
            elif detail:
                note = detail
            try:
                guard.resolve(form.get("key", ""), outcome, result=result, note=note)
            except KeyError:
                return self._send(404, "no such operation", "text/plain")
            except ValueError as exc:
                return self._send(409, str(exc), "text/plain")
            self._send(303, "", headers={"Location": "/"})

    return Handler


def serve(ledger: BaseLedger, host: str = "127.0.0.1", port: int = 8787, token: str | None = None) -> ThreadingHTTPServer:
    """Start the dashboard in a background thread and return the server."""
    if host not in LOOPBACK and not token:
        raise ValueError("refusing to listen on a public address without --token")
    server = ThreadingHTTPServer((host, port), make_handler(ledger, token))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run(ledger: BaseLedger, host: str, port: int, token: str | None) -> None:  # pragma: no cover
    server = serve(ledger, host, port, token)
    where = f"http://{host}:{server.server_address[1]}"
    print(f"onceguard dashboard on {where}" + (f"/login?token={token}" if token else ""))
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.shutdown()

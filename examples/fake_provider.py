"""A small payment provider that fails the way real ones do.

Run it:  python examples/fake_provider.py --port 8099

Every POST /refunds picks a fault (or takes one from the X-Fault header):

    ok                 apply the refund, answer 201
    apply_then_hang    apply the refund, then never answer in time
    apply_then_500     apply the refund, then answer 500
    late_apply         answer nothing in time; the refund lands a moment later
    drop               never apply, never answer in time
    reject             answer 503 without applying

GET /refunds?order_id=X lists what was really applied. GET /stats sums it up.
All data is fictional and lives in memory.
"""

from __future__ import annotations

import argparse
import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

FAULTS = {"ok": 0.55, "apply_then_hang": 0.12, "apply_then_500": 0.08, "late_apply": 0.08, "drop": 0.07, "reject": 0.10}


class Provider:
    def __init__(self, hang: float = 1.0, late: float = 0.6, honor_keys: bool = False, seed: int = 7) -> None:
        self.hang, self.late, self.honor_keys = hang, late, honor_keys
        self.random = random.Random(seed)
        self.lock = threading.Lock()
        self.refunds: list[dict] = []
        self.by_key: dict[str, dict] = {}
        self.requests = 0

    def pick_fault(self) -> str:
        with self.lock:
            return self.random.choices(list(FAULTS), weights=list(FAULTS.values()))[0]

    def apply(self, order_id: str, amount: float, key: str | None) -> dict:
        with self.lock:
            if self.honor_keys and key and key in self.by_key:
                return self.by_key[key]
            refund = {"refund_id": f"RF-{len(self.refunds) + 1:05d}", "order_id": order_id, "amount": amount}
            if key:
                refund["idempotency_key"] = key
            self.refunds.append(refund)
            if key:
                self.by_key[key] = refund
            return refund

    def find(self, order_id: str, key: str | None = None) -> list[dict]:
        with self.lock:
            found = [refund for refund in self.refunds if refund["order_id"] == order_id]
            return [refund for refund in found if refund.get("idempotency_key") == key] if key else found


def make_handler(provider: Provider) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            pass

        def _send(self, status: int, body: object) -> None:
            data = json.dumps(body).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass  # the client gave up waiting; that is the point of the fault

        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path == "/refunds":
                query = parse_qs(url.query)
                self._send(200, provider.find(query.get("order_id", [""])[0], query.get("idempotency_key", [None])[0]))
            elif url.path == "/stats":
                with provider.lock:
                    self._send(200, {"refunds": len(provider.refunds), "requests": provider.requests})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if urlparse(self.path).path != "/refunds":
                return self._send(404, {"error": "not found"})
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            key = self.headers.get("Idempotency-Key")
            fault = self.headers.get("X-Fault") or provider.pick_fault()
            with provider.lock:
                provider.requests += 1
            order_id, amount = body["order_id"], body["amount"]
            if fault == "ok":
                self._send(201, provider.apply(order_id, amount, key))
            elif fault == "apply_then_hang":
                provider.apply(order_id, amount, key)
                time.sleep(provider.hang)
                self._send(201, {"late": True})
            elif fault == "apply_then_500":
                provider.apply(order_id, amount, key)
                self._send(500, {"error": "internal error after commit"})
            elif fault == "late_apply":
                threading.Timer(provider.late, provider.apply, (order_id, amount, key)).start()
                time.sleep(provider.hang)
                self._send(201, {"late": True})
            elif fault == "drop":
                time.sleep(provider.hang)
                self._send(504, {"error": "gateway timeout"})
            else:
                self._send(503, {"error": "payment gateway unavailable"})

    return Handler


def serve(provider: Provider, port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(provider))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--honor-keys", action="store_true", help="deduplicate on the Idempotency-Key header")
    options = parser.parse_args()
    running = serve(Provider(honor_keys=options.honor_keys), options.port)
    print(f"fake provider on http://127.0.0.1:{running.server_address[1]}")
    threading.Event().wait()

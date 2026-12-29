"""The refund tool an agent would call, written against the fake provider."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

TIMEOUT = 0.3


def issue_refund(base_url: str, order_id: str, amount: float, idempotency_key: str | None = None, fault: str | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    if fault:
        headers["X-Fault"] = fault
    request = urllib.request.Request(
        f"{base_url}/refunds", data=json.dumps({"order_id": order_id, "amount": amount}).encode(), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as exc:  # urllib wraps some timeouts
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError(str(exc.reason)) from exc
        raise


def find_refund(base_url: str, order_id: str, idempotency_key: str | None = None) -> dict | None:
    """Look a refund up. With a key, only the record created by that exact request matches."""
    query = f"order_id={order_id}" + (f"&idempotency_key={idempotency_key}" if idempotency_key else "")
    with urllib.request.urlopen(f"{base_url}/refunds?{query}", timeout=5) as response:
        found = json.loads(response.read())
    return found[0] if found else None


def response_was_lost(exc: BaseException) -> bool:
    """Which errors mean "the refund may have happened"?

    A timeout, a dropped connection, and a 500/502/504 all leave the outcome
    open. This provider documents 503 as "not applied", so that one is a
    definite failure and safe to try again.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (500, 502, 504)
    return isinstance(exc, (TimeoutError, ConnectionError))

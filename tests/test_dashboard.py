import json
import re
import urllib.error
import urllib.parse
import urllib.request

import pytest

from onceguard import EffectUnknown, Guard
from onceguard.dashboard import serve


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


opener = urllib.request.build_opener(NoRedirect)


def fetch(url, data=None, headers=None):
    request = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None, headers=headers or {})
    try:
        with opener.open(request, timeout=5) as response:
            return response.status, response.read().decode(), response.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(), exc.headers


@pytest.fixture
def setup(ledger_target):
    guard = Guard(ledger_target)

    @guard.effect(identity=["order_id"], name="issue_refund")
    def refund(order_id, fail=False):
        if fail:
            raise TimeoutError("lost")
        return {"refund_id": "RF-1"}

    refund("ORD-1")
    refund("ORD-1")
    for order_id in ("ORD-2", "<script>alert(1)</script>"):
        with pytest.raises(EffectUnknown):
            refund(order_id, fail=True)
    return guard, refund


def start(guard, token=None):
    server = serve(guard.ledger, port=0, token=token)
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_page_lists_unknown_operations_and_escapes_them(setup):
    guard, _ = setup
    server, base = start(guard)
    status, page, headers = fetch(base + "/")
    server.shutdown()
    assert status == 200 and "ORD-2" in page and "It did not happen" in page
    assert "<script>alert" not in page and "&lt;script&gt;" in page
    assert headers["X-Frame-Options"] == "DENY"


def test_person_settles_an_operation_and_the_agent_gets_that_result(setup):
    guard, refund = setup
    server, base = start(guard)
    _, page, _ = fetch(base + "/")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    key = refund.onceguard_key("ORD-2")
    status, _, headers = fetch(base + "/resolve", {"csrf": csrf, "key": key, "outcome": "succeeded", "detail": '{"refund_id": "RF-77"}'})
    assert status == 303 and headers["Location"] == "/"
    assert refund("ORD-2") == {"refund_id": "RF-77"}
    again, _, _ = fetch(base + "/resolve", {"csrf": csrf, "key": key, "outcome": "failed"})
    counts = json.loads(fetch(base + "/api/stats")[1])
    server.shutdown()
    assert again == 409
    assert counts["succeeded"] == 2 and counts["unknown"] == 1 and counts["duplicate_calls_stopped"] >= 1


def test_marking_failed_lets_the_agent_try_again(setup):
    guard, refund = setup
    server, base = start(guard)
    csrf = re.search(r'name="csrf" value="([^"]+)"', fetch(base + "/")[1]).group(1)
    form = {"csrf": csrf, "key": refund.onceguard_key("ORD-2"), "outcome": "failed", "detail": "not in dashboard"}
    status, _, _ = fetch(base + "/resolve", form)
    server.shutdown()
    assert status == 303 and refund("ORD-2") == {"refund_id": "RF-1"}


def test_forged_form_is_rejected(setup):
    guard, refund = setup
    server, base = start(guard)
    status, _, _ = fetch(base + "/resolve", {"csrf": "guess", "key": refund.onceguard_key("ORD-2"), "outcome": "succeeded"})
    server.shutdown()
    assert status == 403 and guard.ledger.get(refund.onceguard_key("ORD-2")).state == "unknown"


def test_token_is_required_when_set(setup):
    guard, _ = setup
    server, base = start(guard, token="s3cret-token")
    assert fetch(base + "/")[0] == 401
    assert fetch(base + "/api/operations")[0] == 401
    assert fetch(base + "/resolve", {"key": "x"})[0] == 401
    assert fetch(base + "/login?token=wrong")[0] == 403
    status, _, headers = fetch(base + "/login?token=s3cret-token")
    cookie = headers["Set-Cookie"].split(";")[0]
    page_status = fetch(base + "/", headers={"Cookie": cookie})[0]
    api = fetch(base + "/api/operations?state=unknown", headers={"Authorization": "Bearer s3cret-token"})
    server.shutdown()
    assert status == 303 and "HttpOnly" in headers["Set-Cookie"] and page_status == 200
    assert api[0] == 200 and len(json.loads(api[1])) == 2


def test_public_address_needs_a_token(setup, capsys):
    guard, _ = setup
    with pytest.raises(ValueError):
        serve(guard.ledger, host="0.0.0.0", port=0)

"""Tests for the status-aware retry patch.

The first three tests describe what razorpay-python does today; they pass on an
unpatched install and are the reproduction. The rest describe the fix.

    pip install razorpay==2.0.1 pytest
    pytest -q test_retry_status.py
"""

import json

import pytest
import razorpay
from razorpay.errors import BadRequestError, ServerError

import retry_fix

AUTH = ("rzp_test_key", "rzp_test_secret")


class FakeResponse:
    def __init__(self, status, payload=None, headers=None, text=None, reason=""):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = text if text is not None else ("" if payload is None else json.dumps(payload))
        self.reason = reason

    def json(self):
        if self._payload is None:
            raise json.JSONDecodeError("Expecting value", self.text, 0)
        return self._payload


class FakeSession:
    """Returns the queued responses in order, repeating the last one."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.slept = []

    def _send(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        index = min(len(self.calls) - 1, len(self.responses) - 1)
        return self.responses[index]

    def get(self, url, **kw):
        return self._send("get", url, **kw)

    def post(self, url, **kw):
        return self._send("post", url, **kw)

    def patch(self, url, **kw):
        return self._send("patch", url, **kw)

    def put(self, url, **kw):
        return self._send("put", url, **kw)

    def delete(self, url, **kw):
        return self._send("delete", url, **kw)


def make_client(responses, retries=3):
    client = razorpay.Client(auth=AUTH, max_retries=retries, initial_delay=0)
    client.enable_retry(True)
    session = FakeSession(responses)
    client.session = session
    client.slept = session.slept
    return client, session


def install(client):
    retry_fix.install(client)
    # keep the fake clock off the real one
    client._sleep = client.session.slept.append
    return client


SERVER_ERROR = {"error": {"code": "SERVER_ERROR", "description": "server blew up"}}
RATE_LIMIT = {"error": {"code": "BAD_REQUEST_ERROR", "description": "Too many requests"}}
OK = {"id": "order_1", "status": "created"}


# --- before: what the stock client does -------------------------------------


def test_stock_does_not_retry_a_500():
    client, session = make_client([FakeResponse(500, SERVER_ERROR), FakeResponse(200, OK)])
    with pytest.raises(ServerError):
        client.order.create({"amount": 100, "currency": "INR"})
    assert len(session.calls) == 1


def test_stock_does_not_retry_a_429():
    client, session = make_client([FakeResponse(429, RATE_LIMIT), FakeResponse(200, OK)])
    with pytest.raises(BadRequestError):
        client.order.create({"amount": 100, "currency": "INR"})
    assert len(session.calls) == 1


def test_stock_crashes_on_a_gateway_error_with_an_html_body():
    html = FakeResponse(502, None, text="<html>502 Bad Gateway</html>")
    client, session = make_client([html, FakeResponse(200, OK)])
    with pytest.raises(json.JSONDecodeError):
        client.order.create({"amount": 100, "currency": "INR"})
    assert len(session.calls) == 1


# --- after: what the patch does --------------------------------------------


def test_retries_a_500_until_it_succeeds():
    client, session = make_client(
        [FakeResponse(500, SERVER_ERROR), FakeResponse(500, SERVER_ERROR), FakeResponse(200, OK)]
    )
    install(client)
    assert client.get("/v1/orders", {"count": 1})["id"] == "order_1"
    assert len(session.calls) == 3


def test_retries_a_429_and_honours_retry_after():
    client, session = make_client(
        [FakeResponse(429, RATE_LIMIT, headers={"Retry-After": "7"}), FakeResponse(200, OK)]
    )
    install(client)
    client.get("/v1/orders", {"count": 1})
    assert len(session.calls) == 2
    assert session.slept == [7.0]


def test_gives_up_after_max_retries_and_says_what_happened():
    client, session = make_client([FakeResponse(503, SERVER_ERROR)], retries=3)
    install(client)
    with pytest.raises(ServerError) as excinfo:
        client.get("/v1/orders", {"count": 1})
    assert len(session.calls) == 3
    assert "server blew up" in str(excinfo.value)


def test_retries_an_html_gateway_error_and_raises_a_readable_error():
    html = FakeResponse(502, None, text="<html>502 Bad Gateway</html>", reason="Bad Gateway")
    client, session = make_client([html, html, FakeResponse(200, OK)])
    install(client)
    assert client.get("/v1/orders", {"count": 1})["id"] == "order_1"
    assert len(session.calls) == 3

    client, session = make_client([html], retries=2)
    install(client)
    with pytest.raises(ServerError) as excinfo:
        client.get("/v1/orders", {"count": 1})
    message = str(excinfo.value)
    assert "502" in message and "Bad Gateway" in message
    assert not isinstance(excinfo.value, json.JSONDecodeError)


def test_does_not_retry_a_400():
    client, session = make_client(
        [FakeResponse(400, {"error": {"code": "BAD_REQUEST_ERROR", "description": "bad amount"}})]
    )
    install(client)
    with pytest.raises(BadRequestError):
        client.order.create({"amount": -1, "currency": "INR"})
    assert len(session.calls) == 1


def test_does_not_retry_a_post_without_an_idempotency_key():
    """A retried create could charge twice, so only repeatable calls are repeated."""
    client, session = make_client([FakeResponse(500, SERVER_ERROR), FakeResponse(200, OK)])
    install(client)
    with pytest.raises(ServerError):
        client.order.create({"amount": 100, "currency": "INR"})
    assert len(session.calls) == 1


def test_retries_a_post_that_carries_an_idempotency_key():
    client, session = make_client(
        [FakeResponse(500, SERVER_ERROR), FakeResponse(200, OK)],
    )
    install(client)
    result = client.post(
        "/v1/orders",
        {"amount": 100, "currency": "INR"},
        headers={"X-Razorpay-Idempotency-Key": "order-receipt-1234"},
    )
    assert result["id"] == "order_1"
    assert len(session.calls) == 2


def test_retries_a_get_on_a_connection_error():
    import requests

    class Flaky(FakeSession):
        def get(self, url, **kw):
            self.calls.append({"method": "get", "url": url})
            if len(self.calls) == 1:
                raise requests.exceptions.ConnectionError("connection reset")
            return FakeResponse(200, OK)

    client, _ = make_client([FakeResponse(200, OK)])
    session = Flaky([])
    client.session = session
    client._sleep = session.slept.append
    install(client)
    assert client.get("/v1/orders", {"count": 1})["id"] == "order_1"
    assert len(session.calls) == 2


def test_a_204_still_returns_an_empty_json_object():
    client, _ = make_client([FakeResponse(204, None)])
    install(client)
    assert client.delete("/v1/orders/order_1", {}) == json.dumps({})


def test_no_stdout_noise(capsys):
    client, _ = make_client([FakeResponse(500, SERVER_ERROR), FakeResponse(200, OK)])
    install(client)
    client.get("/v1/orders", {"count": 1})
    assert capsys.readouterr().out == ""

"""Shows what razorpay-python does with transient HTTP failures, before and after the patch.

    pip install razorpay==1.4.3
    python repro.py
"""

import json

import razorpay
from razorpay.errors import BadRequestError, ServerError

import retry_fix

SERVER_ERROR = {"error": {"code": "SERVER_ERROR", "description": "server blew up"}}
RATE_LIMIT = {"error": {"code": "BAD_REQUEST_ERROR", "description": "Too many requests"}}
OK = {"id": "order_1", "status": "created"}


class Resp:
    def __init__(self, status, payload=None, headers=None, text=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = text or ""

    def json(self):
        if self._payload is None:
            raise json.JSONDecodeError("Expecting value", self.text, 0)
        return self._payload


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.slept = []

    def _send(self, url, **kw):
        self.calls += 1
        return self.responses[min(self.calls - 1, len(self.responses) - 1)]

    get = post = patch = put = delete = _send


SCENARIOS = [
    ("500, then 200", [Resp(500, SERVER_ERROR), Resp(500, SERVER_ERROR), Resp(200, OK)]),
    ("429 + Retry-After: 7, then 200", [Resp(429, RATE_LIMIT, {"Retry-After": "7"}), Resp(200, OK)]),
    ("502 with an HTML body, then 200", [Resp(502, None, text="<html>502 Bad Gateway</html>"), Resp(200, OK)]),
]


def run(label, responses, patched):
    client = razorpay.Client(auth=("rzp_test_key", "rzp_test_secret"), max_retries=3, initial_delay=0)
    client.enable_retry(True)
    session = Session(responses)
    client.session = session
    client._sleep = session.slept.append
    if patched:
        retry_fix.install(client)
    try:
        result = client.get("/v1/orders", {"count": 1})
        outcome = "ok ({})".format(result.get("id"))
    except Exception as exc:  # noqa: BLE001 - the point is to show what escapes
        outcome = "{}: {}".format(type(exc).__name__, exc)
    print("{:<34} {:>2} HTTP call(s)  {}".format(label, session.calls, outcome))


print("before (stock razorpay-python, enable_retry(True), max_retries=3)")
for label, responses in SCENARIOS:
    run(label, responses, patched=False)

print("\nafter (retry_fix.install)")
for label, responses in SCENARIOS:
    run(label, responses, patched=True)

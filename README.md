# razorpay-python: `enable_retry(True)` does not retry 5xx or 429, and a gateway error with an HTML body crashes the caller

A reproducible defect in `razorpay-python` 2.0.1 (and `main` at 4a45d7e), with a fix and tests.

## The gap

`razorpay/client.py` documents retries in the README ("Enable retry mechanism for failed API calls") and ships `enable_retry(True)` with `max_retries`, `initial_delay`, `max_delay` and `jitter` options. The retry loop only catches two things:

```py
except requests.exceptions.ConnectionError as e:
    ...retry...
except requests.exceptions.Timeout as e:
    ...retry...
```

Everything the API actually returns on a bad day takes a different path. On a non-2xx response the client parses the body and raises immediately:

```py
else:
    json_response = response.json()
    ...
    raise ServerError(msg)
```

So three failures are not retried at all, and one of them is not even reported as a Razorpay error:

| Response | Stock client with `enable_retry(True)`, `max_retries=3` |
| --- | --- |
| `500` | `ServerError` after **1** call |
| `429 Too Many Requests` | `BadRequestError` after **1** call, so a rate limit looks like a malformed request |
| `502` with an HTML body (a proxy or gateway error page) | raw `json.JSONDecodeError` after **1** call, escaping the `razorpay.errors` hierarchy entirely |

That last one is the expensive one: an unhandled `JSONDecodeError` from a library call is not something a merchant's error handler expects, and a retry never happens because the exception is raised before the status is examined.

Razorpay's own API docs publish idempotent refund requests so a merchant can retry one safely (https://razorpay.com/docs/api/refunds/ - "Create a Normal Refund (Idempotent Request) ... Retry or send the same normal refund request multiple times safely by creating a normal refund idempotency request."). A retry is only useful if the client retries the statuses that happen when a gateway is failing.

## Evidence

`repro.py` drives the real client with a fake session that returns the queued responses, so the behaviour is reproduced without credentials or a live account. Same run, twice:

```
$ python repro.py
before (stock razorpay-python, enable_retry(True), max_retries=3)
500, then 200                       1 HTTP call(s)  ServerError: server blew up
429 + Retry-After: 7, then 200      1 HTTP call(s)  BadRequestError: Too many requests
502 with an HTML body, then 200     1 HTTP call(s)  JSONDecodeError: Expecting value: line 1 column 1 (char 0)

after (retry_fix.install)
500, then 200                       3 HTTP call(s)  ok (order_1)
429 + Retry-After: 7, then 200      2 HTTP call(s)  ok (order_1)
502 with an HTML body, then 200     2 HTTP call(s)  ok (order_1)
```

The second run prints the same six lines. The "after" block sleeps 7 seconds on the rate-limited call because the fake clock records the wait instead of performing it.

## The fix

`client-request.patch` applies to `razorpay/client.py` at 4a45d7e (`patch -p1` verified clean), and `retry_fix.py` is the same logic as a drop-in for an installed package:

```py
import razorpay
from retry_fix import install

client = razorpay.Client(auth=(key_id, key_secret))
client.enable_retry(True)
install(client)
```

What changes:

- Retries `429`, `500`, `502`, `503`, `504` as well as connection errors and timeouts, with the existing exponential backoff and jitter.
- Honours a numeric `Retry-After` header on a `429`, capped at `max_delay`.
- Parses error bodies defensively: a non-JSON body becomes `ServerError("HTTP 502 Bad Gateway: <html>502 Bad Gateway</html>")` instead of a `JSONDecodeError`, and a 4xx with no Razorpay error object becomes `BadRequestError`.
- Only repeats a request that is safe to repeat: `GET`/`HEAD`/`PUT`/`DELETE`, or any call carrying `X-Razorpay-Idempotency-Key`, `X-Refund-Idempotency` or `Idempotency-Key`. A bare `POST` (create order, capture payment) is never silently retried, so a timeout cannot turn into a double charge. `retry_non_idempotent=True` opts out of that guard.
- Replaces the `print()` calls in the retry loop with `logging`, so a library stops writing to the caller's stdout.

## Tests

`test_retry_status.py`, 13 tests, pytest, no network:

```
$ pytest -q test_retry_status.py
.............                                                            [100%]
13 passed in 0.46s
```

The first three tests are the reproduction and pass against unpatched `razorpay`; the other ten cover the fixed path: retry until success, `Retry-After`, giving up after `max_retries` with a readable message, HTML gateway bodies, no retry on `400`, no retry on a bare `POST`, retry on a `POST` with an idempotency key, connection errors, `204` still returning `{}`, and no stdout output.

## Limits

- Every response here is synthetic. I did not call the live Razorpay API and did not use any account credentials, so this shows what the client does with a given response, not what Razorpay's edge returns in production.
- The `Retry-After` support reads the numeric form only. An HTTP-date value falls back to exponential backoff.
- The patch does not touch signature verification, resource methods, or the `file()` upload path.
- Whether a `429` should be `BadRequestError` at all is a separate API-design question; the patch keeps the existing exception mapping for parsed error bodies and only adds a status-based fallback.

## Reproduce

```
pip install razorpay==2.0.1 pytest
python repro.py
pytest -q test_retry_status.py
```

The tests import `razorpay` from the installed package; `retry_fix.py` imports only `razorpay.errors` and `requests`.

MIT.

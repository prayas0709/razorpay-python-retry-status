"""Status-aware retry for razorpay-python.

`client.enable_retry(True)` only retries connection errors and timeouts. A 500,
a 502 or a 429 raises on the first attempt, and a gateway error with an HTML
body escapes as a raw `json.JSONDecodeError`. This module replaces
`Client.request` with a version that also retries transient HTTP statuses,
honours `Retry-After`, and never lets a non-JSON body crash the caller.

Usage:

    import razorpay
    from retry_fix import install
    client = razorpay.Client(auth=(key_id, key_secret))
    client.enable_retry(True)
    install(client)
"""

import json
import logging
import random
import time

import requests

from razorpay.errors import BadRequestError, GatewayError, ServerError

log = logging.getLogger("razorpay.retry")

# Statuses Razorpay's own retry guidance covers: rate limiting and the
# transient server/gateway failures that are safe to repeat.
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

IDEMPOTENT_METHODS = frozenset({"get", "head", "put", "delete"})

# Any of these on the request means repeating the call cannot double-charge.
IDEMPOTENCY_HEADERS = (
    "x-razorpay-idempotency-key",
    "x-refund-idempotency",
    "idempotency-key",
)


def _header(headers, name):
    for key, value in (headers or {}).items():
        if key.lower() == name.lower():
            return value
    return None


def _has_idempotency_key(headers):
    return any(_header(headers, name) for name in IDEMPOTENCY_HEADERS)


def _retry_after_seconds(response):
    """Seconds from a Retry-After header, or None. Only the numeric form."""
    raw = _header(getattr(response, "headers", None), "Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except (TypeError, ValueError):
        return None


def _body_text(response):
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text.strip()
    return ""


def _safe_json(response, default=None):
    """response.json() that returns `default` instead of raising."""
    try:
        return response.json()
    except Exception:
        return default


def _error_message(payload, response, status):
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        error = payload["error"]
        description = error.get("description")
        code = error.get("code")
        if description and code:
            return "{} ({})".format(description, code)
        if description:
            return description
    snippet = _body_text(response).replace("\n", " ")[:120]
    reason = getattr(response, "reason", "") or ""
    label = "HTTP {}{}".format(status, " " + reason if reason else "")
    return "{}: {}".format(label, snippet) if snippet else label


def _error_for(payload, response, status):
    """Pick the exception type the way the stock client does, with a status fallback."""
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        code = str(payload["error"].get("code") or "").upper()
        message = _error_message(payload, response, status)
        if code == "BAD_REQUEST_ERROR":
            return BadRequestError(message)
        if code == "GATEWAY_ERROR":
            return GatewayError(message)
        if code == "SERVER_ERROR":
            return ServerError(message)
    message = _error_message(payload, response, status)
    if 400 <= status < 500:
        return BadRequestError(message)
    return ServerError(message)


def _backoff(client, base_delay, retry_after):
    if retry_after is not None:
        return min(retry_after, client.max_delay)
    jitter = random.uniform(-client.jitter, client.jitter)
    return min(base_delay * (1 + jitter), client.max_delay)


def request_with_status_retry(self, method, path, **options):
    """Replacement for razorpay.client.Client.request."""
    options = self._update_user_agent_header(options)

    use_public_auth = options.pop("use_public_auth", False)
    auth_to_use = self.auth
    if use_public_auth and isinstance(self.auth, tuple) and len(self.auth) >= 1:
        auth_to_use = (self.auth[0], "")

    device_mode = options.pop("device_mode", None)
    if device_mode is not None:
        options.setdefault("headers", {})["X-Razorpay-Device-Mode"] = device_mode

    retry_non_idempotent = options.pop(
        "retry_non_idempotent", getattr(self, "retry_non_idempotent", False)
    )
    sleep = options.pop("_sleep", getattr(self, "_sleep", time.sleep))

    url = "{}{}".format(self.base_url, path)
    max_attempts = self.max_retries if self.retry_enabled else 1
    headers = options.get("headers") or {}
    repeatable = (
        method.lower() in IDEMPOTENT_METHODS
        or _has_idempotency_key(headers)
        or retry_non_idempotent
    )

    delay = self.initial_delay
    attempt = 1
    while True:
        try:
            response = getattr(self.session, method)(
                url, auth=auth_to_use, verify=self.cert_path, **options
            )
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            if attempt < max_attempts and repeatable:
                wait = _backoff(self, delay, None)
                log.warning(
                    "razorpay %s %s failed (%s); retry %d/%d in %.2fs",
                    method.upper(), path, type(exc).__name__, attempt, max_attempts - 1, wait,
                )
                sleep(wait)
                delay *= 2
                attempt += 1
                continue
            raise

        status = response.status_code

        if 200 <= status < 300:
            if status == 204:
                return json.dumps({})
            payload = _safe_json(response, default=None)
            if payload is None:
                raise ServerError(
                    "HTTP {} returned a non-JSON body".format(status)
                )
            return payload

        payload = _safe_json(response, default=None)

        if status in RETRYABLE_STATUS and attempt < max_attempts and repeatable:
            wait = _backoff(self, delay, _retry_after_seconds(response))
            log.warning(
                "razorpay %s %s returned HTTP %d; retry %d/%d in %.2fs",
                method.upper(), path, status, attempt, max_attempts - 1, wait,
            )
            sleep(wait)
            delay *= 2
            attempt += 1
            continue

        raise _error_for(payload, response, status)


def install(client):
    """Point this client's requests at the status-aware retry."""
    client.request = request_with_status_retry.__get__(client, type(client))
    return client

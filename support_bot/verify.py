"""Sent webhook wire format: signature verification, signing for tests and the mock, and event payloads.

Sent signs a delivery with HMAC SHA256 over `id.timestamp.body`, keyed by the base64 decoded part of the `whsec_`
secret. The `webhook-*` headers are the current set. The older `x-webhook-*` set carries a separate event id.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

TOLERANCE_SECONDS = 300
SECRET_PREFIX = "whsec_"  # noqa: S105


class HeaderError(Exception):
    """A delivery that is refused before the signature is compared. `status` is the HTTP answer to give."""

    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class Delivery:
    version: int
    signed_id: str
    #: The unique id of the delivery. A repeat of the same event carries the same one.
    event_id: str
    timestamp: str
    signature: str


def read_headers(headers: Mapping[str, str]) -> Delivery:
    """Reads one header set. The two sets are never mixed: `webhook-id` present means the current set."""
    lowered = {name.lower(): value for name, value in headers.items()}
    if "webhook-id" in lowered:
        webhook_id = lowered["webhook-id"]
        timestamp = lowered.get("webhook-timestamp")
        signature = lowered.get("webhook-signature")
        if not (webhook_id and timestamp and signature):
            raise HeaderError("missing_headers", "Required webhook headers are missing.", 400)
        return Delivery(2, webhook_id, webhook_id, timestamp, signature)
    signed_id = lowered.get("x-webhook-id")
    event_id = lowered.get("x-webhook-event-id")
    timestamp = lowered.get("x-webhook-timestamp")
    signature = lowered.get("x-webhook-signature")
    if not (signed_id and event_id and timestamp and signature):
        raise HeaderError("missing_headers", "Required webhook headers are missing.", 400)
    # `x-webhook-event-id` is not signed, so a replay could change it and claim again. The claim key is built from the
    # signed id, the timestamp and the signature instead. The signed id alone could be a constant per subscription.
    claim = hashlib.sha256(f"{signed_id}\n{timestamp}\n{signature}".encode()).hexdigest()
    return Delivery(1, signed_id, f"v1:{claim}", timestamp, signature)


def check_timestamp(value: str, now: float) -> None:
    """Refuses a timestamp that is not whole seconds or is more than five minutes from `now`, in either direction."""
    if not re.fullmatch(r"[0-9]{1,12}", value):
        raise HeaderError("invalid_timestamp", "The webhook timestamp is not an integer.", 400)
    if abs(now - int(value)) > TOLERANCE_SECONDS:
        raise HeaderError("timestamp_out_of_range", "The webhook timestamp is outside the allowed window.", 401)


def _key(secret: str) -> bytes:
    try:
        return base64.b64decode(secret.removeprefix(SECRET_PREFIX), validate=True)
    except (binascii.Error, ValueError):
        return b""


def sign(secret: str, signed_id: str, timestamp: int | str, body: bytes | str) -> str:
    """The `v1,<base64>` signature Sent puts on a delivery. Raises ValueError for a secret that is not base64."""
    key = _key(secret)
    if not key:
        raise ValueError("The webhook secret is not a base64 value.")
    raw = body.encode() if isinstance(body, str) else body
    digest = hmac.new(key, f"{signed_id}.{timestamp}.".encode() + raw, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def signature_matches(secret: str, delivery: Delivery, body: bytes) -> bool:
    """Constant time comparison against every space separated `v1,...` candidate in the header."""
    if not _key(secret):
        return False
    expected = sign(secret, delivery.signed_id, delivery.timestamp, body).encode()
    matched = False
    for token in delivery.signature.split():
        if hmac.compare_digest(token.encode(), expected):
            matched = True
    return matched


def verify(secret: str, headers: Mapping[str, str], body: bytes, now: float | None = None) -> Delivery:
    """Checks the headers, the replay window and the signature. Raises HeaderError, with the HTTP status to answer."""
    delivery = read_headers(headers)
    check_timestamp(delivery.timestamp, time.time() if now is None else now)
    if not signature_matches(secret, delivery, body):
        raise HeaderError("invalid_signature", "The webhook signature does not match.", 401)
    return delivery


def new_secret() -> str:
    """A fresh signing secret in Sent's form, for the mock and for tests."""
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(32)).decode()


def signed_headers(
    secret: str,
    body: bytes | str,
    *,
    now: int,
    delivery_id: str | None = None,
    legacy: bool = False,
) -> dict[str, str]:
    """The headers of one signed delivery. `legacy=True` gives the older `x-webhook-*` set."""
    signed_id = delivery_id or f"msg_{uuid.uuid4().hex}"
    signature = sign(secret, signed_id, now, body)
    if legacy:
        return {
            "content-type": "application/json",
            "x-webhook-id": signed_id,
            "x-webhook-event-id": f"evt_{uuid.uuid4().hex}",
            "x-webhook-timestamp": str(now),
            "x-webhook-signature": signature,
        }
    return {
        "content-type": "application/json",
        "webhook-id": signed_id,
        "webhook-timestamp": str(now),
        "webhook-signature": signature,
    }


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def inbound_event(
    *,
    message_id: str,
    from_phone: str,
    to_phone: str,
    text: str,
    channel: str,
    now: float,
    account_id: str = "acct_mock_1",
) -> dict[str, Any]:
    """A `message.received` event with the payload fields in Sent's event reference."""
    return {
        "field": "message",
        "event": "message.received",
        "timestamp": _iso(now),
        "payload": {
            "message_id": message_id,
            "updated_at": _iso(now),
            "account_id": account_id,
            "inbound_number": from_phone,
            "outbound_number": to_phone,
            "text": text,
            "channel": channel,
            "received_at": _iso(now),
        },
    }


def status_event(
    *,
    message_id: str,
    status: str,
    to_phone: str,
    channel: str,
    body: str | None,
    now: float,
    template_name: str | None = None,
    reason_code: str | None = None,
    reason: str | None = None,
    account_id: str = "acct_mock_1",
) -> dict[str, Any]:
    """A `message.<status>` event for an outbound message, with the payload fields in Sent's event reference."""
    payload: dict[str, Any] = {
        "updated_at": _iso(now),
        "account_id": account_id,
        "message_id": message_id,
        "template_id": None,
        "template_name": template_name or "FREE_TEXT_SYS_TEMPLATE",
        "outbound_number": to_phone,
        "message_status": status.upper(),
        "channel": channel,
        "body": body,
    }
    if reason_code:
        payload["reason_code"] = reason_code
        payload["reason"] = reason or ""
    return {"field": "message", "event": f"message.{status.lower()}", "timestamp": _iso(now), "payload": payload}


def encode_event(event: Mapping[str, Any]) -> bytes:
    """The compact JSON bytes of an event. Sign exactly these bytes."""
    return json.dumps(event, separators=(",", ":")).encode()

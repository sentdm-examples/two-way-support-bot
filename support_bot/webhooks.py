"""`POST /webhooks/sent`: verify a delivery, claim its event id once, then route it.

A repeated delivery answers 200 and changes nothing. A failure while handling releases the claim and answers 500, so
Sent retries. An event that fails three times is kept as claimed and answered 200, so one bad event cannot be retried
forever. A status for a message that is not recorded yet gets one 503 when the event is at most 15 seconds old, then
200. Older ones and repeats get 200 at once, which covers the replies Sent itself sends to STOP, START and HELP.
Request bodies are never logged, and no answer names a setting or a path.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from .flusher import Flusher
from .phone import normalize_phone
from .ratelimit import DbCounter
from .state import AppState, get_state
from .threads import Inbound
from .verify import HeaderError, verify
from .windows import normalize_channel

log = logging.getLogger("support_bot")

router = APIRouter()

MAX_FAILURES = 3
MAX_TEXT_CHARS = 1600
MAX_ID_CHARS = 120
#: A status for a message the database does not know is retried once, and only while the event is this fresh.
UNKNOWN_MESSAGE_RETRY = timedelta(seconds=15)
UNKNOWN_MESSAGE_TRIES = 2
FAILURE_WINDOW_SECONDS = 3600
NOT_CONFIGURED = "The service is not configured. Check the deployment logs."

NAME_KEYS = ("sender_name", "profile_name", "contact_name", "name")
PHONE_KEYS = ("phone_number", "phone", "contact_phone", "inbound_number", "outbound_number", "from", "to")


class UnknownMessage(Exception):
    """A status arrived for a message id this app has not recorded. Sent should try again shortly."""


def _reply(result: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"ok": True, "result": result}, status_code=status)


def _error(status: int, message: str, code: str) -> JSONResponse:
    return JSONResponse({"error": message, "code": code}, status_code=status)


def _text(value: object, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) and value.strip() else None


def _moment(value: object, fallback: datetime) -> datetime:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return fallback
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return fallback


def _phone(payload: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str):
            phone = normalize_phone(value)
            if phone:
                return phone
    return None


def _event_id(raw: str) -> str:
    return raw if len(raw) <= MAX_ID_CHARS else hashlib.sha256(raw.encode()).hexdigest()


# ---- failure counter -------------------------------------------------------------------------------------------


def _counter(state: AppState) -> DbCounter:
    return DbCounter(state.db, state.clock)


def _failure_key(event_id: str) -> str:
    return f"webhook_failures:{event_id}"[:MAX_ID_CHARS]


def _count_failure(state: AppState, event_id: str) -> int:
    """Add one failure for an event id and return the total."""
    return _counter(state).add(_failure_key(event_id), FAILURE_WINDOW_SECONDS)


def _failure_count(state: AppState, event_id: str) -> int:
    return _counter(state).count(_failure_key(event_id), FAILURE_WINDOW_SECONDS)


def _clear_failures(state: AppState, event_id: str) -> None:
    _counter(state).reset(_failure_key(event_id))


# ---- routing ----------------------------------------------------------------------------------------------------


def _inbound(state: AppState, payload: dict[str, Any]) -> str:
    message_id = _text(payload.get("message_id"), 80)
    phone = _phone(payload, ("inbound_number",))
    body = _text(payload.get("text"), MAX_TEXT_CHARS)
    if message_id is None or phone is None or body is None:
        return "ignored"
    channel = normalize_channel(payload.get("channel"))
    name = next((found for key in NAME_KEYS if (found := _text(payload.get(key), 80))), None)
    now = state.clock()
    account_id = _text(payload.get("account_id"), 80)
    inbound = Inbound(
        message_id, phone, body.strip(), channel, _moment(payload.get("received_at"), now), name, account_id
    )
    # `process` records the text once and sends the single reply for this message id through the outbound service.
    return state.inbound.process(inbound).action


def _price(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _status(state: AppState, document: dict[str, Any], event: str, payload: dict[str, Any]) -> str:
    message_id = _text(payload.get("message_id"), 80)
    if message_id is None:
        return "ignored"
    status = _text(payload.get("message_status"), 40) or event.removeprefix("message.")
    code = _text(payload.get("reason_code"), 80)
    sentence = _text(payload.get("reason"), 300)
    # Keep the error code beside the sentence, as `sentclient._reason` does for a send that fails at once.
    reason = f"{code}: {sentence}" if code and sentence else code or sentence
    row = state.outbound.apply_status(message_id, status, price=_price(payload.get("price")), reason=reason)
    if row is not None:
        return "status"
    now = state.clock()
    # An event with no readable time counts as old: nothing says the send could still be on its way to the database.
    happened = _moment(payload.get("updated_at") or document.get("timestamp"), now - 2 * UNKNOWN_MESSAGE_RETRY)
    # A status that arrives within seconds of the send may beat the database write, so Sent is asked to try once more.
    # Anything older is for a message this app never made, such as Sent's own reply to STOP, START or HELP.
    if abs(now - happened) <= UNKNOWN_MESSAGE_RETRY:
        raise UnknownMessage
    log.debug("Ignored a status event for a message this app did not record (%s).", event)
    return "unknown_message"


def opt_change(event: str, payload: dict[str, Any]) -> bool | None:
    """Opt-out state for an exact contact event, honouring a boolean payload flag."""
    expected = {"contact.opt_out": True, "contact.opt_in": False}.get(event)
    if expected is None and event != "contact.updated":
        return None
    if isinstance(flag := payload.get("opt_out"), bool) and expected is not None and flag != expected:
        log.warning("payload.opt_out disagrees with event %s", event)
    return flag if isinstance(flag, bool) else expected


def _opt(state: AppState, opted_out: bool, payload: dict[str, Any]) -> str:
    phone = _phone(payload, PHONE_KEYS)
    if phone is None:
        return "ignored"
    state.threads.set_opted_out_by_phone(phone, opted_out, source="sent")
    return "opted_out" if opted_out else "opted_in"


def route(state: AppState, document: dict[str, Any], event: str, payload: dict[str, Any]) -> str:
    """Apply one event and name what happened. Unknown events are ignored."""
    name = event.lower()
    changed = opt_change(event, payload)
    if changed is not None:
        return _opt(state, changed, payload)
    if name == "message.received":
        return _inbound(state, payload)
    if name.startswith("message."):
        return _status(state, document, name, payload)
    return "ignored"


def handle(state: AppState, headers: dict[str, str], raw: bytes) -> JSONResponse:
    secret = state.settings.webhook_secret
    if not secret:
        log.error("WEBHOOK_SECRET is not set, so every webhook is refused. Set it to the webhook's signing secret.")
        return _error(503, NOT_CONFIGURED, "no_secret")
    try:
        delivery = verify(secret, headers, raw, now=state.clock().timestamp())
    except HeaderError as exc:
        return _error(exc.status, exc.message, exc.code)
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        return _error(400, "The webhook body is not valid JSON.", "bad_json")
    if not isinstance(document, dict):
        return _error(400, "The webhook body must be a JSON object.", "bad_body")

    event = _text(document.get("event"), 60) or ""
    payload = document.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    event_id = _event_id(delivery.event_id)
    if not state.db.claim_event(event_id, event, _text(payload.get("message_id"), 80)):
        return _reply("duplicate")
    try:
        result = route(state, document, event, payload)
    except Exception as exc:
        retry_later = isinstance(exc, UnknownMessage)
        failures = _count_failure(state, event_id)
        if not retry_later:
            log.warning(
                "Webhook event %s failed with %s, attempt %d.", event or "unknown", type(exc).__name__, failures
            )
        if failures >= (UNKNOWN_MESSAGE_TRIES if retry_later else MAX_FAILURES):
            # The claim stays, so the event is stored as seen and a later delivery of it does nothing.
            _clear_failures(state, event_id)
            if retry_later:
                log.debug("Dropped a status event for a message this app did not record (%s).", event or "unknown")
                return _reply("unknown_message")
            log.warning("Webhook event %s was dropped after %d tries.", event or "unknown", failures)
            return _reply("dropped")
        state.db.release_event(event_id)
        if retry_later:
            return _error(503, "The message is not recorded yet. Try again shortly.", "retry_later")
        return _error(500, "The event could not be processed. Try again.", "processing_failed")
    if _failure_count(state, event_id):
        _clear_failures(state, event_id)
    return _reply(result)


@router.post("/webhooks/sent")
async def receive(request: Request) -> JSONResponse:
    raw = await request.body()
    response = await run_in_threadpool(handle, get_state(request), dict(request.headers), raw)
    flusher: Flusher = request.app.state.flusher
    if flusher.after_requests:
        response.background = BackgroundTask(flusher.step)
    return response

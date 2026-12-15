"""A local stand in for Sent. Tests and the demo use it instead of the real service.

One HTTP server answers the REST calls that `support_bot.sentclient` and the CLI make: the account, messages with
idempotency keys, templates with review statuses, webhooks, channels and conversations. It also delivers signed
webhook events (`message.received` and status events) with the real signing scheme and payload shape.

The mock plays the rules of Sent that matter to a support line:

* A send is accepted with 202 and decided afterwards, as in Sent. A contact who opted out ends `FILTERED`
  (`BUSINESS_004`). Free text on WhatsApp outside the 24 hour window ends `FAILED` (`WHATSAPP_TEMPLATE_REQUIRED`).
  Free text on SMS to a contact who never replied and got no template in 7 days ends `BLOCKED`
  (`CONVERSATION_TEMPLATE_REQUIRED`).
* A template send needs an approved template and every variable.
* A send may carry the `x-profile-id` header. The mock records it on the message (`MockMessage.profile_id`) and applies
  the WhatsApp window to that profile: it opens on the account that received the contact's message, so free text sent
  as another profile ends `FAILED` (`WHATSAPP_TEMPLATE_REQUIRED`). A profile's inbound event reaches only a webhook
  registered as inheritable.
* The same Idempotency-Key with the same body replays the first answer and sends once.

Nothing here is a real number, key or account. Run it by hand with `python scripts/mock_sent.py --help`.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from support_bot.phone import mask_phone
from support_bot.verify import (
    encode_event,
    inbound_event,
    new_secret,
    sign,
    signed_headers,
    status_event,
)

Json = dict[str, Any]

API_KEY = "mock-sent-key-0123456789"
ACCOUNT_ID = "acct_mock_1"
BUSINESS_NUMBER = "+14155550100"
WHATSAPP_WINDOW_SECONDS = 24 * 3600
TEMPLATE_WINDOW_SECONDS = 7 * 24 * 3600
OPT_OUT_WORDS = frozenset({"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"})
OPT_IN_WORDS = frozenset({"START", "UNSTOP", "YES"})
E164 = re.compile(r"^\+[1-9]\d{7,14}$")
PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_]+)(?::([A-Za-z]+))?\s*\}\}")
CHANNELS = frozenset({"sms", "whatsapp", "rcs", "mms", "sent"})
TERMINAL = frozenset({"FAILED", "BLOCKED", "FILTERED", "CANCELLED"})


class ManualClock:
    """A clock that moves only when a test says so. Pass it as `clock`."""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.current = start

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _uid(prefix: int, number: int) -> str:
    return f"{prefix:08x}-0000-4000-8000-{number:012x}"


def _envelope(data: Any, error: Json | None = None) -> Json:
    return {
        "success": error is None,
        "data": data,
        "error": error,
        "meta": {"request_id": "req_mock", "version": "v3"},
    }


@dataclass
class Reply:
    status: int
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    drop: bool = False


def ok(data: Any, status: int = 200) -> Reply:
    return Reply(status, _envelope(data))


def refuse(status: int, code: str, message: str, details: dict[str, list[str]] | None = None) -> Reply:
    error: Json = {"code": code, "message": message}
    if details:
        error["details"] = details
    return Reply(status, _envelope(None, error))


def _paged(items: list[Json], key: str, query: dict[str, str]) -> Reply:
    page = max(1, int(query.get("page", "1") or 1))
    size = min(100, max(1, int(query.get("page_size", "20") or 20)))
    chunk = items[(page - 1) * size : page * size]
    pagination = {
        "page": page,
        "page_size": size,
        "total_count": len(items),
        "total_pages": max(1, -(-len(items) // size)),
        "has_more": page * size < len(items),
    }
    return ok({key: chunk, "pagination": pagination})


# ---------------------------------------------------------------------------------------------
# Records


@dataclass
class MockMessage:
    id: str
    to: str
    channel: str
    text: str | None
    template: str | None
    parameters: dict[str, str]
    body: str
    created_at: float
    idempotency_key: str | None
    #: A terminal outcome decided at acceptance, as (status, reason_code, reason). None while the message progresses.
    outcome: tuple[str, str, str] | None = None
    #: A status a test forced with `set_message_status`.
    forced: tuple[str, str | None, str | None] | None = None
    #: The `x-profile-id` the send carried, or None when it went out as the organization.
    profile_id: str | None = None


@dataclass
class MockInbound:
    id: str
    from_phone: str
    to_phone: str
    text: str
    channel: str
    at: float


@dataclass
class MockTemplate:
    id: str
    name: str
    category: str
    language: str
    status: str
    definition: Json
    created_at: float


@dataclass
class MockWebhook:
    id: str
    display_name: str
    endpoint_url: str
    event_types: list[str]
    is_active: bool
    signing_secret: str
    is_inheritable: bool = False


@dataclass
class RecordedRequest:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: Any
    status: int = 0


@dataclass
class DeliveryRecord:
    url: str
    event: str
    #: The HTTP status the endpoint answered, or 0 when it could not be reached.
    status: int


@dataclass
class SignedRequest:
    """One signed webhook request, as the app would receive it."""

    url: str | None
    headers: dict[str, str]
    body: bytes
    secret: str
    deliveries: list[DeliveryRecord] = field(default_factory=list)


@dataclass
class Fault:
    """Makes a route fail. A fault applies to the next `times` requests that match.

    `status` answers with an error. `delay` handles the request and answers late, so that a client with a short
    timeout gives up after Sent acted. `drop` handles the request and cuts the connection without an answer.
    """

    path: str | re.Pattern[str]
    method: str | None = None
    times: int = 1
    kind: Literal["status", "delay", "drop"] = "status"
    status: int = 500
    code: str | None = None
    message: str = "The mock was told to fail this request."
    headers: dict[str, str] = field(default_factory=dict)
    delay_seconds: float = 1.0
    #: For `status`: handle the request first, then answer with the error.
    after_effect: bool = False

    def matches(self, method: str, path: str) -> bool:
        if self.method and self.method != method:
            return False
        if isinstance(self.path, re.Pattern):
            return self.path.fullmatch(path) is not None
        return self.path == path


# ---------------------------------------------------------------------------------------------
# Template rules from https://docs.sent.dm/reference/api/template-definition


def template_errors(category: str, definition: Any) -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {}
    if not isinstance(definition, dict) or not isinstance(definition.get("body"), dict):
        return {"definition": ["definition.body is required"]}
    body: Json = definition["body"]
    shared = isinstance(body.get("multiChannel"), dict)
    pair = isinstance(body.get("sms"), dict) and isinstance(body.get("whatsapp"), dict)
    if (shared and (body.get("sms") or body.get("whatsapp"))) or (not shared and not pair):
        errors["body"] = [
            "Body must have either multiChannel OR both sms and whatsapp channels (not both strategies). "
            "An rcs or mms body may accompany either, but cannot stand on its own."
        ]
    for channel, content in body.items():
        if not isinstance(content, dict) or not isinstance(content.get("template"), str):
            continue
        problems = _body_problems(category, content["template"], content.get("variables"))
        if problems:
            errors[f"body.{channel}"] = problems
    return errors


def _body_problems(category: str, text: str, variables: Any) -> list[str]:
    problems: list[str] = []
    if len(text) > 1024:
        problems.append("Body is longer than 1024 characters.")
    matches = list(PLACEHOLDER.finditer(text))
    declared = {str(item.get("id")): item for item in variables or [] if isinstance(item, dict)}
    for match in matches:
        if match.group(2) is not None and match.group(2) not in {"variable", "link", "media"}:
            problems.append(
                "template contains a placeholder with an unsupported type. "
                "Placeholders must use 'variable', 'link', or 'media'."
            )
        variable = declared.get(match.group(1))
        if variable is None and match.group(1).isdigit():
            problems.append(f"Placeholder {match.group(1)} has no variable in 'variables'.")
        elif variable is not None and not variable.get("name"):
            problems.append(f"Variable {match.group(1)} needs a name.")
    if category == "AUTHENTICATION" or not matches:
        return problems
    before = text[: matches[0].start()]
    after = text[matches[-1].end() :]
    if not re.search(r"[A-Za-z]", before):
        problems.append("Body needs at least one letter before the first variable.")
    if not re.search(r"[A-Za-z]", after):
        problems.append("Body needs at least one letter after the last variable.")
    words = PLACEHOLDER.sub(" ", text).split()
    if len(words) < 2 * len(matches) + 1:
        problems.append(f"Body needs at least {2 * len(matches) + 1} words besides its variables.")
    if re.search(r"\}\}\s*\{\{", text):
        problems.append("Two variables cannot be adjacent.")
    if text != text.strip("\n") or "\n\n\n" in text or " " * 5 in text:
        problems.append("Body cannot begin or end with a newline, or run too many line breaks or spaces together.")
    return problems


def render_template(template: MockTemplate, parameters: dict[str, str]) -> str | None:
    """The text as the recipient reads it, or None when a variable has no value."""
    body: Json = template.definition.get("body", {})
    content = body.get("multiChannel") or body.get("sms") or {}
    variables = {str(item.get("id")): item for item in content.get("variables") or []}
    missing = False

    def fill(match: re.Match[str]) -> str:
        nonlocal missing
        variable = variables.get(match.group(1))
        name = str(variable.get("name")) if variable else match.group(1)
        value = parameters.get(name)
        if value is None:
            missing = True
            return ""
        return value

    rendered = PLACEHOLDER.sub(fill, str(content.get("template", "")))
    return None if missing else rendered


# ---------------------------------------------------------------------------------------------
# The server


class MockSent:
    """The running mock. Create it with `start_mock_sent()`."""

    def __init__(
        self,
        *,
        api_key: str = API_KEY,
        account_name: str = "Harbor Coffee Roasters Demo",
        clock: Callable[[], float] = time.time,
        port: int = 0,
        sent_after: float = 1.0,
        delivered_after: float = 3.0,
        review: Callable[[MockTemplate], str] | None = None,
        derive_template_names: bool = False,
    ) -> None:
        self.api_key = api_key
        self.account_name = account_name
        self.clock = clock
        self.sent_after = sent_after
        self.delivered_after = delivered_after
        #: Decides the status of a template when it is submitted. The default leaves it PENDING.
        self.review = review
        #: Mimics Sent deriving a template's display name from its content, so the name is set by a later update.
        self.derive_template_names = derive_template_names

        self.business_number = BUSINESS_NUMBER
        self.whatsapp_number: str | None = "+14155550101"
        self.sms_status = "ACTIVE"
        self.sms_number_type = "TEN_DLC"

        self.messages: list[MockMessage] = []
        self.inbound_messages: list[MockInbound] = []
        self.templates: list[MockTemplate] = []
        self.webhooks: list[MockWebhook] = []
        self.requests: list[RecordedRequest] = []
        self.deliveries: list[DeliveryRecord] = []
        #: Numbers that opted out. A send to one ends FILTERED with BUSINESS_004.
        self.opted_out: set[str] = set()
        #: Ids of the organization's sender profiles. With more than one, `/v3/me` lists them, as Sent does.
        self.profile_ids: list[str] = []

        self._replied: set[str] = set()
        self._last_inbound: dict[tuple[str, str], float] = {}
        self._last_inbound_account: dict[tuple[str, str], str] = {}
        self._last_template: dict[str, float] = {}
        self._cache: dict[str, tuple[str, Reply]] = {}
        self._faults: list[Fault] = []
        self._counter = 0
        self._lock = threading.RLock()
        self._closing = threading.Event()

        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return None

            def _handle(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                parts = urlsplit(self.path)
                query = {key: values[-1] for key, values in parse_qs(parts.query).items()}
                headers = {name.lower(): value for name, value in self.headers.items()}
                reply = mock._dispatch(self.command, parts.path, query, headers, raw)
                if reply.drop:
                    self.close_connection = True
                    with contextlib.suppress(OSError):
                        self.request.shutdown(socket.SHUT_RDWR)
                    return
                payload = b"" if reply.status == 204 else json.dumps(reply.body).encode()
                try:
                    self.send_response(reply.status)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(payload)))
                    for name, value in reply.headers.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    return

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self._thread = threading.Thread(target=lambda: self._server.serve_forever(poll_interval=0.01), daemon=True)
        self._thread.start()

    # Public surface

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host!s}:{port}"

    def close(self) -> None:
        self._closing.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> MockSent:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def fail(self, fault: Fault) -> None:
        with self._lock:
            self._faults.append(fault)

    def timeout_after_acting(self, path: str = "/v3/messages", *, times: int = 1, seconds: float = 2.0) -> None:
        """The next requests change state, then the answer is held back `seconds`, so a short client timeout fires."""
        self.fail(Fault(path, method="POST", times=times, kind="delay", delay_seconds=seconds))

    def server_error(self, path: str = "/v3/messages", *, times: int = 1, after_effect: bool = False) -> None:
        self.fail(Fault(path, method="POST", times=times, status=500, code="INTERNAL_001", after_effect=after_effect))

    def rate_limit(self, path: str = "/v3/messages", *, times: int = 1) -> None:
        self.fail(
            Fault(
                path,
                method="POST",
                times=times,
                status=429,
                code="BUSINESS_002",
                message="Rate limit exceeded",
                headers={"Retry-After": "1"},
            )
        )

    def add_template(self, name: str, status: str = "APPROVED", category: str = "UTILITY") -> MockTemplate:
        with self._lock:
            template = MockTemplate(
                id=self._next_id(0x7A),
                name=name,
                category=category,
                language="en_US",
                status=status,
                definition={
                    "body": {"multiChannel": {"type": "text", "template": f"Hello from {name}.", "variables": []}}
                },
                created_at=self.clock(),
            )
            self.templates.append(template)
            return template

    def set_template_status(self, name_or_id: str, status: str) -> None:
        with self._lock:
            for template in self.templates:
                if name_or_id in {template.name, template.id}:
                    template.status = status

    def set_message_status(
        self, message_id: str, status: str, reason_code: str | None = None, reason: str | None = None
    ) -> None:
        with self._lock:
            self._message(message_id).forced = (status.upper(), reason_code, reason)

    def status_of(self, message: MockMessage) -> tuple[str, str | None, str | None]:
        """The status at the clock's now, with the reason code and sentence when it has one."""
        if message.forced:
            return message.forced
        if message.outcome:
            return message.outcome
        age = self.clock() - message.created_at
        if age >= self.delivered_after:
            return "DELIVERED", None, None
        if age >= self.sent_after:
            return "SENT", None, None
        return "QUEUED", None, None

    def inbound(
        self,
        from_phone: str,
        text: str,
        channel: str = "sms",
        *,
        deliver: bool = True,
        url: str | None = None,
        secret: str | None = None,
        to_phone: str | None = None,
        legacy_headers: bool = False,
        now: float | None = None,
        account_id: str | None = None,
    ) -> SignedRequest:
        """A contact writes. The mock records it, applies STOP and START as Sent does, and signs a `message.received`.

        With `deliver` it posts the event to `url` or to every registered webhook that takes message events. Without
        it, nothing is sent and the returned request is for a test to post itself. The request is signed with `secret`,
        or with the first target's secret, or with a fresh one (see `SignedRequest.secret`).

        `account_id` names the sender profile Sent routes the contact's message to. It defaults to the organization.
        A profile's event reaches only inheritable webhooks, and the WhatsApp window opens on that profile.
        """
        with self._lock:
            at = self.clock() if now is None else now
            account = account_id or ACCOUNT_ID
            inbound = MockInbound(
                id=self._next_id(0x6B),
                from_phone=from_phone,
                to_phone=to_phone or (self.whatsapp_number if channel == "whatsapp" else self.business_number) or "",
                text=text,
                channel=channel,
                at=at,
            )
            self.inbound_messages.append(inbound)
            word = text.strip().upper()
            if word in OPT_OUT_WORDS:
                self.opted_out.add(from_phone)
            else:
                if word in OPT_IN_WORDS:
                    self.opted_out.discard(from_phone)
                self._replied.add(from_phone)
                self._last_inbound[(from_phone, channel)] = at
                self._last_inbound_account[(from_phone, channel)] = account
            event = inbound_event(
                message_id=inbound.id,
                from_phone=from_phone,
                to_phone=inbound.to_phone,
                text=text,
                channel=channel,
                now=at,
                account_id=account,
            )
            targets = self._targets(url, secret, account)
        return self._post_event(event, targets, secret, deliver, legacy_headers, int(at))

    def deliver_status(
        self, message_id: str, *, url: str | None = None, secret: str | None = None, legacy_headers: bool = False
    ) -> SignedRequest:
        """Posts the `message.<status>` event for a message at its current status."""
        with self._lock:
            message = self._message(message_id)
            status, code, reason = self.status_of(message)
            now = self.clock()
            event = status_event(
                message_id=message.id,
                status=status,
                to_phone=message.to,
                channel=message.channel,
                body=message.body,
                now=now,
                template_name=message.template,
                reason_code=code,
                reason=reason,
                account_id=ACCOUNT_ID,
            )
            targets = self._targets(url, secret)
        return self._post_event(event, targets, secret, True, legacy_headers, int(now))

    def _targets(
        self, url: str | None, secret: str | None, account_id: str = ACCOUNT_ID
    ) -> list[tuple[str | None, str | None]]:
        if url:
            return [(url, secret)]
        # Sent delivers the events of a sender profile to a webhook only when the webhook is inheritable.
        return [
            (hook.endpoint_url, hook.signing_secret)
            for hook in self._hooks("message")
            if account_id == ACCOUNT_ID or hook.is_inheritable
        ]

    # Internals

    def _next_id(self, prefix: int) -> str:
        self._counter += 1
        return _uid(prefix, self._counter)

    def _message(self, message_id: str) -> MockMessage:
        for message in self.messages:
            if message.id == message_id:
                return message
        raise KeyError(message_id)

    def _hooks(self, field_name: str) -> list[MockWebhook]:
        return [h for h in self.webhooks if h.is_active and (field_name in h.event_types or not h.event_types)]

    def _post_event(
        self,
        event: Json,
        targets: list[tuple[str | None, str | None]],
        secret: str | None,
        deliver: bool,
        legacy: bool,
        now: int,
    ) -> SignedRequest:
        body = encode_event(event)
        first_url, first_secret = targets[0] if targets else (None, None)
        key = secret or first_secret or new_secret()
        request = SignedRequest(first_url, signed_headers(key, body, now=now, legacy=legacy), body, key)
        if deliver:
            for url, target_secret in targets:
                if url is None:
                    continue
                headers = signed_headers(secret or target_secret or key, body, now=now, legacy=legacy)
                record = DeliveryRecord(url, str(event["event"]), _post(url, headers, body))
                request.deliveries.append(record)
                self.deliveries.append(record)
        return request

    def _take_fault(self, method: str, path: str) -> Fault | None:
        with self._lock:
            for fault in self._faults:
                if fault.times > 0 and fault.matches(method, path):
                    fault.times -= 1
                    return fault
        return None

    def _dispatch(self, method: str, path: str, query: dict[str, str], headers: dict[str, str], raw: bytes) -> Reply:
        try:
            body: Any = json.loads(raw) if raw else None
        except ValueError:
            body = None
        record = RecordedRequest(method, path, query, headers, body)
        with self._lock:
            self.requests.append(record)
        if path.startswith("/_mock/"):
            reply = self._control(method, path, body)
        elif headers.get("x-api-key") != self.api_key and headers.get("authorization") != f"Bearer {self.api_key}":
            reply = refuse(401, "AUTH_002", "Invalid or missing API key")
        else:
            fault = self._take_fault(method, path)
            if fault and fault.kind == "status" and not fault.after_effect:
                reply = self._fault_reply(fault)
            else:
                reply = self._route(method, path, query, headers, body)
                if fault and fault.kind == "status":
                    reply = self._fault_reply(fault)
                elif fault and fault.kind == "delay":
                    self._closing.wait(fault.delay_seconds)
                elif fault and fault.kind == "drop":
                    reply = Reply(0, drop=True)
        record.status = reply.status
        return reply

    @staticmethod
    def _fault_reply(fault: Fault) -> Reply:
        code = fault.code or (
            "BUSINESS_002" if fault.status == 429 else "INTERNAL_001" if fault.status >= 500 else "VALIDATION_001"
        )
        reply = refuse(fault.status, code, fault.message)
        reply.headers.update(fault.headers)
        return reply

    # Routing

    def _route(self, method: str, path: str, query: dict[str, str], headers: dict[str, str], body: Any) -> Reply:
        payload: Json = body if isinstance(body, dict) else {}
        with self._lock:
            if method == "GET" and path == "/v3/me":
                return self._me()
            if method == "GET" and path == "/v3/channels":
                return self._channels()
            if path == "/v3/messages" and method == "POST":
                profile_id = headers.get("x-profile-id")
                return self._idempotent(
                    headers, payload, lambda: self._send(payload, headers.get("idempotency-key"), profile_id)
                )
            match = re.fullmatch(r"/v3/messages/([^/]+)", path)
            if match and method == "GET":
                return self._message_status(match.group(1))
            if path == "/v3/templates":
                if method == "GET":
                    return self._list_templates(query)
                if method == "POST":
                    return self._idempotent(headers, payload, lambda: self._create_template(payload))
            match = re.fullmatch(r"/v3/templates/([^/]+)", path)
            if match:
                return self._template_by_id(method, match.group(1), headers, payload)
            if path == "/v3/webhooks":
                if method == "GET":
                    return _paged([self._webhook_json(h, False) for h in self.webhooks], "webhooks", query)
                if method == "POST":
                    return self._idempotent(headers, payload, lambda: self._create_webhook(payload))
            match = re.fullmatch(r"/v3/webhooks/([^/]+)", path)
            if match and method == "PUT":
                hook_id = match.group(1)
                return self._idempotent(headers, payload, lambda: self._update_webhook(hook_id, payload))
            match = re.fullmatch(r"/v3/webhooks/([^/]+)/test", path)
            if match and method == "POST":
                return self._test_webhook(match.group(1), str(payload.get("event_type", "message.received")))
            if method == "GET" and path == "/v3/conversations":
                return self._conversations(query, None)
            match = re.fullmatch(r"/v3/conversations/([^/]+)", path)
            if match and method == "GET":
                return self._conversations(query, match.group(1))
        return refuse(404, "RESOURCE_013", "No such route in the mock.")

    def _control(self, method: str, path: str, body: Any) -> Reply:
        """Routes for a person driving a standalone mock by hand. Not part of Sent."""
        payload: Json = body if isinstance(body, dict) else {}
        if method == "POST" and path == "/_mock/inbound":
            request = self.inbound(
                str(payload.get("from", "")), str(payload.get("text", "")), str(payload.get("channel", "sms"))
            )
            return ok({"deliveries": [{"url": d.url, "status": d.status} for d in request.deliveries]})
        if method == "GET" and path == "/_mock/messages":
            with self._lock:
                return ok([self._message_json(m, masked=True) for m in self.messages])
        return refuse(404, "RESOURCE_013", "No such control route.")

    def _idempotent(self, headers: dict[str, str], payload: Json, handler: Callable[[], Reply]) -> Reply:
        key = headers.get("idempotency-key")
        if not key:
            return handler()
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        cached = self._cache.get(key)
        if cached:
            if cached[0] != fingerprint:
                return refuse(422, "CONFLICT_005", "This Idempotency-Key was used for a different request.")
            replay = cached[1]
            return Reply(replay.status, replay.body, {**replay.headers, "Idempotent-Replayed": "true"})
        reply = handler()
        if 200 <= reply.status < 300:
            self._cache[key] = (fingerprint, reply)
        return reply

    # Account and channels

    def _me(self) -> Reply:
        whatsapp: Json = {"configured": self.whatsapp_number is not None, "phone_number": self.whatsapp_number}
        return ok(
            {
                "id": ACCOUNT_ID,
                "type": "organization",
                "profiles": [
                    {"id": profile_id, "name": f"Profile {profile_id[:8]}"} for profile_id in self.profile_ids
                ],
                "name": self.account_name,
                "channels": {
                    "sms": {"configured": True, "phone_number": self.business_number},
                    "whatsapp": whatsapp,
                    "rcs": {"configured": False, "phone_number": None},
                },
            }
        )

    def _channels(self) -> Reply:
        market = {
            "country": "US",
            "number_type": self.sms_number_type,
            "status": self.sms_status,
            "numbers": [{"sender_value": self.business_number, "status": self.sms_status, "area_code": "415"}],
        }
        whatsapp = {"status": "ACTIVE", "phone_number_id": "1000000001"} if self.whatsapp_number else None
        return ok({"sms": [market], "whatsapp": whatsapp, "rcs": None})

    # Messages

    def _send(self, payload: Json, key: str | None, profile_id: str | None = None) -> Reply:
        recipients = payload.get("to")
        if not isinstance(recipients, list) or not recipients:
            return refuse(
                400, "VALIDATION_001", "Request validation failed", {"to": ["'to' must contain at least one recipient"]}
            )
        for number in recipients:
            if not isinstance(number, str) or not E164.fullmatch(number):
                return refuse(
                    400,
                    "VALIDATION_002",
                    "Invalid phone number format",
                    {"to": ["use E.164, for example +14155550123"]},
                )
        text, template_ref = payload.get("text"), payload.get("template")
        if (text is None) == (template_ref is None):
            return refuse(
                400,
                "VALIDATION_001",
                "Request validation failed",
                {"template": ["Provide exactly one of 'template' or 'text'"]},
            )
        channels = payload.get("channel") or ["sent"]
        if not isinstance(channels, list) or any(c not in CHANNELS for c in channels):
            return refuse(
                400, "VALIDATION_006", "A field value is invalid", {"channel": ["use sent, sms, whatsapp, rcs or mms"]}
            )

        template: MockTemplate | None = None
        parameters: dict[str, str] = {}
        body_text = str(text) if text is not None else ""
        if template_ref is not None:
            if not isinstance(template_ref, dict):
                return refuse(400, "VALIDATION_001", "Request validation failed", {"template": ["must be an object"]})
            wanted = [
                t
                for t in self.templates
                if template_ref.get("id") == t.id or (template_ref.get("name") and template_ref.get("name") == t.name)
            ]
            template = next((t for t in wanted if t.status == "APPROVED"), wanted[0] if wanted else None)
            if template is None:
                return refuse(404, "RESOURCE_002", "Template not found")
            if template.status != "APPROVED":
                return refuse(400, "BUSINESS_005", "Template not approved for sending")
            parameters = {str(k): str(v) for k, v in (template_ref.get("parameters") or {}).items()}
            rendered = render_template(template, parameters)
            if rendered is None:
                return refuse(400, "VALIDATION_008", "A template variable has no value")
            body_text = rendered

        sandbox = payload.get("sandbox") is True
        now = self.clock()
        result: list[Json] = []
        for number in recipients:
            for channel in dict.fromkeys(channels):
                resolved = self._resolve_channel(number, str(channel), text is not None, now)
                message = MockMessage(
                    id=self._next_id(0x5E) if not sandbox else f"sandbox_{uuid.uuid4().hex[:8]}",
                    to=number,
                    channel=resolved,
                    text=str(text) if text is not None else None,
                    template=template.name if template else None,
                    parameters=parameters,
                    body=body_text,
                    created_at=now,
                    idempotency_key=key,
                    profile_id=profile_id,
                )
                message.outcome = self._gate(message, str(channel), now)
                if not sandbox:
                    self.messages.append(message)
                    if template is not None:
                        self._last_template[number] = now
                result.append({"message_id": message.id, "to": number, "channel": resolved, "body": body_text})
        return ok(
            {
                "recipients": result,
                "status": "QUEUED",
                "template_id": template.id if template else None,
                "template_name": template.name if template else "FREE_TEXT_SYS_TEMPLATE",
            },
            202,
        )

    def _resolve_channel(self, number: str, requested: str, free_text: bool, now: float) -> str:
        if requested != "sent":
            return requested
        recent = self._last_inbound.get((number, "whatsapp"))
        if recent is not None and now - recent <= WHATSAPP_WINDOW_SECONDS:
            return "whatsapp"
        return "sms"

    def _gate(self, message: MockMessage, requested: str, now: float) -> tuple[str, str, str] | None:
        """The rules Sent applies after accepting a send. None means the message goes out."""
        if message.to in self.opted_out:
            return ("FILTERED", "BUSINESS_004", "The contact has opted out of messages.")
        if message.text is None:
            return None
        if requested == "whatsapp":
            recent = self._last_inbound.get((message.to, "whatsapp"))
            # The window belongs to the account that received the contact's message, so a send as another profile
            # (or as the organization) does not use it.
            owner = self._last_inbound_account.get((message.to, "whatsapp"), ACCOUNT_ID)
            if owner != (message.profile_id or ACCOUNT_ID):
                recent = None
            if recent is None or now - recent > WHATSAPP_WINDOW_SECONDS:
                return (
                    "FAILED",
                    "WHATSAPP_TEMPLATE_REQUIRED",
                    "Free-form WhatsApp messages are only allowed within 24 hours of the user's latest inbound "
                    "WhatsApp message. Send an approved template instead.",
                )
            return None
        template_at = self._last_template.get(message.to)
        recent_template = template_at is not None and now - template_at <= TEMPLATE_WINDOW_SECONDS
        if message.to not in self._replied and not recent_template:
            return (
                "BLOCKED",
                "CONVERSATION_TEMPLATE_REQUIRED",
                "No open conversation with this contact. Send an approved template to start one before sending "
                "free-form content.",
            )
        return None

    def _message_json(self, message: MockMessage, *, masked: bool = False) -> Json:
        status, code, reason = self.status_of(message)
        events: list[Json] = [{"status": "QUEUED", "timestamp": _iso(message.created_at)}]
        if status != "QUEUED":
            event: Json = {"status": status, "timestamp": _iso(message.created_at)}
            if code:
                event.update(reason_code=code, reason=reason)
            events.append(event)
        phone = mask_phone(message.to) if masked else message.to
        data: Json = {
            "id": message.id,
            "channel": message.channel,
            "contact_id": f"contact_{message.to.lstrip('+')}",
            "created_at": _iso(message.created_at),
            "customer_id": ACCOUNT_ID,
            "direction": "outbound",
            "events": events,
            "message_body": {"content": message.body},
            "phone": phone,
            "price": 0.0079 if status == "DELIVERED" else None,
            "status": status,
            "template_name": message.template or "FREE_TEXT_SYS_TEMPLATE",
        }
        if code:
            data.update(reason_code=code, reason=reason)
        return data

    def _message_status(self, message_id: str) -> Reply:
        try:
            return ok(self._message_json(self._message(message_id)))
        except KeyError:
            return refuse(404, "RESOURCE_003", "Message not found")

    def _conversations(self, query: dict[str, str], conversation: str | None) -> Reply:
        items: list[tuple[float, Json]] = [(m.created_at, self._message_json(m)) for m in self.messages]
        for item in self.inbound_messages:
            items.append(
                (
                    item.at,
                    {
                        "id": item.id,
                        "channel": item.channel,
                        "contact_id": f"contact_{item.from_phone.lstrip('+')}",
                        "created_at": _iso(item.at),
                        "direction": "inbound",
                        "message_body": {"content": item.text},
                        "phone": item.from_phone,
                        "status": "RECEIVED",
                    },
                )
            )
        rows = [row for _, row in sorted(items, key=lambda pair: pair[0], reverse=True)]
        if conversation is not None:
            rows = [row for row in rows if f"conv_{row['contact_id']}" == conversation]
        return _paged(rows, "messages", query)

    # Templates

    def _template_json(self, template: MockTemplate) -> Json:
        return {
            "id": template.id,
            "customer_id": ACCOUNT_ID,
            "name": template.name,
            "category": template.category,
            "language": template.language,
            "status": template.status,
            "definition": template.definition,
            "channels": ["sms", "whatsapp", "rcs", "mms"],
            "created_at": _iso(template.created_at),
        }

    def _list_templates(self, query: dict[str, str]) -> Reply:
        found = [
            t
            for t in self.templates
            if query.get("search", "").lower() in t.name.lower()
            and (not query.get("status") or t.status == query["status"])
        ]
        return _paged([self._template_json(t) for t in found], "templates", query)

    def _submit_status(self, template: MockTemplate) -> str:
        return self.review(template) if self.review else "PENDING"

    def _create_template(self, payload: Json) -> Reply:
        category = str(payload.get("category") or "UTILITY")
        errors = template_errors(category, payload.get("definition"))
        if errors:
            return refuse(400, "VALIDATION_001", "Request validation failed", errors)
        if payload.get("sandbox") is True:
            return ok({"id": "sandbox_template", "name": payload.get("name"), "status": "DRAFT"}, 201)
        name = str(payload.get("name") or "")
        template = MockTemplate(
            id=self._next_id(0x7A),
            name=f"template_{uuid.uuid4().hex[:8]}" if self.derive_template_names or not name else name,
            category=category,
            language=str(payload.get("language") or "en_US"),
            status="DRAFT",
            definition=dict(payload["definition"]),
            created_at=self.clock(),
        )
        if payload.get("submit_for_review") is True:
            template.status = self._submit_status(template)
        self.templates.append(template)
        return ok(self._template_json(template), 201)

    def _template_by_id(self, method: str, template_id: str, headers: dict[str, str], payload: Json) -> Reply:
        template = next((t for t in self.templates if t.id == template_id), None)
        if template is None:
            return refuse(404, "RESOURCE_002", "Template not found")
        if method == "GET":
            return ok(self._template_json(template))
        if method == "DELETE":
            self.templates.remove(template)
            return Reply(204)
        if method != "PUT":
            return refuse(404, "RESOURCE_013", "No such route in the mock.")
        return self._idempotent(headers, payload, lambda: self._update_template(template, payload))

    def _update_template(self, template: MockTemplate, payload: Json) -> Reply:
        if template.status == "PENDING" and payload.get("submit_for_review") is True:
            return refuse(409, "CONFLICT_006", "Template is in review")
        category = str(payload.get("category") or template.category)
        definition = payload.get("definition", template.definition)
        errors = template_errors(category, definition)
        if errors:
            return refuse(400, "VALIDATION_001", "Request validation failed", errors)
        template.name = str(payload.get("name") or template.name)
        template.category = category
        template.language = str(payload.get("language") or template.language)
        template.definition = dict(definition)
        if payload.get("submit_for_review") is True:
            template.status = self._submit_status(template)
        return ok(self._template_json(template))

    # Webhooks

    def _webhook_json(self, hook: MockWebhook, with_secret: bool) -> Json:
        data: Json = {
            "id": hook.id,
            "display_name": hook.display_name,
            "endpoint_url": hook.endpoint_url,
            "event_types": hook.event_types,
            "is_active": hook.is_active,
            "is_inheritable": hook.is_inheritable,
        }
        if with_secret:
            data["signing_secret"] = hook.signing_secret
        return data

    def _create_webhook(self, payload: Json) -> Reply:
        url = str(payload.get("endpoint_url") or "")
        if not re.match(r"^(https://|http://(127\.0\.0\.1|localhost)[:/])", url):
            return refuse(
                400, "VALIDATION_001", "Request validation failed", {"endpoint_url": ["must be an https address"]}
            )
        hook = MockWebhook(
            id=self._next_id(0x3C),
            display_name=str(payload.get("display_name") or "Webhook"),
            endpoint_url=url,
            event_types=[str(t) for t in payload.get("event_types") or ["message"]],
            is_active=True,
            signing_secret=new_secret(),
            is_inheritable=payload.get("is_inheritable") is True,
        )
        if payload.get("sandbox") is not True:
            self.webhooks.append(hook)
        return ok(self._webhook_json(hook, True), 201)

    def _update_webhook(self, webhook_id: str, payload: Json) -> Reply:
        """A PUT changes the fields it carries. The signing secret is never part of the answer."""
        hook = next((h for h in self.webhooks if h.id == webhook_id), None)
        if hook is None:
            return refuse(404, "RESOURCE_008", "Webhook not found")
        if payload.get("display_name"):
            hook.display_name = str(payload["display_name"])
        if payload.get("endpoint_url"):
            hook.endpoint_url = str(payload["endpoint_url"])
        if payload.get("event_types"):
            hook.event_types = [str(t) for t in payload["event_types"]]
        if isinstance(payload.get("is_inheritable"), bool):
            hook.is_inheritable = bool(payload["is_inheritable"])
        return ok(self._webhook_json(hook, False))

    def register_webhook(
        self, url: str, secret: str, event_types: list[str] | None = None, *, inheritable: bool = False
    ) -> MockWebhook:
        """Adds a webhook with a known secret, so an app can be configured with it ahead of time."""
        with self._lock:
            hook = MockWebhook(
                self._next_id(0x3C), "Support bot", url, event_types or ["message"], True, secret, inheritable
            )
            self.webhooks.append(hook)
            return hook

    def _test_webhook(self, webhook_id: str, event_type: str) -> Reply:
        hook = next((h for h in self.webhooks if h.id == webhook_id), None)
        if hook is None:
            return refuse(404, "RESOURCE_008", "Webhook not found")
        now = self.clock()
        event = inbound_event(
            message_id=self._next_id(0x6B),
            from_phone="+14155550199",
            to_phone=self.business_number,
            text="Webhook test",
            channel="sms",
            now=now,
            account_id=ACCOUNT_ID,
        )
        event["event"] = event_type
        body = encode_event(event)
        status = _post(hook.endpoint_url, signed_headers(hook.signing_secret, body, now=int(now)), body)
        self.deliveries.append(DeliveryRecord(hook.endpoint_url, event_type, status))
        success = 200 <= status < 300
        return ok({"success": success, "message": "Delivered." if success else f"The endpoint answered {status}."})


def _post(url: str, headers: dict[str, str], body: bytes) -> int:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            return int(response.status)
    except urllib.error.HTTPError as error:
        return int(error.code)
    except (urllib.error.URLError, OSError):
        return 0


def start_mock_sent(**options: Any) -> MockSent:
    """Starts the mock on a free local port. Call `close()` when done, or use it as a context manager."""
    return MockSent(**options)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="A local stand in for Sent, for the demo and for manual runs.",
        epilog="Make a signing secret with:\n"
        "  python -c \"import secrets,base64;print('whsec_'+base64.b64encode(secrets.token_bytes(32)).decode())\"",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--api-key", default=API_KEY, help="the key the mock accepts (default: API_KEY in this file)")
    parser.add_argument(
        "--webhook-url", help="register this webhook address at start, for example http://127.0.0.1:8080/webhooks/sent"
    )
    parser.add_argument(
        "--webhook-secret",
        default="",
        help="signing secret for that webhook, required with --webhook-url (see the end of this help)",
    )
    parser.add_argument("--auto-approve", action="store_true", help="approve a template as soon as it is submitted")
    args = parser.parse_args(argv)
    if args.webhook_url:
        if not args.webhook_secret:
            parser.error("--webhook-url needs --webhook-secret. The mock never makes or prints a secret.")
        try:
            sign(args.webhook_secret, "check", 0, b"")
        except ValueError:
            parser.error("--webhook-secret must be 'whsec_' followed by base64, as in the --help example.")
    mock = start_mock_sent(
        api_key=args.api_key,
        port=args.port,
        review=(lambda _template: "APPROVED") if args.auto_approve else None,
    )
    print(f"Mock Sent is running at {mock.base_url}")
    print("The API key and the webhook secret are the values passed on the command line (--api-key, --webhook-secret).")
    if args.webhook_url:
        mock.register_webhook(args.webhook_url, args.webhook_secret)
        print(f"Webhook registered: {args.webhook_url}")
    print(
        f'Play a customer: curl -X POST {mock.base_url}/_mock/inbound -d \'{{"from":"+14155550142","text":"hours"}}\''
    )
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        mock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

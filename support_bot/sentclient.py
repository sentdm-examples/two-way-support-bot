"""The only module that imports the Sent SDK.

`SentMessenger` sends the two kinds of outbound text and reads a message back. `SentAdmin` holds the account calls
that the CLI and the readiness check need. Both turn every SDK failure into a `MessengerError`.

Sent accepts a send with 202 and decides afterwards. A free text message to a WhatsApp contact outside the 24 hour
window, or to a contact who opted out, is accepted and then ends as `failed`, `blocked` or `filtered` with a reason
code. `SentMessenger.status` hands that code back in `TextStatus.reason`, and `failure_kind` classifies it.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import sent_dm

from .messenger_types import (
    Accepted,
    Channel,
    ErrorKind,
    Messenger,
    MessengerError,
    OutboundTemplate,
    OutboundText,
    TextStatus,
)
from .phone import mask_phone, mask_phones_in

SEND_TIMEOUT_SECONDS = 8.0
ADMIN_TIMEOUT_SECONDS = 15.0
#: After a failed read of the organization's account id, wait this long before asking again.
ACCOUNT_RETRY_SECONDS = 30.0
PAGE_SIZE = 100
MAX_LIST = 2000
PINNABLE: frozenset[str] = frozenset({"sms", "whatsapp", "rcs"})

#: Reason and error codes that name a condition the caller acts on. Sent reports the first four on a message that
#: ended `failed`, `blocked` or `filtered`, and keeps the same code when it refuses a request outright.
CODE_KINDS: dict[str, ErrorKind] = {
    "BUSINESS_004": "opted_out",
    "ERR_CONSENT_BLOCKED": "opted_out",
    "WHATSAPP_TEMPLATE_REQUIRED": "window_closed",
    "CONVERSATION_TEMPLATE_REQUIRED": "window_closed",
    "BUSINESS_005": "template_missing",
    "BUSINESS_012": "template_missing",
    "RESOURCE_002": "template_missing",
    "BUSINESS_002": "rate_limit",
    "LIMIT_001": "rate_limit",
    "AUTH_001": "auth",
    "AUTH_002": "auth",
    "AUTH_004": "auth",
    "AUTH_006": "auth",
    "AUTH_007": "auth",
    "BUSINESS_014": "auth",
}

BASE_MESSAGE: dict[ErrorKind, str] = {
    "auth": "Sent refused the credentials, or the account may not do this",
    "rate_limit": "Sent is rate limiting requests",
    "rejected": "Sent rejected the request",
    "opted_out": "The contact has opted out of messages",
    "window_closed": "Free text is not allowed now: the conversation window is closed",
    "template_missing": "The template is missing or not approved",
    "unavailable": "Sent could not be reached or did not answer in time",
    "unknown": "Sent returned an unexpected answer",
}

_CODE = re.compile(r"^([A-Z]+(?:_[A-Z0-9]+)+)\b")


def failure_kind(reason: str | None) -> ErrorKind | None:
    """The kind behind a `TextStatus.reason` (`CODE: sentence`) or a bare code. None for an unknown code."""
    if not reason:
        return None
    match = _CODE.match(reason.strip())
    return CODE_KINDS.get(match.group(1)) if match else None


def _failure(kind: ErrorKind, *, ambiguous: bool, code: str | None = None, detail: str | None = None) -> MessengerError:
    text = mask_phones_in(detail) if detail else ""
    message = f"{BASE_MESSAGE[kind]}: {text}" if text else BASE_MESSAGE[kind]
    return MessengerError(kind, message, code=code, ambiguous=ambiguous)


def _error_fields(body: object) -> tuple[str | None, str | None]:
    """The code and the first sentence of an error envelope, or Nones when the body is something else."""
    if not isinstance(body, dict):
        return None, None
    error = body.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    parts: list[str] = []
    message = error.get("message")
    if isinstance(message, str) and message:
        parts.append(message)
    details = error.get("details")
    if isinstance(details, dict):
        for value in details.values():
            first = value[0] if isinstance(value, list) and value else None
            if isinstance(first, str):
                parts.append(first)
                break
    return (code if isinstance(code, str) else None), (": ".join(parts) or None)


def to_messenger_error(exc: BaseException, *, sending: bool = False) -> MessengerError:
    """Maps anything the SDK raises. `ambiguous` is true when the request may have reached Sent.

    A timeout, a lost connection, a 5xx, an idempotent request that Sent is still working on (409 CONFLICT_001) and an
    answer that cannot be read are ambiguous: the caller must retry under the same idempotency key.
    """
    if isinstance(exc, MessengerError):
        return exc
    if isinstance(exc, sent_dm.APITimeoutError):
        return _failure("unavailable", ambiguous=True, code="timeout", detail="the request timed out")
    if isinstance(exc, sent_dm.APIConnectionError):
        return _failure("unavailable", ambiguous=True, code="connection", detail="the connection failed")
    if isinstance(exc, sent_dm.APIStatusError):
        code, detail = _error_fields(exc.body)
        status = exc.status_code
        if status >= 500 or status == 408:
            return _failure("unavailable", ambiguous=True, code=code, detail=detail)
        if status == 409 and code == "CONFLICT_001":
            return _failure("unavailable", ambiguous=True, code=code, detail=detail)
        known = CODE_KINDS.get(code or "")
        if known:
            return _failure(known, ambiguous=False, code=code, detail=detail)
        if status in {401, 403}:
            return _failure("auth", ambiguous=False, code=code, detail=detail)
        if status == 429:
            return _failure("rate_limit", ambiguous=False, code=code, detail=detail)
        if sending and status == 404:
            return _failure("template_missing", ambiguous=False, code=code, detail=detail)
        return _failure("rejected", ambiguous=False, code=code, detail=detail)
    if isinstance(exc, sent_dm.APIResponseValidationError):
        return _failure("unknown", ambiguous=sending, code="unreadable_answer", detail="the answer could not be read")
    return _failure("unknown", ambiguous=sending, detail=type(exc).__name__)


def _client(api_key: str, base_url: str, timeout: float) -> sent_dm.Sent:
    # The service retries under one idempotency key, so the SDK must not retry on its own.
    return sent_dm.Sent(api_key=api_key, base_url=base_url or None, timeout=timeout, max_retries=0)


def _pin(channel: Channel) -> list[str] | sent_dm.Omit:
    return [channel] if channel in PINNABLE else sent_dm.omit


def _accepted(response: Any) -> Accepted:
    data = response.data
    recipients = data.recipients if data else None
    message_id = recipients[0].message_id if recipients else None
    if not message_id:
        raise _failure(
            "unknown", ambiguous=True, code="no_message_id", detail="Sent accepted the request without a message id"
        )
    return Accepted(message_id=str(message_id))


def _reason(code: str | None, sentence: str | None) -> str | None:
    if code and sentence:
        return f"{code}: {sentence}"
    return code or sentence or None


class SentMessenger:
    """Implements `Messenger` with the Sent SDK.

    One organization can own several sender profiles that share a WhatsApp number. Sent gives a reply to the profile
    it is routed to and opens the 24 hour window there, so a send for that conversation must go out as that profile
    (the `x-profile-id` header). The rule: a send carries the thread's `account_id` as the profile when it is set and
    differs from the organization's own account id, and carries no profile otherwise. The organization's id is
    `SENT_ACCOUNT_ID` when set, else the id Sent reports for the API key, read once and kept. When neither is known
    no profile is sent.
    """

    def __init__(
        self,
        api_key: str,
        *,
        sandbox: bool = False,
        base_url: str = "",
        timeout: float = SEND_TIMEOUT_SECONDS,
        client: sent_dm.Sent | None = None,
        account_id: str = "",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sandbox = sandbox
        self._client = client or _client(api_key, base_url, timeout)
        #: None until known. An empty string means Sent answered without an id.
        self._organization_id: str | None = account_id.strip() or None
        self._clock = clock
        self._lookup_retry_at = 0.0

    def _organization(self) -> str:
        """The organization's own account id, empty when Sent does not report one. Raises when Sent cannot be read.

        A failed read is not repeated for `ACCOUNT_RETRY_SECONDS`, so a console page that polls cannot queue up calls.
        """
        if self._organization_id is not None:
            return self._organization_id
        if self._clock() < self._lookup_retry_at:
            raise _failure("unavailable", ambiguous=False, code="account_unknown", detail="the account id is unknown")
        try:
            data = self._client.me.retrieve().data
        except Exception as exc:
            self._lookup_retry_at = self._clock() + ACCOUNT_RETRY_SECONDS
            raise to_messenger_error(exc) from None
        self._organization_id = (data.id if data else None) or ""
        return self._organization_id

    def _profile(self, account_id: str | None) -> str | None:
        """The `x-profile-id` for a thread, or None when the send goes out as the organization."""
        if not account_id:
            return None
        organization = self._organization()
        return account_id if organization and account_id != organization else None

    def sender_profile(self, account_id: str | None) -> str | None:
        try:
            return self._profile(account_id)
        except MessengerError:
            return None

    def _send_as(self, account_id: str | None) -> str | sent_dm.Omit:
        return self._profile(account_id) or sent_dm.omit

    def send_text(self, request: OutboundText) -> Accepted:
        """Free text. Sent allows it only inside an open conversation; a refusal arrives later as a message status."""
        try:
            response = self._client.messages.send(
                to=[request.to],
                text=request.body,
                channel=_pin(request.channel),
                sandbox=self._sandbox,
                idempotency_key=request.idempotency_key,
                x_profile_id=self._send_as(request.account_id),
            )
            return _accepted(response)
        except Exception as exc:
            raise to_messenger_error(exc, sending=True) from None

    def send_template(self, request: OutboundTemplate) -> Accepted:
        try:
            response = self._client.messages.send(
                to=[request.to],
                template={"name": request.template, "parameters": request.parameters},
                channel=_pin(request.channel),
                sandbox=self._sandbox,
                idempotency_key=request.idempotency_key,
                x_profile_id=self._send_as(request.account_id),
            )
            return _accepted(response)
        except Exception as exc:
            raise to_messenger_error(exc, sending=True) from None

    def status(self, message_id: str, account_id: str | None = None) -> TextStatus:
        try:
            message = self._client.messages.retrieve_status(message_id, x_profile_id=self._send_as(account_id)).data
        except Exception as exc:
            raise to_messenger_error(exc) from None
        if message is None:
            raise _failure("unknown", ambiguous=False, code="no_message", detail="Sent returned no message")
        code, sentence = message.reason_code, message.reason
        if not (code or sentence):
            for event in reversed(message.events or []):
                if event.reason_code or event.reason:
                    code, sentence = event.reason_code, event.reason
                    break
        return TextStatus(
            status=(message.status or "unknown").strip().lower(),
            price=message.price if isinstance(message.price, int | float) else None,
            reason=mask_phones_in(_reason(code, sentence) or "") or None,
        )


def build_messenger(api_key: str, sandbox: bool = False, base_url: str = "", account_id: str = "") -> Messenger:
    return SentMessenger(api_key, sandbox=sandbox, base_url=base_url, account_id=account_id)


# ---------------------------------------------------------------------------------------------
# Account administration


@dataclass(frozen=True)
class TemplateFile:
    """A file in `templates/`: the body of `POST /v3/templates` plus the name the app looks it up by."""

    name: str
    category: str
    language: str
    definition: dict[str, Any]

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> TemplateFile:
        return cls(
            name=str(data["name"]),
            category=str(data.get("category", "UTILITY")),
            language=str(data.get("language", "en_US")),
            definition=dict(data["definition"]),
        )


@dataclass(frozen=True)
class TemplateInfo:
    id: str
    name: str
    status: str
    category: str = ""
    created_at: datetime | None = None


@dataclass(frozen=True)
class AccountInfo:
    id: str  # empty when Sent did not say
    name: str
    profile_count: int


@dataclass(frozen=True)
class WebhookInfo:
    id: str
    name: str
    endpoint_url: str
    event_types: list[str]
    active: bool
    #: True when the organization's sender profiles also deliver their events to this endpoint.
    inheritable: bool = False


INHERITABLE_DETAIL = (
    "The webhook is not inheritable and the account has {count} sender profiles. When Sent routes a reply to "
    "another profile, this app never receives it."
)
INHERITABLE_FIX = (
    "Run `python -m support_bot.cli webhook register https://your-address --inheritable`. It turns the setting on "
    "for the registered webhook and keeps its signing secret."
)


def profile_events_missing(hooks: list[WebhookInfo], profiles: int) -> bool:
    """True when the account has several sender profiles and none of these webhooks receives their events."""
    return profiles > 1 and not any(hook.inheritable for hook in hooks)


@dataclass(frozen=True)
class SmsMarket:
    country: str
    number_type: str
    status: str
    numbers: list[tuple[str, str]] = field(default_factory=list)  # (number, status)


@dataclass(frozen=True)
class ChannelStatus:
    configured: bool
    status: str  # Sent's status word, or "" when it reports none
    detail: str = ""


@dataclass(frozen=True)
class Channels:
    sms: list[SmsMarket]
    whatsapp: ChannelStatus
    rcs: ChannelStatus


@dataclass(frozen=True)
class SendingNumber:
    channel: str
    number: str
    status: str


@dataclass(frozen=True)
class HistoryMessage:
    id: str
    direction: str
    channel: str
    phone: str
    status: str
    body: str
    created_at: datetime | None
    reason: str | None


def _template_info(template: Any) -> TemplateInfo:
    return TemplateInfo(
        id=template.id or "",
        name=template.name or "",
        status=(template.status or "").upper(),
        category=template.category or "",
        created_at=template.created_at,
    )


def _webhook_info(hook: Any) -> WebhookInfo:
    return WebhookInfo(
        id=hook.id or "",
        name=hook.display_name or "",
        endpoint_url=hook.endpoint_url or "",
        event_types=list(hook.event_types or []),
        active=hook.is_active is not False,
        inheritable=hook.is_inheritable is True,
    )


def _history(message: Any) -> HistoryMessage:
    body = message.message_body.content if message.message_body else None
    return HistoryMessage(
        id=message.id or "",
        direction=(message.direction or "").lower(),
        channel=(message.channel or "").lower(),
        phone=mask_phone(message.phone or ""),
        status=(message.status or "").lower(),
        body=body or "",
        created_at=message.created_at,
        reason=mask_phones_in(_reason(message.reason_code, message.reason) or "") or None,
    )


class SentAdmin:
    """Account calls for the CLI and readiness. Every failure is a `MessengerError`."""

    def __init__(
        self,
        api_key: str,
        *,
        sandbox: bool = False,
        base_url: str = "",
        timeout: float = ADMIN_TIMEOUT_SECONDS,
        client: sent_dm.Sent | None = None,
    ) -> None:
        self._sandbox = sandbox
        self._client = client or _client(api_key, base_url, timeout)

    @property
    def _write(self) -> dict[str, Any]:
        return {"sandbox": True} if self._sandbox else {}

    def account(self) -> AccountInfo:
        try:
            data = self._client.me.retrieve().data
        except Exception as exc:
            raise to_messenger_error(exc) from None
        return AccountInfo(
            id=(data.id if data else None) or "",
            name=(data.name if data else None) or "your account",
            profile_count=len(data.profiles or []) if data else 0,
        )

    def account_name(self) -> str:
        return self.account().name

    def profile_count(self) -> int:
        """How many sender profiles the organization has. More than one means a reply can arrive on another profile."""
        return self.account().profile_count

    # Templates

    def list_templates(self, name: str | None = None) -> list[TemplateInfo]:
        """Every template, or every template whose name is exactly `name`. Sent lets several share one name."""
        found: list[TemplateInfo] = []
        try:
            pages = self._client.templates.list(page_size=PAGE_SIZE, search=name or sent_dm.omit)
            for index, template in enumerate(pages):
                if index >= MAX_LIST:
                    break
                if template.id and (name is None or template.name == name):
                    found.append(_template_info(template))
        except Exception as exc:
            raise to_messenger_error(exc) from None
        return found

    def template_statuses(self) -> dict[str, str]:
        """Name to status. When names repeat, an APPROVED one wins."""
        statuses: dict[str, str] = {}
        for template in self.list_templates():
            if statuses.get(template.name) != "APPROVED":
                statuses[template.name] = template.status
        return statuses

    def validate_template(self, template: TemplateFile) -> None:
        """Asks Sent to check a template with `sandbox=True`. Nothing is created."""
        try:
            self._client.templates.create(
                name=template.name,
                category=template.category,
                language=template.language,
                definition=template.definition,  # type: ignore[arg-type]
                sandbox=True,
            )
        except Exception as exc:
            raise to_messenger_error(exc) from None

    def create_template(self, template: TemplateFile, idempotency_key: str | None = None) -> TemplateInfo:
        """Saves a draft. The key makes a retry safe; the SDK once retried a timed out create into duplicates.

        After an answer that may have been lost, the account is searched by name before the error is raised.
        """
        key = idempotency_key or f"template-{template.name}-{uuid.uuid4().hex}"
        try:
            response = self._client.templates.create(
                name=template.name,
                category=template.category,
                language=template.language,
                definition=template.definition,  # type: ignore[arg-type]
                submit_for_review=False,
                idempotency_key=key,
                **self._write,
            )
            data = response.data
            if data is None or not data.id:
                raise _failure("unknown", ambiguous=True, code="no_template", detail="Sent returned no template")
            created = _template_info(data)
            if created.name == template.name or self._sandbox:
                return created
            # Sent can derive the display name from the content, so the name is set in a second step.
            renamed = self._client.templates.update(created.id, name=template.name, idempotency_key=f"{key}-name")
            return _template_info(renamed.data) if renamed.data else created
        except Exception as exc:
            error = to_messenger_error(exc)
            if error.ambiguous:
                existing = self.list_templates(template.name)
                if existing:
                    return existing[0]
            raise error from None

    def submit_template(self, template_id: str, template: TemplateFile) -> TemplateInfo:
        """Submits a draft for review and answers with the new status."""
        try:
            response = self._client.templates.update(
                template_id,
                name=template.name,
                category=template.category,
                language=template.language,
                definition=template.definition,  # type: ignore[arg-type]
                submit_for_review=True,
                idempotency_key=f"submit-{template_id}-{uuid.uuid4().hex}",
                **self._write,
            )
        except Exception as exc:
            raise to_messenger_error(exc) from None
        if response.data is None:
            raise _failure("unknown", ambiguous=False, code="no_template", detail="Sent returned no template")
        return _template_info(response.data)

    # Webhooks

    def list_webhooks(self) -> list[WebhookInfo]:
        try:
            return [
                _webhook_info(hook)
                for _, hook in zip(range(MAX_LIST), self._client.webhooks.list(page_size=PAGE_SIZE), strict=False)
            ]
        except Exception as exc:
            raise to_messenger_error(exc) from None

    def create_webhook(
        self,
        name: str,
        url: str,
        event_types: list[str],
        idempotency_key: str | None = None,
        *,
        inheritable: bool = False,
    ) -> tuple[WebhookInfo, str]:
        """Registers an endpoint. The signing secret is in this answer only.

        `inheritable` also delivers the events of the organization's sender profiles to the endpoint.
        """
        key = idempotency_key or f"webhook-{uuid.uuid4().hex}"
        extra: dict[str, Any] = {"is_inheritable": True} if inheritable else {}
        try:
            response = self._client.webhooks.create(
                display_name=name,
                endpoint_url=url,
                event_types=event_types,
                idempotency_key=key,
                **extra,
                **self._write,
            )
        except Exception as exc:
            raise to_messenger_error(exc) from None
        data = response.data
        if data is None or not data.signing_secret:
            raise _failure("unknown", ambiguous=False, code="no_secret", detail="Sent returned no signing secret")
        return _webhook_info(data), data.signing_secret

    def set_webhook_inheritable(self, hook: WebhookInfo, inheritable: bool) -> WebhookInfo:
        """Turns inheritance on or off for a registered webhook. The signing secret does not change."""
        try:
            response = self._client.webhooks.update(
                hook.id,
                display_name=hook.name,
                endpoint_url=hook.endpoint_url,
                event_types=hook.event_types,
                is_inheritable=inheritable,
                idempotency_key=f"webhook-inheritable-{hook.id}-{uuid.uuid4().hex}",
                **self._write,
            )
        except Exception as exc:
            raise to_messenger_error(exc) from None
        if response.data is None:
            raise _failure("unknown", ambiguous=False, code="no_webhook", detail="Sent returned no webhook")
        return _webhook_info(response.data)

    def test_webhook(self, webhook_id: str, event_type: str = "message.received") -> tuple[bool, str]:
        try:
            data = self._client.webhooks.test(webhook_id, event_type=event_type, **self._write).data
        except Exception as exc:
            raise to_messenger_error(exc) from None
        return (bool(data.success) if data else False), ((data.message if data else None) or "")

    # Channels and numbers

    def channels(self) -> Channels:
        try:
            state = self._client.channels.list().data
        except Exception as exc:
            raise to_messenger_error(exc) from None
        markets = [
            SmsMarket(
                country=(market.country or "").upper(),
                number_type=(market.number_type or "").upper(),
                status=market.status or "",
                numbers=[(number.sender_value or "", number.status or "") for number in market.numbers or []],
            )
            for market in (state.sms if state and state.sms else [])
        ]

        def one(channel: Any) -> ChannelStatus:
            if channel is None:
                return ChannelStatus(False, "")
            return ChannelStatus(True, channel.status or "", channel.reason or "")

        return Channels(
            sms=markets, whatsapp=one(state.whatsapp if state else None), rcs=one(state.rcs if state else None)
        )

    def numbers(self) -> list[SendingNumber]:
        """The numbers this account sends and receives on: SMS senders, plus the WhatsApp number when one is set."""
        found = [
            SendingNumber("sms", number or "pending", status)
            for market in self.channels().sms
            for number, status in market.numbers
        ]
        try:
            account = self._client.me.retrieve().data
        except Exception as exc:
            raise to_messenger_error(exc) from None
        whatsapp = account.channels.whatsapp if account and account.channels else None
        if whatsapp and whatsapp.configured and whatsapp.phone_number:
            found.append(SendingNumber("whatsapp", whatsapp.phone_number, "ACTIVE"))
        return found

    # Conversations

    def recent_messages(self, limit: int = PAGE_SIZE) -> list[HistoryMessage]:
        """Inbound and outbound messages across all conversations, newest first."""
        return self._take(self._client.conversations.list(page_size=min(limit, PAGE_SIZE)), limit)

    def conversation_messages(self, conversation_id: str, limit: int = PAGE_SIZE) -> list[HistoryMessage]:
        return self._take(
            self._client.conversations.list_messages(conversation_id, page_size=min(limit, PAGE_SIZE)), limit
        )

    @staticmethod
    def _take(pages: Iterable[Any], limit: int) -> list[HistoryMessage]:
        found: list[HistoryMessage] = []
        try:
            for message in pages:
                found.append(_history(message))
                if len(found) >= limit:
                    break
        except Exception as exc:
            raise to_messenger_error(exc) from None
        return found

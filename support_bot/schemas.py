"""Request bodies and the JSON the console reads. Every phone number in a response is masked."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from .auth import display_name
from .errors import explain_refusal
from .outbound import SendOutcome
from .phone import mask_phones_in
from .readiness import Readiness
from .threads import EventView, MessageView, ThreadSummary
from .windows import SendCheck

MAX_CLIENT_KEY = 80


def mask_text(text: str) -> str:
    """Hide every phone number inside free text, whatever way it is written."""
    return mask_phones_in(text)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class LoginBody(Body):
    password: str = Field(default="", max_length=2000)
    name: str = Field(default="", max_length=200)


class CloseBody(Body):
    note: str = Field(default="", max_length=2000)


class ReplyBody(Body):
    text: str = Field(max_length=10_000)
    client_key: str | None = Field(default=None, max_length=MAX_CLIENT_KEY, pattern=r"^[A-Za-z0-9_.:-]+$")


class FollowUpBody(Body):
    client_key: str | None = Field(default=None, max_length=MAX_CLIENT_KEY, pattern=r"^[A-Za-z0-9_.:-]+$")


class SessionView(BaseModel):
    required: bool
    signed_in: bool
    staff: str | None
    default_staff: str
    business_name: str
    timezone: str
    sandbox: bool
    max_message_chars: int
    handoff_after_misses: int


class ThreadRow(BaseModel):
    id: str
    state: str
    name: str | None
    phone: str
    channel: str
    assigned_to: str | None
    misses: int
    handoff_reason: str | None
    opted_out: bool
    state_changed_at: datetime
    last_message_at: datetime
    last_direction: str | None
    preview: str
    waiting_seconds: int | None


class ThreadList(BaseModel):
    state: str | None
    counts: dict[str, int]
    threads: list[ThreadRow]


class WaitingLongest(BaseModel):
    thread_id: str
    seconds: int


class SummaryView(BaseModel):
    counts: dict[str, int]
    waiting_longest: WaitingLongest | None
    bot_replies_today: int
    failed_sends: int
    held_texts: int


class MessageOut(BaseModel):
    id: str
    direction: str
    sender: str
    author: str | None
    kind: str
    body: str
    channel: str
    status: str
    reason: str | None
    price: float | None
    send_after: datetime | None
    created_at: datetime


class EventOut(BaseModel):
    id: int
    kind: str
    reason: str | None
    detail: str
    actor: str
    at: datetime


class SendCheckOut(BaseModel):
    allowed: bool
    reason: str | None
    message: str | None
    fix: str | None
    opens_at: datetime | None
    template_offered: bool
    #: Whether the follow up template may go out right now (it can, even when the WhatsApp window is closed).
    template_allowed: bool
    template_message: str | None


class ThreadDetailOut(BaseModel):
    thread: ThreadRow
    messages: list[MessageOut]
    events: list[EventOut]
    closed_note: str | None
    send_check: SendCheckOut
    whatsapp_window_closes_at: datetime | None
    #: True when the signed in staff member holds the thread and may reply.
    can_reply: bool
    #: Why the reply box is off when `can_reply` is false and the thread is not simply closed to this contact.
    reply_note: str | None
    you: str
    #: Older messages exist before `oldest_message_id`. Ask for them with `before=`.
    has_more_messages: bool
    oldest_message_id: str | None
    newest_message_id: str | None
    #: The first 8 characters of the sender profile that replies go out as. None when they go out as the organization.
    sender_profile: str | None = None


class ReplyOut(BaseModel):
    ok: bool = True
    status: Literal["sent", "held", "duplicate"]
    message: str
    message_id: str | None
    send_after: datetime | None


class FlushOut(BaseModel):
    sent: int
    cancelled: int
    held_again: int
    failed: int


class OrderOut(BaseModel):
    number: str
    customer_name: str
    phone: str
    status: str
    items: str
    eta: date | None
    total_cents: int


class CheckOut(BaseModel):
    id: str
    label: str
    status: str
    detail: str
    fix: str | None


class ReadinessOut(BaseModel):
    status: str
    checks: list[CheckOut]
    checked_at: datetime


def thread_row(summary: ThreadSummary, now: datetime) -> ThreadRow:
    waiting = max(0, int((now - summary.state_changed_at).total_seconds())) if summary.state == "waiting" else None
    return ThreadRow(
        id=summary.id,
        state=summary.state,
        name=mask_text(summary.name) if summary.name else None,
        phone=summary.phone,
        channel=summary.channel,
        assigned_to=display_name(summary.assigned_to),
        misses=summary.misses,
        handoff_reason=summary.handoff_reason,
        opted_out=summary.opted_out,
        state_changed_at=summary.state_changed_at,
        last_message_at=summary.last_message_at,
        last_direction=summary.last_direction,
        preview=mask_text(summary.preview),
        waiting_seconds=waiting,
    )


def message_out(message: MessageView) -> MessageOut:
    return MessageOut(
        id=message.id,
        direction=message.direction,
        sender=message.sender,
        author=message.author,
        kind=message.kind,
        body=mask_text(message.body),
        channel=message.channel,
        status=message.status,
        reason=mask_text(message.reason) if message.reason else None,
        price=message.price,
        send_after=message.send_after,
        created_at=message.created_at,
    )


def event_out(event: EventView) -> EventOut:
    return EventOut(
        id=event.id,
        kind=event.kind,
        reason=event.reason,
        detail=mask_text(event.detail),
        actor=event.actor,
        at=event.at,
    )


def _explained(check: SendCheck, tz: ZoneInfo) -> tuple[str | None, str | None]:
    if check.reason is None:
        return None, None
    local = check.opens_at.astimezone(tz) if check.opens_at else None
    explained = explain_refusal(check.reason, local, local.tzname() if local else None)
    return explained.message, explained.fix


def send_check_out(check: SendCheck, template: SendCheck, tz: ZoneInfo) -> SendCheckOut:
    message, fix = _explained(check, tz)
    template_message, _ = _explained(template, tz)
    return SendCheckOut(
        allowed=check.allowed,
        reason=check.reason,
        message=message,
        fix=fix,
        opens_at=check.opens_at,
        template_offered=check.template_offered,
        template_allowed=template.allowed,
        template_message=template_message,
    )


def readiness_out(report: Readiness) -> ReadinessOut:
    return ReadinessOut(
        status=report.status,
        checks=[CheckOut(id=c.id, label=c.label, status=c.status, detail=c.detail, fix=c.fix) for c in report.checks],
        checked_at=report.checked_at,
    )


def outcome_body(outcome: SendOutcome) -> dict[str, object]:
    """The JSON of a refused or failed send, in the shape of every other error with the reason spelled out."""
    return {
        "error": outcome.message or explain_refusal(outcome.reason or "unknown").message,
        "code": outcome.reason or outcome.status,
        "status": outcome.status,
        "fix": outcome.fix,
        "template_offered": outcome.template_offered,
        "retryable": outcome.retryable,
        "message_id": outcome.message_id,
    }

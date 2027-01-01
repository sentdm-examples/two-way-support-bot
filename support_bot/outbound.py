"""Every text that leaves the app goes through here, after the channel rules and limits have been applied."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, cast

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import Settings
from .db import Database, affected
from .errors import ApiError, explain_refusal, messenger_reason
from .messenger_types import (
    Channel,
    Messenger,
    MessengerError,
    OutboundTemplate,
    OutboundText,
)
from .models import Clock, Contact, Message, Thread, new_id, utcnow
from .phone import mask_phones_in, zone_for_phone
from .ratelimit import DbRateLimiter
from .threads import ThreadService, clean_staff
from .windows import ALLOWED, SendCheck, can_send_free_text, can_send_template

log = logging.getLogger("support_bot")

OutcomeStatus = Literal["sent", "held", "duplicate", "refused", "skipped", "failed", "unconfirmed", "conflict"]
Sender = Literal["bot", "person", "system"]

PENDING_LEASE = timedelta(seconds=60)
UNCONFIRMED_MAX_AGE = timedelta(hours=1)
MAX_KEY_PART = 64
MAX_REASON_CHARS = 300
MAX_LIMIT_KEY = 100
COMPLIANCE_AUTHOR = "compliance"

#: How far along a message is. A late webhook never moves a message backwards.
STATUS_RANK = {
    "pending": 0,
    "held": 0,
    "unconfirmed": 0,
    "queued": 1,
    "accepted": 1,
    "sent": 2,
    "failed": 3,
    "blocked": 3,
    "filtered": 3,
    "undelivered": 3,
    "expired": 3,
    "delivered": 4,
    "read": 5,
}
FAILED_STATUSES = frozenset({"failed", "blocked", "filtered", "undelivered", "expired"})


@dataclass(frozen=True)
class SendOutcome:
    """The result of a send. It never raises: a refusal or a failure is a value with a reason code and safe text."""

    status: OutcomeStatus
    reason: str | None = None
    message: str = ""
    fix: str | None = None
    message_id: str | None = None
    send_after: datetime | None = None
    #: True when free text is refused only because the WhatsApp window is closed, so a template can go instead.
    template_offered: bool = False
    #: True when sending the same request again is safe and may work.
    retryable: bool = False

    @property
    def ok(self) -> bool:
        """The text went out, is held for later, or was already handled."""
        return self.status in {"sent", "held", "duplicate"}


@dataclass(frozen=True)
class FlushResult:
    sent: int = 0
    cancelled: int = 0
    held_again: int = 0
    failed: int = 0


@dataclass(frozen=True)
class _Request:
    sender: Sender
    author: str | None
    kind: Literal["text", "template"]
    body: str
    key: str
    #: What the staff limiter counts instead of the author's name, for example a server issued staff id.
    limit_key: str | None = None

    @property
    def exempt(self) -> bool:
        """A reply to HELP: it goes out even to a contact who opted out, and during quiet hours."""
        return self.sender == "system" and self.author == COMPLIANCE_AUTHOR


@dataclass(frozen=True)
class _ContactState:
    phone: str
    opted_out: bool
    last_inbound_at: datetime | None


def _key_part(value: str) -> str:
    return value if len(value) <= MAX_KEY_PART else hashlib.sha256(value.encode()).hexdigest()


def _text_hash(kind: str, body: str) -> str:
    return hashlib.sha256(f"{kind}\0{body.strip()}".encode()).hexdigest()


def _limit_key(who: str) -> str:
    lowered = who.lower()
    return lowered if len(lowered) <= MAX_LIMIT_KEY else hashlib.sha256(lowered.encode()).hexdigest()


def _channel(value: str) -> Channel:
    return cast(Channel, value if value in {"sms", "whatsapp", "rcs"} else "unknown")


def _first_name(contact: Contact) -> str:
    return contact.name.split()[0] if contact.name and contact.name.split() else "there"


class OutboundService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        messenger: Messenger,
        threads: ThreadService,
        clock: Clock = utcnow,
        bot_limiter: DbRateLimiter | None = None,
        staff_limiter: DbRateLimiter | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.messenger = messenger
        self.threads = threads
        self.clock = clock
        self.bot_limiter = bot_limiter or DbRateLimiter(
            db, settings.bot_replies_per_contact_per_hour, 3600, clock, scope="bot:"
        )
        self.staff_limiter = staff_limiter or DbRateLimiter(
            db, settings.staff_sends_per_minute, 60, clock, scope="staff:"
        )
        # Caps that hold across every contact, so many numbers cannot be used to run up sending cost.
        self.contact_day_limiter = DbRateLimiter(
            db, settings.bot_replies_per_contact_per_day, 86400, clock, scope="botday:"
        )
        self.global_hour_limiter = DbRateLimiter(
            db, settings.max_bot_replies_per_hour, 3600, clock, scope="botall-hour:"
        )
        self.global_day_limiter = DbRateLimiter(db, settings.max_bot_replies_per_day, 86400, clock, scope="botall-day:")

    # ---- public sends ------------------------------------------------------------------------------------------

    def reply_as_bot(self, thread: Thread | str, text: str, *, inbound_message_id: str) -> SendOutcome:
        """An answer to one inbound text. A second call for the same inbound id sends nothing."""
        request = _Request("bot", None, "text", text, f"reply:{_key_part(inbound_message_id)}")
        return self._submit(thread, request)

    def send_notice(
        self, thread: Thread | str, text: str, *, inbound_message_id: str, compliance: bool = False
    ) -> SendOutcome:
        """A fixed notice from the system, such as the handoff notice. It goes out whatever state the thread is in.

        `compliance` marks the reply to HELP: it is sent even to a contact who opted out, and not held by quiet hours.
        """
        author = COMPLIANCE_AUTHOR if compliance else None
        request = _Request("system", author, "text", text, f"reply:{_key_part(inbound_message_id)}")
        return self._submit(thread, request)

    def reply_as_person(
        self,
        thread: Thread | str,
        staff: str,
        text: str,
        *,
        client_key: str | None = None,
        limit_key: str | None = None,
    ) -> SendOutcome:
        """Free text from a staff member who holds the thread. `client_key` makes a retry safe, see below.

        The same `client_key` after an `unconfirmed` outcome resends under the same idempotency key, so Sent drops
        a duplicate. After a definite failure the key is free again and the same `client_key` sends a new request.
        """
        try:
            author = clean_staff(staff)
        except ApiError:
            return self._outcome("refused", "not_assigned")
        key = f"staff:{self._thread_id(thread)}:{_key_part(client_key) if client_key else new_id()}"
        return self._submit(thread, _Request("person", author, "text", text, key, limit_key))

    def send_follow_up_template(
        self, thread: Thread | str, staff: str, *, client_key: str | None = None, limit_key: str | None = None
    ) -> SendOutcome:
        """The approved follow up template, for a contact whose WhatsApp window is closed or any time a person wants."""
        try:
            author = clean_staff(staff)
        except ApiError:
            return self._outcome("refused", "not_assigned")
        key = f"template:{self._thread_id(thread)}:{_key_part(client_key) if client_key else new_id()}"
        body = f"Template {self.settings.follow_up_template}"
        return self._submit(thread, _Request("person", author, "template", body, key, limit_key))

    # ---- shared pipeline ---------------------------------------------------------------------------------------

    @staticmethod
    def _thread_id(thread: Thread | str) -> str:
        return thread if isinstance(thread, str) else thread.id

    def _outcome(
        self,
        status: OutcomeStatus,
        reason: str | None = None,
        *,
        message_id: str | None = None,
        send_after: datetime | None = None,
        recipient_phone: str = "",
        template_offered: bool = False,
        retryable: bool = False,
    ) -> SendOutcome:
        local = send_after.astimezone(zone_for_phone(recipient_phone, self.settings.tz)) if send_after else None
        explained = explain_refusal(reason, local, local.tzname() if local else None) if reason else None
        if status == "sent":
            message = "The message was handed to Sent."
        elif status == "duplicate":
            message = "This message was already sent."
        else:
            message = explained.message if explained else ""
        return SendOutcome(
            status,
            reason,
            message,
            explained.fix if explained and status not in {"sent", "duplicate"} else None,
            message_id,
            send_after,
            template_offered,
            retryable,
        )

    def _submit(self, thread: Thread | str, request: _Request) -> SendOutcome:
        try:
            return self._submit_checked(self._thread_id(thread), request)
        except Exception as exc:
            # Never let a send problem reach the caller. The row, if one was written, is retried by `flush`.
            log.warning("A send failed with %s.", type(exc).__name__)
            return self._outcome("failed", "internal", retryable=True)

    def _gate(self, request: _Request, thread: Thread, contact: Contact) -> SendOutcome | None:
        if request.sender == "bot" and thread.state != "bot":
            return self._outcome("skipped", "not_bot_state")
        if request.sender != "person" and not self.settings.allows_number(contact.phone):
            return self._outcome("refused", "country_blocked")
        if request.sender == "person":
            if thread.state != "with_person":
                return self._outcome("refused", "not_with_person")
            if thread.assigned_to != request.author:
                return self._outcome("refused", "not_assigned")
        text = request.body.strip()
        if request.kind == "text":
            if not text:
                return self._outcome("refused", "empty")
            if len(text) > self.settings.max_message_chars:
                return self._outcome("refused", "too_long")
        return None

    def _check(self, request: _Request, contact: Contact, now: datetime) -> SendCheck:
        channel = contact.channel
        state = _ContactState(contact.phone, contact.opted_out and not request.exempt, contact.last_inbound_at)
        if request.kind == "template":
            return can_send_template(channel, state, now, self.settings)
        check = can_send_free_text(channel, state, now, self.settings)
        if request.exempt and check.reason == "quiet_hours":
            return ALLOWED
        return check

    def _submit_checked(self, thread_id: str, request: _Request) -> SendOutcome:
        now = self.clock()
        existing_id: str | None = None
        message_id: str | None = None
        held_until: datetime | None = None
        with self.db.session() as session:
            thread = session.get(Thread, thread_id, with_for_update=True)
            if thread is None:
                return self._outcome("refused", "thread_not_found")
            contact = session.get(Contact, thread.contact_id)
            assert contact is not None
            phone = contact.phone
            blocked = self._gate(request, thread, contact)
            if blocked is not None:
                return blocked
            request = replace(request, key=self._attempt_key(session, request.key))
            existing_id = session.scalar(select(Message.id).where(Message.idempotency_key == request.key))
            if existing_id is not None and request.sender == "person":
                stored = session.scalar(select(Message.text_hash).where(Message.id == existing_id))
                if stored is not None and stored != _text_hash(request.kind, request.body):
                    return self._outcome("conflict", "key_conflict", message_id=existing_id)
            if existing_id is None:
                result = self._store(session, thread, contact, request, now)
                if isinstance(result, SendOutcome):
                    return result
                row, held_until = result
                try:
                    session.commit()
                    message_id = row.id
                except IntegrityError:
                    # Another request with the same key won the race.
                    session.rollback()
                    existing_id = session.scalar(select(Message.id).where(Message.idempotency_key == request.key))
                    if existing_id is None:
                        raise
        if existing_id is not None:
            return self._existing(existing_id, phone)
        assert message_id is not None
        if held_until:
            return self._outcome(
                "held", "quiet_hours", message_id=message_id, send_after=held_until, recipient_phone=phone
            )
        return self._dispatch(message_id)

    def _store(
        self, session: Session, thread: Thread, contact: Contact, request: _Request, now: datetime
    ) -> SendOutcome | tuple[Message, datetime | None]:
        """Apply the channel rules and limits, then add the message row. A refusal is returned as an outcome."""
        actor = request.author or request.sender
        check = self._check(request, contact, now)
        held_until: datetime | None = None
        if not check.allowed:
            if check.reason != "quiet_hours":
                reason = check.reason or "unknown"
                self.threads.add_event(
                    session,
                    thread.id,
                    "send_refused",
                    reason=reason,
                    detail=self._outcome("refused", reason).message,
                    actor=actor,
                )
                session.commit()
                return self._outcome("refused", reason, template_offered=check.template_offered)
            held_until = check.opens_at
        refused = self._consume(session, request, contact)
        if refused is not None:
            self.threads.add_event(
                session,
                thread.id,
                "send_refused",
                reason=refused,
                detail=self._outcome("refused", refused).message,
                actor=actor,
            )
            session.commit()
            return self._outcome("refused", refused, retryable=True)
        row = Message(
            id=new_id(),
            thread_id=thread.id,
            direction="out",
            sender=request.sender,
            author=request.author,
            kind=request.kind,
            body=request.body.strip(),
            text_hash=_text_hash(request.kind, request.body),
            channel=contact.channel,
            status="held" if held_until else "pending",
            idempotency_key=request.key,
            send_after=held_until,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        thread.last_message_at = now
        if held_until:
            local = held_until.astimezone(zone_for_phone(contact.phone, self.settings.tz))
            self.threads.add_event(
                session,
                thread.id,
                "held",
                reason="quiet_hours",
                detail=f"Quiet hours. The text goes out at {local:%H:%M} {local.tzname()}.",
                actor=actor,
            )
        return row, held_until

    def _consume(self, session: Session, request: _Request, contact: Contact) -> str | None:
        """Count one send against every limit that applies. Returns the reason code of the first limit that is full.

        The counts are made in one savepoint, so a refusal at one limit leaves the others untouched.
        """
        if request.sender == "person":
            key = f"staff:{_limit_key(request.limit_key or request.author or '')}"
            return None if self.staff_limiter.allow(key, session) else "rate_limited"
        steps = (
            (self.bot_limiter, f"bot:{contact.id}", "rate_limited"),
            (self.contact_day_limiter, f"botday:{contact.id}", "daily_limit"),
            (self.global_hour_limiter, "botall-hour:all", "global_limit"),
            (self.global_day_limiter, "botall-day:all", "global_limit"),
        )
        savepoint = session.begin_nested()
        for limiter, key, reason in steps:
            if not limiter.allow(key, session):
                savepoint.rollback()
                return reason
        savepoint.commit()
        return None

    @staticmethod
    def _attempt_key(session: Session, base: str) -> str:
        """The key for the next try of a request. A definite failure retires its key, so the retry gets a new one."""
        retired = or_(
            Message.idempotency_key.startswith(f"{base}:failed:", autoescape=True),
            and_(
                Message.idempotency_key.startswith(f"{base}:r", autoescape=True),
                Message.idempotency_key.contains(":failed:"),
            ),
        )
        failures = session.scalar(select(func.count()).select_from(Message).where(retired)) or 0
        return f"{base}:r{failures}" if failures else base

    def _existing(self, message_id: str, phone: str) -> SendOutcome:
        """The request was seen before. Resend only when the earlier try is unconfirmed, never a second copy."""
        with self.db.session() as session:
            row = session.get(Message, message_id)
            assert row is not None
            status, send_after, reason = row.status, row.send_after, row.reason
            stale = self.clock() - row.updated_at > PENDING_LEASE
        if status == "unconfirmed" or (status == "pending" and stale):
            return self._retry(message_id)
        if status == "held":
            return self._outcome(
                "held", "quiet_hours", message_id=message_id, send_after=send_after, recipient_phone=phone
            )
        if status == "cancelled":
            return self._outcome("refused", reason or "unknown", message_id=message_id)
        return self._outcome("duplicate", message_id=message_id)

    def _blocker(
        self, row: Message, thread: Thread, contact: Contact, now: datetime
    ) -> tuple[str, datetime | None] | None:
        """Why a stored message may no longer go out: the checks of a first send, run again. None means it may."""
        request = _Request(
            cast(Sender, row.sender), row.author, cast(Literal["text", "template"], row.kind), row.body, ""
        )
        if contact.opted_out and not request.exempt:
            return "opted_out", None
        if row.sender == "bot" and thread.state != "bot":
            return "not_bot_state", None
        if row.sender == "person" and (thread.state != "with_person" or thread.assigned_to != row.author):
            return "not_assigned", None
        if row.sender != "person" and not self.settings.allows_number(contact.phone):
            return "country_blocked", None
        check = self._check(request, contact, now)
        if not check.allowed:
            return check.reason or "unknown", check.opens_at
        return None

    def _retry(self, message_id: str) -> SendOutcome:
        """Send a stored message again under its own key, after the same checks a first send passes.

        A message that fails them is cancelled with a timeline event and keeps its key, so it can never be sent later
        by another retry. Cancelling is safe: an unconfirmed message that did reach Sent is not touched.
        """
        now = self.clock()
        with self.db.session() as session:
            row = session.get(Message, message_id)
            assert row is not None
            thread = session.get(Thread, row.thread_id)
            contact = session.get(Contact, thread.contact_id) if thread else None
            assert thread is not None
            assert contact is not None
            if row.status not in {"unconfirmed", "pending"}:
                return self._outcome("duplicate", message_id=message_id)
            blocked = self._blocker(row, thread, contact, now)
            if blocked is not None:
                reason = blocked[0]
                row.status, row.reason, row.updated_at = "cancelled", reason, now
                self.threads.add_event(
                    session,
                    thread.id,
                    "retry_cancelled",
                    reason=reason,
                    detail="A text Sent had not confirmed was not sent again, because the rules no longer allow it.",
                    actor="system",
                )
                session.commit()
                outcome = self._outcome(
                    "skipped" if reason == "not_bot_state" else "refused", reason, message_id=message_id
                )
                if reason == "quiet_hours":
                    return replace(outcome, message="Quiet hours began, so the unconfirmed text was not sent again.")
                return outcome
        return self._dispatch(message_id)

    def _dispatch(self, message_id: str) -> SendOutcome:
        """Hand one stored message to Sent and record what happened. No database session is open during the call."""
        with self.db.session() as session:
            row = session.get(Message, message_id)
            assert row is not None
            thread = session.get(Thread, row.thread_id)
            assert thread is not None
            contact = session.get(Contact, thread.contact_id)
            assert contact is not None
            key = row.idempotency_key
            body, kind, channel, phone = row.body, row.kind, _channel(contact.channel), contact.phone
            customer = _first_name(contact)
            contact_id = contact.id
            account_id = thread.sent_account_id
        if key is None:
            return self._outcome("failed", "internal")
        try:
            if kind == "template":
                parameters = {"customer_name": customer, "business_name": self.settings.business_name}
                accepted = self.messenger.send_template(
                    OutboundTemplate(phone, self.settings.follow_up_template, parameters, key, channel, account_id)
                )
            else:
                accepted = self.messenger.send_text(OutboundText(phone, body, key, channel, account_id))
        except MessengerError as exc:
            return self._failed(
                message_id, contact_id, exc.kind, messenger_reason(exc), exc.code, str(exc), exc.ambiguous
            )
        except Exception as exc:
            log.warning("A send raised %s.", type(exc).__name__)
            return self._failed(message_id, contact_id, "unknown", "unconfirmed", None, type(exc).__name__, True)
        now = self.clock()
        with self.db.session() as session:
            session.execute(
                update(Message)
                .where(Message.id == message_id)
                .values(status="queued", sent_message_id=accepted.message_id, reason=None, updated_at=now)
            )
            session.commit()
        return self._outcome("sent", message_id=message_id)

    def _failed(
        self, message_id: str, contact_id: str, kind: str, reason: str, code: str | None, text: str, ambiguous: bool
    ) -> SendOutcome:
        now = self.clock()
        detail = mask_phones_in(f"{code + ': ' if code else ''}{text}")[:MAX_REASON_CHARS]
        with self.db.session() as session:
            row = session.get(Message, message_id)
            assert row is not None
            if ambiguous:
                # Keep the idempotency key: a retry must reuse it, or Sent could deliver the text twice.
                row.status, row.reason, row.updated_at = "unconfirmed", detail, now
                self.threads.add_event(
                    session,
                    row.thread_id,
                    "send_unconfirmed",
                    reason="unconfirmed",
                    detail="Sent did not confirm the text.",
                    actor=row.author or row.sender,
                )
            else:
                # A definite refusal: nothing was sent. The key is retired and a retry gets a fresh one.
                row.status, row.reason, row.updated_at = "failed", detail, now
                row.idempotency_key = f"{row.idempotency_key}:failed:{row.id}"
                self.threads.add_event(
                    session, row.thread_id, "send_failed", reason=reason, detail=detail, actor=row.author or row.sender
                )
            session.commit()
        if ambiguous:
            return self._outcome("unconfirmed", "unconfirmed", message_id=message_id, retryable=True)
        if kind == "opted_out":
            self.threads.set_opted_out(contact_id, True, source="sent")
        return self._outcome(
            "failed",
            reason,
            message_id=message_id,
            template_offered=kind == "window_closed",
            retryable=kind in {"rate_limit", "unavailable", "unknown"},
        )

    # ---- later work --------------------------------------------------------------------------------------------

    def flush(self, limit: int = 50) -> FlushResult:
        """Send held texts whose quiet hours have ended and retry unconfirmed ones. Run it on a timer or a cron call."""
        now = self.clock()
        sent = cancelled = held_again = failed = 0
        with self.db.session() as session:
            due = list(
                session.scalars(
                    select(Message.id)
                    .where(Message.status == "held", Message.send_after <= now)
                    .order_by(Message.send_after, Message.id)
                    .limit(limit)
                )
            )
            retry = list(
                session.scalars(
                    select(Message.id)
                    .where(
                        Message.direction == "out",
                        Message.status.in_(["unconfirmed", "pending"]),
                        Message.updated_at < now - PENDING_LEASE,
                        Message.updated_at > now - UNCONFIRMED_MAX_AGE,
                    )
                    .order_by(Message.updated_at, Message.id)
                    .limit(limit)
                )
            )
        for message_id in due:
            outcome = self._release_held(message_id)
            sent, cancelled, held_again, failed = (
                sent + (outcome == "sent"),
                cancelled + (outcome == "cancelled"),
                held_again + (outcome == "held"),
                failed + (outcome == "failed"),
            )
        for message_id in retry:
            result = self._retry(message_id)
            sent = sent + (result.status == "sent")
            failed = failed + (result.status == "failed")
            cancelled = cancelled + (result.status in {"refused", "skipped"})
        return FlushResult(sent, cancelled, held_again, failed)

    def _release_held(self, message_id: str) -> Literal["sent", "cancelled", "held", "failed"]:
        now = self.clock()
        with self.db.session() as session:
            claimed = session.execute(
                update(Message)
                .where(Message.id == message_id, Message.status == "held")
                .values(status="pending", updated_at=now)
            )
            if affected(claimed) != 1:
                session.rollback()
                return "cancelled"
            row = session.get(Message, message_id)
            assert row is not None
            thread = session.get(Thread, row.thread_id)
            assert thread is not None
            contact = session.get(Contact, thread.contact_id)
            assert contact is not None
            blocked = self._blocker(row, thread, contact, now)
            if blocked is not None:
                reason, opens_at = blocked
                if reason == "quiet_hours" and opens_at is not None:
                    row.status, row.send_after = "held", opens_at
                    session.commit()
                    return "held"
                row.status, row.reason, row.idempotency_key = "cancelled", reason, None
                self.threads.add_event(
                    session,
                    thread.id,
                    "held_cancelled",
                    reason=reason,
                    detail="A held text was dropped because the thread or the contact changed.",
                    actor="system",
                )
                session.commit()
                return "cancelled"
            session.commit()
        outcome = self._dispatch(message_id)
        return "sent" if outcome.status == "sent" else "failed"

    def apply_status(
        self,
        sent_message_id: str,
        status: str,
        *,
        price: float | None = None,
        reason: str | None = None,
    ) -> Message | None:
        """Record a delivery status from Sent. A status never moves a message backwards. Unknown ids return None."""
        new = status.strip().lower()
        with self.db.session() as session:
            row = session.scalar(select(Message).where(Message.sent_message_id == sent_message_id))
            if row is None:
                return None
            if price is not None:
                row.price = price
            if STATUS_RANK.get(new, 2) > STATUS_RANK.get(row.status, 0):
                row.status = new
                row.updated_at = self.clock()
                if reason:
                    row.reason = mask_phones_in(reason)[:MAX_REASON_CHARS]
                if new in FAILED_STATUSES:
                    self.threads.add_event(
                        session,
                        row.thread_id,
                        "delivery_failed",
                        reason=new,
                        detail=row.reason or "Sent could not deliver the text.",
                        actor="sent",
                    )
            session.commit()
            return row

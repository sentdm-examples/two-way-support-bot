"""Threads: the state machine, the timeline, inbound recording with deduplication, and the views the console reads."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from .config import Settings
from .db import Database, affected
from .errors import ApiError
from .models import Clock, Contact, Message, Thread, ThreadEvent, new_id, utcnow
from .phone import mask_phone
from .ratelimit import DbCounter
from .windows import SendCheck, can_send_free_text, whatsapp_window_closes_at

Actor = Literal["bot", "customer", "staff", "system"]
ThreadState = Literal["bot", "waiting", "with_person", "closed"]

#: Every allowed move and who may make it. Anything else is refused.
TRANSITIONS: dict[tuple[str, str], frozenset[Actor]] = {
    ("bot", "waiting"): frozenset({"bot", "customer"}),
    ("bot", "with_person"): frozenset({"staff"}),
    ("waiting", "with_person"): frozenset({"staff"}),
    ("waiting", "bot"): frozenset({"staff"}),
    ("with_person", "bot"): frozenset({"staff"}),
    ("bot", "closed"): frozenset({"staff"}),
    ("waiting", "closed"): frozenset({"staff"}),
    ("with_person", "closed"): frozenset({"staff"}),
    ("closed", "bot"): frozenset({"customer"}),
}

INBOUND_LEASE_SECONDS = 60
MAX_NOTE_CHARS = 500
MAX_STAFF_CHARS = 60
PREVIEW_CHARS = 80
DETAIL_PAGE = 100
MAX_DETAIL_PAGE = 500


class ThreadConflict(ApiError):
    """The thread is not in a state that allows the move. Another person may have changed it first."""

    def __init__(self, message: str, code: str = "thread_state", current: str | None = None) -> None:
        super().__init__(409, message, code)
        self.current = current


def clean_staff(name: str) -> str:
    cleaned = " ".join(name.split())[:MAX_STAFF_CHARS]
    if not cleaned:
        raise ApiError(400, "A staff name is required.", "staff_required")
    return cleaned


@dataclass(frozen=True)
class Inbound:
    message_id: str  # Sent's id, the dedupe key
    phone: str  # E.164
    body: str
    channel: str
    received_at: datetime
    name: str | None = None
    #: The Sent account the text arrived on: the organization, or the sender profile Sent routed the contact to.
    account_id: str | None = None


@dataclass(frozen=True)
class InboundRecord:
    contact: Contact
    thread: Thread
    #: None only when the text was dropped by the per contact inbound limit.
    message: Message | None
    #: True when this message id was recorded before.
    duplicate: bool
    #: True when this call owns the processing: a new message, or a duplicate whose earlier attempt went stale.
    claimed: bool
    reopened: bool = False
    #: True when the contact sent more texts this hour than MAX_INBOUND_PER_CONTACT_PER_HOUR allows. Nothing is stored.
    dropped: bool = False


@dataclass(frozen=True)
class MessageView:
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


@dataclass(frozen=True)
class EventView:
    id: int
    kind: str
    reason: str | None
    detail: str
    actor: str
    at: datetime


@dataclass(frozen=True)
class ThreadSummary:
    id: str
    state: str
    name: str | None
    phone: str  # masked
    channel: str
    assigned_to: str | None
    misses: int
    handoff_reason: str | None
    opted_out: bool
    state_changed_at: datetime
    last_message_at: datetime
    last_direction: str | None
    preview: str


@dataclass(frozen=True)
class ThreadDetail:
    thread: ThreadSummary
    messages: list[MessageView]
    events: list[EventView]
    closed_note: str | None
    #: What a free text reply would meet right now: an opt out, a closed WhatsApp window or quiet hours.
    send_check: SendCheck
    whatsapp_window_closes_at: datetime | None
    #: True when messages older than the first one returned exist. Pass `oldest_message_id` as `before` to get them.
    has_more_messages: bool = False
    #: True when events older than the first one returned exist.
    has_more_events: bool = False
    oldest_message_id: str | None = None
    newest_message_id: str | None = None


def _preview(body: str) -> str:
    flat = " ".join(body.split())
    return flat if len(flat) <= PREVIEW_CHARS else flat[: PREVIEW_CHARS - 3] + "..."


class ThreadService:
    def __init__(self, db: Database, settings: Settings, clock: Clock = utcnow) -> None:
        self.db = db
        self.settings = settings
        self.clock = clock
        self.counter = DbCounter(db, clock)

    # ---- timeline ----------------------------------------------------------------------------------------------

    def add_event(
        self,
        session: Session,
        thread_id: str,
        kind: str,
        *,
        reason: str | None = None,
        detail: str = "",
        actor: str = "system",
    ) -> None:
        session.add(
            ThreadEvent(thread_id=thread_id, kind=kind, reason=reason, detail=detail, actor=actor, at=self.clock())
        )

    def log(
        self, thread_id: str, kind: str, *, reason: str | None = None, detail: str = "", actor: str = "system"
    ) -> None:
        with self.db.session() as session:
            self.add_event(session, thread_id, kind, reason=reason, detail=detail, actor=actor)
            session.commit()

    # ---- state machine -----------------------------------------------------------------------------------------

    def _move(
        self,
        session: Session,
        thread_id: str,
        target: ThreadState,
        actor: Actor,
        actor_name: str,
        *,
        kind: str,
        expected: Collection[str] | None = None,
        reason: str | None = None,
        detail: str = "",
        assigned_to: str | None = None,
        assignee_only: str | None = None,
        reset_misses: bool = False,
        note: str | None = None,
    ) -> bool:
        """One atomic move. The UPDATE names the states it may start from, so only one of two racers can win."""
        starts = [
            start
            for (start, end), actors in TRANSITIONS.items()
            if end == target and actor in actors and (expected is None or start in expected)
        ]
        if not starts:
            raise ThreadConflict(f"A {actor} cannot move a thread to {target}.", "not_allowed")
        condition: ColumnElement[bool] = Thread.state.in_(starts)
        if assignee_only is not None:
            # A thread a person holds can be moved on only by that person. The other states have no owner.
            condition = or_(
                and_(Thread.state == "with_person", Thread.assigned_to == assignee_only),
                and_(Thread.state.in_([start for start in starts if start != "with_person"])),
            )
        now = self.clock()
        values: dict[str, object] = {"state": target, "state_changed_at": now, "assigned_to": assigned_to}
        if reason is not None and target == "waiting":
            values["handoff_reason"] = reason
        if target == "bot":
            values["handoff_reason"] = None
        if reset_misses:
            values["misses"] = 0
        if note is not None:
            values["closed_note"] = note
        moved = affected(session.execute(update(Thread).where(Thread.id == thread_id, condition).values(**values))) == 1
        if moved:
            self.add_event(session, thread_id, kind, reason=reason, detail=detail, actor=actor_name)
        return moved

    def _refuse(self, session: Session, thread_id: str, action: str) -> ThreadConflict | ApiError:
        current = session.scalar(select(Thread.state).where(Thread.id == thread_id))
        if current is None:
            return ApiError(404, "That thread does not exist.", "thread_not_found")
        return ThreadConflict(f"The thread is {current.replace('_', ' ')}, so it cannot be {action}.", current=current)

    def _run(
        self,
        thread_id: str,
        target: ThreadState,
        actor: Actor,
        actor_name: str,
        action: str,
        **options: Any,
    ) -> Thread:
        with self.db.session() as session:
            if not self._move(session, thread_id, target, actor, actor_name, **options):
                raise self._refuse(session, thread_id, action)
            session.commit()
            thread = session.get(Thread, thread_id)
            assert thread is not None
            return thread

    def handoff(self, thread_id: str, reason: str, detail: str, *, actor: Literal["bot", "customer"] = "bot") -> Thread:
        """Move a bot thread to `waiting` and write why. Raises ThreadConflict when the bot no longer holds it."""
        return self._run(
            thread_id,
            "waiting",
            actor,
            actor,
            "handed off",
            kind="handoff",
            expected={"bot"},
            reason=reason,
            detail=detail,
        )

    def take(self, thread_id: str, staff: str) -> Thread:
        """A staff member takes a thread. Two staff cannot both succeed: the loser gets ThreadConflict."""
        staff = clean_staff(staff)
        return self._run(
            thread_id,
            "with_person",
            "staff",
            staff,
            "taken",
            kind="taken",
            expected={"bot", "waiting"},
            assigned_to=staff,
            detail=f"{staff} took the thread.",
        )

    def release(self, thread_id: str, staff: str) -> Thread:
        """Hand a thread back to the bot. A thread a person holds is released by that person only."""
        staff = clean_staff(staff)
        return self._run(
            thread_id,
            "bot",
            "staff",
            staff,
            "released",
            kind="released",
            expected={"with_person", "waiting"},
            assignee_only=staff,
            reset_misses=True,
            detail=f"{staff} handed the thread back to the bot.",
        )

    def close(self, thread_id: str, staff: str, note: str = "") -> Thread:
        staff = clean_staff(staff)
        cleaned = " ".join(note.split())[:MAX_NOTE_CHARS]
        return self._run(
            thread_id,
            "closed",
            "staff",
            staff,
            "closed",
            kind="closed",
            expected={"bot", "waiting", "with_person"},
            assignee_only=staff,
            note=cleaned,
            detail=cleaned or f"{staff} closed the thread.",
        )

    def record_miss(self, thread_id: str, message_id: str | None = None) -> int | None:
        """Count one reply that did not help. Returns the new total, or None when the bot no longer holds the thread.

        With the `message_id` of the inbound text, the miss is counted once however often the text is processed.
        """
        with self.db.session() as session:
            if message_id is not None:
                first = update(Message).where(Message.id == message_id, Message.miss_counted.is_(False))
                if affected(session.execute(first.values(miss_counted=True))) != 1:
                    total = session.scalar(select(Thread.misses).where(Thread.id == thread_id))
                    session.commit()
                    return total
            counted = session.execute(
                update(Thread).where(Thread.id == thread_id, Thread.state == "bot").values(misses=Thread.misses + 1)
            )
            total = (
                session.scalar(select(Thread.misses).where(Thread.id == thread_id)) if affected(counted) == 1 else None
            )
            session.commit()
            return total

    def reset_misses(self, thread_id: str) -> None:
        with self.db.session() as session:
            session.execute(update(Thread).where(Thread.id == thread_id, Thread.misses > 0).values(misses=0))
            session.commit()

    # ---- contacts and opt outs ---------------------------------------------------------------------------------

    def get_thread(self, thread_id: str) -> Thread | None:
        with self.db.session() as session:
            return session.get(Thread, thread_id)

    def get_contact(self, contact_id: str) -> Contact | None:
        with self.db.session() as session:
            return session.get(Contact, contact_id)

    def contact_by_phone(self, phone: str) -> Contact | None:
        with self.db.session() as session:
            return session.scalar(select(Contact).where(Contact.phone == phone))

    def set_opted_out(self, contact_id: str, opted_out: bool, *, source: str) -> bool:
        """Set the opt out flag and write it to the thread timeline. Returns True when the flag changed."""
        with self.db.session() as session:
            flip = update(Contact).where(Contact.id == contact_id, Contact.opted_out != opted_out)
            changed = affected(session.execute(flip.values(opted_out=opted_out))) == 1
            if changed:
                thread_id = session.scalar(select(Thread.id).where(Thread.contact_id == contact_id))
                if thread_id is not None:
                    kind = "opted_out" if opted_out else "opted_in"
                    self.add_event(session, thread_id, kind, detail=f"Source: {source}.", actor=source)
            session.commit()
            return changed

    def set_opted_out_by_phone(self, phone: str, opted_out: bool, *, source: str) -> bool:
        """Apply an opt out or opt in that Sent reports for a number. An unknown number creates its contact."""
        with self.db.session() as session:
            contact = self._contact(session, phone, None)
            session.commit()
        return self.set_opted_out(contact.id, opted_out, source=source)

    # ---- inbound -----------------------------------------------------------------------------------------------

    def _contact(self, session: Session, phone: str, name: str | None) -> Contact:
        existing = session.scalar(select(Contact).where(Contact.phone == phone))
        if existing is not None:
            return existing
        try:
            with session.begin_nested():
                contact = Contact(id=new_id(), phone=phone, name=name, created_at=self.clock())
                session.add(contact)
            return contact
        except IntegrityError:
            found = session.scalar(select(Contact).where(Contact.phone == phone))
            assert found is not None
            return found

    def _thread(self, session: Session, contact: Contact) -> Thread:
        existing = session.scalar(select(Thread).where(Thread.contact_id == contact.id))
        if existing is not None:
            return existing
        now = self.clock()
        try:
            with session.begin_nested():
                thread = Thread(
                    id=new_id(),
                    contact_id=contact.id,
                    state="bot",
                    opened_at=now,
                    state_changed_at=now,
                    last_message_at=now,
                )
                session.add(thread)
            self.add_event(session, thread.id, "opened", detail="The customer wrote in.", actor="customer")
            return thread
        except IntegrityError:
            found = session.scalar(select(Thread).where(Thread.contact_id == contact.id))
            assert found is not None
            return found

    def _claim_stale(self, session: Session, message_id: str) -> bool:
        now = self.clock()
        stale = now - timedelta(seconds=INBOUND_LEASE_SECONDS)
        claimed = session.execute(
            update(Message)
            .where(
                Message.id == message_id,
                Message.processed_at.is_(None),
                or_(Message.claimed_at.is_(None), Message.claimed_at < stale),
            )
            .values(claimed_at=now)
        )
        return affected(claimed) == 1

    def _duplicate(self, inbound_id: str) -> InboundRecord:
        with self.db.session() as session:
            message = session.scalar(select(Message).where(Message.inbound_message_id == inbound_id))
            assert message is not None
            claimed = self._claim_stale(session, message.id)
            session.commit()
            thread = session.get(Thread, message.thread_id)
            assert thread is not None
            contact = session.get(Contact, thread.contact_id)
            assert contact is not None
            return InboundRecord(contact, thread, message, duplicate=True, claimed=claimed)

    def record_inbound(self, inbound: Inbound) -> InboundRecord:
        """Store a customer text once. A repeated Sent message id returns the first record with `duplicate` set.

        The contact and thread are created or updated in the same transaction as the message, so a duplicate
        changes nothing. A closed thread reopens to the bot. The caller must call `finish_inbound` when done.
        """
        now = self.clock()
        received = min(inbound.received_at, now)
        with self.db.session() as session:
            if session.scalar(select(Message.id).where(Message.inbound_message_id == inbound.message_id)) is not None:
                session.rollback()
                return self._duplicate(inbound.message_id)
            contact = self._contact(session, inbound.phone, inbound.name)
            newest = contact.last_inbound_at is None or received >= contact.last_inbound_at
            if newest:
                contact.last_inbound_at = received
                contact.channel = inbound.channel
            if inbound.name and not contact.name:
                contact.name = inbound.name[:80]
            thread = self._thread(session, contact)
            if newest and inbound.account_id:
                thread.sent_account_id = inbound.account_id
            if self._throttled(session, contact, thread):
                session.commit()
                return InboundRecord(contact, thread, None, duplicate=False, claimed=False, dropped=True)
            reopened = False
            if thread.state == "closed":
                reopened = self._move(
                    session,
                    thread.id,
                    "bot",
                    "customer",
                    "customer",
                    kind="reopened",
                    reset_misses=True,
                    expected={"closed"},
                    detail="The customer wrote again after the thread was closed.",
                )
                session.refresh(thread)
            message = Message(
                id=new_id(),
                thread_id=thread.id,
                direction="in",
                sender="customer",
                body=inbound.body,
                channel=inbound.channel,
                status="received",
                inbound_message_id=inbound.message_id,
                claimed_at=now,
                created_at=received,
                updated_at=now,
            )
            session.add(message)
            thread.last_message_at = max(thread.last_message_at, received)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return self._duplicate(inbound.message_id)
            return InboundRecord(contact, thread, message, duplicate=False, claimed=True, reopened=reopened)

    def _throttled(self, session: Session, contact: Contact, thread: Thread) -> bool:
        """Count one inbound text for the contact. True when this hour's limit is used up, and the text is not kept."""
        limit = self.settings.max_inbound_per_contact_per_hour
        if self.counter.add(f"inbound:{contact.id}", 3600, session) <= limit:
            return False
        if self.counter.add(f"inbound_note:{contact.id}", 3600, session) == 1:
            self.add_event(
                session,
                thread.id,
                "inbound_dropped",
                reason="inbound_limit",
                detail=f"More than {limit} texts in an hour. Further texts this hour are dropped.",
                actor="system",
            )
        return True

    def release_inbound(self, message_id: str) -> None:
        """Give up the claim on an inbound text after a failure, so the next delivery of it is handled at once."""
        with self.db.session() as session:
            released = update(Message).where(Message.id == message_id, Message.processed_at.is_(None))
            session.execute(released.values(claimed_at=None))
            session.commit()

    def finish_inbound(self, message_id: str) -> None:
        """Mark an inbound text as fully handled, so a later repeat of it does nothing."""
        with self.db.session() as session:
            session.execute(update(Message).where(Message.id == message_id).values(processed_at=self.clock()))
            session.commit()

    # ---- views -------------------------------------------------------------------------------------------------

    def _summary(self, session: Session, thread: Thread, contact: Contact) -> ThreadSummary:
        last = session.execute(
            select(Message.direction, Message.body)
            .where(Message.thread_id == thread.id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(1)
        ).first()
        return ThreadSummary(
            id=thread.id,
            state=thread.state,
            name=contact.name,
            phone=mask_phone(contact.phone),
            channel=contact.channel,
            assigned_to=thread.assigned_to,
            misses=thread.misses,
            handoff_reason=thread.handoff_reason,
            opted_out=contact.opted_out,
            state_changed_at=thread.state_changed_at,
            last_message_at=thread.last_message_at,
            last_direction=last[0] if last else None,
            preview=_preview(last[1]) if last else "",
        )

    def list_threads(
        self, state: str | None = None, *, limit: int = 50, offset: int = 0, oldest_first: bool = False
    ) -> list[ThreadSummary]:
        """Threads newest activity first, or longest in their state first with `oldest_first`. Phones are masked."""
        query = select(Thread, Contact).join(Contact, Contact.id == Thread.contact_id)
        if state is not None:
            query = query.where(Thread.state == state)
        order = (
            (Thread.state_changed_at.asc(), Thread.id.asc())
            if oldest_first
            else (Thread.last_message_at.desc(), Thread.id.desc())
        )
        query = query.order_by(*order).limit(max(1, min(limit, 200))).offset(offset)
        with self.db.session() as session:
            return [self._summary(session, thread, contact) for thread, contact in session.execute(query).all()]

    def counts(self) -> dict[str, int]:
        counts = {"bot": 0, "waiting": 0, "with_person": 0, "closed": 0}
        with self.db.session() as session:
            for state, total in session.execute(select(Thread.state, func.count()).group_by(Thread.state)).all():
                counts[state] = total
        return counts

    def _message_view(self, m: Message) -> MessageView:
        return MessageView(
            m.id, m.direction, m.sender, m.author, m.kind, m.body, m.channel, m.status, m.reason, m.price,
            m.send_after, m.created_at,
        )  # fmt: skip

    @staticmethod
    def _cursor(session: Session, thread_id: str, message_id: str) -> Message:
        cursor = session.get(Message, message_id)
        if cursor is None or cursor.thread_id != thread_id:
            raise ApiError(400, "That message cursor does not belong to this thread.", "invalid_cursor")
        return cursor

    def detail(self, thread_id: str, before: str | None = None, limit: int = DETAIL_PAGE) -> ThreadDetail:
        """One page of a thread: the newest `limit` messages and events, oldest first.

        With `before` (a message id, normally `oldest_message_id` of the previous page) the page ends just before
        that message, and the events are those up to the time of that message. `has_more_messages` and
        `has_more_events` say whether older rows exist. `limit` is clamped to 1 to 500.
        """
        size = max(1, min(limit, MAX_DETAIL_PAGE))
        with self.db.session() as session:
            row = session.execute(
                select(Thread, Contact).join(Contact, Contact.id == Thread.contact_id).where(Thread.id == thread_id)
            ).first()
            if row is None:
                raise ApiError(404, "That thread does not exist.", "thread_not_found")
            thread, contact = row
            message_query = select(Message).where(Message.thread_id == thread_id)
            event_query = select(ThreadEvent).where(ThreadEvent.thread_id == thread_id)
            if before is not None:
                cursor = self._cursor(session, thread_id, before)
                message_query = message_query.where(
                    or_(
                        Message.created_at < cursor.created_at,
                        and_(Message.created_at == cursor.created_at, Message.id < cursor.id),
                    )
                )
                event_query = event_query.where(ThreadEvent.at <= cursor.created_at)
            found = session.scalars(
                message_query.order_by(Message.created_at.desc(), Message.id.desc()).limit(size + 1)
            ).all()
            found_events = session.scalars(
                event_query.order_by(ThreadEvent.at.desc(), ThreadEvent.id.desc()).limit(size + 1)
            ).all()
            summary = self._summary(session, thread, contact)
        messages = list(reversed(found[:size]))
        events = list(reversed(found_events[:size]))
        closes = whatsapp_window_closes_at(contact.last_inbound_at) if contact.channel == "whatsapp" else None
        return ThreadDetail(
            thread=summary,
            messages=[self._message_view(m) for m in messages],
            events=[EventView(e.id, e.kind, e.reason, e.detail, e.actor, e.at) for e in events],
            closed_note=thread.closed_note,
            send_check=can_send_free_text(contact.channel, contact, self.clock(), self.settings),
            whatsapp_window_closes_at=closes,
            has_more_messages=len(found) > size,
            has_more_events=len(found_events) > size,
            oldest_message_id=messages[0].id if messages else None,
            newest_message_id=messages[-1].id if messages else None,
        )

    def messages_after(self, thread_id: str, message_id: str | None, limit: int = MAX_DETAIL_PAGE) -> list[MessageView]:
        """Messages newer than `message_id`, oldest first, for polling. With None, the newest `limit` messages."""
        size = max(1, min(limit, MAX_DETAIL_PAGE))
        with self.db.session() as session:
            if session.get(Thread, thread_id) is None:
                raise ApiError(404, "That thread does not exist.", "thread_not_found")
            query = select(Message).where(Message.thread_id == thread_id)
            if message_id is None:
                found = list(
                    reversed(
                        session.scalars(query.order_by(Message.created_at.desc(), Message.id.desc()).limit(size)).all()
                    )
                )
            else:
                cursor = self._cursor(session, thread_id, message_id)
                newer = or_(
                    Message.created_at > cursor.created_at,
                    and_(Message.created_at == cursor.created_at, Message.id > cursor.id),
                )
                found = list(session.scalars(query.where(newer).order_by(Message.created_at, Message.id).limit(size)))
            return [self._message_view(m) for m in found]

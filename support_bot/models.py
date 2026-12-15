"""Tables. Times are stored as naive UTC and read back as aware UTC."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

Clock = Callable[[], datetime]

THREAD_STATES = ("bot", "waiting", "with_person", "closed")
DIRECTIONS = ("in", "out")
SENDERS = ("customer", "bot", "person", "system")


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    """A 32 character id that sorts by creation time, so rows with equal timestamps keep their order."""
    return f"{time.time_ns():016x}{uuid.uuid4().hex[:16]}"


class UtcDateTime(TypeDecorator[datetime]):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetimes are not stored, pass an aware one")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class Contact(Base):
    __tablename__ = "contacts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    phone: Mapped[str] = mapped_column(String(20), unique=True)
    name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    opted_out: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    channel: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    last_inbound_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class Thread(Base):
    """One thread per contact. A closed thread reopens when the contact writes again."""

    __tablename__ = "threads"
    __table_args__ = (
        CheckConstraint("state in ('bot', 'waiting', 'with_person', 'closed')", name="ck_thread_state"),
        Index("ix_threads_state_changed", "state", "state_changed_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    contact_id: Mapped[str] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), unique=True)
    state: Mapped[str] = mapped_column(String(16), default="bot")
    assigned_to: Mapped[str | None] = mapped_column(String(60), nullable=True)
    misses: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    handoff_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    state_changed_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    last_message_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    closed_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The Sent account that received the contact's latest message: the organization or one of its sender profiles.
    #: Sends for the thread go out as that profile, because the WhatsApp window belongs to it.
    sent_account_id: Mapped[str | None] = mapped_column(String(80), nullable=True)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint("direction in ('in', 'out')", name="ck_message_direction"),
        CheckConstraint("sender in ('customer', 'bot', 'person', 'system')", name="ck_message_sender"),
        Index("ix_messages_thread_created", "thread_id", "created_at"),
        Index("ix_messages_status_send_after", "status", "send_after"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    thread_id: Mapped[str] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"))
    direction: Mapped[str] = mapped_column(String(4))
    sender: Mapped[str] = mapped_column(String(16))
    author: Mapped[str | None] = mapped_column(String(60), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), default="text", server_default="text")
    body: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(String(16), default="unknown")
    sent_message_id: Mapped[str | None] = mapped_column(String(80), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(16), default="received")
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    inbound_message_id: Mapped[str | None] = mapped_column(String(80), nullable=True, unique=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True)
    send_after: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    #: sha256 of the kind and text of an outbound message, so a reused client key with other text is detected.
    text_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: True once this inbound text was counted as a miss, so processing it again cannot count it twice.
    miss_counted: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    claimed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class ThreadEvent(Base):
    """The timeline of a thread: why it moved, who moved it and what the rules did."""

    __tablename__ = "thread_events"
    __table_args__ = (Index("ix_thread_events_thread_at", "thread_id", "at"),)

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    thread_id: Mapped[str] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(60), default="system")
    at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class Order(Base):
    """Demo orders the bot reads. The number, the phone and the status decide what a customer is told."""

    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    number: Mapped[str] = mapped_column(String(32), unique=True)
    phone: Mapped[str] = mapped_column(String(20), index=True)
    customer_name: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(24))
    items: Mapped[str] = mapped_column(String(300))
    eta: Mapped[date | None] = mapped_column(Date, nullable=True)
    total_cents: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class WebhookEvent(Base):
    __tablename__ = "webhook_events"

    id: Mapped[str] = mapped_column(String(120), primary_key=True)
    event: Mapped[str] = mapped_column(String(60))
    sent_message_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    received_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class RateCounter(Base):
    """Fixed window counters shared by every instance that uses the same database."""

    __tablename__ = "rate_counters"

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(UtcDateTime, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)


class RevokedSession(Base):
    """A console session that was signed out. The row is only needed until the cookie would have expired."""

    __tablename__ = "revoked_sessions"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime, index=True)

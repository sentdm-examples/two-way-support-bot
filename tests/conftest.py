from __future__ import annotations

import itertools
import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, update

from support_bot.config import REPO_ROOT, Settings, normalize_database_url
from support_bot.handoff import InboundResult
from support_bot.messenger_types import (
    Accepted,
    MessengerError,
    OutboundTemplate,
    OutboundText,
    TextStatus,
)
from support_bot.models import Base, Contact, Message, Thread, ThreadEvent
from support_bot.outbound import SendOutcome
from support_bot.state import AppState, build_state
from support_bot.threads import Inbound

from .helpers import fake_whsec

PASSWORD = "correct horse battery"
SESSION_SECRET = "test-session-secret-0123456789abcdef"
PHONE = "+14155550101"  # owns demo order HC-1001
PHONE_B = "+14155550102"  # owns demo order HC-1002
STRANGER = "+14155550177"  # owns no order
KNOWLEDGE = str(REPO_ROOT / "knowledge" / "harbor.yaml")
#: Monday 10:00 in California: outside quiet hours, and a normal working day.
NOON = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime = NOON) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    def set(self, now: datetime) -> None:
        self.now = now


@dataclass
class Scripted:
    error: MessengerError | Exception
    #: True when the request reached Sent before the failure, as with a lost response.
    delivered: bool = False


@dataclass
class FakeMessenger:
    """Stands in for Sent. It drops a repeated idempotency key the way Sent does and can fail on demand."""

    texts: list[OutboundText] = field(default_factory=list)
    templates: list[OutboundTemplate] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    script: list[Scripted] = field(default_factory=list)
    #: The account id each send attempt carried, in order, including attempts that failed.
    accounts: list[str | None] = field(default_factory=list)
    #: The organization's own account id. A send for any other account goes out as that sender profile.
    organization_id: str = "acct_mock_1"
    _accepted: dict[str, Accepted] = field(default_factory=dict)
    _counter: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def fail_next(self, error: MessengerError | Exception, *, delivered: bool = False) -> None:
        self.script.append(Scripted(error, delivered))

    def _accept(self, key: str) -> tuple[Accepted, bool]:
        if key in self._accepted:
            return self._accepted[key], False
        accepted = Accepted(f"sent_msg_{next(self._counter)}")
        self._accepted[key] = accepted
        return accepted, True

    def send_text(self, request: OutboundText) -> Accepted:
        self.keys.append(request.idempotency_key)
        self.accounts.append(request.account_id)
        scripted = self.script.pop(0) if self.script else None
        if scripted is not None and not scripted.delivered:
            raise scripted.error
        accepted, fresh = self._accept(request.idempotency_key)
        if fresh:
            self.texts.append(request)
        if scripted is not None:
            raise scripted.error
        return accepted

    def send_template(self, request: OutboundTemplate) -> Accepted:
        self.keys.append(request.idempotency_key)
        self.accounts.append(request.account_id)
        scripted = self.script.pop(0) if self.script else None
        if scripted is not None and not scripted.delivered:
            raise scripted.error
        accepted, fresh = self._accept(request.idempotency_key)
        if fresh:
            self.templates.append(request)
        if scripted is not None:
            raise scripted.error
        return accepted

    def sender_profile(self, account_id: str | None) -> str | None:
        return account_id if account_id and account_id != self.organization_id else None

    def status(self, message_id: str, account_id: str | None = None) -> TextStatus:
        return TextStatus("delivered", None, None)

    @property
    def bodies(self) -> list[str]:
        return [item.body for item in self.texts]


@dataclass
class Env:
    state: AppState
    messenger: FakeMessenger
    clock: FakeClock
    settings: Settings
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def inbound(
        self,
        text: str,
        *,
        phone: str = PHONE,
        channel: str = "sms",
        message_id: str | None = None,
        at: datetime | None = None,
        name: str | None = None,
        account_id: str | None = None,
    ) -> InboundResult:
        return self.state.inbound.process(self.inbound_message(text, phone, channel, message_id, at, name, account_id))

    def inbound_message(
        self,
        text: str,
        phone: str = PHONE,
        channel: str = "sms",
        message_id: str | None = None,
        at: datetime | None = None,
        name: str | None = None,
        account_id: str | None = None,
    ) -> Inbound:
        identifier = message_id or f"sm_in_{next(self._ids)}"
        return Inbound(identifier, phone, text, channel, at or self.clock(), name, account_id)

    def thread(self, phone: str = PHONE) -> Thread:
        with self.state.db.session() as session:
            contact = session.scalar(select(Contact).where(Contact.phone == phone))
            assert contact is not None
            thread = session.scalar(select(Thread).where(Thread.contact_id == contact.id))
            assert thread is not None
            return thread

    def contact(self, phone: str = PHONE) -> Contact:
        contact = self.state.threads.contact_by_phone(phone)
        assert contact is not None
        return contact

    def messages(self, phone: str = PHONE) -> list[Message]:
        thread = self.thread(phone)
        with self.state.db.session() as session:
            return list(
                session.scalars(
                    select(Message).where(Message.thread_id == thread.id).order_by(Message.created_at, Message.id)
                )
            )

    def events(self, phone: str = PHONE) -> list[ThreadEvent]:
        thread = self.thread(phone)
        with self.state.db.session() as session:
            return list(
                session.scalars(
                    select(ThreadEvent)
                    .where(ThreadEvent.thread_id == thread.id)
                    .order_by(ThreadEvent.at, ThreadEvent.id)
                )
            )

    def event_kinds(self, phone: str = PHONE) -> list[str]:
        return [event.kind for event in self.events(phone)]

    def state_of(self, phone: str = PHONE) -> str:
        return self.thread(phone).state

    def open_thread(self, phone: str = PHONE, channel: str = "sms", text: str = "hours") -> Thread:
        """Start a thread with one answered text so the contact and the thread exist."""
        self.inbound(text, phone=phone, channel=channel)
        return self.thread(phone)

    def force_state(self, state: str, *, assigned_to: str | None = None, phone: str = PHONE) -> None:
        """Put a thread in a state directly, to test a rule from a known starting point."""
        thread = self.thread(phone)
        with self.state.db.session() as session:
            session.execute(update(Thread).where(Thread.id == thread.id).values(state=state, assigned_to=assigned_to))
            session.commit()

    def with_person(self, phone: str = PHONE, staff: str = "Dana", channel: str = "sms") -> Thread:
        thread = self.open_thread(phone, channel)
        self.state.threads.take(thread.id, staff)
        return self.thread(phone)


def reply_of(result: InboundResult) -> SendOutcome:
    """The send outcome of a handled text, which must exist."""
    assert result.reply is not None
    return result.reply


def _reset(url: str) -> None:
    engine = create_engine(normalize_database_url(url))
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def make_env(tmp_path: Path) -> Iterator[Callable[..., Env]]:
    built: list[AppState] = []
    urls: list[str] = []
    external = os.environ.get("TEST_DATABASE_URL", "")

    def build(**overrides: object) -> Env:
        url = external or f"sqlite:///{tmp_path}/support-{uuid.uuid4().hex}.db"
        if external:
            _reset(url)
        urls.append(url)
        values: dict[str, object] = {
            "database_url": url,
            "admin_password": PASSWORD,
            "session_secret": SESSION_SECRET,
            "sent_dm_api_key": "test-key",
            "webhook_secret": fake_whsec("test-webhook-key-0123456789"),
            "knowledge_file": KNOWLEDGE,
            **overrides,
        }
        settings = Settings.model_validate(values)
        clock = FakeClock()
        messenger = FakeMessenger()
        state = build_state(settings, messenger, clock)
        state.orders.seed_demo(clock().date())
        built.append(state)
        return Env(state, messenger, clock, settings)

    yield build
    for state in built:
        state.close()
    if external:
        for url in urls:
            _reset(url)


@pytest.fixture
def env(make_env: Callable[..., Env]) -> Env:
    return make_env()

"""The whole line over the real app and the mock Sent: signed webhooks in, the console API, texts out over HTTP."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from scripts.mock_sent import ManualClock, MockSent, SignedRequest, start_mock_sent
from support_bot.config import Settings
from support_bot.main import create_app
from support_bot.models import Message, Thread
from support_bot.sentclient import build_messenger
from support_bot.state import AppState, build_state
from support_bot.verify import encode_event, new_secret, signed_headers, status_event

from .apphelp import BASE_URL, DANA, SAM
from .conftest import KNOWLEDGE, NOON, PASSWORD, PHONE, PHONE_B, STRANGER, FakeClock

QUIET_NIGHT = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)  # 22:00 in California
MORNING = datetime(2026, 12, 15, 16, 5, tzinfo=UTC)  # 08:05 in California
NUMBER = re.compile(r"\+1\d{10}")


class Recording(TestClient):
    """A test client that keeps the text of every answer, to look for numbers in afterwards."""

    seen: list[str]

    def request(self, *args: Any, **kwargs: Any) -> httpx.Response:
        response: httpx.Response = super().request(*args, **kwargs)
        self.seen.append(response.text)
        return response


@dataclass
class Line:
    """The app, the mock Sent and one clock that moves both."""

    mock: MockSent
    state: AppState
    client: Recording
    clock: FakeClock
    mock_clock: ManualClock
    secret: str
    staff: dict[str, Recording] = field(default_factory=dict)

    # time
    def set_time(self, moment: datetime) -> None:
        self.clock.set(moment)
        self.mock_clock.current = moment.timestamp()
        # A session lasts twelve hours of the app's own clock, so a browser signs in again after time moves.
        self.staff.clear()

    def advance(self, **delta: float) -> None:
        self.set_time(self.clock() + timedelta(**delta))

    # customers
    def customer(self, phone: str, text: str, *, channel: str = "sms", secret: str | None = None) -> SignedRequest:
        return self.mock.inbound(phone, text, channel, deliver=False, secret=secret or self.secret)

    def post(self, request: SignedRequest) -> httpx.Response:
        response: httpx.Response = self.client.post("/webhooks/sent", content=request.body, headers=request.headers)
        return response

    def say(self, phone: str, text: str, *, channel: str = "sms") -> httpx.Response:
        return self.post(self.customer(phone, text, channel=channel))

    def deliver_status(self, sent_message_id: str) -> httpx.Response:
        message = next(m for m in self.mock.messages if m.id == sent_message_id)
        status, code, reason = self.mock.status_of(message)
        event = status_event(
            message_id=message.id,
            status=status,
            to_phone=message.to,
            channel=message.channel,
            body=message.body,
            now=self.mock_clock(),
            template_name=message.template,
            reason_code=code,
            reason=reason,
        )
        body = encode_event(event)
        headers = signed_headers(self.secret, body, now=int(self.mock_clock()))
        response: httpx.Response = self.client.post("/webhooks/sent", content=body, headers=headers)
        return response

    # staff
    def staff_client(self, name: str) -> Recording:
        if name not in self.staff:
            browser = Recording(self.client.app, base_url=BASE_URL, raise_server_exceptions=False)
            browser.seen = self.client.seen
            login = browser.post("/api/login", json={"password": PASSWORD, "name": name})
            assert login.status_code == 200
            self.staff[name] = browser
        return self.staff[name]

    # reads
    def thread_id(self, phone: str) -> str:
        with self.state.db.session() as session:
            contact = self.state.threads.contact_by_phone(phone)
            assert contact is not None
            found = session.scalar(select(Thread.id).where(Thread.contact_id == contact.id))
            assert found is not None
            return found

    def state_of(self, phone: str) -> str:
        thread = self.state.threads.get_thread(self.thread_id(phone))
        assert thread is not None
        return thread.state

    def sent_to(self, phone: str) -> list[Any]:
        return [m for m in self.mock.messages if m.to == phone]

    def bodies_to(self, phone: str) -> list[str]:
        return [m.body for m in self.sent_to(phone)]

    def stored(self, phone: str, sender: str) -> list[Message]:
        with self.state.db.session() as session:
            return list(
                session.scalars(
                    select(Message)
                    .where(Message.thread_id == self.thread_id(phone), Message.sender == sender)
                    .order_by(Message.created_at, Message.id)
                )
            )

    def say_text(self, name: str) -> str:
        return self.state.bot.message(name)


@pytest.fixture
def line(tmp_path: Path) -> Iterator[Line]:
    mock_clock = ManualClock(start=NOON.timestamp())
    mock = start_mock_sent(clock=mock_clock)
    mock.add_template("support_follow_up", "APPROVED")
    secret = new_secret()
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/support.db",
        admin_password=PASSWORD,
        session_secret="e2e-session-secret-0123456789",
        sent_dm_api_key=mock.api_key,
        sent_base_url=mock.base_url,
        webhook_secret=secret,
        knowledge_file=KNOWLEDGE,
        public_base_url="https://support.example.com",
    )
    clock = FakeClock()
    state = build_state(settings, build_messenger(mock.api_key, False, mock.base_url), clock)
    state.orders.seed_demo(clock().date())
    app = create_app(settings, state, flush_interval=None, warn=False, stable_staff_ids=True)
    client = Recording(app, base_url=BASE_URL, raise_server_exceptions=False)
    client.seen = []
    yield Line(mock, state, client, clock, mock_clock, secret)
    state.close()
    mock.close()


def hours(line: Line) -> str:
    return line.state.bot.say(line.state.knowledge.intent("hours").answer or "")


# ---- the bot ------------------------------------------------------------------------------------------------------


def test_an_inbound_text_gets_one_bot_reply_recorded_and_sent(line: Line) -> None:
    response = line.say(PHONE, "what are your hours")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "result": "replied"}
    assert line.bodies_to(PHONE) == [hours(line)]
    (stored,) = line.stored(PHONE, "bot")
    assert stored.body == hours(line)
    assert stored.status == "queued"
    assert stored.sent_message_id == line.sent_to(PHONE)[0].id


def test_the_same_webhook_delivered_twice_gives_one_reply(line: Line) -> None:
    request = line.customer(PHONE, "what are your hours")
    first, second = line.post(request), line.post(request)
    assert (first.status_code, second.status_code) == (200, 200)
    assert second.json()["result"] == "duplicate"
    assert len(line.sent_to(PHONE)) == 1
    assert len(line.stored(PHONE, "bot")) == 1
    assert len(line.stored(PHONE, "customer")) == 1


def test_the_same_text_delivered_again_under_a_new_event_id_still_gets_one_reply(line: Line) -> None:
    request = line.customer(PHONE, "what are your hours")
    line.post(request)
    body = request.body
    again = line.client.post(
        "/webhooks/sent", content=body, headers=signed_headers(line.secret, body, now=int(line.mock_clock()))
    )
    assert again.json()["result"] == "duplicate"
    assert len(line.sent_to(PHONE)) == 1


def test_talk_to_a_person_moves_the_thread_to_waiting_and_the_bot_goes_quiet(line: Line) -> None:
    assert line.say(PHONE, "talk to a person").json()["result"] == "handed_off"
    assert line.state_of(PHONE) == "waiting"
    assert line.bodies_to(PHONE) == [line.say_text("handoff_notice")]
    quiet = line.say(PHONE, "what are your hours")
    assert quiet.json()["result"] == "with_staff"
    assert len(line.sent_to(PHONE)) == 1
    summary = line.staff_client("Dana").get("/api/threads?state=waiting").json()
    assert [row["phone"] for row in summary["threads"]] == ["+1***0101"]


def test_two_unclear_messages_hand_the_thread_to_a_person(line: Line) -> None:
    first = line.say(PHONE, "blorp zibble")
    assert first.json()["result"] == "replied"
    assert line.state_of(PHONE) == "bot"
    assert line.bodies_to(PHONE) == [line.say_text("fallback")]
    second = line.say(PHONE, "wibble wobble")
    assert second.json()["result"] == "handed_off"
    assert line.state_of(PHONE) == "waiting"
    assert line.bodies_to(PHONE)[-1] == line.say_text("handoff_notice")
    line.say(PHONE, "hello??")
    assert len(line.sent_to(PHONE)) == 2
    detail = line.staff_client("Dana").get(f"/api/threads/{line.thread_id(PHONE)}").json()
    handoff = next(event for event in detail["events"] if event["kind"] == "handoff")
    assert handoff["reason"] == "misses"


def test_a_question_about_someone_elses_order_gets_the_neutral_reply(line: Line) -> None:
    line.say(PHONE_B, "where is my order HC-1001")
    (reply,) = line.bodies_to(PHONE_B)
    assert reply == line.say_text("order_not_found")
    assert "HC-1001" not in reply
    assert "Harbor Blend" not in reply
    owner = line.say(PHONE, "where is my order HC-1001")
    assert owner.json()["result"] == "replied"
    assert "Harbor Blend" in line.bodies_to(PHONE)[0]
    # A stranger gets the very same words for an order that does not exist, so a reply never confirms one.
    line.say(STRANGER, "where is my order HC-9999")
    assert line.bodies_to(STRANGER) == [reply]


# ---- staff -------------------------------------------------------------------------------------------------------


def test_staff_take_reply_and_hand_back_to_the_bot(line: Line) -> None:
    line.say(PHONE, "talk to a person")
    dana = line.staff_client("Dana")
    thread = line.thread_id(PHONE)
    assert dana.post(f"/api/threads/{thread}/take").status_code == 200
    sent = dana.post(f"/api/threads/{thread}/reply", json={"text": "Hi, this is Dana. I can help.", "client_key": "k1"})
    assert sent.status_code == 200
    assert line.bodies_to(PHONE)[-1] == "Hi, this is Dana. I can help."
    (person,) = line.stored(PHONE, "person")
    assert person.author == DANA

    assert line.say(PHONE, "what are your hours").json()["result"] == "with_staff"
    assert len(line.sent_to(PHONE)) == 2

    back = dana.post(f"/api/threads/{thread}/release")
    assert back.json()["thread"]["state"] == "bot"
    assert line.say(PHONE, "what are your hours").json()["result"] == "replied"
    assert line.bodies_to(PHONE)[-1] == hours(line)


def test_delivery_status_from_sent_reaches_the_console_as_ticks(line: Line) -> None:
    line.say(PHONE, "what are your hours")
    sent = line.sent_to(PHONE)[0]
    line.advance(seconds=10)
    assert line.deliver_status(sent.id).status_code == 200
    detail = line.staff_client("Dana").get(f"/api/threads/{line.thread_id(PHONE)}").json()
    assert [m["status"] for m in detail["messages"] if m["sender"] == "bot"] == ["delivered"]


def test_a_failed_delivery_shows_its_reason_and_a_failure_in_the_summary(line: Line) -> None:
    line.say(PHONE, "what are your hours")
    sent = line.sent_to(PHONE)[0]
    line.mock.set_message_status(sent.id, "FAILED", "DELIVERY_001", f"The carrier could not reach {PHONE}.")
    line.deliver_status(sent.id)
    dana = line.staff_client("Dana")
    detail = dana.get(f"/api/threads/{line.thread_id(PHONE)}").json()
    bot = next(m for m in detail["messages"] if m["sender"] == "bot")
    assert bot["status"] == "failed"
    assert bot["reason"]
    assert PHONE not in bot["reason"]
    assert dana.get("/api/summary").json()["failed_sends"] == 1


def test_two_staff_taking_the_same_thread_one_wins_and_one_gets_409(line: Line) -> None:
    line.say(PHONE, "talk to a person")
    thread = line.thread_id(PHONE)
    answers = [line.staff_client(name).post(f"/api/threads/{thread}/take") for name in ("Dana", "Sam")]
    assert sorted(answer.status_code for answer in answers) == [200, 409]
    loser = next(answer for answer in answers if answer.status_code == 409)
    assert loser.json()["code"] == "thread_state"
    winner = line.state.threads.get_thread(thread)
    assert winner is not None
    assert winner.assigned_to in {DANA, SAM}


def test_closing_with_a_note_and_the_customer_writing_again(line: Line) -> None:
    line.say(PHONE, "talk to a person")
    dana = line.staff_client("Dana")
    thread = line.thread_id(PHONE)
    dana.post(f"/api/threads/{thread}/take")
    closed = dana.post(f"/api/threads/{thread}/close", json={"note": "Refund sent."}).json()
    assert closed["closed_note"] == "Refund sent."
    assert line.say(PHONE, "what are your hours").json()["result"] == "replied"
    assert line.state_of(PHONE) == "bot"
    events = [e["kind"] for e in dana.get(f"/api/threads/{thread}").json()["events"]]
    assert "reopened" in events


# ---- the channel rules --------------------------------------------------------------------------------------------


def test_a_whatsapp_reply_after_24_hours_is_refused_and_the_template_goes_out(line: Line) -> None:
    line.say(PHONE, "talk to a person", channel="whatsapp")
    dana = line.staff_client("Dana")
    thread = line.thread_id(PHONE)
    dana.post(f"/api/threads/{thread}/take")
    line.advance(hours=25)
    dana = line.staff_client("Dana")

    check = dana.get(f"/api/threads/{thread}").json()["send_check"]
    assert (check["allowed"], check["reason"], check["template_offered"]) == (False, "window_closed", True)

    before = len(line.sent_to(PHONE))
    refused = dana.post(f"/api/threads/{thread}/reply", json={"text": "Are you still there?", "client_key": "w1"})
    assert (refused.status_code, refused.json()["code"]) == (409, "window_closed")
    assert refused.json()["template_offered"] is True
    assert len(line.sent_to(PHONE)) == before

    template = dana.post(f"/api/threads/{thread}/follow-up", json={"client_key": "t1"})
    assert template.status_code == 200
    went = line.sent_to(PHONE)[-1]
    assert went.template == "support_follow_up"
    assert went.channel == "whatsapp"
    assert went.parameters == {"customer_name": "there", "business_name": "Harbor Coffee Roasters"}

    line.say(PHONE, "I am here", channel="whatsapp")
    ok = dana.post(f"/api/threads/{thread}/reply", json={"text": "Great, thanks for replying.", "client_key": "w2"})
    assert ok.status_code == 200
    assert line.bodies_to(PHONE)[-1] == "Great, thanks for replying."


def test_quiet_hours_hold_an_sms_and_flush_sends_it_after(line: Line) -> None:
    line.set_time(QUIET_NIGHT)
    assert line.say(PHONE, "what are your hours").status_code == 200
    assert line.sent_to(PHONE) == []
    dana = line.staff_client("Dana")
    assert dana.get("/api/summary").json()["held_texts"] == 1
    assert dana.post("/api/flush").json()["sent"] == 0
    assert line.sent_to(PHONE) == []

    line.set_time(MORNING)
    assert dana.post("/api/flush").json() == {"sent": 1, "cancelled": 0, "held_again": 0, "failed": 0}
    assert line.bodies_to(PHONE) == [hours(line)]
    assert dana.get("/api/summary").json()["held_texts"] == 0
    assert dana.post("/api/flush").json()["sent"] == 0


def test_a_person_reply_in_quiet_hours_is_held_and_says_when_it_goes_out(line: Line) -> None:
    line.say(PHONE, "talk to a person")
    dana = line.staff_client("Dana")
    thread = line.thread_id(PHONE)
    dana.post(f"/api/threads/{thread}/take")
    line.set_time(QUIET_NIGHT)
    dana = line.staff_client("Dana")
    check = dana.get(f"/api/threads/{thread}").json()["send_check"]
    assert check["reason"] == "quiet_hours"
    assert "08:00 PST" in check["message"]
    held = dana.post(f"/api/threads/{thread}/reply", json={"text": "First thing tomorrow.", "client_key": "q1"})
    assert held.json()["status"] == "held"
    line.set_time(MORNING)
    dana.post("/api/flush")
    assert line.bodies_to(PHONE)[-1] == "First thing tomorrow."


def test_stop_ends_everything_and_a_staff_reply_is_refused_until_start(line: Line) -> None:
    line.say(PHONE, "talk to a person")
    dana = line.staff_client("Dana")
    thread = line.thread_id(PHONE)
    dana.post(f"/api/threads/{thread}/take")
    sent_before = len(line.sent_to(PHONE))

    assert line.say(PHONE, "STOP").json()["result"] == "opted_out"
    assert line.state.threads.contact_by_phone(PHONE) is not None
    contact = line.state.threads.contact_by_phone(PHONE)
    assert contact is not None
    assert contact.opted_out is True
    detail = dana.get(f"/api/threads/{thread}").json()
    assert detail["thread"]["opted_out"] is True
    assert detail["send_check"]["reason"] == "opted_out"
    assert "opted_out" in [event["kind"] for event in detail["events"]]

    refused = dana.post(f"/api/threads/{thread}/reply", json={"text": "Sorry to bother you.", "client_key": "s1"})
    assert (refused.status_code, refused.json()["code"]) == (409, "opted_out")
    template = dana.post(f"/api/threads/{thread}/follow-up", json={"client_key": "s2"})
    assert template.status_code == 409
    assert len(line.sent_to(PHONE)) == sent_before

    # The bot is silent for an opted out contact too.
    line.say(PHONE, "what are your hours")
    assert len(line.sent_to(PHONE)) == sent_before

    assert line.say(PHONE, "START").json()["result"] == "opted_in"
    back = dana.post(f"/api/threads/{thread}/reply", json={"text": "Welcome back.", "client_key": "s3"})
    assert back.status_code == 200
    assert line.bodies_to(PHONE)[-1] == "Welcome back."


# ---- security ----------------------------------------------------------------------------------------------------


def test_a_forged_signature_is_401_and_nothing_happens(line: Line) -> None:
    forged = line.customer(PHONE, "what are your hours", secret=new_secret())
    response = line.post(forged)
    assert response.status_code == 401
    assert line.sent_to(PHONE) == []
    assert line.state.threads.contact_by_phone(PHONE) is None


def test_the_console_api_without_a_login_is_401(line: Line) -> None:
    line.say(PHONE, "what are your hours")
    thread = line.thread_id(PHONE)
    for path in ("/api/summary", "/api/threads", f"/api/threads/{thread}", "/api/orders", "/api/readiness"):
        assert line.client.get(path).status_code == 401
    for path in (f"/api/threads/{thread}/take", f"/api/threads/{thread}/reply", "/api/flush"):
        assert line.client.post(path, json={"text": "x"}).status_code == 401


def test_a_post_with_a_wrong_origin_is_refused_even_with_a_valid_session(line: Line) -> None:
    line.say(PHONE, "talk to a person")
    dana = line.staff_client("Dana")
    thread = line.thread_id(PHONE)
    refused = dana.post(f"/api/threads/{thread}/take", headers={"origin": "https://evil.example"})
    assert (refused.status_code, refused.json()["code"]) == (403, "bad_origin")
    assert line.state_of(PHONE) == "waiting"
    allowed = dana.post(f"/api/threads/{thread}/take", headers={"origin": BASE_URL})
    assert allowed.status_code == 200


def test_phone_numbers_never_appear_unmasked_in_any_answer_or_log(
    line: Line, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG, logger="support_bot")
    with caplog.at_level(logging.INFO):
        line.say(PHONE, "what are your hours")
        line.say(PHONE_B, f"where is my order HC-1001, call me on {PHONE_B}")
        line.say(STRANGER, "talk to a person")
        line.say(STRANGER, "STOP")
        dana = line.staff_client("Dana")
        for phone in (PHONE, PHONE_B, STRANGER):
            thread = line.thread_id(phone)
            dana.get(f"/api/threads/{thread}")
            dana.post(f"/api/threads/{thread}/take")
            dana.post(f"/api/threads/{thread}/reply", json={"text": f"Calling {phone} now.", "client_key": phone[-4:]})
        line.deliver_status(line.sent_to(PHONE)[0].id)
        for path in ("/api/threads", "/api/threads?state=with_person", "/api/summary", "/api/orders", "/api/readiness"):
            dana.get(path)
        line.say(PHONE, "blorp")
        line.client.get("/api/threads")  # refused, and still must not leak
    shown = "\n".join(line.client.seen)
    logged = caplog.text + capfd.readouterr().out + capfd.readouterr().err
    assert len(line.client.seen) > 20
    for raw in (PHONE, PHONE_B, STRANGER):
        assert raw not in shown
        assert raw not in logged
    assert not NUMBER.search(shown), NUMBER.findall(shown)
    assert not NUMBER.search(logged), NUMBER.findall(logged)
    assert "+1***0101" in shown


# ---- sender profiles ----------------------------------------------------------------------------------------------

PROFILE = "7c1f0a52-3b9e-4d6a-8f21-0123456789ab"


def test_a_whatsapp_conversation_routed_to_a_profile_is_answered_as_that_profile(line: Line) -> None:
    line.mock.profile_ids = [PROFILE, "another-profile-id"]
    reply = line.post(
        line.mock.inbound(
            PHONE, "what are your hours", "whatsapp", deliver=False, secret=line.secret, account_id=PROFILE
        )
    )
    assert reply.json()["result"] == "replied"
    (sent,) = line.sent_to(PHONE)
    assert sent.profile_id == PROFILE
    assert line.mock.status_of(sent)[0] != "FAILED"  # the window opened on that profile, so the text is allowed

    dana = line.staff_client("Dana")
    thread = line.thread_id(PHONE)
    assert dana.post(f"/api/threads/{thread}/take").status_code == 200
    assert (
        dana.post(f"/api/threads/{thread}/reply", json={"text": "Hi, Dana here.", "client_key": "pr1"}).status_code
        == 200
    )
    assert dana.post(f"/api/threads/{thread}/follow-up", json={"client_key": "pr2"}).status_code == 200
    assert [m.profile_id for m in line.sent_to(PHONE)] == [PROFILE] * 3
    assert all(line.mock.status_of(m)[0] != "FAILED" for m in line.sent_to(PHONE))
    detail = dana.get(f"/api/threads/{thread}").json()
    assert detail["sender_profile"] == PROFILE[:8]
    assert PROFILE not in str(detail)


def test_a_conversation_on_the_organization_account_sends_without_a_profile_and_shows_no_note(line: Line) -> None:
    line.mock.profile_ids = [PROFILE, "another-profile-id"]
    line.say(PHONE, "what are your hours", channel="whatsapp")
    line.say(PHONE_B, "what are your hours")
    assert [m.profile_id for m in line.mock.messages] == [None, None]
    detail = line.staff_client("Dana").get(f"/api/threads/{line.thread_id(PHONE)}").json()
    assert detail["sender_profile"] is None


def test_a_thread_follows_the_profile_of_the_latest_inbound(line: Line) -> None:
    line.post(line.mock.inbound(PHONE, "what are your hours", "whatsapp", deliver=False, secret=line.secret))
    line.advance(minutes=5)
    line.post(
        line.mock.inbound(PHONE, "and your address", "whatsapp", deliver=False, secret=line.secret, account_id=PROFILE)
    )
    assert [m.profile_id for m in line.sent_to(PHONE)] == [None, PROFILE]

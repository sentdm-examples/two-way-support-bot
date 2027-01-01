from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from support_bot.messenger_types import MessengerError

from .apphelp import BASE_URL, DANA, SAM, client_for, sign_in, staff_client
from .conftest import PHONE, PHONE_B, STRANGER, Env

Make = Callable[..., Env]
QUIET_NIGHT = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)  # 22:00 in California
MORNING_AFTER = datetime(2026, 12, 15, 16, 5, tzinfo=UTC)  # 08:05 in California

ADMIN_ROUTES = [
    ("get", "/api/summary"),
    ("get", "/api/threads"),
    ("get", "/api/threads/abc"),
    ("post", "/api/threads/abc/take"),
    ("post", "/api/threads/abc/release"),
    ("post", "/api/threads/abc/close"),
    ("post", "/api/threads/abc/reply"),
    ("post", "/api/threads/abc/follow-up"),
    ("post", "/api/flush"),
    ("get", "/api/readiness"),
    ("get", "/api/orders"),
]


def second_staff(client: TestClient, name: str) -> TestClient:
    """Another browser of the same app, signed in as `name`."""
    other = TestClient(client.app, base_url=BASE_URL, raise_server_exceptions=False)
    return sign_in(other, name)


def thread_url(env: Env, phone: str = PHONE, action: str = "") -> str:
    return f"/api/threads/{env.thread(phone).id}" + (f"/{action}" if action else "")


# ---- access -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
def test_every_console_route_needs_a_session(env: Env, method: str, path: str) -> None:
    response = getattr(client_for(env), method)(path)
    assert response.status_code == 401
    assert response.json() == {"error": "Sign in to continue.", "code": "unauthorized"}


def test_the_cron_route_is_not_open_to_a_console_session_and_needs_its_own_secret(make_env: Make) -> None:
    env = make_env(cron_secret="cron-secret-0123456789")
    client = staff_client(env)
    assert client.get("/api/cron/flush").status_code == 401
    assert client.get("/api/cron/flush", headers={"authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/cron/flush", headers={"authorization": "Basic cron-secret-0123456789"}).status_code == 401


def test_the_cron_route_is_off_without_a_secret(env: Env) -> None:
    assert client_for(env).get("/api/cron/flush", headers={"authorization": "Bearer "}).status_code == 404


def test_the_health_check_needs_no_login_and_reports_the_database(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    client = client_for(env)
    assert client.get("/healthz").json() == {"ok": True}
    monkeypatch.setattr(env.state.db, "ping", lambda: False)
    down = client.get("/healthz")
    assert down.status_code == 503
    assert down.json() == {"ok": False}


# ---- errors -----------------------------------------------------------------------------------------------------


def test_errors_are_json_with_a_code_and_never_a_stack_trace(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    client = staff_client(env)

    def broken() -> dict[str, int]:
        raise RuntimeError("secret internals at /srv/app/db.py line 12")

    monkeypatch.setattr(env.state.threads, "counts", broken)
    crashed = client.get("/api/summary")
    assert crashed.status_code == 500
    assert crashed.json() == {"error": "Something went wrong on the server. Try again.", "code": "server_error"}
    assert "secret internals" not in crashed.text
    assert "Traceback" not in crashed.text

    missing = client.get("/api/nothing")
    assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    wrong_method = client.delete("/api/summary")
    assert wrong_method.status_code == 405
    assert "error" in wrong_method.json()


def test_a_missing_thread_is_404_with_its_code(env: Env) -> None:
    client = staff_client(env)
    for method, path in (("get", "/api/threads/nope"), ("post", "/api/threads/nope/take")):
        response = getattr(client, method)(path)
        assert response.status_code == 404
        assert response.json()["code"] == "thread_not_found"


def test_bad_input_is_400_without_echoing_it(env: Env) -> None:
    env.with_person(PHONE, DANA)
    client = staff_client(env)
    url = thread_url(env, action="reply")
    for body in ({}, {"text": 5}, {"text": "hi", "client_key": "has space"}, {"text": "hi", "extra": 1}):
        response = client.post(url, json=body)
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_input"
    assert client.get("/api/threads?state=banana").json()["code"] == "invalid_state"
    assert client.get("/api/threads?limit=0").status_code == 400
    assert client.get("/api/threads?limit=500").status_code == 400
    assert client.get("/api/threads?offset=-1").status_code == 400


# ---- lists and summary ------------------------------------------------------------------------------------------


def test_the_summary_counts_threads_replies_and_failures(env: Env) -> None:
    env.inbound("What are your hours?", phone=PHONE)
    env.inbound("I want to talk to a person", phone=PHONE_B)
    env.clock.advance(minutes=30)
    client = staff_client(env)
    summary = client.get("/api/summary").json()
    assert summary["counts"] == {"bot": 1, "waiting": 1, "with_person": 0, "closed": 0}
    assert summary["bot_replies_today"] == 1
    assert summary["failed_sends"] == 0
    assert summary["held_texts"] == 0
    longest = summary["waiting_longest"]
    assert longest["thread_id"] == env.thread(PHONE_B).id
    assert longest["seconds"] == 30 * 60

    sent_id = next(m.sent_message_id for m in env.messages(PHONE) if m.sender == "bot")
    env.state.outbound.apply_status(sent_id or "", "failed", reason="blocked")
    after = client.get("/api/summary").json()
    assert after["failed_sends"] == 1
    assert after["bot_replies_today"] == 0


def test_threads_are_listed_by_state_and_waiting_ones_oldest_first(env: Env) -> None:
    for index, phone in enumerate(("+14155550111", "+14155550112", "+14155550113")):
        env.inbound("I want to talk to a person", phone=phone)
        env.clock.advance(minutes=10 * (index + 1))
    env.inbound("What are your hours?", phone=PHONE)
    client = staff_client(env)

    waiting = client.get("/api/threads?state=waiting").json()
    assert [row["phone"] for row in waiting["threads"]] == ["+1***0111", "+1***0112", "+1***0113"]
    assert waiting["threads"][0]["waiting_seconds"] > waiting["threads"][2]["waiting_seconds"]
    assert waiting["counts"] == {"bot": 1, "waiting": 3, "with_person": 0, "closed": 0}
    bot = client.get("/api/threads?state=bot").json()["threads"]
    assert [row["phone"] for row in bot] == ["+1***0101"]
    assert len(client.get("/api/threads").json()["threads"]) == 4
    assert len(client.get("/api/threads?state=all").json()["threads"]) == 4


def test_the_list_pages(env: Env) -> None:
    for index in range(5):
        env.inbound("hours", phone=f"+1415555012{index}")
        env.clock.advance(minutes=1)
    client = staff_client(env)
    first = client.get("/api/threads?limit=2&offset=0").json()["threads"]
    second = client.get("/api/threads?limit=2&offset=2").json()["threads"]
    third = client.get("/api/threads?limit=2&offset=4").json()["threads"]
    ids = [row["id"] for row in (*first, *second, *third)]
    assert len(ids) == 5
    assert len(set(ids)) == 5


def test_numbers_are_masked_in_every_list_and_text(env: Env) -> None:
    env.inbound(f"Call me on {PHONE_B} or (415) 555-0188 about order HC-1001", phone=PHONE)
    env.state.threads.log(env.thread().id, "note", detail=f"The customer gave {STRANGER}.")
    client = staff_client(env)
    blobs = [
        client.get("/api/threads").text,
        client.get(thread_url(env)).text,
        client.get("/api/orders").text,
        client.get("/api/summary").text,
    ]
    joined = "\n".join(blobs)
    for raw in (PHONE, PHONE_B, STRANGER, "555-0188", "5550188"):
        assert raw not in joined
    assert "+1***0101" in joined
    assert "+1***0102" in joined  # the number the customer typed, masked
    assert "+1***0188" in joined


# ---- the thread view ---------------------------------------------------------------------------------------------


def test_the_thread_detail_has_messages_the_timeline_and_the_send_check(env: Env) -> None:
    env.inbound("What are your hours?")
    client = staff_client(env)
    detail = client.get(thread_url(env)).json()
    assert [(m["sender"], m["direction"]) for m in detail["messages"]] == [("customer", "in"), ("bot", "out")]
    assert detail["messages"][1]["status"] == "queued"
    assert [e["kind"] for e in detail["events"]] == ["opened"]
    assert detail["thread"]["phone"] == "+1***0101"
    assert detail["send_check"]["allowed"] is True
    assert detail["can_reply"] is False
    assert detail["reply_note"] == "Take the thread to reply."
    assert detail["you"] == "Dana"


def test_the_send_check_says_why_a_reply_would_be_refused(env: Env) -> None:
    env.open_thread(PHONE, "whatsapp")
    env.open_thread(PHONE_B, "sms")
    env.clock.advance(hours=25)
    client = staff_client(env)
    closed = client.get(thread_url(env, PHONE)).json()["send_check"]
    assert closed["allowed"] is False
    assert closed["reason"] == "window_closed"
    assert closed["template_offered"] is True
    assert closed["template_allowed"] is True
    assert "24 hour window is closed" in closed["message"]
    assert "template" in closed["fix"]

    env.clock.set(QUIET_NIGHT)
    quiet = client.get(thread_url(env, PHONE_B)).json()["send_check"]
    assert quiet["reason"] == "quiet_hours"
    assert quiet["opens_at"] == "2026-12-15T16:00:00Z"
    assert "08:00 PST" in quiet["message"]

    env.state.threads.set_opted_out(env.contact(PHONE_B).id, True, source="customer")
    opted = client.get(thread_url(env, PHONE_B)).json()
    assert opted["send_check"]["reason"] == "opted_out"
    assert opted["send_check"]["template_allowed"] is False
    assert opted["thread"]["opted_out"] is True


def test_the_reply_note_tells_who_holds_the_thread(env: Env) -> None:
    env.with_person(PHONE, SAM)
    mine = staff_client(env, "Sam").get(thread_url(env)).json()
    theirs = staff_client(env, "Dana").get(thread_url(env)).json()
    assert (mine["can_reply"], mine["reply_note"]) == (True, None)
    assert (theirs["can_reply"], theirs["reply_note"]) == (False, "Sam has this thread.")
    env.state.threads.close(env.thread().id, SAM, "done")
    closed = staff_client(env, "Sam").get(thread_url(env)).json()
    assert closed["closed_note"] == "done"
    assert "closed" in closed["reply_note"]


# ---- taking, releasing and closing ----------------------------------------------------------------------------------


def test_staff_take_release_and_close_with_a_note(env: Env) -> None:
    env.inbound("I want to talk to a person")
    client = staff_client(env, "Dana")
    taken = client.post(thread_url(env, action="take")).json()
    assert taken["thread"]["state"] == "with_person"
    assert taken["thread"]["assigned_to"] == "Dana"
    assert taken["can_reply"] is True
    released = client.post(thread_url(env, action="release")).json()
    assert released["thread"]["state"] == "bot"
    client.post(thread_url(env, action="take"))
    closed = client.post(thread_url(env, action="close"), json={"note": "Replacement shipped."}).json()
    assert closed["thread"]["state"] == "closed"
    assert closed["closed_note"] == "Replacement shipped."
    kinds = [event["kind"] for event in closed["events"]]
    assert kinds == ["opened", "handoff", "taken", "released", "taken", "closed"]
    assert {event["actor"] for event in closed["events"] if event["kind"] in {"taken", "closed"}} == {DANA}


def test_two_staff_cannot_take_the_same_thread(env: Env) -> None:
    env.inbound("I want to talk to a person")
    dana = staff_client(env, "Dana")
    sam = second_staff(dana, "Sam")
    results = sorted(
        [dana.post(thread_url(env, action="take")).status_code, sam.post(thread_url(env, action="take")).status_code]
    )
    assert results == [200, 409]
    assert env.thread().state == "with_person"
    refused = (
        sam.post(thread_url(env, action="take"))
        if env.thread().assigned_to == DANA
        else dana.post(thread_url(env, action="take"))
    )
    assert refused.json()["code"] == "thread_state"
    assert "with person" in refused.json()["error"]


def test_only_the_holder_can_hand_back_or_close(env: Env) -> None:
    env.with_person(PHONE, SAM)
    dana = staff_client(env, "Dana")
    assert dana.post(thread_url(env, action="release")).status_code == 409
    assert dana.post(thread_url(env, action="close"), json={"note": "x"}).status_code == 409
    assert env.thread().state == "with_person"
    assert env.thread().assigned_to == SAM


def test_the_close_note_is_optional_and_trimmed(env: Env) -> None:
    env.inbound("hours")
    client = staff_client(env)
    closed = client.post(thread_url(env, action="close")).json()
    assert closed["thread"]["state"] == "closed"
    assert closed["closed_note"] in (None, "")


# ---- replies --------------------------------------------------------------------------------------------------------


def test_a_reply_goes_out_as_the_person_who_holds_the_thread(env: Env) -> None:
    env.with_person(PHONE, DANA)
    client = staff_client(env, "Dana")
    response = client.post(
        thread_url(env, action="reply"), json={"text": "Your order ships today.", "client_key": "ck-1"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["status"] == "sent"
    assert env.messenger.bodies[-1] == "Your order ships today."
    sent = [m for m in env.messages() if m.sender == "person"]
    assert [(m.author, m.body) for m in sent] == [(DANA, "Your order ships today.")]


def test_sending_the_same_compose_twice_sends_one_text(env: Env) -> None:
    env.with_person(PHONE, DANA)
    client = staff_client(env, "Dana")
    url = thread_url(env, action="reply")
    first = client.post(url, json={"text": "One moment.", "client_key": "ck-double"})
    second = client.post(url, json={"text": "One moment.", "client_key": "ck-double"})
    assert (first.json()["status"], second.json()["status"]) == ("sent", "duplicate")
    assert env.messenger.bodies.count("One moment.") == 1


def test_a_reply_needs_the_thread_taken_by_the_sender(env: Env) -> None:
    env.inbound("I want to talk to a person")
    client = staff_client(env, "Dana")
    url = thread_url(env, action="reply")
    untaken = client.post(url, json={"text": "Hello"})
    assert (untaken.status_code, untaken.json()["code"]) == (409, "not_with_person")
    assert "Take the thread" in untaken.json()["error"]

    env.state.threads.take(env.thread().id, SAM)
    other = client.post(url, json={"text": "Hello"})
    assert (other.status_code, other.json()["code"]) == (409, "not_assigned")
    assert env.messenger.bodies == [env.state.bot.message("handoff_notice")]


def test_a_reply_to_a_contact_who_opted_out_is_refused(env: Env) -> None:
    env.with_person(PHONE, DANA)
    env.state.threads.set_opted_out(env.contact().id, True, source="customer")
    sent_before = len(env.messenger.texts)
    response = staff_client(env, "Dana").post(thread_url(env, action="reply"), json={"text": "Hello"})
    assert (response.status_code, response.json()["code"]) == (409, "opted_out")
    assert response.json()["template_offered"] is False
    assert response.json()["fix"]
    assert len(env.messenger.texts) == sent_before


def test_a_whatsapp_reply_after_the_window_is_refused_and_the_template_goes_instead(env: Env) -> None:
    env.with_person(PHONE, DANA, channel="whatsapp")
    env.clock.advance(hours=25)
    client = staff_client(env, "Dana")
    refused = client.post(thread_url(env, action="reply"), json={"text": "Still there?", "client_key": "ck-w"})
    assert (refused.status_code, refused.json()["code"]) == (409, "window_closed")
    assert refused.json()["template_offered"] is True
    assert "Still there?" not in env.messenger.bodies

    sent = client.post(thread_url(env, action="follow-up"), json={"client_key": "ck-t"})
    assert sent.status_code == 200
    assert sent.json()["status"] == "sent"
    assert [t.template for t in env.messenger.templates] == ["support_follow_up"]
    assert env.messenger.templates[0].to == PHONE
    again = client.post(thread_url(env, action="follow-up"), json={"client_key": "ck-t"})
    assert again.json()["status"] == "duplicate"
    assert len(env.messenger.templates) == 1


def test_the_follow_up_template_needs_the_thread_too(env: Env) -> None:
    env.open_thread(PHONE, "whatsapp")
    response = staff_client(env).post(thread_url(env, action="follow-up"))
    assert (response.status_code, response.json()["code"]) == (409, "not_with_person")
    assert env.messenger.templates == []


def test_a_reply_in_quiet_hours_is_held_and_flush_sends_it_after(env: Env) -> None:
    env.with_person(PHONE, DANA)
    env.clock.set(QUIET_NIGHT)
    client = staff_client(env, "Dana")
    held = client.post(thread_url(env, action="reply"), json={"text": "Good morning, it ships today."})
    assert held.status_code == 200
    assert held.json()["status"] == "held"
    assert held.json()["send_after"] == "2026-12-15T16:00:00Z"
    assert "08:00" in held.json()["message"]
    assert "Good morning, it ships today." not in env.messenger.bodies

    early = client.post("/api/flush").json()
    assert early["sent"] == 0
    env.clock.set(MORNING_AFTER)
    flushed = client.post("/api/flush").json()
    assert flushed == {"sent": 1, "cancelled": 0, "held_again": 0, "failed": 0}
    assert env.messenger.bodies[-1] == "Good morning, it ships today."
    detail = client.get(thread_url(env)).json()
    assert [m["status"] for m in detail["messages"] if m["sender"] == "person"] == ["queued"]


def test_cron_flush_with_the_secret_sends_held_texts(make_env: Make) -> None:
    env = make_env(cron_secret="cron-secret-0123456789")
    env.with_person(PHONE, DANA)
    env.clock.set(QUIET_NIGHT)
    staff_client(env, "Dana").post(thread_url(env, action="reply"), json={"text": "See you soon."})
    env.clock.set(MORNING_AFTER)
    anonymous = client_for(env)
    sent = anonymous.get("/api/cron/flush", headers={"authorization": "Bearer cron-secret-0123456789"})
    assert sent.status_code == 200
    assert sent.json()["sent"] == 1
    assert env.messenger.bodies[-1] == "See you soon."


def test_empty_and_long_replies_are_400_with_a_reason(env: Env) -> None:
    env.with_person(PHONE, DANA)
    client = staff_client(env, "Dana")
    url = thread_url(env, action="reply")
    empty = client.post(url, json={"text": "   "})
    assert (empty.status_code, empty.json()["code"]) == (400, "empty")
    long = client.post(url, json={"text": "x" * (env.settings.max_message_chars + 1)})
    assert (long.status_code, long.json()["code"]) == (400, "too_long")


def test_the_staff_send_limit_is_429_with_retry_after(make_env: Make) -> None:
    env = make_env(staff_sends_per_minute=1)
    env.with_person(PHONE, DANA)
    client = staff_client(env, "Dana")
    url = thread_url(env, action="reply")
    assert client.post(url, json={"text": "first"}).status_code == 200
    limited = client.post(url, json={"text": "second"})
    assert (limited.status_code, limited.json()["code"]) == (429, "rate_limited")
    assert int(limited.headers["retry-after"]) >= 1
    assert limited.json()["retryable"] is True


def test_a_send_that_sent_rejects_is_502_and_a_retry_sends_again(env: Env) -> None:
    env.with_person(PHONE, DANA)
    env.messenger.fail_next(MessengerError("rejected", "Sent rejected the message", code="VALIDATION_001"))
    client = staff_client(env, "Dana")
    url = thread_url(env, action="reply")
    failed = client.post(url, json={"text": "Hello", "client_key": "ck-r"})
    assert (failed.status_code, failed.json()["code"]) == (502, "rejected")
    assert failed.json()["retryable"] is False
    retried = client.post(url, json={"text": "Hello", "client_key": "ck-r"})
    assert retried.json()["status"] == "sent"
    assert env.messenger.bodies.count("Hello") == 1


def test_an_unconfirmed_send_is_retried_under_the_same_key_so_it_goes_out_once(env: Env) -> None:
    env.with_person(PHONE, DANA)
    env.messenger.fail_next(MessengerError("unavailable", "timed out", ambiguous=True), delivered=True)
    client = staff_client(env, "Dana")
    url = thread_url(env, action="reply")
    unsure = client.post(url, json={"text": "Hello again", "client_key": "ck-u"})
    assert (unsure.status_code, unsure.json()["code"]) == (502, "unconfirmed")
    assert unsure.json()["retryable"] is True
    retried = client.post(url, json={"text": "Hello again", "client_key": "ck-u"})
    assert retried.json()["status"] == "sent"
    assert env.messenger.bodies.count("Hello again") == 1
    assert len(set(env.messenger.keys[-2:])) == 1


# ---- orders and background steps ------------------------------------------------------------------------------------


def test_the_orders_page_lists_the_demo_orders_with_masked_numbers(env: Env) -> None:
    orders = staff_client(env).get("/api/orders").json()
    assert [order["number"] for order in orders] == ["HC-1001", "HC-1002", "HC-1003", "HC-1004"]
    assert orders[0]["phone"] == "+1***0101"
    assert orders[0]["customer_name"] == "Ava Brooks"
    assert PHONE not in json.dumps(orders)


def test_held_texts_are_flushed_at_the_end_of_a_console_request_when_asked(env: Env) -> None:
    env.with_person(PHONE, DANA)
    env.clock.set(QUIET_NIGHT)
    client = staff_client(env, "Dana", flush_after_requests=True)
    client.post(thread_url(env, action="reply"), json={"text": "Morning note."})
    assert "Morning note." not in env.messenger.bodies
    env.clock.set(MORNING_AFTER)
    # The step that ended the reply request ran a moment ago, so let the next one run at once.
    client.app.state.flusher._last = float("-inf")  # type: ignore[attr-defined]
    assert client.get("/api/summary").status_code == 200
    assert env.messenger.bodies[-1] == "Morning note."


def test_the_thread_says_which_sender_profile_replies_go_out_as_only_when_it_is_not_the_organization(
    env: Env,
) -> None:
    env.inbound("hi", account_id="acct_mock_1")
    env.inbound("hi", phone=PHONE_B, account_id="7c1f0a52-3b9e-4d6a-8f21-0123456789ab")
    client = staff_client(env)
    assert client.get(thread_url(env)).json()["sender_profile"] is None
    assert client.get(thread_url(env, PHONE_B)).json()["sender_profile"] == "7c1f0a52"


def test_recipient_clock_in_thread_preview(env: Env) -> None:
    phone = "+12135550123"
    env.clock.set(datetime(2026, 12, 14, 19, 0, tzinfo=UTC))
    env.open_thread(phone)
    env.clock.set(datetime(2026, 12, 15, 6, 30, tzinfo=UTC))
    check = staff_client(env).get(thread_url(env, phone)).json()["send_check"]
    assert check["opens_at"] == "2026-12-15T16:00:00Z"
    assert "08:00 PST" in check["message"]
    assert "08:00 PST" in check["template_message"]

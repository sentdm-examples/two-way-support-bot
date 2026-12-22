from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from support_bot.models import Message, RateCounter, WebhookEvent
from support_bot.verify import encode_event

from .apphelp import (
    client_for,
    inbound_payload,
    json_body,
    post_event,
    raw_post,
    receive,
    status_payload,
)
from .conftest import PHONE, PHONE_B, Env

Make = Callable[..., Env]
SIGNING_SECRET = "whsec_dGVzdC13ZWJob29rLWtleS0wMTIzNDU2Nzg5"


def hours_text(env: Env) -> str:
    return env.state.bot.say(env.state.knowledge.intent("hours").answer or "")


def count(env: Env, model: type) -> int:
    with env.state.db.session() as session:
        return int(session.scalar(select(func.count()).select_from(model)) or 0)


# ---- verification ---------------------------------------------------------------------------------------------------


def test_a_missing_secret_answers_503_and_names_the_setting(make_env: Make) -> None:
    env = make_env(webhook_secret="")
    response = post_event(client_for(env), env, inbound_payload(env, "hours", PHONE), secret=SIGNING_SECRET)
    assert response.status_code == 503
    assert "WEBHOOK_SECRET" not in response.text
    assert response.json()["code"] == "no_secret"
    assert env.messenger.texts == []


def test_a_forged_signature_is_401_and_changes_nothing(env: Env) -> None:
    other = "whsec_" + "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    response = post_event(client_for(env), env, inbound_payload(env, "hours", PHONE), secret=other)
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_signature"
    assert env.messenger.texts == []
    assert count(env, WebhookEvent) == 0


def test_a_body_changed_after_signing_is_refused(env: Env) -> None:
    client = client_for(env)
    original = encode_event(inbound_payload(env, "hours", PHONE, message_id="sm_1"))
    from support_bot.verify import signed_headers

    headers = signed_headers(env.settings.webhook_secret, original, now=int(env.clock().timestamp()))
    response = client.post("/webhooks/sent", content=original.replace(b"hours", b"refund"), headers=headers)
    assert response.status_code == 401


def test_missing_headers_are_400(env: Env) -> None:
    response = client_for(env).post("/webhooks/sent", content=b"{}", headers={"content-type": "application/json"})
    assert response.status_code == 400
    assert response.json()["code"] == "missing_headers"


def test_a_stale_signature_is_refused_as_a_replay(env: Env) -> None:
    stale = int(env.clock().timestamp()) - 3600
    response = post_event(client_for(env), env, inbound_payload(env, "hours", PHONE), at=stale)
    assert response.status_code == 401
    assert response.json()["code"] == "timestamp_out_of_range"
    assert env.messenger.texts == []


def test_the_older_header_set_is_accepted(env: Env) -> None:
    response = post_event(client_for(env), env, inbound_payload(env, "hours", PHONE), legacy=True)
    assert response.status_code == 200
    assert env.messenger.bodies == [hours_text(env)]


@pytest.mark.parametrize(
    ("body", "code"), [(b"not json", "bad_json"), (b"[1, 2]", "bad_body"), (b'"text"', "bad_body")]
)
def test_a_signed_body_that_is_not_an_object_is_400(env: Env, body: bytes, code: str) -> None:
    response = raw_post(client_for(env), env.settings.webhook_secret, body, at=int(env.clock().timestamp()))
    assert response.status_code == 400
    assert response.json()["code"] == code


def test_a_body_over_the_cap_is_413_before_anything_is_read(env: Env) -> None:
    body = b'{"event":"message.received","payload":{"text":"' + b"x" * 70_000 + b'"}}'
    response = raw_post(client_for(env), env.settings.webhook_secret, body, at=int(env.clock().timestamp()))
    assert response.status_code == 413
    assert count(env, WebhookEvent) == 0


# ---- inbound ------------------------------------------------------------------------------------------------------


def test_an_inbound_text_gets_one_bot_reply_through_the_outbound_service(env: Env) -> None:
    response = receive(client_for(env), env, "What are your hours?", PHONE)
    assert response.status_code == 200
    assert json_body(response) == {"ok": True, "result": "replied"}
    assert env.messenger.bodies == [hours_text(env)]
    assert env.messenger.texts[0].to == PHONE
    bot = [m for m in env.messages() if m.sender == "bot"]
    assert [m.status for m in bot] == ["queued"]


def test_the_same_delivery_twice_changes_nothing_the_second_time(env: Env) -> None:
    client = client_for(env)
    payload = inbound_payload(env, "What are your hours?", PHONE, message_id="sm_dup")
    first = post_event(client, env, payload, delivery_id="msg_same")
    second = post_event(client, env, payload, delivery_id="msg_same")
    assert (first.status_code, second.status_code) == (200, 200)
    assert json_body(second)["result"] == "duplicate"
    assert len(env.messenger.texts) == 1
    assert len(env.messages()) == 2


def test_a_second_delivery_of_one_message_with_a_new_event_id_still_replies_once(env: Env) -> None:
    client = client_for(env)
    payload = inbound_payload(env, "What are your hours?", PHONE, message_id="sm_dup2")
    post_event(client, env, payload, delivery_id="msg_a")
    again = post_event(client, env, payload, delivery_id="msg_b")
    assert json_body(again)["result"] == "duplicate"
    assert len(env.messenger.texts) == 1


def test_a_text_that_asks_for_a_person_moves_the_thread_and_tells_the_customer(env: Env) -> None:
    response = receive(client_for(env), env, "I want to talk to a person", PHONE)
    assert json_body(response)["result"] == "handed_off"
    assert env.state_of() == "waiting"
    assert env.messenger.bodies == [env.state.bot.message("handoff_notice")]


def test_an_inbound_event_with_no_usable_number_or_text_is_ignored_with_200(env: Env) -> None:
    client = client_for(env)
    for payload in (
        inbound_payload(env, "hello", "not-a-number"),
        inbound_payload(env, "   ", PHONE),
        {"event": "message.received", "payload": {"message_id": "sm_x"}},
    ):
        response = post_event(client, env, payload)
        assert response.status_code == 200
        assert json_body(response)["result"] == "ignored"
    assert env.messenger.texts == []
    assert count(env, Message) == 0


def test_the_channel_of_the_event_is_kept_for_the_window_rule(env: Env) -> None:
    receive(client_for(env), env, "hours", PHONE, channel="whatsapp")
    assert env.contact().channel == "whatsapp"


def test_a_stop_text_opts_the_contact_out_without_a_reply(env: Env) -> None:
    client = client_for(env)
    receive(client, env, "STOP", PHONE)
    assert env.contact().opted_out is True
    assert env.messenger.texts == []


# ---- statuses and opt events -------------------------------------------------------------------------------------


def test_delivery_events_move_a_message_forward_and_a_late_one_never_back(env: Env) -> None:
    client = client_for(env)
    receive(client, env, "hours", PHONE)
    sent_id = next(m.sent_message_id for m in env.messages() if m.sender == "bot")
    assert sent_id is not None

    delivered = post_event(client, env, status_payload(env, sent_id, "delivered", PHONE))
    assert json_body(delivered)["result"] == "status"
    late = post_event(client, env, status_payload(env, sent_id, "sent", PHONE))
    assert late.status_code == 200
    assert [m.status for m in env.messages() if m.sender == "bot"] == ["delivered"]


def test_a_failed_delivery_records_the_reason_on_the_message_and_the_timeline(env: Env) -> None:
    client = client_for(env)
    receive(client, env, "hours", PHONE)
    sent_id = next(m.sent_message_id for m in env.messages() if m.sender == "bot")
    assert sent_id is not None
    post_event(client, env, status_payload(env, sent_id, "failed", PHONE, reason=f"Carrier refused {PHONE}"))
    bot = next(m for m in env.messages() if m.sender == "bot")
    assert bot.status == "failed"
    assert bot.reason is not None
    assert PHONE not in bot.reason
    assert bot.reason.startswith("DELIVERY_001: ")
    assert "delivery_failed" in env.event_kinds()


def test_a_status_for_a_message_this_app_never_sent_is_retried_once_then_dropped(env: Env) -> None:
    client = client_for(env)
    event = status_payload(env, "someone_elses_message", "delivered", PHONE)
    codes = [post_event(client, env, event, delivery_id="msg_foreign").status_code for _ in range(3)]
    assert codes == [503, 200, 200]


def test_an_unknown_event_is_acknowledged(env: Env) -> None:
    response = post_event(client_for(env), env, {"field": "template", "event": "template.approved", "payload": {}})
    assert response.status_code == 200
    assert json_body(response)["result"] == "ignored"


@pytest.mark.parametrize(
    ("event", "expected"),
    [("contact.opt_out", True), ("contact.opt_in", False)],
)
def test_opt_events_from_sent_set_the_flag_for_the_number(env: Env, event: str, expected: bool) -> None:
    client = client_for(env)
    env.open_thread(PHONE_B)
    if not expected:
        env.state.threads.set_opted_out(env.contact(PHONE_B).id, True, source="customer")
    response = post_event(client, env, {"event": event, "payload": {"phone_number": PHONE_B}})
    assert json_body(response)["result"] == ("opted_out" if expected else "opted_in")
    assert env.contact(PHONE_B).opted_out is expected


def test_an_opt_out_from_sent_creates_the_contact_so_the_first_text_is_refused(env: Env) -> None:
    client = client_for(env)
    post_event(client, env, {"event": "contact.opt_out", "payload": {"phone_number": PHONE_B}})
    assert env.state.threads.contact_by_phone(PHONE_B) is not None
    receive(client, env, "What are your hours?", PHONE_B)
    assert env.messenger.texts == []


def sent_contact_event(event: str, contact: str, text: str) -> dict[str, object]:
    """A contact event shaped like the Sent events reference: `from` is the contact, `to` is the business number."""
    return {
        "field": "contact",
        "event": event,
        "timestamp": "2026-09-24T14:00:00Z",
        "payload": {
            "account_id": "7ba7b820-9dad-11d1-80b4-00c04fd430c8",
            "contact_id": "a1b2c3d4-9dad-11d1-80b4-00c04fd430c8",
            "from": contact,
            "to": "+18005550100",
            "opt_out": event == "contact.opt_out",
            "source": "INBOUND_KEYWORD",
            "channel": "sms",
            "text": text,
            "message_id": None,
            "template_id": None,
        },
    }


@pytest.mark.parametrize(
    ("event", "text", "expected"), [("contact.opt_out", "STOP", True), ("contact.opt_in", "START", False)]
)
def test_contact_events_in_the_sent_reference_shape_act_on_the_contact_not_the_business_number(
    env: Env, event: str, text: str, expected: bool
) -> None:
    client = client_for(env)
    env.open_thread(PHONE_B)
    if not expected:
        env.state.threads.set_opted_out(env.contact(PHONE_B).id, True, source="customer")
    response = post_event(client, env, sent_contact_event(event, PHONE_B, text))
    assert json_body(response)["result"] == ("opted_out" if expected else "opted_in")
    assert env.contact(PHONE_B).opted_out is expected
    assert env.state.threads.contact_by_phone("+18005550100") is None


@pytest.mark.parametrize("event", ["contact.help", "contact.custom_keyword"])
def test_help_and_custom_keyword_events_change_no_consent(env: Env, event: str) -> None:
    env.open_thread(PHONE_B)
    response = post_event(client_for(env), env, sent_contact_event(event, PHONE_B, "HELP"))
    assert json_body(response)["result"] == "ignored"
    assert env.contact(PHONE_B).opted_out is False


@pytest.mark.parametrize("event", ["contact.opted_out", "contact.unsubscribed", "contact.opt_out.extra"])
def test_near_miss_contact_event_names_change_no_consent(env: Env, event: str) -> None:
    env.open_thread(PHONE_B)
    response = post_event(client_for(env), env, sent_contact_event(event, PHONE_B, "STOP"))
    assert json_body(response)["result"] == "ignored"
    assert env.contact(PHONE_B).opted_out is False


@pytest.mark.parametrize(("flag", "expected"), [(True, True), (False, False), ("yes", None)])
def test_contact_updated_follows_a_boolean_opt_out_flag(env: Env, flag: object, expected: bool | None) -> None:
    env.open_thread(PHONE_B)
    event = sent_contact_event("contact.updated", PHONE_B, "")
    payload = event["payload"]
    assert isinstance(payload, dict)
    payload["opt_out"] = flag
    response = post_event(client_for(env), env, event)
    result = "ignored" if expected is None else "opted_out" if expected else "opted_in"
    assert json_body(response)["result"] == result
    assert env.contact(PHONE_B).opted_out is bool(expected)


def test_a_boolean_opt_out_flag_wins_over_the_event_name_and_warns(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    env.open_thread(PHONE_B)
    event = sent_contact_event("contact.opt_out", PHONE_B, "STOP")
    payload = event["payload"]
    assert isinstance(payload, dict)
    payload["opt_out"] = False
    with caplog.at_level(logging.WARNING, logger="support_bot"):
        response = post_event(client_for(env), env, event)
    assert json_body(response)["result"] == "opted_in"
    assert env.contact(PHONE_B).opted_out is False
    assert "payload.opt_out disagrees with event contact.opt_out" in caplog.text


def test_a_non_boolean_opt_out_flag_falls_back_to_the_event_name(env: Env) -> None:
    env.open_thread(PHONE_B)
    event = sent_contact_event("contact.opt_out", PHONE_B, "STOP")
    payload = event["payload"]
    assert isinstance(payload, dict)
    payload["opt_out"] = "yes"
    response = post_event(client_for(env), env, event)
    assert json_body(response)["result"] == "opted_out"
    assert env.contact(PHONE_B).opted_out is True


# ---- failures ------------------------------------------------------------------------------------


def test_a_failure_releases_the_claim_and_answers_500_so_sent_retries(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_for(env)
    payload = inbound_payload(env, "What are your hours?", PHONE, message_id="sm_flaky")
    real = env.state.inbound.process

    def broken(inbound: object) -> object:
        raise RuntimeError("database went away")

    monkeypatch.setattr(env.state.inbound, "process", broken)
    first = post_event(client, env, payload, delivery_id="msg_flaky")
    assert first.status_code == 500
    assert first.json()["code"] == "processing_failed"
    assert count(env, WebhookEvent) == 0

    monkeypatch.setattr(env.state.inbound, "process", real)
    retry = post_event(client, env, payload, delivery_id="msg_flaky")
    assert retry.status_code == 200
    assert json_body(retry)["result"] == "replied"
    assert len(env.messenger.texts) == 1
    assert [key for key in failure_keys(env) if key.startswith("webhook_failures")] == []


def failure_keys(env: Env) -> list[str]:
    with env.state.db.session() as session:
        return list(session.scalars(select(RateCounter.key)))


def test_an_event_that_keeps_failing_is_stored_and_answered_200_after_three_tries(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = client_for(env)
    payload = inbound_payload(env, "poison marker text", PHONE, message_id="sm_poison")

    def broken(inbound: object) -> object:
        raise RuntimeError("always broken")

    monkeypatch.setattr(env.state.inbound, "process", broken)
    with caplog.at_level(logging.WARNING, logger="support_bot"):
        statuses = [post_event(client, env, payload, delivery_id="msg_poison").status_code for _ in range(3)]
    assert statuses == [500, 500, 200]
    assert count(env, WebhookEvent) == 1
    assert failure_keys(env) == []

    monkeypatch.undo()
    after = post_event(client, env, payload, delivery_id="msg_poison")
    assert json_body(after)["result"] == "duplicate"
    assert env.messenger.texts == []
    assert "poison marker text" not in caplog.text


def test_a_success_after_one_failure_clears_the_counter(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    client = client_for(env)
    payload = inbound_payload(env, "What are your hours?", PHONE, message_id="sm_once")
    real = env.state.inbound.process
    calls = {"n": 0}

    def flaky(inbound: object) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("one bad moment")
        return real(inbound)  # type: ignore[arg-type]

    monkeypatch.setattr(env.state.inbound, "process", flaky)
    assert post_event(client, env, payload, delivery_id="msg_once").status_code == 500
    assert [k for k in failure_keys(env) if k.startswith("webhook_failures")]
    assert post_event(client, env, payload, delivery_id="msg_once").status_code == 200
    assert [k for k in failure_keys(env) if k.startswith("webhook_failures")] == []


def test_a_webhook_on_serverless_hosting_sends_due_held_texts_in_a_background_step(env: Env) -> None:
    env.with_person(PHONE, "Dana")
    env.clock.set(datetime(2026, 12, 15, 3, 0, tzinfo=UTC))  # 22:00 in New York
    held = env.state.outbound.reply_as_person(env.thread().id, "Dana", "Morning note.")
    assert held.status == "held"
    env.clock.set(datetime(2026, 12, 15, 13, 5, tzinfo=UTC))  # 08:05
    plain = client_for(env)
    post_event(plain, env, {"event": "template.approved", "payload": {}})
    assert "Morning note." not in env.messenger.bodies

    serverless = client_for(env, flush_after_requests=True)
    assert post_event(serverless, env, {"event": "template.approved", "payload": {}}).status_code == 200
    assert env.messenger.bodies[-1] == "Morning note."


def test_bodies_and_numbers_never_reach_the_logs(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    client = client_for(env)
    with caplog.at_level(logging.DEBUG):
        receive(client, env, "my secret question about order zebra", PHONE)
        post_event(client, env, {"event": "contact.opt_out", "payload": {"phone_number": PHONE_B}})
        raw_post(client, env.settings.webhook_secret, b"not json", at=int(env.clock().timestamp()))
    assert "zebra" not in caplog.text
    assert PHONE not in caplog.text
    assert PHONE_B not in caplog.text

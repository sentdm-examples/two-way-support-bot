from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from support_bot.messenger_types import MessengerError
from support_bot.models import Message
from support_bot.outbound import SendOutcome
from support_bot.ratelimit import DbCounter

from .conftest import PHONE, PHONE_B, Env, reply_of

Make = Callable[..., Env]

NIGHT = datetime(2026, 12, 15, 6, 30, tzinfo=UTC)  # 22:30 in California
MORNING = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)  # 08:00 in California, quiet hours end


def person(env: Env, text: str = "Happy to help.", *, key: str | None = None, staff: str = "Dana") -> SendOutcome:
    return env.state.outbound.reply_as_person(env.thread().id, staff, text, client_key=key)


def rows(env: Env, direction: str = "out") -> list[Message]:
    return [row for row in env.messages() if row.direction == direction]


@pytest.fixture
def held_thread(env: Env) -> Env:
    """A thread a person holds, with the bot's first answer already sent and forgotten."""
    env.with_person()
    env.messenger.texts.clear()
    env.messenger.keys.clear()
    return env


# ---- the bot's reply --------------------------------------------------------------------------------------------


def test_a_bot_reply_goes_to_the_customer_on_the_channel_they_used(env: Env) -> None:
    env.inbound("what are your hours", channel="whatsapp")
    (sent,) = env.messenger.texts
    assert (sent.to, sent.channel) == (PHONE, "whatsapp")
    assert sent.body == env.state.bot.say(env.state.knowledge.intent("hours").answer or "")
    assert sent.idempotency_key == "reply:sm_in_1"
    (row,) = rows(env)
    assert (row.sender, row.status, row.sent_message_id, row.channel) == ("bot", "queued", "sent_msg_1", "whatsapp")


def test_a_second_reply_for_the_same_inbound_message_is_never_sent(env: Env) -> None:
    thread = env.open_thread()
    again = env.state.outbound.reply_as_bot(thread.id, "A different answer", inbound_message_id="sm_in_1")
    assert (again.status, again.ok) == ("duplicate", True)
    assert len(env.messenger.texts) == 1
    assert len(rows(env)) == 1


@pytest.mark.parametrize("state", ["waiting", "with_person", "closed"])
def test_the_bot_stays_quiet_when_it_does_not_hold_the_thread(env: Env, state: str) -> None:
    thread = env.open_thread()
    env.messenger.texts.clear()
    env.force_state(state, assigned_to="Dana" if state == "with_person" else None)
    outcome = env.state.outbound.reply_as_bot(thread.id, "Hello", inbound_message_id="sm_new")
    assert (outcome.status, outcome.reason) == ("skipped", "not_bot_state")
    assert env.messenger.texts == []
    assert len(rows(env)) == 1  # only the first answer


# ---- a person's reply -------------------------------------------------------------------------------------------


def test_a_person_reply_is_recorded_with_who_sent_it(held_thread: Env) -> None:
    outcome = person(held_thread, "Your bag ships today.", key="c1")
    assert (outcome.status, outcome.ok) == ("sent", True)
    (text,) = held_thread.messenger.texts
    assert (text.to, text.body) == (PHONE, "Your bag ships today.")
    assert text.idempotency_key.startswith("staff:")
    row = rows(held_thread)[-1]
    assert (row.sender, row.author, row.kind, row.status) == ("person", "Dana", "text", "queued")


def test_only_the_person_who_holds_the_thread_can_reply(env: Env) -> None:
    env.open_thread()
    before_taking = person(env)
    assert (before_taking.status, before_taking.reason) == ("refused", "not_with_person")
    env.state.threads.take(env.thread().id, "Dana")
    other = person(env, staff="Sam")
    assert (other.status, other.reason) == ("refused", "not_assigned")
    assert person(env, staff="Dana").ok
    assert len(env.messenger.texts) == 2  # the first bot answer and Dana's reply


def test_a_missing_thread_and_a_blank_staff_name_are_refusals_not_errors(held_thread: Env) -> None:
    missing = held_thread.state.outbound.reply_as_person("nope", "Dana", "hi")
    assert (missing.status, missing.reason) == ("refused", "thread_not_found")
    blank = held_thread.state.outbound.reply_as_person(held_thread.thread().id, "  ", "hi")
    assert blank.status == "refused"
    assert held_thread.messenger.texts == []


# ---- opt outs ---------------------------------------------------------------------------------------------------


def test_nothing_goes_to_a_contact_who_opted_out(held_thread: Env) -> None:
    held_thread.inbound("STOP")
    text = person(held_thread)
    assert (text.status, text.reason, text.ok) == ("refused", "opted_out", False)
    assert "opted out" in text.message
    template = held_thread.state.outbound.send_follow_up_template(held_thread.thread().id, "Dana")
    assert template.reason == "opted_out"
    assert held_thread.messenger.texts == []
    assert held_thread.messenger.templates == []
    refusal = held_thread.events()[-1]
    assert (refusal.kind, refusal.reason, refusal.actor) == ("send_refused", "opted_out", "Dana")


# ---- WhatsApp window --------------------------------------------------------------------------------------------


def test_whatsapp_free_text_is_refused_after_24_hours_and_the_template_is_offered(env: Env) -> None:
    env.with_person(channel="whatsapp")
    env.clock.advance(hours=23, minutes=59, seconds=59)
    assert person(env, "Still inside the window").status == "sent"
    env.clock.advance(seconds=1)
    refused = person(env, "Now outside it")
    assert (refused.status, refused.reason, refused.template_offered, refused.ok) == (
        "refused",
        "window_closed",
        True,
        False,
    )
    assert "24 hour" in refused.message
    assert "template" in (refused.fix or "")
    assert [item.body for item in env.messenger.texts][-1] == "Still inside the window"


def test_the_follow_up_template_goes_out_when_the_window_is_closed(env: Env) -> None:
    env.inbound("hi", channel="whatsapp", name="Ava Brooks")
    env.state.threads.take(env.thread().id, "Dana")
    env.clock.advance(days=3)
    assert person(env).reason == "window_closed"
    outcome = env.state.outbound.send_follow_up_template(env.thread().id, "Dana", client_key="t1")
    assert outcome.status == "sent"
    (template,) = env.messenger.templates
    assert template.template == "support_follow_up"
    assert template.parameters == {"customer_name": "Ava", "business_name": "Harbor Coffee Roasters"}
    assert (template.to, template.channel) == (PHONE, "whatsapp")
    row = rows(env)[-1]
    assert (row.kind, row.sender, row.author, row.status) == ("template", "person", "Dana", "queued")


def test_a_contact_without_a_name_is_greeted_as_there(env: Env) -> None:
    env.with_person()
    env.state.outbound.send_follow_up_template(env.thread().id, "Dana")
    assert env.messenger.templates[0].parameters["customer_name"] == "there"


def test_the_template_follows_the_same_ownership_rule(env: Env) -> None:
    env.open_thread()
    outcome = env.state.outbound.send_follow_up_template(env.thread().id, "Dana")
    assert (outcome.status, outcome.reason) == ("refused", "not_with_person")
    assert env.messenger.templates == []


def test_sent_saying_the_window_is_closed_offers_the_template_too(held_thread: Env) -> None:
    held_thread.messenger.fail_next(MessengerError("window_closed", "The window is closed.", code="WHATSAPP_TEMPLATE"))
    outcome = person(held_thread)
    assert (outcome.status, outcome.reason, outcome.template_offered) == ("failed", "window_closed", True)


# ---- quiet hours ------------------------------------------------------------------------------------------------


def test_a_staff_text_at_night_is_held_and_says_when_it_goes(held_thread: Env) -> None:
    env = held_thread
    env.clock.set(NIGHT)
    outcome = person(env, "Your replacement is on the way.", key="n1")
    assert (outcome.status, outcome.reason, outcome.ok) == ("held", "quiet_hours", True)
    assert outcome.send_after == MORNING
    assert "08:00 PST" in outcome.message
    assert env.messenger.texts == []
    row = rows(env)[-1]
    assert (row.status, row.send_after) == ("held", MORNING)
    held = [event for event in env.events() if event.kind == "held"]
    assert len(held) == 1
    assert "08:00 PST" in held[0].detail

    env.clock.set(MORNING - timedelta(seconds=1))
    assert env.state.outbound.flush().sent == 0
    env.clock.set(MORNING)
    assert env.state.outbound.flush().sent == 1
    assert [item.body for item in env.messenger.texts] == ["Your replacement is on the way."]
    assert rows(env)[-1].status == "queued"
    assert env.state.outbound.flush().sent == 0
    assert len(env.messenger.texts) == 1


def test_sending_the_same_held_text_again_does_not_queue_a_second_copy(held_thread: Env) -> None:
    env = held_thread
    env.clock.set(NIGHT)
    first = person(env, "One", key="same")
    second = person(env, "One", key="same")
    assert (first.status, second.status) == ("held", "held")
    assert second.message_id == first.message_id
    assert len(rows(env)) == 2  # the first bot answer and one held text


def test_the_bot_reply_at_night_is_held_too(env: Env) -> None:
    env.clock.set(NIGHT)
    result = env.inbound("what are your hours")
    assert result.reply is not None
    assert (result.reply.status, result.reply.send_after) == ("held", MORNING)
    assert env.messenger.texts == []
    env.clock.set(MORNING)
    assert env.state.outbound.flush().sent == 1
    assert len(env.messenger.texts) == 1


def test_a_held_text_is_dropped_when_the_thread_changed_hands(held_thread: Env) -> None:
    env = held_thread
    env.clock.set(NIGHT)
    person(env)
    env.state.threads.release(env.thread().id, "Dana")
    env.clock.set(MORNING)
    result = env.state.outbound.flush()
    assert (result.sent, result.cancelled) == (0, 1)
    assert env.messenger.texts == []
    assert env.events()[-1].kind == "held_cancelled"
    assert rows(env)[-1].status == "cancelled"


def test_a_held_bot_reply_is_dropped_when_a_person_took_the_thread(env: Env) -> None:
    env.clock.set(NIGHT)
    env.inbound("what are your hours")
    env.state.threads.take(env.thread().id, "Dana")
    env.clock.set(MORNING)
    assert env.state.outbound.flush().cancelled == 1
    assert env.messenger.texts == []


def test_a_held_text_is_dropped_when_the_contact_opts_out_meanwhile(held_thread: Env) -> None:
    env = held_thread
    env.clock.set(NIGHT)
    person(env)
    env.inbound("STOP", at=NIGHT)
    env.clock.set(MORNING)
    assert env.state.outbound.flush().cancelled == 1
    assert env.messenger.texts == []


def test_whatsapp_is_not_held_by_quiet_hours(env: Env) -> None:
    env.clock.set(NIGHT - timedelta(hours=1))
    env.with_person(channel="whatsapp")
    env.messenger.texts.clear()
    env.clock.set(NIGHT)
    assert person(env).status == "sent"


def test_a_template_to_an_sms_contact_waits_for_quiet_hours_to_end(held_thread: Env) -> None:
    held_thread.clock.set(NIGHT)
    outcome = held_thread.state.outbound.send_follow_up_template(held_thread.thread().id, "Dana")
    assert (outcome.status, outcome.send_after) == ("held", MORNING)
    held_thread.clock.set(MORNING)
    assert held_thread.state.outbound.flush().sent == 1
    assert len(held_thread.messenger.templates) == 1


# ---- limits -----------------------------------------------------------------------------------------------------


def test_the_bot_cannot_flood_one_contact(make_env: Make) -> None:
    env = make_env(bot_replies_per_contact_per_hour=2)
    results = [env.inbound(text) for text in ("hours", "shipping", "returns")]
    assert [r.reply.status if r.reply else None for r in results] == ["sent", "sent", "refused"]
    assert reply_of(results[2]).reason == "rate_limited"
    assert len(env.messenger.texts) == 2
    other = env.inbound("hours", phone=PHONE_B)
    assert reply_of(other).status == "sent"
    env.clock.advance(hours=1)
    again = env.inbound("contact")
    assert reply_of(again).status == "sent"
    assert env.event_kinds().count("send_refused") == 1


def test_staff_sends_are_limited_per_person_per_minute(make_env: Make) -> None:
    env = make_env(staff_sends_per_minute=2)
    env.with_person()
    env.open_thread(PHONE_B)
    env.state.threads.take(env.thread(PHONE_B).id, "Sam")
    sent = [person(env, f"Message {n}").status for n in range(3)]
    assert sent == ["sent", "sent", "refused"]
    limited = person(env, "One more")
    assert (limited.reason, limited.retryable) == ("rate_limited", True)
    sam = env.state.outbound.reply_as_person(env.thread(PHONE_B).id, "Sam", "Hello from Sam")
    assert sam.status == "sent"
    env.clock.advance(seconds=60)
    assert person(env, "Later").status == "sent"


def test_a_refused_send_does_not_use_up_the_limit(make_env: Make) -> None:
    env = make_env(staff_sends_per_minute=1)
    env.inbound("hi", channel="whatsapp")
    env.state.threads.take(env.thread().id, "Dana")
    env.clock.advance(days=2)
    assert person(env).reason == "window_closed"
    assert person(env).reason == "window_closed"
    assert env.state.outbound.send_follow_up_template(env.thread().id, "Dana").status == "sent"
    assert env.state.outbound.send_follow_up_template(env.thread().id, "Dana").reason == "rate_limited"


def test_the_message_length_cap_counts_the_trimmed_text(env: Env) -> None:
    cap = env.settings.max_message_chars
    env.with_person()
    exact = person(env, "x" * cap)
    padded = person(env, "   " + "y" * cap + "   ")
    over = person(env, "z" * (cap + 1))
    blank = person(env, "   \n ")
    assert (exact.status, padded.status) == ("sent", "sent")
    assert (over.status, over.reason) == ("refused", "too_long")
    assert (blank.status, blank.reason) == ("refused", "empty")
    assert [item.body for item in env.messenger.texts][-2:] == ["x" * cap, "y" * cap]
    assert len([item for item in rows(env) if item.sender == "person"]) == 2


def test_a_smaller_cap_is_enforced_and_must_fit_the_knowledge_file(make_env: Make) -> None:
    from support_bot.knowledge import KnowledgeError

    with pytest.raises(KnowledgeError, match="over the limit"):
        make_env(max_message_chars=100)
    env = make_env(max_message_chars=400)
    env.with_person()
    assert person(env, "x" * 401).reason == "too_long"
    assert person(env, "x" * 400).status == "sent"


# ---- failures from Sent -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("delivered", [True, False])
def test_an_ambiguous_failure_keeps_the_key_so_a_retry_cannot_send_twice(held_thread: Env, delivered: bool) -> None:
    env = held_thread
    env.messenger.fail_next(MessengerError("unavailable", "timed out", ambiguous=True), delivered=delivered)
    first = person(env, "Your bag ships today.", key="c1")
    assert (first.status, first.reason, first.retryable) == ("unconfirmed", "unconfirmed", True)
    (row,) = rows(env)[-1:]
    assert row.status == "unconfirmed"
    key = row.idempotency_key
    assert key is not None
    assert ":failed:" not in key

    retry = person(env, "Your bag ships today.", key="c1")
    assert retry.status == "sent"
    assert env.messenger.keys == [key, key]
    assert len(env.messenger.texts) == 1  # Sent dropped the repeat or never saw the first
    sent_rows = [item for item in rows(env) if item.sender == "person"]
    assert len(sent_rows) == 1
    assert (sent_rows[0].status, sent_rows[0].idempotency_key) == ("queued", key)


def test_a_surprise_exception_is_treated_as_ambiguous_and_leaks_nothing(held_thread: Env) -> None:
    held_thread.messenger.fail_next(RuntimeError(f"boom for {PHONE} with key sk_live_secret"))
    outcome = person(held_thread, key="c1")
    assert (outcome.status, outcome.reason) == ("unconfirmed", "unconfirmed")
    assert "boom" not in outcome.message
    assert PHONE not in outcome.message
    stored = " ".join(str(item.reason) for item in rows(held_thread))
    assert "sk_live_secret" not in stored
    assert PHONE not in stored


def test_a_definite_failure_retires_the_key_and_a_retry_uses_a_new_one(held_thread: Env) -> None:
    env = held_thread
    env.messenger.fail_next(MessengerError("rejected", "Sent rejected the message.", code="VALIDATION_001"))
    failed = person(env, "Hello", key="c1")
    assert (failed.status, failed.reason, failed.retryable) == ("failed", "rejected", False)
    first_row = rows(env)[-1]
    assert first_row.status == "failed"
    assert ":failed:" in (first_row.idempotency_key or "")
    assert "VALIDATION_001" in (first_row.reason or "")

    retry = person(env, "Hello", key="c1")
    assert retry.status == "sent"
    first_key, second_key = env.messenger.keys
    assert first_key != second_key
    assert second_key == first_key + ":r1"
    assert [item.status for item in rows(env) if item.sender == "person"] == ["failed", "queued"]
    again = person(env, "Hello", key="c1")  # the same request once more is a duplicate of the one that worked
    assert again.status == "duplicate"
    assert len(env.messenger.texts) == 1


def test_a_second_definite_failure_gets_the_next_key(held_thread: Env) -> None:
    env = held_thread
    for _ in range(2):
        env.messenger.fail_next(MessengerError("rejected", "no"))
        assert person(env, key="c1").status == "failed"
    assert person(env, key="c1").status == "sent"
    base = env.messenger.keys[0]
    assert env.messenger.keys == [base, f"{base}:r1", f"{base}:r2"]


def test_sent_reporting_an_opt_out_marks_the_contact_and_stops_later_sends(held_thread: Env) -> None:
    env = held_thread
    env.messenger.fail_next(MessengerError("opted_out", "The contact opted out.", code="BUSINESS_004"))
    outcome = person(env)
    assert (outcome.status, outcome.reason) == ("failed", "opted_out")
    assert env.contact().opted_out is True
    assert "opted_out" in env.event_kinds()
    calls = len(env.messenger.keys)
    assert person(env).reason == "opted_out"
    assert len(env.messenger.keys) == calls


def test_failure_text_never_keeps_a_full_phone_number(held_thread: Env) -> None:
    held_thread.messenger.fail_next(MessengerError("rejected", f"Bad destination {PHONE}.", code="VALIDATION_009"))
    outcome = person(held_thread)
    row = rows(held_thread)[-1]
    assert PHONE not in (row.reason or "")
    assert "+1***0101" in (row.reason or "")
    assert PHONE not in outcome.message
    events = " ".join(event.detail for event in held_thread.events())
    assert PHONE not in events


@pytest.mark.parametrize(
    ("kind", "reason", "retryable"),
    [("auth", "auth", False), ("rate_limit", "rate_limited", True), ("unavailable", "unavailable", True)],
)
def test_other_sent_errors_become_safe_outcomes(held_thread: Env, kind: str, reason: str, retryable: bool) -> None:
    held_thread.messenger.fail_next(MessengerError(kind, "internal detail", code="X_1"))  # type: ignore[arg-type]
    outcome = person(held_thread)
    assert (outcome.status, outcome.reason, outcome.retryable) == ("failed", reason, retryable)
    assert "internal detail" not in outcome.message


def test_flush_retries_an_unconfirmed_bot_reply_under_the_same_key(env: Env) -> None:
    env.messenger.fail_next(MessengerError("unavailable", "lost", ambiguous=True), delivered=True)
    result = env.inbound("what are your hours")
    assert reply_of(result).status == "unconfirmed"
    env.clock.advance(seconds=10)
    assert env.state.outbound.flush().sent == 0  # too soon, the first try may still be in flight
    env.clock.advance(seconds=60)
    assert env.state.outbound.flush().sent == 1
    assert env.messenger.keys == ["reply:sm_in_1", "reply:sm_in_1"]
    assert len(env.messenger.texts) == 1
    assert rows(env)[0].status == "queued"


def test_flush_does_not_resend_a_definite_failure(env: Env) -> None:
    env.messenger.fail_next(MessengerError("rejected", "no"))
    env.inbound("what are your hours")
    env.clock.advance(minutes=10)
    assert env.state.outbound.flush().sent == 0
    assert len(env.messenger.keys) == 1


# ---- delivery status --------------------------------------------------------------------------------------------


def test_a_status_never_moves_a_message_backwards(held_thread: Env) -> None:
    person(held_thread, "Hello")
    sent_id = rows(held_thread)[-1].sent_message_id
    assert sent_id is not None
    service = held_thread.state.outbound
    assert service.apply_status(sent_id, "SENT")
    assert service.apply_status(sent_id, "DELIVERED", price=0.0079)
    late = service.apply_status(sent_id, "sent")
    assert late is not None
    with held_thread.state.db.session() as session:
        row = session.scalar(select(Message).where(Message.sent_message_id == sent_id))
        assert row is not None
        assert (row.status, row.price) == ("delivered", 0.0079)
    assert service.apply_status("unknown_id", "delivered") is None


def test_a_failed_delivery_is_recorded_with_its_reason_in_the_timeline(held_thread: Env) -> None:
    person(held_thread, "Hello")
    sent_id = rows(held_thread)[-1].sent_message_id or ""
    held_thread.state.outbound.apply_status(sent_id, "failed", reason=f"DELIVERY_004: blocked for {PHONE}")
    row = rows(held_thread)[-1]
    assert row.status == "failed"
    assert PHONE not in (row.reason or "")
    event = held_thread.events()[-1]
    assert (event.kind, event.reason, event.actor) == ("delivery_failed", "failed", "sent")
    assert "DELIVERY_004" in event.detail
    held_thread.state.outbound.apply_status(sent_id, "queued")
    assert rows(held_thread)[-1].status == "failed"


# ---- retries run the same checks as a first send -----------------------------------------------------------------


def unconfirmed_person_text(env: Env, text: str = "Your bag ships today.", key: str = "c1") -> SendOutcome:
    env.messenger.fail_next(MessengerError("unavailable", "timed out", ambiguous=True))
    outcome = person(env, text, key=key)
    assert outcome.status == "unconfirmed"
    return outcome


def test_a_stop_after_an_unconfirmed_text_keeps_the_retry_from_sending(held_thread: Env) -> None:
    env = held_thread
    unconfirmed_person_text(env)
    env.inbound("STOP")
    env.clock.advance(seconds=90)
    result = env.state.outbound.flush()
    assert (result.sent, result.cancelled) == (0, 1)
    assert len(env.messenger.keys) == 1  # only the first, unconfirmed attempt ever reached the messenger
    row = rows(env)[-1]
    assert (row.status, row.reason) == ("cancelled", "opted_out")
    event = env.events()[-1]
    assert (event.kind, event.reason) == ("retry_cancelled", "opted_out")
    env.clock.advance(minutes=10)
    assert env.state.outbound.flush().sent == 0


def test_repeating_the_request_after_a_stop_is_refused_not_resent(held_thread: Env) -> None:
    env = held_thread
    unconfirmed_person_text(env)
    env.inbound("STOP")
    again = person(env, "Your bag ships today.", key="c1")
    assert (again.status, again.reason, again.ok) == ("refused", "opted_out", False)
    assert len(env.messenger.keys) == 1
    assert rows(env)[-1].status == "cancelled"
    assert person(env, "Your bag ships today.", key="c1").reason == "opted_out"  # and it stays cancelled


def test_quiet_hours_starting_before_the_retry_stop_the_retry(env: Env) -> None:
    env.clock.set(datetime(2026, 12, 15, 4, 50, tzinfo=UTC))  # 20:50 in California, ten minutes before quiet hours
    env.with_person()
    env.messenger.texts.clear()
    env.messenger.keys.clear()
    unconfirmed_person_text(env)
    env.clock.set(datetime(2026, 12, 15, 5, 5, tzinfo=UTC))  # 21:05
    result = env.state.outbound.flush()
    assert (result.sent, result.cancelled) == (0, 1)
    row = rows(env)[-1]
    assert (row.status, row.reason) == ("cancelled", "quiet_hours")
    assert env.events()[-1].kind == "retry_cancelled"
    assert len(env.messenger.keys) == 1


def test_repeating_the_request_during_quiet_hours_says_so(env: Env) -> None:
    env.clock.set(datetime(2026, 12, 15, 4, 50, tzinfo=UTC))
    env.with_person()
    env.messenger.keys.clear()
    unconfirmed_person_text(env)
    env.clock.set(datetime(2026, 12, 15, 5, 5, tzinfo=UTC))
    again = person(env, "Your bag ships today.", key="c1")
    assert (again.status, again.reason) == ("refused", "quiet_hours")
    assert "not sent again" in again.message
    assert len(env.messenger.keys) == 1


def test_a_bot_text_is_not_resent_after_a_person_took_the_thread(env: Env) -> None:
    env.messenger.fail_next(MessengerError("unavailable", "lost", ambiguous=True))
    result = env.inbound("what are your hours")
    assert reply_of(result).status == "unconfirmed"
    env.state.threads.take(env.thread().id, "Dana")
    env.clock.advance(seconds=90)
    flushed = env.state.outbound.flush()
    assert (flushed.sent, flushed.cancelled) == (0, 1)
    assert len(env.messenger.keys) == 1
    row = rows(env)[0]
    assert (row.status, row.reason) == ("cancelled", "not_bot_state")


def test_a_person_text_is_not_resent_after_the_thread_was_released(held_thread: Env) -> None:
    env = held_thread
    unconfirmed_person_text(env)
    env.state.threads.release(env.thread().id, "Dana")
    env.clock.advance(seconds=90)
    assert env.state.outbound.flush().cancelled == 1
    assert len(env.messenger.keys) == 1
    assert rows(env)[-1].reason == "not_assigned"


def test_an_unconfirmed_text_that_still_passes_every_check_is_resent_under_its_key(held_thread: Env) -> None:
    env = held_thread
    unconfirmed_person_text(env)
    env.clock.advance(seconds=90)
    assert env.state.outbound.flush().sent == 1
    assert env.messenger.keys[0] == env.messenger.keys[1]
    assert rows(env)[-1].status == "queued"


def test_a_stale_pending_row_is_checked_before_it_is_sent_again(held_thread: Env) -> None:
    env = held_thread
    person(env, "Hello", key="p1")
    row = rows(env)[-1]
    from sqlalchemy import update

    with env.state.db.session() as session:  # as if the process died before the call to Sent finished
        session.execute(update(Message).where(Message.id == row.id).values(status="pending", sent_message_id=None))
        session.commit()
    env.inbound("STOP")
    env.clock.advance(seconds=90)
    assert env.state.outbound.flush().cancelled == 1
    assert len(env.messenger.keys) == 1


def test_a_held_text_whose_window_closed_is_dropped_not_held_forever(env: Env) -> None:
    env.inbound("hi", channel="whatsapp")
    env.state.threads.take(env.thread().id, "Dana")
    env.messenger.texts.clear()
    with env.state.db.session() as session:  # a held row from before the window closed
        from support_bot.models import new_id

        thread = env.thread()
        session.add(
            Message(
                id=new_id(),
                thread_id=thread.id,
                direction="out",
                sender="person",
                author="Dana",
                body="late",
                channel="whatsapp",
                status="held",
                idempotency_key="held-1",
                send_after=env.clock(),
                created_at=env.clock(),
                updated_at=env.clock(),
            )
        )
        session.commit()
    env.clock.advance(hours=30)
    result = env.state.outbound.flush()
    assert (result.sent, result.cancelled, result.held_again) == (0, 1, 0)
    assert env.messenger.texts == []


# ---- reusing a client key ---------------------------------------------------------------------------------------


def test_the_same_client_key_with_different_text_is_a_conflict(held_thread: Env) -> None:
    env = held_thread
    first = person(env, "Your bag ships today.", key="k1")
    assert first.status == "sent"
    other = person(env, "A completely different message.", key="k1")
    assert (other.status, other.reason, other.ok) == ("conflict", "key_conflict", False)
    assert other.message_id == first.message_id
    assert env.messenger.bodies == ["Your bag ships today."]
    assert person(env, "  Your bag ships today.  ", key="k1").status == "duplicate"  # same text, so a plain repeat


def test_the_text_hash_is_stored_and_a_conflict_also_covers_an_unconfirmed_send(held_thread: Env) -> None:
    env = held_thread
    unconfirmed_person_text(env, "First wording", key="k2")
    assert rows(env)[-1].text_hash is not None
    changed = person(env, "Second wording", key="k2")
    assert changed.status == "conflict"
    assert len(env.messenger.keys) == 1  # nothing was sent for the changed text, and the first stays unconfirmed
    assert rows(env)[-1].status == "unconfirmed"


def test_a_bot_reply_for_the_same_inbound_id_is_a_duplicate_not_a_conflict(env: Env) -> None:
    thread = env.open_thread()
    again = env.state.outbound.reply_as_bot(thread.id, "Other words", inbound_message_id="sm_in_1")
    assert again.status == "duplicate"


# ---- the staff limiter key --------------------------------------------------------------------------------------


def test_the_staff_limit_follows_the_limit_key_not_the_display_name(make_env: Make) -> None:
    env = make_env(staff_sends_per_minute=1)
    env.open_thread(PHONE)
    env.open_thread(PHONE_B)
    env.state.threads.take(env.thread(PHONE).id, "Dana #ab12")
    env.state.threads.take(env.thread(PHONE_B).id, "Dana #cd34")
    outbound = env.state.outbound
    first = outbound.reply_as_person(env.thread(PHONE).id, "Dana #ab12", "One", limit_key="ab12")
    assert first.status == "sent"
    again = outbound.reply_as_person(env.thread(PHONE).id, "Dana #ab12", "Two", limit_key="ab12")
    assert again.reason == "rate_limited"
    # The same display name with another staff id has its own budget.
    other = outbound.reply_as_person(env.thread(PHONE_B).id, "Dana #cd34", "Three", limit_key="cd34")
    assert other.status == "sent"
    # Changing the name does not buy a new budget while the staff id stays the same.
    env.state.threads.release(env.thread(PHONE_B).id, "Dana #cd34")
    env.state.threads.take(env.thread(PHONE_B).id, "Renamed #ab12")
    renamed = outbound.reply_as_person(env.thread(PHONE_B).id, "Renamed #ab12", "Four", limit_key="ab12")
    assert renamed.reason == "rate_limited"
    template = outbound.send_follow_up_template(env.thread(PHONE).id, "Dana #ab12", limit_key="ab12")
    assert template.reason == "rate_limited"


def test_a_name_with_a_staff_id_suffix_is_kept_whole(held_thread: Env) -> None:
    env = held_thread
    env.state.threads.release(env.thread().id, "Dana")
    env.state.threads.take(env.thread().id, "Dana Reyes #ab12")
    assert env.thread().assigned_to == "Dana Reyes #ab12"
    assert env.state.outbound.reply_as_person(env.thread().id, "Dana Reyes #ab12", "Hi", limit_key="ab12").ok


def test_a_very_long_limit_key_does_not_overflow_the_counter_key(held_thread: Env) -> None:
    assert person(held_thread).status == "sent"
    outcome = held_thread.state.outbound.reply_as_person(held_thread.thread().id, "Dana", "Hi", limit_key="X" * 500)
    assert outcome.status == "sent"


# ---- caps across every contact ----------------------------------------------------------------------------------

THIRD = "+14155550103"
FOURTH = "+14155550104"


def test_the_global_hourly_cap_stops_the_bot_for_every_contact(make_env: Make) -> None:
    env = make_env(max_bot_replies_per_hour=3)
    replies = [env.inbound("hours", phone=phone) for phone in (PHONE, PHONE_B, THIRD, FOURTH)]
    assert [reply_of(item).status for item in replies] == ["sent", "sent", "sent", "refused"]
    assert reply_of(replies[3]).reason == "global_limit"
    assert len(env.messenger.texts) == 3
    event = next(e for e in env.events(FOURTH) if e.kind == "send_refused")
    assert event.reason == "global_limit"
    # The refused send used none of the fourth contact's own allowance.
    counter = DbCounter(env.state.db, env.clock)
    assert counter.count(f"bot:{env.contact(FOURTH).id}", 3600) == 0
    assert counter.count(f"botday:{env.contact(FOURTH).id}", 86400) == 0
    env.clock.advance(hours=1)
    assert reply_of(env.inbound("shipping", phone=FOURTH)).status == "sent"


def test_the_global_daily_cap_holds_across_hours(make_env: Make) -> None:
    env = make_env(max_bot_replies_per_day=2)
    assert reply_of(env.inbound("hours", phone=PHONE)).status == "sent"
    env.clock.advance(hours=2)
    assert reply_of(env.inbound("hours", phone=PHONE_B)).status == "sent"
    env.clock.advance(hours=2)
    third = reply_of(env.inbound("hours", phone=THIRD))
    assert (third.status, third.reason) == ("refused", "global_limit")
    env.clock.advance(days=1)
    assert reply_of(env.inbound("hours", phone=THIRD)).status == "sent"


def test_a_contact_has_a_daily_cap_on_top_of_the_hourly_one(make_env: Make) -> None:
    env = make_env(bot_replies_per_contact_per_day=3, bot_replies_per_contact_per_hour=2)
    outcomes = []
    for text in ("hours", "shipping"):
        outcomes.append(reply_of(env.inbound(text)))
    env.clock.advance(hours=1)
    outcomes.append(reply_of(env.inbound("returns")))
    env.clock.advance(hours=1)
    outcomes.append(reply_of(env.inbound("contact")))
    assert [o.status for o in outcomes] == ["sent", "sent", "sent", "refused"]
    assert outcomes[3].reason == "daily_limit"
    other = reply_of(env.inbound("hours", phone=PHONE_B))
    assert other.status == "sent"
    env.clock.advance(days=1)
    assert reply_of(env.inbound("contact")).status == "sent"


def test_staff_replies_do_not_use_the_bot_caps(make_env: Make) -> None:
    env = make_env(max_bot_replies_per_hour=1, staff_sends_per_minute=5)
    env.with_person()
    for number in range(3):
        assert person(env, f"Message {number}").status == "sent"


def test_a_global_cap_refusal_leaves_the_other_counts_alone(make_env: Make) -> None:
    env = make_env(max_bot_replies_per_hour=1, bot_replies_per_contact_per_hour=5)
    env.inbound("hours", phone=PHONE)
    refused = env.inbound("hours", phone=PHONE_B)
    assert reply_of(refused).reason == "global_limit"
    counter = DbCounter(env.state.db, env.clock)
    assert counter.count(f"bot:{env.contact(PHONE_B).id}", 3600) == 0


# ---- countries and compliance replies ---------------------------------------------------------------------------


def test_the_bot_cannot_be_made_to_text_a_number_outside_the_allowed_countries(env: Env) -> None:
    record = env.state.threads.record_inbound(env.inbound_message("hi", phone="+442079460958"))
    outcome = env.state.outbound.reply_as_bot(record.thread.id, "Hello", inbound_message_id="sm_in_9")
    assert (outcome.status, outcome.reason) == ("refused", "country_blocked")
    assert env.messenger.texts == []


def test_a_person_can_still_answer_a_number_outside_the_list(env: Env) -> None:
    record = env.state.threads.record_inbound(env.inbound_message("hi", phone="+442079460958"))
    env.state.threads.take(record.thread.id, "Dana")
    assert env.state.outbound.reply_as_person(record.thread.id, "Dana", "Hello").status == "sent"


def test_a_notice_marked_as_compliance_reaches_an_opted_out_contact_but_other_notices_do_not(env: Env) -> None:
    thread = env.open_thread()
    env.inbound("STOP")
    env.messenger.texts.clear()
    plain = env.state.outbound.send_notice(thread.id, "Hello", inbound_message_id="sm_x1")
    assert (plain.status, plain.reason) == ("refused", "opted_out")
    helped = env.state.outbound.send_notice(thread.id, "Help text", inbound_message_id="sm_x2", compliance=True)
    assert helped.status == "sent"
    assert env.messenger.bodies == ["Help text"]


# ---- sender profiles --------------------------------------------------------------------------------------------


def test_every_send_for_a_thread_carries_the_account_the_contact_last_wrote_to(env: Env) -> None:
    env.inbound("hi", channel="whatsapp", account_id="acct_profile")
    assert env.messenger.accounts == ["acct_profile"]  # the bot reply
    env.state.threads.take(env.thread().id, "Dana")
    assert person(env, "On it.", key="p1").status == "sent"
    assert env.state.outbound.send_follow_up_template(env.thread().id, "Dana", client_key="t1").status == "sent"
    assert env.messenger.accounts == ["acct_profile"] * 3


def test_a_thread_without_an_account_sends_without_one(env: Env) -> None:
    env.inbound("hi")
    assert env.messenger.accounts == [None]


def test_a_held_text_keeps_the_profile_when_it_is_released(env: Env) -> None:
    env.inbound("hi", account_id="acct_profile")
    env.state.threads.take(env.thread().id, "Dana")
    env.messenger.accounts.clear()
    env.clock.set(NIGHT)
    assert person(env, "First thing tomorrow.", key="h1").status == "held"
    assert env.messenger.accounts == []
    env.clock.set(MORNING)
    assert env.state.outbound.flush().sent == 1
    assert env.messenger.accounts == ["acct_profile"]


def test_a_retried_send_keeps_the_profile(env: Env) -> None:
    env.messenger.fail_next(MessengerError("unavailable", "lost", ambiguous=True), delivered=True)
    env.inbound("what are your hours", account_id="acct_profile")
    env.clock.advance(seconds=90)
    assert env.state.outbound.flush().sent == 1
    assert env.messenger.accounts == ["acct_profile", "acct_profile"]


def test_a_retry_after_a_definite_failure_keeps_the_profile(env: Env) -> None:
    env.inbound("hi", account_id="acct_profile")
    env.state.threads.take(env.thread().id, "Dana")
    env.messenger.fail_next(MessengerError("rejected", "no"))
    assert person(env, "Hello", key="r1").status == "failed"
    assert person(env, "Hello", key="r1").status == "sent"
    assert env.messenger.accounts[-2:] == ["acct_profile", "acct_profile"]


def test_held_release_and_timeline_use_the_recipient_zone(env: Env) -> None:
    phone = "+12135550123"
    env.clock.set(datetime(2026, 12, 14, 19, 0, tzinfo=UTC))
    thread = env.with_person(phone)
    env.clock.set(datetime(2026, 12, 15, 6, 30, tzinfo=UTC))
    sent_before = len(env.messenger.texts)
    for _ in range(2):
        result = env.state.outbound.reply_as_person(thread.id, "Dana", "Ready.", client_key="west")
        assert result.status == "held"
        assert result.send_after == datetime(2026, 12, 15, 16, 0, tzinfo=UTC)
        assert "08:00 PST" in result.message
    held = [event for event in env.events(phone) if event.kind == "held"]
    assert len(held) == 1
    assert "08:00 PST" in held[0].detail
    env.clock.set(datetime(2026, 12, 15, 13, 0, tzinfo=UTC))
    # An old held row may have been scheduled for the shop's opening.
    with env.state.db.session() as session:
        row = session.get(Message, result.message_id)
        assert row is not None
        row.send_after = env.clock()
        session.commit()
    flush = env.state.outbound.flush()
    assert (flush.sent, flush.held_again) == (0, 1)
    assert len(env.messenger.texts) == sent_before
    env.clock.advance(hours=3)
    assert env.state.outbound.flush().sent == 1
    assert len(env.messenger.texts) == sent_before + 1

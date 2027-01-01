from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from support_bot.handoff import InboundResult
from support_bot.messenger_types import MessengerError
from support_bot.threads import INBOUND_LEASE_SECONDS

from .conftest import PHONE_B, STRANGER, Env, reply_of

Make = Callable[..., Env]


def intent_text(env: Env, intent: str) -> str:
    return env.state.bot.say(env.state.knowledge.intent(intent).answer or "")


def notice(env: Env) -> str:
    return env.state.bot.message("handoff_notice")


# ---- answers ----------------------------------------------------------------------------------------------------


def test_a_question_gets_the_answer_from_the_file_and_both_sides_are_recorded(env: Env) -> None:
    result = env.inbound("What are your hours?")
    assert result.action == "replied"
    assert result.reason == "hours"
    assert env.messenger.bodies == [intent_text(env, "hours")]
    customer, bot = env.messages()
    assert (customer.direction, customer.sender, customer.body) == ("in", "customer", "What are your hours?")
    assert (bot.direction, bot.sender, bot.body) == ("out", "bot", intent_text(env, "hours"))
    assert env.state_of() == "bot"


def test_a_repeated_webhook_for_the_same_message_gets_one_reply(env: Env) -> None:
    first = env.inbound("hours", message_id="sm_dup")
    second = env.inbound("hours", message_id="sm_dup")
    third = env.inbound("hours", message_id="sm_dup")
    assert (first.action, second.action, third.action) == ("replied", "duplicate", "duplicate")
    assert len(env.messenger.texts) == 1
    assert [row.direction for row in env.messages()] == ["in", "out"]


def test_deliveries_of_one_message_arriving_together_get_one_reply(env: Env) -> None:
    barrier = threading.Barrier(6)

    def deliver(_: int) -> InboundResult:
        barrier.wait()
        return env.state.inbound.process(env.inbound_message("shipping", message_id="sm_race"))

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(deliver, range(6)))
    assert [r.action for r in results].count("replied") == 1
    assert [r.action for r in results].count("duplicate") == 5
    assert len(env.messenger.texts) == 1
    assert len([row for row in env.messages() if row.direction == "in"]) == 1


def test_a_crash_between_saving_and_answering_is_healed_by_the_next_delivery(env: Env) -> None:
    message = env.inbound_message("what are your hours", message_id="sm_crash")
    env.state.threads.record_inbound(message)  # the process dies here, before the bot answers
    early = env.state.inbound.process(message)
    assert early.action == "duplicate"  # the first attempt may still be running
    assert env.messenger.texts == []
    env.clock.advance(seconds=INBOUND_LEASE_SECONDS + 1)
    healed = env.state.inbound.process(message)
    assert healed.action == "replied"
    assert env.messenger.bodies == [intent_text(env, "hours")]
    assert env.state.inbound.process(message).action == "duplicate"
    assert len(env.messenger.texts) == 1


# ---- misses -----------------------------------------------------------------------------------------------------


def test_two_misses_in_a_row_hand_the_thread_to_a_person(env: Env) -> None:
    first = env.inbound("asdf qwer")
    assert (first.action, first.reply and first.reply.status) == ("replied", "sent")
    assert env.messenger.bodies[-1] == env.state.bot.message("fallback")
    assert (env.state_of(), env.thread().misses) == ("bot", 1)

    second = env.inbound("zxcv uiop")
    assert (second.action, second.reason) == ("handed_off", "misses")
    thread = env.thread()
    assert (thread.state, thread.handoff_reason, thread.misses) == ("waiting", "misses", 2)
    assert env.messenger.bodies[-1] == notice(env)
    assert "Monday to Friday, 9am to 5pm Eastern" in notice(env)
    assert len(env.messenger.texts) == 2  # the fallback and the notice, no third text
    handoff = next(event for event in env.events() if event.kind == "handoff")
    assert (handoff.reason, handoff.actor) == ("misses", "bot")
    assert "2 times" in handoff.detail


def test_a_good_answer_resets_the_count_of_misses(env: Env) -> None:
    env.inbound("asdf qwer")
    env.inbound("what are your hours")
    assert env.thread().misses == 0
    env.inbound("zxcv uiop")
    assert (env.state_of(), env.thread().misses) == ("bot", 1)


def test_the_number_of_misses_is_a_setting(make_env: Make) -> None:
    env = make_env(handoff_after_misses=3)
    for text in ("asdf qwer", "zxcv uiop"):
        assert env.inbound(text).action == "replied"
    assert env.inbound("tyui ghjk").action == "handed_off"


def test_once_handed_off_the_bot_stays_silent_but_every_message_is_kept(env: Env) -> None:
    env.inbound("agent")
    sent = len(env.messenger.texts)
    for text in ("what are your hours", "hello?", "anyone there"):
        assert env.inbound(text).action == "with_staff"
    assert len(env.messenger.texts) == sent
    assert [row.body for row in env.messages() if row.direction == "in"][-3:] == [
        "what are your hours",
        "hello?",
        "anyone there",
    ]


# ---- triggers ---------------------------------------------------------------------------------------------------


def test_asking_for_a_person_moves_the_thread_and_tells_the_customer(env: Env) -> None:
    result = env.inbound("Can I talk to a human please")
    assert (result.action, result.reason) == ("handed_off", "customer_asked")
    assert env.state_of() == "waiting"
    assert env.messenger.bodies == [notice(env)]
    event = next(event for event in env.events() if event.kind == "handoff")
    assert (event.reason, event.actor) == ("customer_asked", "customer")
    assert "asked for a person" in event.detail


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("this is a complaint", "a complaint"),
        ("the bag arrived broken", "a damaged or missing item"),
        ("does it contain nuts, I have an allergy", "an allergy question"),
        ("I was charged twice for one order", "a billing dispute"),
    ],
)
def test_needs_a_person_topics_go_to_a_person_without_an_answer(env: Env, text: str, label: str) -> None:
    result = env.inbound(text)
    assert (result.action, result.reason) == ("handed_off", "needs_person")
    assert env.state_of() == "waiting"
    assert env.messenger.bodies == [notice(env)]
    event = next(event for event in env.events() if event.kind == "handoff")
    assert event.reason == "needs_person"
    assert label in event.detail


def test_a_refund_above_the_limit_goes_to_a_person_and_one_at_the_limit_does_not(env: Env) -> None:
    small = env.inbound("I want a refund of $50", phone=PHONE_B)
    assert small.action == "replied"
    assert env.messenger.bodies == [intent_text(env, "returns")]
    assert env.state_of(PHONE_B) == "bot"

    big = env.inbound("I want a refund of $50.01")
    assert (big.action, big.reason) == ("handed_off", "refund_over_limit")
    assert env.state_of() == "waiting"
    event = next(event for event in env.events() if event.kind == "handoff")
    assert "$50.01 is above the limit of $50.00" in event.detail


def test_the_refund_limit_follows_the_setting(make_env: Make) -> None:
    env = make_env(refund_handoff_cents=100_000)
    assert env.inbound("refund of $900").action == "replied"


# ---- staff and the bot ------------------------------------------------------------------------------------------


def test_while_a_person_holds_the_thread_the_bot_does_not_answer(env: Env) -> None:
    env.inbound("agent")
    env.state.threads.take(env.thread().id, "Dana")
    sent = len(env.messenger.texts)
    assert env.inbound("what are your hours").action == "with_staff"
    assert len(env.messenger.texts) == sent
    assert env.state_of() == "with_person"


def test_after_a_release_the_bot_answers_again(env: Env) -> None:
    env.inbound("agent")
    env.state.threads.take(env.thread().id, "Dana")
    env.state.threads.release(env.thread().id, "Dana")
    result = env.inbound("what are your hours")
    assert result.action == "replied"
    assert env.messenger.bodies[-1] == intent_text(env, "hours")


def test_a_customer_who_writes_after_a_close_starts_with_the_bot_again(env: Env) -> None:
    env.inbound("agent")
    env.state.threads.take(env.thread().id, "Dana")
    env.state.threads.close(env.thread().id, "Dana", "Replacement sent")
    result = env.inbound("where are you located")
    assert result.action == "replied"
    assert env.state_of() == "bot"
    assert env.thread().misses == 0


def test_a_failed_notice_does_not_undo_the_handoff(env: Env) -> None:
    env.messenger.fail_next(MessengerError("rejected", "no"))
    result = env.inbound("agent")
    assert result.action == "handed_off"
    assert reply_of(result).status == "failed"
    assert env.state_of() == "waiting"
    assert env.inbound("agent", message_id="sm_in_1").action == "duplicate"


# ---- compliance words -------------------------------------------------------------------------------------------


def test_stop_ends_every_reply_and_start_brings_them_back(env: Env) -> None:
    env.inbound("what are your hours")
    sent = len(env.messenger.texts)

    stop = env.inbound("STOP")
    assert stop.action == "opted_out"
    assert env.contact().opted_out is True
    assert len(env.messenger.texts) == sent  # Sent confirms the opt out itself

    for text in ("what are your hours", "agent", "refund $900"):
        assert env.inbound(text).action == "ignored"
    assert len(env.messenger.texts) == sent
    assert env.state_of() == "bot"
    assert env.thread().misses == 0

    start = env.inbound("START")
    assert start.action == "opted_in"
    assert env.contact().opted_out is False
    assert len(env.messenger.texts) == sent

    assert env.inbound("what are your hours").action == "replied"
    assert len(env.messenger.texts) == sent + 1
    kinds = env.event_kinds()
    assert kinds.index("opted_out") < kinds.index("opted_in")


@pytest.mark.parametrize("word", ["stop", "Unsubscribe", "CANCEL", "quit", "END"])
def test_every_opt_out_word_stops_replies(env: Env, word: str) -> None:
    assert env.inbound(word).action == "opted_out"
    assert env.inbound("hours").action == "ignored"
    assert env.messenger.texts == []


def test_a_first_ever_message_of_stop_creates_the_contact_and_sends_nothing(env: Env) -> None:
    assert env.inbound("STOP", phone=STRANGER).action == "opted_out"
    assert env.contact(STRANGER).opted_out is True
    assert env.messenger.texts == []


def test_help_gets_the_help_text_even_while_a_person_holds_the_thread(env: Env) -> None:
    env.inbound("agent")
    env.state.threads.take(env.thread().id, "Dana")
    result = env.inbound("HELP")
    assert result.action == "help"
    assert env.messenger.bodies[-1] == env.state.bot.message("help")
    assert env.state_of() == "with_person"


def test_a_stop_while_a_person_holds_the_thread_blocks_their_reply_until_start(env: Env) -> None:
    env.inbound("agent")
    thread_id = env.thread().id
    env.state.threads.take(thread_id, "Dana")
    env.inbound("STOP")
    refused = env.state.outbound.reply_as_person(thread_id, "Dana", "Are you there?")
    assert (refused.status, refused.reason) == ("refused", "opted_out")
    env.inbound("START")
    assert env.state.outbound.reply_as_person(thread_id, "Dana", "Welcome back.").status == "sent"


def test_yes_is_ordinary_text_and_never_clears_an_opt_out(env: Env) -> None:
    result = env.inbound("yes")
    assert result.action == "replied"
    assert env.messenger.bodies == [env.state.bot.message("fallback")]
    env.inbound("STOP")
    sent = len(env.messenger.texts)
    assert env.inbound("yes").action == "ignored"
    assert env.contact().opted_out is True
    assert len(env.messenger.texts) == sent
    assert env.inbound("hours").action == "ignored"
    assert env.inbound("SUBSCRIBE").action == "opted_in"
    assert env.contact().opted_out is False


# ---- orders -----------------------------------------------------------------------------------------------------


def test_an_order_status_goes_only_to_the_number_that_owns_it(env: Env) -> None:
    owner = env.inbound("where is my order HC-1001")
    assert owner.action == "replied"
    assert env.messenger.bodies[-1].startswith("Order HC-1001 is on its way.")

    stranger = env.inbound("where is my order HC-1001", phone=STRANGER)
    assert env.messenger.bodies[-1] == env.state.bot.message("order_not_found")
    unknown = env.inbound("where is my order HC-7777", phone="+14155550178")
    assert env.messenger.bodies[-1] == env.state.bot.message("order_not_found")
    assert (stranger.action, unknown.action) == ("replied", "replied")
    for body in env.messenger.bodies[1:]:
        assert "Harbor Blend" not in body
        assert "Ava" not in body


def test_guessing_order_numbers_ends_in_a_person_after_two_tries(env: Env) -> None:
    assert env.inbound("status HC-1001", phone=STRANGER).action == "replied"
    guess = env.inbound("status HC-1002", phone=STRANGER)
    assert (guess.action, guess.reason) == ("handed_off", "misses")
    assert env.inbound("status HC-1003", phone=STRANGER).action == "with_staff"
    assert all("Order HC-" not in body for body in env.messenger.bodies)


# ---- channels ---------------------------------------------------------------------------------------------------


def test_the_reply_goes_out_on_the_channel_the_customer_used(env: Env) -> None:
    env.inbound("hours", channel="whatsapp")
    env.inbound("hours", phone=PHONE_B, channel="sms")
    assert [item.channel for item in env.messenger.texts] == ["whatsapp", "sms"]


def test_a_contact_who_wrote_on_whatsapp_and_then_sms_is_sent_to_on_sms(env: Env) -> None:
    env.inbound("hours", channel="whatsapp")
    env.clock.advance(hours=2)
    env.inbound("shipping", channel="sms")
    assert [item.channel for item in env.messenger.texts] == ["whatsapp", "sms"]
    assert env.contact().channel == "sms"


# ---- failures after the text was saved --------------------------------------------------------------------------


def test_a_failure_after_the_text_was_saved_does_not_block_the_retry(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    real = env.state.outbound.reply_as_bot

    def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(env.state.outbound, "reply_as_bot", broken)
    with pytest.raises(RuntimeError):
        env.inbound("what are your hours", message_id="sm_flaky")
    monkeypatch.setattr(env.state.outbound, "reply_as_bot", real)

    retry = env.inbound("what are your hours", message_id="sm_flaky")  # Sent retries at once, inside the 60 s lease
    assert retry.action == "replied"
    assert env.messenger.bodies == [intent_text(env, "hours")]
    assert env.inbound("what are your hours", message_id="sm_flaky").action == "duplicate"
    assert len(env.messenger.texts) == 1


def test_a_miss_is_counted_once_however_often_the_text_is_processed(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    real = env.state.outbound.reply_as_bot

    def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(env.state.outbound, "reply_as_bot", broken)
    with pytest.raises(RuntimeError):
        env.inbound("asdf qwer", message_id="sm_miss")
    assert env.thread().misses == 1
    monkeypatch.setattr(env.state.outbound, "reply_as_bot", real)

    result = env.inbound("asdf qwer", message_id="sm_miss")
    assert result.action == "replied"  # a second count would have handed the thread to a person
    assert (env.state_of(), env.thread().misses) == ("bot", 1)
    assert env.messenger.bodies == [env.state.bot.message("fallback")]


# ---- flood control ----------------------------------------------------------------------------------------------


def test_texts_beyond_the_hourly_inbound_limit_are_dropped_with_one_note_per_hour(make_env: Make) -> None:
    env = make_env(max_inbound_per_contact_per_hour=3)
    actions = [env.inbound(text).action for text in ("hours", "shipping", "returns", "hours", "hours", "hours")]
    assert actions == ["replied", "replied", "replied", "dropped", "dropped", "dropped"]
    assert len([row for row in env.messages() if row.direction == "in"]) == 3
    assert len(env.messenger.texts) == 3
    assert env.event_kinds().count("inbound_dropped") == 1

    env.clock.advance(hours=1)
    assert env.inbound("contact").action == "replied"
    assert env.inbound("hours").action == "replied"
    assert env.inbound("hours").action == "replied"
    assert env.inbound("hours").action == "dropped"  # the fourth text of the new hour
    assert env.event_kinds().count("inbound_dropped") == 2
    for _ in range(3):
        assert env.inbound("hours").action == "dropped"
    assert env.event_kinds().count("inbound_dropped") == 2  # one note per hour, however many texts are dropped


def test_the_inbound_limit_is_per_contact_and_a_repeat_does_not_use_it_up(make_env: Make) -> None:
    env = make_env(max_inbound_per_contact_per_hour=2)
    assert env.inbound("hours", message_id="sm_a").action == "replied"
    for _ in range(5):
        assert env.inbound("hours", message_id="sm_a").action == "duplicate"
    assert env.inbound("shipping").action == "replied"
    assert env.inbound("returns").action == "dropped"
    assert env.inbound("hours", phone=PHONE_B).action == "replied"


def test_a_dropped_text_still_lets_a_stop_through_next_hour(make_env: Make) -> None:
    env = make_env(max_inbound_per_contact_per_hour=1)
    env.inbound("hours")
    assert env.inbound("hours").action == "dropped"
    env.clock.advance(hours=1)
    assert env.inbound("STOP").action == "opted_out"


# ---- numbers outside the allowed countries ----------------------------------------------------------------------

UK = "+442079460958"


def test_a_number_outside_the_allowed_countries_gets_no_bot_reply_and_one_note(env: Env) -> None:
    assert env.inbound("what are your hours", phone=UK).action == "blocked_country"
    assert env.inbound("agent", phone=UK).action == "blocked_country"
    assert env.inbound("HELP", phone=UK).action == "blocked_country"
    assert env.messenger.texts == []
    assert env.state_of(UK) == "bot"
    assert len([row for row in env.messages(UK) if row.direction == "in"]) == 3
    assert env.event_kinds(UK).count("country_blocked") == 1
    env.clock.advance(days=1)
    env.inbound("hours", phone=UK)
    assert env.event_kinds(UK).count("country_blocked") == 2


def test_stop_from_any_country_is_still_honoured(env: Env) -> None:
    assert env.inbound("STOP", phone=UK).action == "opted_out"
    assert env.contact(UK).opted_out is True


def test_the_country_list_is_a_setting(make_env: Make) -> None:
    env = make_env(allowed_country_codes="+1,+44")
    assert env.inbound("what are your hours", phone=UK).action == "replied"
    assert env.messenger.texts[0].to == UK


# ---- compliance words -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "word",
    ["STOP ALL", "\uff33\uff34\uff2f\uff30", "revoke", "OPT OUT", "optout", "stop, please", "STOPALL"],
)
def test_the_other_standard_stop_forms_opt_the_contact_out(env: Env, word: str) -> None:
    assert env.inbound(word).action == "opted_out"
    assert env.contact().opted_out is True
    assert env.messenger.texts == []
    assert env.inbound("what are your hours").action == "ignored"


def test_a_contact_who_opted_out_still_gets_the_help_text(env: Env) -> None:
    env.inbound("STOP")
    result = env.inbound("HELP")
    assert result.action == "help"
    assert env.messenger.bodies == [env.state.bot.message("help")]
    assert env.contact().opted_out is True
    assert env.inbound("what are your hours").action == "ignored"
    assert len(env.messenger.texts) == 1


def test_the_help_reply_is_not_held_by_quiet_hours(env: Env) -> None:
    env.inbound("STOP")
    env.clock.set(datetime(2026, 12, 15, 6, 30, tzinfo=UTC))  # 22:30 in California
    result = env.inbound("help")
    assert reply_of(result).status == "sent"
    other = env.inbound("what are your hours", phone=PHONE_B)
    assert reply_of(other).status == "held"


# ---- cancelling an order ----------------------------------------------------------------------------------------


def test_a_cancel_request_for_the_senders_order_moves_to_a_person_with_a_short_notice(env: Env) -> None:
    result = env.inbound("Cancel order HC-1001")
    assert (result.action, result.reason) == ("handed_off", "cancel_request")
    assert env.state_of() == "waiting"
    (notice,) = env.messenger.bodies
    assert "check whether order HC-1001 can still be cancelled" in notice
    assert "Order HC-1001 is" not in notice  # not the plain status reply
    event = next(event for event in env.events() if event.kind == "handoff")
    assert (event.reason, event.actor) == ("cancel_request", "bot")
    assert "HC-1001" in event.detail
    assert env.inbound("anything else").action == "with_staff"
    assert len(env.messenger.texts) == 1  # nothing was cancelled or confirmed by the bot


def test_cancel_without_a_number_asks_for_it_and_does_not_hand_off(env: Env) -> None:
    result = env.inbound("Cancel my order please")
    assert result.action == "replied"
    assert env.messenger.bodies == [env.state.bot.message("cancel_ask_number")]
    assert env.state_of() == "bot"
    assert env.inbound("it is HC-1001, cancel it").action == "handed_off"


def test_cancelling_an_order_that_is_not_the_senders_looks_like_an_unknown_order(env: Env) -> None:
    result = env.inbound("cancel order HC-1001", phone=STRANGER)
    assert result.action == "replied"
    assert env.messenger.bodies == [env.state.bot.message("order_not_found")]
    assert env.state_of(STRANGER) == "bot"
    assert env.thread(STRANGER).misses == 1

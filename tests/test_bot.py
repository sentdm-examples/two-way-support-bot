from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from support_bot.bot import Bot, OrderRecord, amounts_in_cents, compliance_word, demo_orders, money
from support_bot.config import REPO_ROOT, Settings
from support_bot.knowledge import KnowledgeError, load_knowledge, normalize, parse_knowledge

TODAY = date(2026, 12, 14)
OWNER = "+14155550101"
STRANGER = "+14155550177"


class StubOrders:
    def __init__(self) -> None:
        self.records = {order.number: order for order in demo_orders(TODAY)}

    def find(self, number: str) -> OrderRecord | None:
        return self.records.get(number.upper())


def make_bot(**overrides: object) -> Bot:
    settings = Settings.model_validate(
        {"admin_password": "a long enough password", "session_secret": "s" * 32, **overrides}
    )
    knowledge = load_knowledge(REPO_ROOT / "knowledge" / "harbor.yaml", max_chars=settings.max_message_chars)
    return Bot(knowledge, settings, StubOrders())


@pytest.fixture(scope="module")
def bot() -> Bot:
    return make_bot()


def answers(bot: Bot) -> dict[str, str]:
    return {item.id: bot.say(item.answer or "") for item in bot.knowledge.intents if item.action == "answer"}


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("What are your hours?", "hours"),
        ("what time do you close on sunday", "hours"),
        ("Are you open today", "hours"),
        ("How much is shipping to Oregon", "shipping"),
        ("do you offer free shipping?", "shipping"),
        ("what is your return policy", "returns"),
        ("can I exchange a bag", "returns"),
        ("how do I pause my plan", "subscriptions"),
        ("my subscription renews too often", "subscriptions"),
        ("which grind for a French press?", "grind_sizes"),
        ("do you sell whole bean", "grind_sizes"),
        ("how can I contact you", "contact"),
        ("where are you located", "contact"),
    ],
)
def test_each_intent_answers_with_its_text_from_the_file(bot: Bot, text: str, intent: str) -> None:
    decision = bot.decide(text, OWNER)
    assert (decision.kind, decision.intent) == ("reply", intent)
    assert decision.reply == answers(bot)[intent]


def test_the_bot_only_ever_says_text_from_the_file(bot: Bot) -> None:
    allowed = set(answers(bot).values())
    allowed |= {bot.message(name) for name in ("help", "fallback", "order_ask_number", "order_not_found")}
    corpus = [
        "hello there",
        "asdf qwer zxcv",
        "what is the meaning of life",
        "hours",
        "shipping and returns",
        "tell me a joke",
        "can you write me a poem about coffee",
        "order",
        "HC-9999",
        "refund",
        "refund $10",
        "",
        "   ",
        "12345",
        "ünïcödé ☕",
    ]
    for text in corpus:
        decision = bot.decide(text, OWNER)
        if decision.kind in {"reply", "miss", "help"}:
            assert decision.reply in allowed, text


def test_unknown_text_is_a_miss_with_the_fallback(bot: Bot) -> None:
    for text in ("tell me a joke", "", "   ", "☕☕☕"):
        decision = bot.decide(text, OWNER)
        assert decision.kind == "miss"
        assert decision.reply == bot.message("fallback")


def test_keywords_match_whole_words_only(bot: Bot) -> None:
    assert bot.decide("shipwreck stories", OWNER).kind == "miss"
    assert bot.decide("relationship advice", OWNER).kind == "miss"
    assert bot.decide("hourglass", OWNER).kind == "miss"
    assert bot.decide("ship it", OWNER).intent == "shipping"


def test_a_phrase_outscores_a_single_keyword(bot: Bot) -> None:
    # "return" is one point for returns. "shipping cost" is two points for shipping.
    assert bot.decide("return shipping cost", OWNER).intent == "shipping"
    assert bot.decide("return return", OWNER).intent == "returns"


def test_a_tie_goes_to_the_intent_listed_first(bot: Bot) -> None:
    assert bot.decide("shipping hours", OWNER).intent == "hours"
    assert bot.decide("hours shipping", OWNER).intent == "hours"


def test_matching_ignores_case_punctuation_and_accents(bot: Bot) -> None:
    assert bot.decide("WHAT'S YOUR RETURN POLICY???", OWNER).intent == "returns"
    assert bot.decide("  s h i p p i n g  ", OWNER).kind == "miss"
    assert bot.decide("shipping!!!", OWNER).intent == "shipping"
    assert normalize("Caf\u00e9 \u2014 d\u00e9j\u00e0 vu") == "cafe deja vu"


def test_the_same_text_always_gives_the_same_decision(bot: Bot) -> None:
    first = bot.decide("do you ship and what are your hours", OWNER)
    assert all(bot.decide("do you ship and what are your hours", OWNER) == first for _ in range(20))


# ---- compliance words -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["STOP", "stop", "  Stop  ", "STOP.", "UNSUBSCRIBE", "cancel", "QUIT", "End", "stopall"]
)
def test_opt_out_words_stop_everything_and_send_nothing(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert (decision.kind, decision.reply) == ("opt_out", None)


@pytest.mark.parametrize("text", ["START", "unstop", "Subscribe", "start."])
def test_opt_in_words_restore_replies_without_a_reply_of_their_own(bot: Bot, text: str) -> None:
    for opted_out in (True, False):
        decision = bot.decide(text, OWNER, opted_out=opted_out)
        assert (decision.kind, decision.reply) == ("opt_in", None)


def test_yes_opts_back_in_only_for_a_contact_who_opted_out(bot: Bot) -> None:
    assert bot.decide("yes", OWNER, opted_out=True).kind == "opt_in"
    assert bot.decide("yes", OWNER, opted_out=False).kind == "miss"


@pytest.mark.parametrize("text", ["HELP", "help", "Info"])
def test_help_words_get_the_help_text(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert (decision.kind, decision.reply) == ("help", bot.message("help"))
    assert "STOP" in (decision.reply or "")


def test_an_opted_out_contact_gets_silence_for_anything_but_a_keyword(bot: Bot) -> None:
    for text in ("hours", "where is HC-1001", "agent please", "refund $900"):
        assert bot.decide(text, OWNER, opted_out=True).kind == "silent", text
    assert bot.decide("STOP", OWNER, opted_out=True).kind == "opt_out"


def test_opt_out_words_inside_a_sentence_are_ordinary_text(bot: Bot) -> None:
    assert compliance_word("please stop") is None
    assert compliance_word("stop") == "stop"
    assert bot.decide("how long does shipping take, do not stop my order", OWNER).intent == "shipping"


def test_compliance_words_cannot_be_hijacked_by_the_matcher(bot: Bot) -> None:
    assert bot.decide("end", OWNER).kind == "opt_out"
    assert bot.decide("cancel", OWNER).kind == "opt_out"


@pytest.mark.parametrize(
    "text",
    [
        "STOP ALL",
        "stop all",
        "STOPALL",
        "Stop, please",
        "stop please",
        "STOP NOW",
        "stop!!!",
        "stop?",
        "\uff33\uff34\uff2f\uff30",  # full width STOP
        "\uff53\uff54\uff4f\uff50\u3000\uff41\uff4c\uff4c",  # full width "stop all", ideographic space
        "REVOKE",
        "optout",
        "OPT OUT",
        "opt-out",
        "Unsubscribe!!!",
        "  CANCEL  ",
        "st\u200bop",  # a zero width space inside the word
        "END.",
        "Quit",
    ],
)
def test_the_standard_opt_out_forms_are_honoured(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert (decision.kind, decision.reply) == ("opt_out", None), text


@pytest.mark.parametrize(
    "text",
    [
        "do not stop",
        "don't stop",
        "please stop",
        "stop texting me",
        "stop all the nonsense",
        "I want to opt out of the subscription",
        "cancel my order",
        "end of month",
        "quit smoking",
        "stop the shipping please",
    ],
)
def test_opt_out_words_inside_longer_sentences_are_not_an_opt_out(bot: Bot, text: str) -> None:
    assert bot.decide(text, OWNER).kind != "opt_out", text


@pytest.mark.parametrize("text", ["HELP", "help!", "Info", "\uff28\uff25\uff2c\uff30"])
def test_help_is_answered_even_for_a_contact_who_opted_out(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER, opted_out=True)
    assert (decision.kind, decision.reply) == ("help", bot.message("help"))


def test_a_new_opt_out_word_cannot_be_used_as_a_knowledge_keyword() -> None:
    broken = valid_file().replace("keywords: [contact, email,", "keywords: [contact, revoke, email,")
    assert any("'revoke'" in item and "compliance" in item for item in problems_for(broken))
    broken = valid_file().replace("      - where are you\n", "      - where are you\n      - opt out\n")
    assert any("'opt out'" in item and "compliance" in item for item in problems_for(broken))


# ---- a person ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "agent",
        "AGENT",
        "I want to talk to a human",
        "can I speak to someone please",
        "get me a real person",
        "representative",
        "let me talk to the manager",
        "Customer service please",
    ],
)
def test_asking_for_a_person_hands_off(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert decision.kind == "handoff"
    assert decision.reason == "customer_asked"
    assert decision.reply is None


@pytest.mark.parametrize(
    ("text", "topic"),
    [
        ("I want to file a complaint", "complaint"),
        ("this is unacceptable", "complaint"),
        ("my bag arrived broken", "damaged"),
        ("the order never arrived", "damaged"),
        ("I got the wrong item", "damaged"),
        ("is the decaf safe, I have an allergy", "allergy"),
        ("I think there was a cross contamination", "allergy"),
        ("I was charged twice", "billing dispute"),
        ("I will file a chargeback", "billing dispute"),
    ],
)
def test_needs_a_person_topics_are_never_answered(bot: Bot, text: str, topic: str) -> None:
    decision = bot.decide(text, OWNER)
    assert decision.kind == "handoff"
    assert decision.reason == "needs_person"
    assert topic in (decision.detail or "")


def test_a_topic_wins_over_an_answerable_word_in_the_same_text(bot: Bot) -> None:
    decision = bot.decide("my shipping box arrived broken, what are your return rules", OWNER)
    assert (decision.kind, decision.reason) == ("handoff", "needs_person")


# ---- cancelling an order ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Cancel order HC-1001",
        "cancel my order HC-1001 please",
        "I would like to cancel the order, it is HC-1001",
        "cancel HC-1001",
        "HC-1001 cancellation",
        "CANCEL ORDER hc 1001",
    ],
)
def test_a_cancel_request_for_an_order_the_sender_owns_goes_to_a_person(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert (decision.kind, decision.reason) == ("handoff", "cancel_request"), text
    assert decision.reply is None
    assert "HC-1001" in (decision.detail or "")
    assert "check whether order HC-1001 can still be cancelled" in (decision.notice or "")
    assert "Support hours: Monday to Friday" in (decision.notice or "")


@pytest.mark.parametrize("text", ["Cancel my order please", "I want to cancel an order", "cancellation"])
def test_a_cancel_request_without_an_order_number_asks_for_it(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert (decision.kind, decision.reply) == ("reply", bot.message("cancel_ask_number")), text
    assert "HC-1001" in (decision.reply or "")


def test_cancelling_someone_elses_order_gets_the_neutral_reply_of_an_unknown_order(bot: Bot) -> None:
    other = bot.decide("cancel order HC-1001", STRANGER)
    unknown = bot.decide("cancel order HC-5555", STRANGER)
    assert (other.kind, other.reply) == ("miss", bot.message("order_not_found"))
    assert (unknown.kind, unknown.reply) == (other.kind, other.reply)
    assert other.reason is None
    assert other.notice is None


def test_the_bare_word_cancel_is_still_an_opt_out_and_a_cancelled_order_is_not_a_cancel_request(bot: Bot) -> None:
    assert bot.decide("cancel", OWNER).kind == "opt_out"
    assert bot.decide("Cancel.", OWNER).kind == "opt_out"
    assert bot.decide("my order was cancelled", OWNER).reason != "cancel_request"


def test_a_cancel_request_never_changes_the_order() -> None:
    orders = StubOrders()
    before = dict(orders.records)
    settings = Settings.model_validate({"admin_password": "a long enough password", "session_secret": "s" * 32})
    knowledge = load_knowledge(REPO_ROOT / "knowledge" / "harbor.yaml", max_chars=1000)
    Bot(knowledge, settings, orders).decide("cancel order HC-1001", OWNER)
    assert orders.records == before


# ---- refunds ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "hands_off"),
    [
        ("I would like a refund", False),
        ("refund please, it was $20", False),
        ("refund of $50", False),  # at the limit, not above it
        ("refund of $50.00", False),
        ("refund of $50.01", True),
        ("I want my money back, $80", True),
        ("refund for 120 dollars", True),
        ("refund for 20 dollars", False),
        ("refund $1,200.50", True),
        ("refund $9999999999999", True),
    ],
)
def test_a_refund_above_the_limit_goes_to_a_person(bot: Bot, text: str, hands_off: bool) -> None:
    decision = bot.decide(text, OWNER)
    if hands_off:
        assert (decision.kind, decision.reason) == ("handoff", "refund_over_limit")
        assert "above the limit of $50.00" in (decision.detail or "")
    else:
        assert (decision.kind, decision.intent) == ("reply", "returns")
        assert decision.reply == answers(bot)["returns"]


def test_the_refund_limit_is_a_setting() -> None:
    strict = make_bot(refund_handoff_cents=1000)
    assert strict.decide("refund $11", OWNER).reason == "refund_over_limit"
    assert strict.decide("refund $10", OWNER).kind == "reply"
    lenient = make_bot(refund_handoff_cents=100_000)
    assert lenient.decide("refund $900", OWNER).kind == "reply"


def test_a_refund_on_a_named_order_uses_the_order_total(bot: Bot) -> None:
    assert bot.decide("refund for HC-1004", "+14155550104").reason == "refund_over_limit"  # $249.00
    assert bot.decide("refund for HC-1001", OWNER).reason == "refund_over_limit"  # $54.00
    cheap = bot.decide("refund for HC-1002", "+14155550102")  # $38.00
    assert (cheap.kind, cheap.intent) == ("reply", "returns")


def test_a_refund_on_someone_elses_order_is_the_neutral_reply_and_a_miss(bot: Bot) -> None:
    decision = bot.decide("refund for HC-1004", OWNER)
    assert decision.kind == "miss"
    assert decision.reply == bot.message("order_not_found")


@pytest.mark.parametrize(
    "text",
    [
        "refund $5k",
        "refund $5K",
        "refund 5000",
        "refund 5,000",
        "refund 5.000 euros",
        "refund \u00a3500",
        "refund \u20ac500",
        "refund 500 euros",
        "refund 500 EUR",
        "refund 500 pounds",
        "refund 500 USD",
        "refund five hundred dollars",
        "refund a thousand dollars",
        "refund twenty five hundred",
        "refund 5 thousand",
        "refund 5 hundred",
        "refund $1.2k",
        "refund 100000 pesos",
        "give me my money back, 700",
        "refund two grand",
    ],
)
def test_a_refund_amount_cannot_slip_past_the_limit_by_how_it_is_written(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert (decision.kind, decision.reason) == ("handoff", "refund_over_limit"), text


@pytest.mark.parametrize("text", ["refund 5x", "refund 3.12.4", "refund 12abc", "refund by 10pm"])
def test_a_refund_with_a_number_that_cannot_be_read_goes_to_a_person(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert (decision.kind, decision.reason) == ("handoff", "refund_amount_unclear"), text


@pytest.mark.parametrize(
    "text",
    [
        "I want a refund",
        "refund $5",
        "refund 5 dollars",
        "refund \u00a320",
        "refund twenty euros",
        "refund 12.50 USD",
        "refund 12,50 euros",
        "refund for two bags, $20",
        "refund for HC-1002",
    ],
)
def test_a_small_or_unspecified_refund_still_gets_the_returns_answer(bot: Bot, text: str) -> None:
    decision = bot.decide(text, "+14155550102")
    assert (decision.kind, decision.intent) == ("reply", "returns"), text


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("$45", [4500]),
        ("$45.5", [4550]),
        ("$ 45.05", [4505]),
        ("$1,200.50", [120050]),
        ("45 dollars", [4500]),
        ("12.50 USD", [1250]),
        ("it was $20 and then $35", [2000, 3500]),
        ("order 1001 is late", [100100]),
        ("call me at 4155550101", [10**11]),
        ("no numbers here", []),
    ],
)
def test_amounts_are_read_from_text(text: str, cents: list[int]) -> None:
    assert sorted(amounts_in_cents(text)) == sorted(cents)


def test_money_formats_cents() -> None:
    assert (money(5000), money(5), money(123456)) == ("$50.00", "$0.05", "$1,234.56")


# ---- orders -----------------------------------------------------------------------------------------------------


def test_the_owner_gets_the_status_of_their_order(bot: Bot) -> None:
    decision = bot.decide("where is my order HC-1001?", OWNER)
    assert decision.kind == "reply"
    reply = decision.reply or ""
    assert reply.startswith("Order HC-1001 is on its way.")
    assert "Harbor Blend" in reply
    assert "Expected delivery: Wednesday, December 16." in reply


def test_an_order_without_a_date_has_no_delivery_sentence(bot: Bot) -> None:
    reply = bot.decide("status of HC-1002", "+14155550102").reply or ""
    assert reply.startswith("Order HC-1002 is being roasted.")
    assert "Expected delivery" not in reply


@pytest.mark.parametrize("text", ["HC-1001", "hc 1001", "hc1001", "#HC-1001 please", "my order number is hc-1001."])
def test_order_numbers_are_found_in_common_spellings(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert decision.intent == "order_status"
    assert (decision.reply or "").startswith("Order HC-1001 ")


def test_another_number_gets_exactly_the_reply_an_unknown_order_gets(bot: Bot) -> None:
    someone_elses = bot.decide("where is my order HC-1001", STRANGER)
    unknown = bot.decide("where is my order HC-5555", STRANGER)
    assert someone_elses == unknown
    assert someone_elses.kind == "miss"
    assert someone_elses.reply == bot.message("order_not_found")


def test_nothing_about_an_order_leaks_to_a_different_number(bot: Bot) -> None:
    for number in ("HC-1001", "HC-1002", "HC-1003", "HC-1004"):
        reply = bot.decide(f"status {number}", STRANGER).reply or ""
        for record in demo_orders(TODAY):
            assert record.customer_name not in reply
            assert record.items not in reply
        assert number not in reply


def test_asking_about_an_order_without_a_number_asks_for_it(bot: Bot) -> None:
    decision = bot.decide("where is my order", OWNER)
    assert (decision.kind, decision.reply) == ("reply", bot.message("order_ask_number"))


def test_order_phone_must_match_exactly(bot: Bot) -> None:
    assert bot.decide("status HC-1001", "+14155550102").kind == "miss"
    assert bot.decide("status HC-1001", "+14155550101").kind == "reply"


# ---- the file ---------------------------------------------------------------------------------------------------


def valid_file() -> str:
    return Path(REPO_ROOT / "knowledge" / "harbor.yaml").read_text(encoding="utf-8")


def problems_for(text: str) -> list[str]:
    with pytest.raises(KnowledgeError) as caught:
        parse_knowledge(text, max_chars=1000)
    return caught.value.problems


def test_a_keyword_shared_by_two_intents_is_an_error() -> None:
    broken = valid_file().replace("keywords: [shipping, ship,", "keywords: [shipping, hours, ship,")
    found = problems_for(broken)
    assert any("'hours'" in item and "intent hours" in item and "intent shipping" in item for item in found), found


def test_a_phrase_shared_with_a_needs_person_topic_is_an_error() -> None:
    broken = valid_file().replace("      - return policy\n", "      - return policy\n      - arrived broken\n")
    assert any("'arrived broken'" in item for item in problems_for(broken))


def test_a_compliance_word_as_a_keyword_is_an_error() -> None:
    broken = valid_file().replace("keywords: [contact, email,", "keywords: [contact, stop, email,")
    assert any("'stop'" in item and "compliance" in item for item in problems_for(broken))


def test_an_unknown_placeholder_is_an_error() -> None:
    broken = valid_file().replace("Support replies come {support_hours}.", "Support replies come {opening_times}.")
    assert any("{opening_times}" in item for item in problems_for(broken))


def test_an_answer_over_the_length_limit_is_an_error() -> None:
    with pytest.raises(KnowledgeError, match="over the limit"):
        parse_knowledge(valid_file(), max_chars=100)


def test_a_missing_answer_and_a_bad_refund_target_are_errors() -> None:
    broken = valid_file().replace("answer_intent: returns", "answer_intent: nowhere")
    assert any("nowhere" in item for item in problems_for(broken))
    no_answer = valid_file().replace(
        "    answer: >-\n      The Dock Street cafe", "    note: >-\n      The Dock Street cafe"
    )
    assert problems_for(no_answer)


def test_not_yaml_is_reported_without_a_traceback() -> None:
    assert problems_for("intents: [unclosed")[0].startswith("the file is not valid YAML")
    assert problems_for("- just\n- a list\n") == ["the file must be a YAML mapping"]


def test_the_cancel_rule_is_validated_like_the_others() -> None:
    clash = valid_file().replace("    - cancel an order\n", "    - cancel an order\n    - return policy\n")
    assert any("'return policy'" in item and "cancel_request" in item for item in problems_for(clash))
    no_notice = valid_file().replace("will check whether order {number} can", "will check whether order {order} can")
    assert any("{order}" in item for item in problems_for(no_notice))
    assert any("cancel_notice" in item for item in problems_for(no_notice))


def test_the_shipped_file_loads_and_has_every_demo_topic() -> None:
    knowledge = load_knowledge(REPO_ROOT / "knowledge" / "harbor.yaml", max_chars=1000)
    assert set(knowledge.intent_ids()) >= {
        "hours",
        "shipping",
        "returns",
        "subscriptions",
        "order_status",
        "grind_sizes",
        "contact",
    }
    assert {topic.id for topic in knowledge.needs_person} >= {"complaint", "damaged", "allergy", "billing_dispute"}

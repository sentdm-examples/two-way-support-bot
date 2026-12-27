from __future__ import annotations

import pytest

from support_bot.bot import Bot, OrderRecord

from .test_bot import make_bot

OWNER = "+14155550101"
SMALL, LARGE, OTHER, SMALL_TOO = "HC-2001", "HC-2002", "HC-2003", "HC-2004"


# The owner has two small orders and one of $249.00. HC-2003 belongs to another number.
RECORDS = {
    SMALL: OrderRecord(SMALL, OWNER, "Ava Brooks", "delivered", "1 bag Lighthouse Espresso 2 lb", None, 3800),
    LARGE: OrderRecord(LARGE, OWNER, "Ava Brooks", "placed", "A 12 week subscription box", None, 24900),
    OTHER: OrderRecord(OTHER, "+14155550102", "Marcus Lee", "placed", "3 bags Tidewater", None, 90000),
    SMALL_TOO: OrderRecord(SMALL_TOO, OWNER, "Ava Brooks", "delivered", "1 bag Harbor Blend", None, 1800),
}


class Orders:
    def find(self, number: str) -> OrderRecord | None:
        return RECORDS.get(number)


@pytest.fixture(scope="module")
def bot() -> Bot:
    base = make_bot()
    return Bot(base.knowledge, base.settings, Orders())


@pytest.mark.parametrize(
    "text",
    [
        f"refund for {LARGE} and {SMALL}",
        f"refund for {SMALL} and {LARGE}",
        f"refund {SMALL}, {LARGE} please",
        f"refund for {OTHER} and {LARGE}",
        f"refund for HC-9999 and {LARGE}",
    ],
)
def test_every_named_order_of_the_sender_counts_toward_the_refund_limit(bot: Bot, text: str) -> None:
    decision = bot.decide(text, OWNER)
    assert (decision.kind, decision.reason) == ("handoff", "refund_over_limit"), text
    assert "$249.00" in (decision.detail or "")


def test_two_small_orders_of_the_sender_get_the_returns_answer(bot: Bot) -> None:
    decision = bot.decide(f"refund for {SMALL} and {SMALL_TOO}", OWNER)
    assert (decision.kind, decision.intent) == ("reply", "returns")


@pytest.mark.parametrize("missing", [OTHER, "HC-9999"])
def test_an_order_that_is_not_the_senders_gets_the_neutral_reply_in_any_position(bot: Bot, missing: str) -> None:
    for text in (f"refund for {SMALL} and {missing}", f"refund for {missing} and {SMALL}", f"refund for {missing}"):
        decision = bot.decide(text, OWNER)
        assert (decision.kind, decision.reply) == ("miss", bot.message("order_not_found")), text

"""The keyword bot. It reads one text and returns a decision. No model, no randomness, no state of its own."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Literal, Protocol

from sqlalchemy import select

from .config import Settings
from .db import Database
from .knowledge import (
    HELP_WORDS,
    OPT_IN_WORDS,
    OPT_OUT_WORDS,
    Knowledge,
    normalize,
    render,
)
from .models import Order, utcnow

DecisionKind = Literal["reply", "miss", "handoff", "opt_out", "opt_in", "help", "silent"]
HandoffReason = Literal[
    "customer_asked", "needs_person", "cancel_request", "refund_over_limit", "refund_amount_unclear", "misses"
]

ORDER_ORDER_BONUS = 2
MAX_WORDS_IN_KEYWORD_TEXT = 4
MAX_AMOUNT_CENTS = Decimal(10**11)
_CORE = re.compile(r"([$\u00a3\u20ac\u00a5]?)\s?([0-9](?:[0-9.,]*[0-9])?)")
_ATTACHED = re.compile(r"[A-Za-z]+")
_SPACED = re.compile(r"\s+([A-Za-z]+)")
_THOUSANDS_COMMA = re.compile(r"[0-9]{1,3}(,[0-9]{3})+")
_THOUSANDS_DOT = re.compile(r"[0-9]{1,3}(\.[0-9]{3})+")
_DECIMAL_COMMA = re.compile(r"[0-9]+,[0-9]{1,2}")
_DECIMAL_DOT = re.compile(r"[0-9]+\.[0-9]{1,2}")
# Letters stuck to a number that mean money or a scale. Any other letters stuck to a number make the amount unclear.
_ATTACHED_OK = {
    "k": 1_000,
    "m": 1_000_000,
    "mm": 1_000_000,
    "usd": 1,
    "eur": 1,
    "gbp": 1,
    "cad": 1,
    "aud": 1,
}
_SPACED_SCALE = {"hundred": 100, "thousand": 1_000, "grand": 1_000, "k": 1_000, "million": 1_000_000}
_SMALL_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
_TEEN_WORDS = ("ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen")
_UNIT_WORDS = (*_SMALL_WORDS, *_TEEN_WORDS, "nineteen")
_TEN_WORDS = ("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
_UNITS = {word: value for value, word in enumerate(_UNIT_WORDS)}
_TENS = {word: 10 * (index + 2) for index, word in enumerate(_TEN_WORDS)}
_SCALES = {"thousand": 1_000, "grand": 1_000, "million": 1_000_000}


@dataclass(frozen=True)
class OrderRecord:
    number: str
    phone: str
    customer_name: str
    status: str
    items: str
    eta: date | None
    total_cents: int


class OrderLookup(Protocol):
    def find(self, number: str) -> OrderRecord | None: ...


@dataclass(frozen=True)
class BotDecision:
    """What to do with one inbound text.

    `reply` is the text to send, or None when nothing goes out (opt outs are confirmed by Sent itself).
    `handoff` carries a `reason` code and a `detail` for the timeline. `miss` is a reply that did not help,
    and the caller counts it toward a handoff.
    """

    kind: DecisionKind
    reply: str | None = None
    intent: str | None = None
    reason: HandoffReason | None = None
    detail: str | None = None
    word: str | None = None
    #: For a handoff: the text the customer is told, when it is not the general handoff notice.
    notice: str | None = None


def _words(text: str) -> list[str]:
    """Casefolded words after NFKC, so full width letters count and invisible characters hide nothing."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    visible = "".join(char for char in folded if unicodedata.category(char) != "Cf")
    return re.findall(r"[^\W_]+", visible)


def compliance_word(text: str) -> str | None:
    """The compliance keyword the whole text consists of, or None.

    Case, full width letters, spacing and punctuation are ignored. `stop` may be followed only by `all`, `please` or
    `now`, so `STOP ALL` and `stop please` count and `do not stop` or `please stop` do not.
    """
    words = _words(text)
    if not words or len(words) > MAX_WORDS_IN_KEYWORD_TEXT:
        return None
    if words[0] == "stop" and all(word in {"all", "please", "now"} for word in words[1:]):
        return "stop"
    joined = " ".join(words)
    joined = {"opt out": "optout", "stop all": "stopall"}.get(joined, joined)
    return joined if joined in OPT_OUT_WORDS | OPT_IN_WORDS | HELP_WORDS else None


def _core_value(core: str) -> Decimal | None:
    """The value of the digits of one amount, or None when they can be read in no single way. Doubt reads as larger."""
    try:
        if "," in core and "." in core:
            decimal = "." if core.rfind(".") > core.rfind(",") else ","
            thousands = "," if decimal == "." else "."
            return Decimal(core.replace(thousands, "").replace(decimal, "."))
        if "," in core:
            if _THOUSANDS_COMMA.fullmatch(core):
                return Decimal(core.replace(",", ""))
            return Decimal(core.replace(",", ".")) if _DECIMAL_COMMA.fullmatch(core) else None
        if "." in core:
            if _THOUSANDS_DOT.fullmatch(core):
                return Decimal(core.replace(".", ""))  # 5.000 may be five or five thousand: take the larger
            return Decimal(core) if _DECIMAL_DOT.fullmatch(core) else None
        return Decimal(core)
    except InvalidOperation:
        return None


def _spelled_values(text: str) -> list[int]:
    """Whole numbers written in English words, such as `five hundred` or `twenty five`."""
    values: list[int] = []
    total = current = 0
    inside = False
    for word in [*re.findall(r"[a-z]+", text.lower()), ""]:
        if word in _UNITS:
            current, inside = current + _UNITS[word], True
        elif word in _TENS:
            current, inside = current + _TENS[word], True
        elif word == "hundred":
            current, inside = (current or 1) * 100, True
        elif word in _SCALES:
            total, current, inside = total + (current or 1) * _SCALES[word], 0, True
        elif word == "and" and inside:
            continue
        elif inside:
            values.append(total + current)
            total = current = 0
            inside = False
    return values


@dataclass(frozen=True)
class AmountRead:
    cents: list[int]
    #: True when a number in the text could not be read as money, for example `5x` or `1.2.3`.
    unclear: bool


def read_amounts(text: str) -> AmountRead:
    """Every amount in a text, in any currency taken at face value. Digits, `$5k`, `500 euros`, `five hundred`.

    Numbers are read as money whether or not a currency is named, because a refund request is checked against a
    limit and a missed amount skips the check. A number that cannot be read sets `unclear`.
    """
    cents: list[int] = []
    unclear = False
    for match in _CORE.finditer(text):
        value = _core_value(match.group(2))
        if value is None:
            unclear = True
            continue
        end = match.end()
        attached = _ATTACHED.match(text, end)
        if attached is not None:
            scale = _ATTACHED_OK.get(attached.group(0).lower())
            if scale is None:
                unclear = True
                scale = 1
            value *= scale
        else:
            spaced = _SPACED.match(text, end)
            if spaced is not None:
                value *= _SPACED_SCALE.get(spaced.group(1).lower(), 1)
        cents.append(int(min(value * 100, MAX_AMOUNT_CENTS)))
    cents.extend(int(min(Decimal(value) * 100, MAX_AMOUNT_CENTS)) for value in _spelled_values(text))
    return AmountRead(cents, unclear)


def amounts_in_cents(text: str) -> list[int]:
    """Money amounts found in a text, as cents."""
    return read_amounts(text).cents


def money(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


class OrderBook:
    """Demo orders in the database. The bot reads them, the demo and the tests write them."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def find(self, number: str) -> OrderRecord | None:
        with self.db.session() as session:
            row = session.scalar(select(Order).where(Order.number == number.upper()))
            if row is None:
                return None
            return OrderRecord(
                row.number, row.phone, row.customer_name, row.status, row.items, row.eta, row.total_cents
            )

    def add(self, record: OrderRecord) -> None:
        with self.db.session() as session:
            session.add(
                Order(
                    number=record.number.upper(),
                    phone=record.phone,
                    customer_name=record.customer_name,
                    status=record.status,
                    items=record.items,
                    eta=record.eta,
                    total_cents=record.total_cents,
                    created_at=utcnow(),
                )
            )
            session.commit()

    def seed_demo(self, today: date | None = None) -> int:
        """Insert the fictional demo orders that are missing. Returns how many were added."""
        base = today or utcnow().date()
        added = 0
        for record in demo_orders(base):
            if self.find(record.number) is None:
                self.add(record)
                added += 1
        return added


def demo_orders(today: date) -> list[OrderRecord]:
    return [
        OrderRecord(
            "HC-1001",
            "+14155550101",
            "Ava Brooks",
            "shipped",
            "2 bags Harbor Blend 12 oz, 1 bag Dock Street Decaf 12 oz",
            today + timedelta(days=2),
            5400,
        ),
        OrderRecord("HC-1002", "+14155550102", "Marcus Lee", "roasting", "1 bag Lighthouse Espresso 2 lb", None, 3800),
        OrderRecord(
            "HC-1003",
            "+14155550103",
            "Sofia Rossi",
            "delivered",
            "3 bags Tidewater Light Roast 12 oz",
            today - timedelta(days=3),
            6100,
        ),
        OrderRecord(
            "HC-1004",
            "+14155550104",
            "Daniel Novak",
            "placed",
            "A 12 week subscription box, medium grind",
            today + timedelta(days=5),
            24900,
        ),
    ]


class Bot:
    def __init__(self, knowledge: Knowledge, settings: Settings, orders: OrderLookup) -> None:
        self.knowledge = knowledge
        self.settings = settings
        self.orders = orders

    def say(self, template: str, **values: str) -> str:
        return render(
            template, business_name=self.settings.business_name, support_hours=self.settings.support_hours, **values
        )

    def message(self, name: str) -> str:
        return self.say(str(getattr(self.knowledge.messages, name)))

    def decide(self, text: str, phone: str, *, opted_out: bool = False) -> BotDecision:
        """Decide what one inbound text gets.

        Order: compliance words, then silence for an opted out contact, then a request for a person, a needs-a-person
        topic, a refund, and last the scored intents. `phone` is the number the text came from. It decides whether an
        order may be shown.
        """
        word = compliance_word(text)
        if word in OPT_OUT_WORDS:
            return BotDecision("opt_out", word=word)
        if word in OPT_IN_WORDS and (opted_out or word != "yes"):
            return BotDecision("opt_in", word=word)
        if word in HELP_WORDS:
            # Help is answered even for a contact who opted out. The caller decides how that reply is sent.
            return BotDecision("help", self.message("help"), intent="help", word=word)
        if opted_out:
            return BotDecision("silent")

        normalized = normalize(text)
        asked = self.knowledge.person_request.matches(normalized)
        if asked:
            return BotDecision(
                "handoff", reason="customer_asked", detail=f"The customer asked for a person ({asked[0].term})."
            )
        for topic in self.knowledge.needs_person:
            hits = topic.terms.matches(normalized)
            if hits:
                return BotDecision(
                    "handoff", reason="needs_person", detail=f"The text is about {topic.label} ({hits[0].term})."
                )

        number = self._order_number(text)
        if self.knowledge.cancel_request.matches(normalized) or (number and "cancel" in normalized.split()):
            return self._cancel(number, phone)
        if self.knowledge.refund.matches(normalized):
            return self._refund(text, phone)

        best, best_score = None, 0
        for intent in self.knowledge.intents:
            score = intent.terms.score(normalized)
            if intent.action == "order_status" and number:
                score += ORDER_ORDER_BONUS
            if score > best_score:
                best, best_score = intent, score
        if best is None:
            return BotDecision("miss", self.message("fallback"))
        if best.action == "order_status":
            return self._order_status(number, phone)
        return BotDecision("reply", self.say(best.answer or ""), intent=best.id)

    def _order_numbers(self, text: str) -> list[str]:
        """Every order number in the text, each one once, in the order they appear."""
        found = (f"{self.knowledge.order_prefix}-{digits}" for digits in self.knowledge.order_number.findall(text))
        return list(dict.fromkeys(found))

    def _order_number(self, text: str) -> str | None:
        return next(iter(self._order_numbers(text)), None)

    def _owned_order(self, number: str, phone: str) -> OrderRecord | None:
        order = self.orders.find(number)
        return order if order is not None and order.phone == phone else None

    def _order_status(self, number: str | None, phone: str) -> BotDecision:
        if number is None:
            return BotDecision("reply", self.message("order_ask_number"), intent="order_status")
        order = self._owned_order(number, phone)
        if order is None:
            # The same text for an unknown number and for someone else's order, so a reply never confirms an order.
            return BotDecision("miss", self.message("order_not_found"), intent="order_status")
        eta = (
            self.say(self.knowledge.messages.order_eta, eta=f"{order.eta:%A, %B} {order.eta.day}") if order.eta else ""
        )
        status = self.knowledge.order_statuses.get(order.status, order.status)
        text = self.say(
            self.knowledge.messages.order_found, number=order.number, status=status, items=order.items, eta=eta
        )
        return BotDecision("reply", text, intent="order_status")

    def _cancel(self, number: str | None, phone: str) -> BotDecision:
        """A request to cancel. The bot never cancels: it hands an order the customer owns to a person."""
        if number is None:
            return BotDecision("reply", self.message("cancel_ask_number"), intent="cancel_request")
        order = self._owned_order(number, phone)
        if order is None:
            # The same neutral text as an unknown order, so a reply never confirms that an order exists.
            return BotDecision("miss", self.message("order_not_found"), intent="cancel_request")
        return BotDecision(
            "handoff",
            reason="cancel_request",
            detail=f"The customer asked to cancel order {order.number}.",
            notice=self.say(self.knowledge.messages.cancel_notice, number=order.number),
        )

    def _refund(self, text: str, phone: str) -> BotDecision:
        read = read_amounts(self.knowledge.order_number.sub(" ", text))
        amounts = list(read.cents)
        numbers = self._order_numbers(text)
        orders = [order for number in numbers if (order := self._owned_order(number, phone)) is not None]
        not_found = BotDecision("miss", self.message("order_not_found"), intent="order_status")
        if numbers and not orders:
            return not_found
        amounts.extend(order.total_cents for order in orders)
        limit = self.settings.refund_handoff_cents
        if amounts and max(amounts) > limit:
            return BotDecision(
                "handoff",
                reason="refund_over_limit",
                detail=f"A refund of {money(max(amounts))} is above the limit of {money(limit)}.",
            )
        if read.unclear:
            return BotDecision(
                "handoff",
                reason="refund_amount_unclear",
                detail="The text asks for a refund and holds a number that could not be read as an amount.",
            )
        if len(orders) < len(numbers):
            return not_found
        answer = self.knowledge.intent(self.knowledge.refund_answer_intent)
        return BotDecision("reply", self.say(answer.answer or ""), intent=answer.id)

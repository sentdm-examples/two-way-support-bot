"""What happens to one inbound text: record it once, ask the bot, hand off to a person when a rule says so."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .bot import Bot
from .config import Settings
from .outbound import OutboundService, SendOutcome
from .threads import Inbound, InboundRecord, ThreadConflict, ThreadService

Action = Literal[
    "duplicate",  # the same Sent message id was handled already
    "opted_out",  # the customer sent STOP or a similar word
    "opted_in",  # the customer sent START or a similar word
    "ignored",  # the contact has opted out, so nothing is sent
    "with_staff",  # the thread is waiting for a person or held by one, so the bot stays quiet
    "replied",  # the bot answered
    "help",  # the help text went out
    "handed_off",  # the thread moved to waiting and the customer was told
    "dropped",  # the contact sent too many texts this hour, so this one was not stored
    "blocked_country",  # the number is outside ALLOWED_COUNTRY_CODES, so the bot does not reply
]


@dataclass(frozen=True)
class InboundResult:
    action: Action
    thread_id: str
    reply: SendOutcome | None = None
    reason: str | None = None


class InboundProcessor:
    def __init__(self, settings: Settings, bot: Bot, threads: ThreadService, outbound: OutboundService) -> None:
        self.settings = settings
        self.bot = bot
        self.threads = threads
        self.outbound = outbound

    def process(self, inbound: Inbound) -> InboundResult:
        """Handle one customer text end to end. Safe to call again with the same Sent message id.

        A failure inside leaves the text unfinished, so Sent's retry (or the next call after the lease) handles it.
        """
        record = self.threads.record_inbound(inbound)
        if record.dropped:
            return InboundResult("dropped", record.thread.id)
        if not record.claimed or record.message is None:
            return InboundResult("duplicate", record.thread.id)
        try:
            result = self._handle(record)
        except Exception:
            # Give the claim back, so the delivery Sent retries is handled now and not after the lease runs out.
            self.threads.release_inbound(record.message.id)
            raise
        self.threads.finish_inbound(record.message.id)
        return result

    def _handle(self, record: InboundRecord) -> InboundResult:
        contact, thread, message = record.contact, record.thread, record.message
        assert message is not None
        inbound_id = message.inbound_message_id or message.id
        decision = self.bot.decide(message.body, contact.phone, opted_out=contact.opted_out)

        if decision.kind == "opt_out":
            self.threads.set_opted_out(contact.id, True, source="customer")
            return InboundResult("opted_out", thread.id)
        if decision.kind == "opt_in":
            self.threads.set_opted_out(contact.id, False, source="customer")
            return InboundResult("opted_in", thread.id)
        if decision.kind == "silent":
            return InboundResult("ignored", thread.id)
        if not self.settings.allows_number(contact.phone):
            if self.threads.counter.add(f"country_note:{contact.id}", 86400) == 1:
                detail = "The number is outside ALLOWED_COUNTRY_CODES, so the bot does not reply to it."
                self.threads.log(thread.id, "country_blocked", reason="country_blocked", detail=detail)
            return InboundResult("blocked_country", thread.id)
        if decision.kind == "help" and decision.reply:
            outcome = self.outbound.send_notice(
                thread.id, decision.reply, inbound_message_id=inbound_id, compliance=True
            )
            return InboundResult("help", thread.id, outcome)
        if thread.state != "bot":
            return InboundResult("with_staff", thread.id)

        if decision.kind == "handoff":
            return self._hand_off(record, decision.reason or "needs_person", decision.detail or "", decision.notice)
        if decision.kind == "miss":
            misses = self.threads.record_miss(thread.id, message.id)
            if misses is None:
                return InboundResult("with_staff", thread.id)
            if misses >= self.settings.handoff_after_misses:
                detail = f"The bot could not help {misses} times in a row."
                return self._hand_off(record, "misses", detail)
        elif decision.kind == "reply":
            self.threads.reset_misses(thread.id)
        outcome = self.outbound.reply_as_bot(thread.id, decision.reply or "", inbound_message_id=inbound_id)
        return InboundResult("replied", thread.id, outcome, decision.intent)

    def _hand_off(self, record: InboundRecord, reason: str, detail: str, notice: str | None = None) -> InboundResult:
        thread, message = record.thread, record.message
        assert message is not None
        actor: Literal["bot", "customer"] = "customer" if reason == "customer_asked" else "bot"
        try:
            self.threads.handoff(thread.id, reason, detail, actor=actor)
        except ThreadConflict:
            # A person took the thread between the check and the move. They have it, so the bot stays quiet.
            return InboundResult("with_staff", thread.id)
        notice = notice or self.bot.message("handoff_notice")
        outcome = self.outbound.send_notice(
            thread.id, notice, inbound_message_id=message.inbound_message_id or message.id
        )
        return InboundResult("handed_off", thread.id, outcome, reason)

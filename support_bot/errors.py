"""Errors the API turns into responses, and the plain wording for every reason a send can be refused."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .messenger_types import MessengerError


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


@dataclass(frozen=True)
class Explained:
    message: str
    fix: str | None = None


REFUSALS: dict[str, Explained] = {
    "opted_out": Explained(
        "The customer opted out of texts, so nothing is sent.",
        "Wait until the customer sends START. Do not contact them another way through this line.",
    ),
    "window_closed": Explained(
        "The WhatsApp 24 hour window is closed, so free text cannot be sent.",
        "Send the approved follow up template. The customer's reply opens the window again.",
    ),
    "quiet_hours": Explained(
        "Quiet hours are on, so the text is held.",
        "No action needed. The text goes out when quiet hours end.",
    ),
    "rate_limited": Explained(
        "The sending limit was reached.",
        "Wait a moment, then send again.",
    ),
    "daily_limit": Explained("The daily sending limit for this contact was reached.", "Try again tomorrow."),
    "global_limit": Explained(
        "The sending limit for the whole line was reached.",
        "Try again later. The limit resets every hour and every day.",
    ),
    "country_blocked": Explained(
        "Texts to this country are not allowed by ALLOWED_COUNTRY_CODES.",
        "Add the calling code to ALLOWED_COUNTRY_CODES.",
    ),
    "key_conflict": Explained(
        "This request key was already used for a different text.", "Send the new text as a new request."
    ),
    "too_long": Explained("The message is longer than the limit.", "Shorten it and send again."),
    "empty": Explained("The message is empty.", "Write a message first."),
    "thread_not_found": Explained("That thread does not exist.", None),
    "not_bot_state": Explained("A person has this thread, so the bot stays quiet.", None),
    "not_with_person": Explained("Take the thread before replying.", "Take the thread, then send the reply."),
    "not_assigned": Explained("Another staff member has this thread.", "Ask them to release it, or pick another."),
    "unconfirmed": Explained(
        "Sent did not confirm the text. It may or may not have been sent.",
        "Send it again with the same request. Sent drops a duplicate.",
    ),
    "auth": Explained("Sent rejected the API key.", "Check SENT_DM_API_KEY."),
    "rejected": Explained("Sent rejected the message.", "Check the text and the number, then try again."),
    "template_missing": Explained(
        "The follow up template is not approved on the Sent account.",
        "Create and approve the template, or check FOLLOW_UP_TEMPLATE.",
    ),
    "unavailable": Explained("Sent could not be reached.", "Try again in a moment."),
    "unknown": Explained("The message could not be sent.", "Try again. If it keeps failing, check the Sent dashboard."),
    "internal": Explained("The message could not be sent because of an internal error.", "Try again in a moment."),
}


def explain_refusal(code: str, opens_at: datetime | None = None, tz_label: str | None = None) -> Explained:
    known = REFUSALS.get(code, REFUSALS["unknown"])
    if code == "quiet_hours" and opens_at is not None:
        when = opens_at.strftime("%H:%M") + (f" {tz_label}" if tz_label else "")
        return Explained(f"Quiet hours are on, so the text is held until {when}.", known.fix)
    return known


def messenger_reason(error: MessengerError) -> str:
    """The reason code for a Sent failure. A rate limit reads as a limit, the rest by kind."""
    return "rate_limited" if error.kind == "rate_limit" else error.kind

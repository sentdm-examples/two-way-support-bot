"""What the rest of the app needs from Sent. `support_bot/sentclient.py` implements it with the Sent SDK."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

Channel = Literal["sms", "whatsapp", "rcs", "unknown"]

ErrorKind = Literal[
    "auth", "rate_limit", "rejected", "opted_out", "window_closed", "template_missing", "unavailable", "unknown"
]


@dataclass(frozen=True)
class OutboundText:
    """Free text to one contact, inside what the channel allows."""

    to: str  # E.164
    body: str
    idempotency_key: str
    channel: Channel = "unknown"  # the channel the contact last wrote on, so the send can be pinned to it
    #: The Sent account that received the contact's latest message. The messenger sends as that sender profile
    #: when it is not the organization's own account.
    account_id: str | None = None


@dataclass(frozen=True)
class OutboundTemplate:
    to: str  # E.164
    template: str  # the template name
    parameters: dict[str, str]
    idempotency_key: str
    channel: Channel = "unknown"
    account_id: str | None = None


@dataclass(frozen=True)
class Accepted:
    message_id: str


@dataclass(frozen=True)
class TextStatus:
    status: str  # Sent's own status word in lower case: queued, sent, delivered, failed ...
    price: float | None
    reason: str | None


class MessengerError(Exception):
    """A failure from Sent with a kind the caller can act on and a message that is safe to show."""

    def __init__(self, kind: ErrorKind, message: str, *, code: str | None = None, ambiguous: bool = False) -> None:
        super().__init__(message)
        self.kind = kind
        self.code = code
        #: True when the request may have reached Sent, so a retry must reuse the idempotency key.
        self.ambiguous = ambiguous


class Messenger(Protocol):
    def send_text(self, request: OutboundText) -> Accepted: ...

    def send_template(self, request: OutboundTemplate) -> Accepted: ...

    def status(self, message_id: str, account_id: str | None = None) -> TextStatus: ...

    def sender_profile(self, account_id: str | None) -> str | None:
        """The sender profile a send for `account_id` goes out as, or None when it goes out as the organization.

        None also covers an organization id that is not known yet. It never raises, so the console can call it.
        """
        ...

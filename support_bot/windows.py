"""Channel rules as pure functions: the WhatsApp 24 hour window, quiet hours and opt outs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from .config import Settings
from .phone import zone_for_phone

WHATSAPP_WINDOW = timedelta(hours=24)
DEFAULT_QUIET = (time(21, 0), time(8, 0))
WINDOW_CHANNELS = frozenset({"whatsapp", "unknown"})

SendReason = Literal["opted_out", "window_closed", "quiet_hours"]

#: The channel words Sent sends, mapped to ours. Anything not listed here is `unknown`, which gets the strictest rules.
CHANNELS = {"sms": "sms", "mms": "sms", "whatsapp": "whatsapp", "rcs": "rcs"}


def normalize_channel(value: object) -> str:
    """Map the channel text of a webhook to `sms`, `whatsapp`, `rcs` or `unknown`. Other words are never guessed."""
    return CHANNELS.get(value.strip().lower(), "unknown") if isinstance(value, str) else "unknown"


class ContactLike(Protocol):
    @property
    def phone(self) -> str: ...

    @property
    def opted_out(self) -> bool: ...

    @property
    def last_inbound_at(self) -> datetime | None: ...


@dataclass(frozen=True)
class SendCheck:
    """The answer to "may free text go out now". `opens_at` is set for quiet hours."""

    allowed: bool
    reason: SendReason | None = None
    opens_at: datetime | None = None
    #: True when a template can still reach the contact: only a closed WhatsApp window offers one.
    template_offered: bool = False


ALLOWED = SendCheck(True)


def _aware(value: datetime) -> datetime:
    """The same instant in UTC. Arithmetic on two datetimes of one zone ignores offset changes, UTC does not."""
    if value.tzinfo is None:
        raise ValueError("datetimes must be timezone aware")
    return value.astimezone(UTC)


def whatsapp_window_closes_at(last_inbound_at: datetime | None) -> datetime | None:
    return None if last_inbound_at is None else _aware(last_inbound_at) + WHATSAPP_WINDOW


def whatsapp_window_open(last_inbound_at: datetime | None, now: datetime) -> bool:
    """True while less than 24 hours have passed since the contact's last message. At exactly 24 hours it is closed."""
    if last_inbound_at is None:
        return False
    return _aware(now) - _aware(last_inbound_at) < WHATSAPP_WINDOW


def quiet_hours_until(now: datetime, tz: ZoneInfo, window: tuple[time, time] | None = DEFAULT_QUIET) -> datetime | None:
    """The instant quiet hours end when `now` is inside them, otherwise None.

    The window is read as wall clock time in `tz`, so a day that gains or loses an hour keeps the same local limits.
    A start after the end means the window crosses midnight.
    """
    if window is None:
        return None
    start, end = window
    local = _aware(now).astimezone(tz)
    clock = local.time().replace(tzinfo=None)
    if start < end:
        inside = start <= clock < end
        day_offset = 0
    else:
        inside = clock >= start or clock < end
        day_offset = 1 if clock >= start else 0
    if not inside:
        return None
    opens_on = local.date() + timedelta(days=day_offset)
    return datetime.combine(opens_on, end, tzinfo=tz).astimezone(UTC)


def quiet_hours(now: datetime, tz: ZoneInfo, window: tuple[time, time] | None = DEFAULT_QUIET) -> bool:
    return quiet_hours_until(now, tz, window) is not None


def can_send_free_text(channel: str, contact: ContactLike, now: datetime, settings: Settings) -> SendCheck:
    """Decide whether free text may go to `contact` on `channel` at `now`.

    Checked in this order: an opt out, the WhatsApp window, quiet hours. The window applies to `whatsapp` and also to
    `unknown`, because a contact that may be on WhatsApp must not be sent text outside the window. Quiet hours apply to
    every channel but `whatsapp`, so `unknown` gets both rule sets. Only `sms` and `rcs` skip the window. The window is
    measured from the contact's last inbound message, which is the one on `channel` when the send is pinned to it.
    """
    if contact.opted_out:
        return SendCheck(False, "opted_out")
    if channel in WINDOW_CHANNELS and not whatsapp_window_open(contact.last_inbound_at, now):
        return SendCheck(False, "window_closed", template_offered=True)
    if channel == "whatsapp":
        return ALLOWED
    opens_at = quiet_hours_until(now, zone_for_phone(contact.phone, settings.tz), settings.quiet_window)
    if opens_at is not None:
        return SendCheck(False, "quiet_hours", opens_at)
    return ALLOWED


def can_send_template(channel: str, contact: ContactLike, now: datetime, settings: Settings) -> SendCheck:
    """A template works outside the WhatsApp window. An opt out and SMS quiet hours still apply."""
    if contact.opted_out:
        return SendCheck(False, "opted_out")
    if channel == "whatsapp":
        return ALLOWED
    opens_at = quiet_hours_until(now, zone_for_phone(contact.phone, settings.tz), settings.quiet_window)
    if opens_at is not None:
        return SendCheck(False, "quiet_hours", opens_at)
    return ALLOWED

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from phonenumbers import PhoneNumberFormat, PhoneNumberType, example_number_for_type, format_number

from support_bot.config import Settings
from support_bot.models import Contact
from support_bot.windows import (
    can_send_free_text,
    can_send_template,
    normalize_channel,
    quiet_hours,
    quiet_hours_until,
    whatsapp_window_closes_at,
    whatsapp_window_open,
)

NY = ZoneInfo("America/New_York")
SYDNEY = ZoneInfo("Australia/Sydney")
START = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def settings(**overrides: object) -> Settings:
    return Settings.model_validate(
        {"admin_password": "a long enough password", "session_secret": "s" * 32, **overrides}
    )


def contact(*, opted_out: bool = False, last_inbound_at: datetime | None = START) -> Contact:
    return Contact(phone="+18005550101", opted_out=opted_out, last_inbound_at=last_inbound_at, channel="sms")


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (timedelta(0), True),
        (timedelta(hours=12), True),
        (timedelta(hours=23, minutes=59, seconds=59), True),
        (timedelta(hours=24), False),
        (timedelta(hours=24, seconds=1), False),
        (timedelta(days=7), False),
    ],
)
def test_whatsapp_window_is_exactly_24_hours(elapsed: timedelta, expected: bool) -> None:
    assert whatsapp_window_open(START, START + elapsed) is expected


def test_whatsapp_window_is_closed_for_a_contact_who_never_wrote() -> None:
    assert whatsapp_window_open(None, START) is False
    assert whatsapp_window_closes_at(None) is None


def test_whatsapp_window_counts_real_hours_across_a_clock_change() -> None:
    last = datetime(2026, 3, 7, 10, 0, tzinfo=NY)
    assert whatsapp_window_open(last, datetime(2026, 3, 8, 10, 0, tzinfo=NY)) is True  # 23 real hours
    assert whatsapp_window_open(last, datetime(2026, 3, 8, 11, 0, tzinfo=NY)) is False  # 24 real hours
    fall = datetime(2026, 10, 31, 10, 0, tzinfo=NY)
    assert whatsapp_window_open(fall, datetime(2026, 11, 1, 9, 0, tzinfo=NY)) is False  # 24 real hours
    assert whatsapp_window_open(fall, datetime(2026, 11, 1, 8, 59, tzinfo=NY)) is True  # 23 real hours 59 minutes


def test_whatsapp_window_closing_time() -> None:
    assert whatsapp_window_closes_at(START) == START + timedelta(hours=24)


def test_naive_datetimes_are_refused() -> None:
    with pytest.raises(ValueError, match="timezone aware"):
        whatsapp_window_open(datetime(2026, 12, 14, 12, 0), START)
    with pytest.raises(ValueError, match="timezone aware"):
        quiet_hours_until(datetime(2026, 12, 14, 12, 0), NY)


# (now in UTC, when quiet hours end in UTC, or None outside quiet hours) for 21:00 to 08:00 in New York.
NEW_YORK_CASES = [
    ("2026-12-14T15:00:00", None),  # 10:00 EST
    ("2026-12-14T01:59:59", None),  # 20:59:59 EST, one second before quiet hours
    ("2026-12-14T02:00:00", "2026-12-14T13:00:00"),  # 21:00 EST sharp
    ("2026-12-14T08:00:00", "2026-12-14T13:00:00"),  # 03:00 EST
    ("2026-12-14T12:59:59", "2026-12-14T13:00:00"),  # 07:59:59 EST
    ("2026-12-14T13:00:00", None),  # 08:00 EST sharp, quiet hours are over
    # Spring forward on 8 March 2026: 02:00 EST becomes 03:00 EDT at 07:00 UTC.
    ("2026-03-08T04:00:00", "2026-03-08T12:00:00"),  # 23:00 EST the evening before, eight real hours of quiet
    ("2026-03-08T06:30:00", "2026-03-08T12:00:00"),  # 01:30 EST
    ("2026-03-08T07:30:00", "2026-03-08T12:00:00"),  # 03:30 EDT
    ("2026-03-08T11:59:59", "2026-03-08T12:00:00"),  # 07:59:59 EDT
    ("2026-03-08T12:00:00", None),  # 08:00 EDT
    ("2026-03-09T01:00:00", "2026-03-09T12:00:00"),  # 21:00 EDT that evening
    # Fall back on 1 November 2026: 02:00 EDT becomes 01:00 EST at 06:00 UTC.
    ("2026-11-01T01:00:00", "2026-11-01T13:00:00"),  # 21:00 EDT the evening before, twelve real hours of quiet
    ("2026-11-01T05:30:00", "2026-11-01T13:00:00"),  # 01:30 EDT, the first one
    ("2026-11-01T06:30:00", "2026-11-01T13:00:00"),  # 01:30 EST, the second one
    ("2026-11-01T12:59:59", "2026-11-01T13:00:00"),  # 07:59:59 EST
    ("2026-11-01T13:00:00", None),  # 08:00 EST
]


@pytest.mark.parametrize(("now", "opens"), NEW_YORK_CASES)
def test_quiet_hours_in_new_york_including_clock_changes(now: str, opens: str | None) -> None:
    expected = utc(opens) if opens else None
    assert quiet_hours_until(utc(now), NY) == expected
    assert quiet_hours(utc(now), NY) is (expected is not None)


def test_quiet_hours_use_the_wall_clock_of_the_given_zone() -> None:
    # 10:30 UTC is 21:30 on a summer evening in Sydney, and 05:30 in New York at the same instant.
    now = utc("2026-12-14T10:30:00")
    assert quiet_hours_until(now, SYDNEY) == utc("2026-12-14T21:00:00")  # 08:00 the next morning in Sydney
    assert quiet_hours_until(now, NY) == utc("2026-12-14T13:00:00")  # 05:30 EST is also inside the window


def test_a_window_inside_one_day() -> None:
    window = (time(13, 0), time(15, 0))
    assert quiet_hours_until(utc("2026-12-14T17:59:59"), NY, window) is None  # 12:59:59
    assert quiet_hours_until(utc("2026-12-14T18:00:00"), NY, window) == utc("2026-12-14T20:00:00")
    assert quiet_hours_until(utc("2026-12-14T19:59:59"), NY, window) == utc("2026-12-14T20:00:00")
    assert quiet_hours_until(utc("2026-12-14T20:00:00"), NY, window) is None


def test_no_window_means_never_quiet() -> None:
    assert quiet_hours_until(utc("2026-12-14T03:00:00"), NY, None) is None


def test_opted_out_wins_over_everything_else() -> None:
    config = settings()
    check = can_send_free_text("whatsapp", contact(opted_out=True, last_inbound_at=None), START, config)
    assert (check.allowed, check.reason, check.template_offered) == (False, "opted_out", False)
    assert can_send_free_text("sms", contact(opted_out=True), START, config).reason == "opted_out"
    assert can_send_template("sms", contact(opted_out=True), START, config).reason == "opted_out"
    assert can_send_template("whatsapp", contact(opted_out=True), START, config).reason == "opted_out"


def test_whatsapp_free_text_needs_an_open_window_and_offers_the_template_when_closed() -> None:
    config = settings()
    last = START
    inside = can_send_free_text(
        "whatsapp", contact(last_inbound_at=last), last + timedelta(hours=23, minutes=59), config
    )
    assert inside.allowed is True
    closed = can_send_free_text("whatsapp", contact(last_inbound_at=last), last + timedelta(hours=24), config)
    assert (closed.allowed, closed.reason, closed.template_offered) == (False, "window_closed", True)
    assert can_send_free_text("whatsapp", contact(last_inbound_at=None), last, config).reason == "window_closed"


def test_a_template_goes_out_when_the_whatsapp_window_is_closed() -> None:
    config = settings()
    stale = contact(last_inbound_at=START - timedelta(days=3))
    assert can_send_free_text("whatsapp", stale, START, config).allowed is False
    assert can_send_template("whatsapp", stale, START, config).allowed is True


def test_sms_has_no_window_but_has_quiet_hours_with_the_time_they_end() -> None:
    config = settings()
    old = contact(last_inbound_at=START - timedelta(days=90))
    assert can_send_free_text("sms", old, utc("2026-12-14T15:00:00"), config).allowed is True
    night = utc("2026-12-14T03:00:00")  # 22:00 EST on the 13th
    held = can_send_free_text("sms", contact(last_inbound_at=night), night, config)
    assert (held.allowed, held.reason, held.opens_at, held.template_offered) == (
        False,
        "quiet_hours",
        utc("2026-12-14T13:00:00"),
        False,
    )
    assert can_send_template("sms", contact(last_inbound_at=night), night, config).reason == "quiet_hours"


def test_quiet_hours_do_not_apply_to_whatsapp_inside_its_window() -> None:
    night = utc("2026-12-14T03:00:00")
    check = can_send_free_text("whatsapp", contact(last_inbound_at=night - timedelta(hours=1)), night, settings())
    assert check.allowed is True


def test_quiet_hours_follow_the_configured_window_and_zone() -> None:
    config = settings(quiet_hours="22:00-06:00", business_timezone="America/Los_Angeles")
    at = utc("2026-12-14T05:30:00")  # 21:30 PST, before this shop's window opens
    assert can_send_free_text("sms", contact(), at, config).allowed is True
    at = utc("2026-12-14T06:00:00")  # 22:00 PST
    held = can_send_free_text("sms", contact(), at, config)
    assert held.reason == "quiet_hours"
    assert held.opens_at == utc("2026-12-14T14:00:00")  # 06:00 PST
    assert can_send_free_text("sms", contact(), at, settings(quiet_hours="off")).allowed is True


@pytest.mark.parametrize("channel", ["rcs", "unknown"])
def test_other_channels_are_treated_like_sms(channel: str) -> None:
    night = utc("2026-12-14T03:00:00")
    assert can_send_free_text(channel, contact(), night, settings()).reason == "quiet_hours"


@pytest.mark.parametrize(
    ("value", "channel"),
    [
        ("sms", "sms"),
        ("SMS", "sms"),
        ("mms", "sms"),
        (" whatsapp ", "whatsapp"),
        ("WhatsApp", "whatsapp"),
        ("rcs", "rcs"),
        ("whatsapp_business", "unknown"),
        ("WhatsApp Business", "unknown"),
        ("whatsapp:", "unknown"),
        ("telegram", "unknown"),
        ("", "unknown"),
        (None, "unknown"),
        (5, "unknown"),
    ],
)
def test_channel_words_are_mapped_strictly(value: object, channel: str) -> None:
    assert normalize_channel(value) == channel


def test_an_unknown_channel_gets_the_window_and_quiet_hours_together() -> None:
    config = settings()
    day = utc("2026-12-14T15:00:00")  # 10:00 in New York
    night = utc("2026-12-14T03:00:00")  # 22:00 on the 13th
    fresh = contact(last_inbound_at=day - timedelta(hours=2))
    stale = contact(last_inbound_at=day - timedelta(hours=30))
    assert can_send_free_text("unknown", fresh, day, config).allowed is True
    closed = can_send_free_text("unknown", stale, day, config)
    assert (closed.reason, closed.template_offered) == ("window_closed", True)
    assert can_send_free_text("unknown", contact(last_inbound_at=night - timedelta(hours=2)), night, config).reason == (
        "quiet_hours"
    )
    # The same stale contact is fine on a channel known to be SMS, which has no window.
    assert can_send_free_text("sms", stale, day, config).allowed is True


def test_a_template_to_an_unknown_channel_needs_no_window_but_respects_quiet_hours() -> None:
    config = settings()
    stale = contact(last_inbound_at=utc("2026-12-01T00:00:00"))
    assert can_send_template("unknown", stale, utc("2026-12-14T15:00:00"), config).allowed is True
    assert can_send_template("unknown", stale, utc("2026-12-14T03:00:00"), config).reason == "quiet_hours"


@pytest.mark.parametrize(
    ("phone", "at", "opens"),
    [
        ("+12135550123", "2026-12-15T02:30", None),
        ("+12125550123", "2026-12-15T02:30", "2026-12-15T13:00"),
        ("+442079460123", "2026-12-15T10:00", None),
        ("+18005550123", "2026-12-15T02:30", "2026-12-15T13:00"),
        ("+12135550123", "2026-03-08T09:30", "2026-03-08T15:00"),
        ("+12135550123", "2026-11-01T09:30", "2026-11-01T16:00"),
    ],
)
def test_recipient_quiet_hours(phone: str, at: str, opens: str | None) -> None:
    recipient = contact()
    recipient.phone = phone
    expected = utc(opens) if opens else None
    for check in (can_send_free_text, can_send_template):
        result = check("sms", recipient, utc(at), settings())
        assert (result.allowed, result.opens_at) == (expected is None, expected)


@pytest.mark.parametrize("phone", ["+19995550123", "+18005550123", "+19075550123", "invalid"])
def test_unmapped_or_ambiguous_numbers_keep_the_shop_clock(phone: str) -> None:
    recipient = contact()
    recipient.phone = phone
    check = can_send_free_text("sms", recipient, utc("2026-12-15T09:30"), settings(business_timezone="Asia/Tokyo"))
    assert check.allowed  # 18:30 in Tokyo


def test_british_mobile_uses_the_uk_clock() -> None:
    example = example_number_for_type("GB", PhoneNumberType.MOBILE)
    assert example is not None
    recipient = contact()
    recipient.phone = format_number(example, PhoneNumberFormat.E164)
    assert can_send_template("sms", recipient, utc("2026-12-15T10:00"), settings()).allowed

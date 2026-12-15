from __future__ import annotations

import pytest

from support_bot.phone import is_e164, mask_phone, mask_phones_in, normalize_phone


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+14155550132", "+14155550132"),
        ("(415) 555-0132", "+14155550132"),
        ("415.555.0132", "+14155550132"),
        ("1 415 555 0132", "+14155550132"),
        ("+1 (415) 555-0132", "+14155550132"),
        ("0044 20 7946 0958", "+442079460958"),
        ("+442079460958", "+442079460958"),
        ("", None),
        ("hello", None),
        ("+0123456789", None),
        ("+1415555", None),
        ("+1415555013212345678", None),
        ("415-555-01", None),
    ],
)
def test_normalize_phone(raw: str, expected: str | None) -> None:
    assert normalize_phone(raw) == expected


def test_default_country_code_is_applied_to_a_bare_number() -> None:
    assert normalize_phone("2079460958", "+44") == "+442079460958"


@pytest.mark.parametrize(
    ("value", "valid"),
    [("+14155550132", True), ("14155550132", False), ("+1415555013x", False), (" +14155550132", False), ("+1", False)],
)
def test_is_e164(value: str, valid: bool) -> None:
    assert is_e164(value) is valid


@pytest.mark.parametrize(
    ("value", "masked"),
    [("+14155550132", "+1***0132"), ("+442079460958", "+4***0958"), ("+1415", "***15"), ("", "***")],
)
def test_mask_phone_keeps_only_the_last_four_digits(value: str, masked: str) -> None:
    assert mask_phone(value) == masked


def test_masked_number_never_contains_the_area_code_or_exchange() -> None:
    number = "+14155550132"
    masked = mask_phone(number)
    assert "415" not in masked
    assert "555" not in masked


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        ("Rejected +14155550132 and then +14155550133 again", "Rejected +1***0132 and then +1***0133 again"),
        ("call 4155550101 now", "call +1***0101 now"),
        ("call 415-555-0101 now", "call +1***0101 now"),
        ("call (415)555-0101 now", "call +1***0101 now"),
        ("call (415) 555 0101.", "call +1***0101."),
        ("call 1 415 555 0101", "call +1***0101"),
        ("call 415.555.0101, ok", "call +1***0101, ok"),
        ("uk +44 20 7946 0958 please", "uk +4***0958 please"),
        ("odd length 1234567", "odd length ***4567"),
        ("012345678901", "***8901"),
    ],
)
def test_phone_numbers_in_any_common_spelling_are_masked_in_text(text: str, masked: str) -> None:
    assert mask_phones_in(text) == masked


@pytest.mark.parametrize(
    "text",
    ["Order HC-1001 ships 2026-12-14", "I have 123456 points", "cost $1,200.50 today", "room 12-34", "version 3.12.4"],
)
def test_text_that_is_not_a_phone_number_is_left_alone(text: str) -> None:
    assert mask_phones_in(text) == text


def test_arabic_indic_digits_are_not_a_phone_number() -> None:
    assert is_e164("+1\u0664\u0661\u0665" + "5550132") is False
    assert normalize_phone("+1\u0664\u0661\u0665" + "5550132") is None
    assert normalize_phone("\u0664\u0661\u0665" + "5550132") is None

"""Phone number helpers. Numbers are stored as E.164 and shown masked."""

from __future__ import annotations

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import phonenumbers
from phonenumbers.timezone import time_zones_for_number

E164 = re.compile(r"\+[1-9][0-9]{6,14}")
NANP_LENGTH = 12
MIN_RUN_DIGITS = 7
_SEPARATORS = re.compile(r"[\s().-]")
# A run that starts and ends with a digit, with digits and phone separators between. The digit count is checked after.
_RUN = re.compile(r"(?<![0-9A-Za-z])\+?\(?[0-9][0-9 ().\-]{5,}[0-9](?![0-9A-Za-z])")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def is_e164(value: str) -> bool:
    return E164.fullmatch(value) is not None


def zone_for_phone(phone: str, fallback: ZoneInfo) -> ZoneInfo:
    """Use the number's numbering-plan zone, or the shop zone if the prefix does not tell us enough."""
    if not is_e164(phone):
        return fallback
    try:
        number = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException:
        return fallback
    if not phonenumbers.is_valid_number(number):
        return fallback
    zones = time_zones_for_number(number)
    if len(zones) == 1 and zones[0] != "Etc/Unknown":
        name = zones[0]
    elif number.country_code == 44 and phonenumbers.region_code_for_number(number) == "GB":
        name = "Europe/London"
    else:
        return fallback
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return fallback


def normalize_phone(value: str, default_country_code: str = "+1") -> str | None:
    """Return the E.164 form of `value`, or None when it cannot be one.

    Spaces, dots, dashes and brackets are dropped. A number without a plus sign takes the default country code, or
    gets a plus when it already starts with the code's digits and has the length of a full number.
    """
    cleaned = _SEPARATORS.sub("", value)
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if not cleaned.startswith("+"):
        code_digits = default_country_code.removeprefix("+")
        if not (cleaned.isascii() and cleaned.isdigit()):
            return None
        if code_digits == "1" and len(cleaned) == 11 and cleaned.startswith("1"):
            cleaned = "+" + cleaned
        else:
            cleaned = default_country_code + cleaned
    if not is_e164(cleaned):
        return None
    # A North American number is always the plus sign, a 1 and ten digits.
    if cleaned.startswith("+1") and len(cleaned) != NANP_LENGTH:
        return None
    return cleaned


def mask_phone(value: str) -> str:
    """Show the first two characters and the last four: `+14155550132` becomes `+1***0132`."""
    if len(value) < 9:
        return "***" + value[-2:] if value else "***"
    return f"{value[:2]}***{value[-4:]}"


def _mask_run(match: re.Match[str]) -> str:
    run = match.group(0)
    digits = "".join(char for char in run if char in "0123456789")
    if len(digits) < MIN_RUN_DIGITS or _ISO_DATE.fullmatch(run):
        return run
    if run.startswith("+"):
        return mask_phone("+" + digits)
    if len(digits) == NANP_LENGTH - 2:
        return mask_phone("+1" + digits)
    if len(digits) == NANP_LENGTH - 1 and digits.startswith("1"):
        return mask_phone("+" + digits)
    return "***" + digits[-4:]


def mask_phones_in(text: str) -> str:
    """Mask every run of seven or more digits that looks like a phone number, in any common spelling."""
    return _RUN.sub(_mask_run, text)

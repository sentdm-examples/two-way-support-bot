from __future__ import annotations

import base64
import hashlib
import hmac

import pytest

from support_bot.verify import (
    TOLERANCE_SECONDS,
    HeaderError,
    new_secret,
    read_headers,
    sign,
    signed_headers,
    verify,
)

KEY = b"test-webhook-key-0123456789abcdef"
SECRET = "whsec_" + base64.b64encode(KEY).decode()
BODY = b'{"field":"message","event":"message.received","payload":{"text":"hours"}}'
NOW = 1_800_000_000


def headers(**overrides: str) -> dict[str, str]:
    return {**signed_headers(SECRET, BODY, now=NOW, delivery_id="msg_abc"), **overrides}


def refusal(secret: str, sent: dict[str, str], body: bytes = BODY, now: float = NOW) -> HeaderError:
    with pytest.raises(HeaderError) as caught:
        verify(secret, sent, body, now)
    return caught.value


def test_a_delivery_signed_by_the_documented_scheme_is_accepted() -> None:
    digest = hmac.new(KEY, b"msg_abc." + str(NOW).encode() + b"." + BODY, hashlib.sha256).digest()
    sent = {
        "webhook-id": "msg_abc",
        "webhook-timestamp": str(NOW),
        "webhook-signature": "v1," + base64.b64encode(digest).decode(),
    }
    assert verify(SECRET, sent, BODY, NOW).event_id == "msg_abc"


def test_the_older_header_set_is_claimed_on_signed_values_not_on_its_unsigned_event_id() -> None:
    sent = signed_headers(SECRET, BODY, now=NOW, delivery_id="msg_old", legacy=True)
    delivery = verify(SECRET, sent, BODY, NOW)
    assert delivery.version == 1
    assert delivery.signed_id == "msg_old"
    assert delivery.event_id.startswith("v1:")
    assert sent["x-webhook-event-id"] not in delivery.event_id
    # A replay of the same signed delivery with another unsigned event id is the same claim.
    replay = {**sent, "x-webhook-event-id": "evt_other"}
    assert verify(SECRET, replay, BODY, NOW).event_id == delivery.event_id
    # A different event under the same signed id (a constant per subscription) is a different claim.
    other = signed_headers(SECRET, BODY + b" ", now=NOW, delivery_id="msg_old", legacy=True)
    assert verify(SECRET, other, BODY + b" ", NOW).event_id != delivery.event_id


def test_header_names_are_matched_without_regard_to_case() -> None:
    sent = {name.title(): value for name, value in headers().items()}
    assert verify(SECRET, sent, BODY, NOW).signed_id == "msg_abc"


def test_a_changed_body_is_refused() -> None:
    error = refusal(SECRET, headers(), BODY.replace(b"hours", b"refund"))
    assert (error.code, error.status) == ("invalid_signature", 401)


def test_one_extra_byte_of_whitespace_in_the_body_is_refused() -> None:
    assert refusal(SECRET, headers(), BODY + b"\n").code == "invalid_signature"


def test_a_different_secret_is_refused() -> None:
    assert refusal(new_secret(), headers()).code == "invalid_signature"


def test_a_signature_over_another_delivery_id_is_refused() -> None:
    other = signed_headers(SECRET, BODY, now=NOW, delivery_id="msg_other")
    swapped = {**other, "webhook-id": "msg_abc"}
    assert refusal(SECRET, swapped).code == "invalid_signature"


@pytest.mark.parametrize("secret", ["", "whsec_", "whsec_not base64 !!!", "not-a-secret"])
def test_a_secret_that_is_unset_or_unusable_never_accepts_anything(secret: str) -> None:
    assert refusal(secret, headers()).status == 401


def test_a_header_that_lists_several_signatures_is_accepted_when_one_matches() -> None:
    good = headers()["webhook-signature"]
    rotated = headers(**{"webhook-signature": f"v1,AAAA {good} v1,BBBB"})
    assert verify(SECRET, rotated, BODY, NOW).signed_id == "msg_abc"


def test_a_signature_with_an_unknown_version_prefix_is_refused() -> None:
    sent = headers(**{"webhook-signature": headers()["webhook-signature"].replace("v1,", "v2,")})
    assert refusal(SECRET, sent).code == "invalid_signature"


@pytest.mark.parametrize("offset", [-TOLERANCE_SECONDS, 0, TOLERANCE_SECONDS])
def test_a_timestamp_up_to_five_minutes_from_now_is_accepted_on_either_side(offset: int) -> None:
    sent = signed_headers(SECRET, BODY, now=NOW + offset, delivery_id="msg_abc")
    assert verify(SECRET, sent, BODY, NOW).signed_id == "msg_abc"


@pytest.mark.parametrize("offset", [-TOLERANCE_SECONDS - 1, TOLERANCE_SECONDS + 1, -86_400])
def test_a_timestamp_outside_the_window_is_refused_even_with_a_valid_signature(offset: int) -> None:
    sent = signed_headers(SECRET, BODY, now=NOW + offset, delivery_id="msg_abc")
    error = refusal(SECRET, sent)
    assert (error.code, error.status) == ("timestamp_out_of_range", 401)


@pytest.mark.parametrize("value", ["abc", "1.5", "-5", "", " 1800000000", "1800000000 ", "1" * 13])
def test_a_timestamp_that_is_not_whole_seconds_is_refused(value: str) -> None:
    sent = headers(**{"webhook-timestamp": value})
    assert refusal(SECRET, sent).status == 400


@pytest.mark.parametrize("missing", ["webhook-id", "webhook-timestamp", "webhook-signature"])
def test_a_delivery_missing_one_current_header_is_refused_with_400(missing: str) -> None:
    sent = headers()
    if missing == "webhook-id":
        # Without webhook-id the older set is read, and it is not there either.
        del sent[missing]
    else:
        sent[missing] = ""
    error = refusal(SECRET, sent)
    assert (error.code, error.status) == ("missing_headers", 400)


@pytest.mark.parametrize(
    "missing", ["x-webhook-id", "x-webhook-event-id", "x-webhook-timestamp", "x-webhook-signature"]
)
def test_a_delivery_missing_one_older_header_is_refused_with_400(missing: str) -> None:
    sent = signed_headers(SECRET, BODY, now=NOW, legacy=True)
    del sent[missing]
    error = refusal(SECRET, sent)
    assert (error.code, error.status) == ("missing_headers", 400)


def test_no_headers_at_all_is_refused_with_400() -> None:
    assert refusal(SECRET, {}).status == 400


def test_the_two_header_sets_are_not_mixed() -> None:
    legacy = signed_headers(SECRET, BODY, now=NOW, legacy=True)
    mixed = {"webhook-id": "msg_abc", **{name: value for name, value in legacy.items() if name != "x-webhook-id"}}
    assert refusal(SECRET, mixed).code == "missing_headers"


def test_sign_refuses_a_secret_that_is_not_base64() -> None:
    with pytest.raises(ValueError, match="base64"):
        sign("whsec_%%%", "id", 1, b"")


def test_a_fresh_secret_signs_and_verifies() -> None:
    secret = new_secret()
    sent = signed_headers(secret, BODY, now=NOW)
    assert read_headers(sent).timestamp == str(NOW)
    assert verify(secret, sent, BODY, NOW)

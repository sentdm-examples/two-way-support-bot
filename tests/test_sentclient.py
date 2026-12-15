from __future__ import annotations

import json
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts.mock_sent import ManualClock, MockSent, start_mock_sent
from support_bot.messenger_types import ErrorKind, Messenger, MessengerError, OutboundTemplate, OutboundText
from support_bot.sentclient import (
    SentAdmin,
    SentMessenger,
    TemplateFile,
    build_messenger,
    failure_kind,
)

from .standin import Reply, StandIn, failure, ok

KEY = "sent-test-key-123"
PHONE = "+14155550123"
FOLLOW_UP = TemplateFile.from_json(json.loads(Path("templates/follow_up.json").read_text()))


@pytest.fixture
def server() -> Iterator[StandIn]:
    standin = StandIn().start()
    yield standin
    standin.stop()


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def mock(clock: ManualClock) -> Iterator[MockSent]:
    running = start_mock_sent(clock=clock, review=lambda _template: "APPROVED")
    yield running
    running.close()


def accepted(message_id: str = "msg_1") -> Reply:
    return ok({"recipients": [{"message_id": message_id, "to": PHONE}], "status": "QUEUED"}, 202)


def text(key: str = "k1", channel: str = "unknown", body: str = "Your order shipped.") -> OutboundText:
    return OutboundText(PHONE, body, key, channel)  # type: ignore[arg-type]


def messenger(server: StandIn, **options: object) -> SentMessenger:
    return SentMessenger(KEY, base_url=server.url, **options)  # type: ignore[arg-type]


# --- sending ---------------------------------------------------------------------------------


def test_free_text_goes_out_as_text_pinned_to_the_channel_the_contact_used(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted())
    result = messenger(server).send_text(text("reply-1", "whatsapp"))
    sent = server.sent("POST", "/v3/messages")[0]
    assert result.message_id == "msg_1"
    assert sent.body == {"to": [PHONE], "text": "Your order shipped.", "channel": ["whatsapp"], "sandbox": False}
    assert sent.headers["idempotency-key"] == "reply-1"
    assert sent.headers["x-api-key"] == KEY


def test_free_text_to_a_contact_on_an_unknown_channel_lets_sent_choose(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted())
    messenger(server).send_text(text(channel="unknown"))
    assert "channel" not in server.sent("POST", "/v3/messages")[0].body


def test_a_template_send_carries_the_name_and_parameters(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted("msg_9"))
    request = OutboundTemplate(
        PHONE, "support_follow_up", {"customer_name": "Maria", "business_name": "Harbor"}, "fu-1", "sms"
    )
    assert messenger(server).send_template(request).message_id == "msg_9"
    sent = server.sent("POST", "/v3/messages")[0]
    assert sent.body == {
        "to": [PHONE],
        "template": {"name": "support_follow_up", "parameters": {"customer_name": "Maria", "business_name": "Harbor"}},
        "channel": ["sms"],
        "sandbox": False,
    }
    assert sent.headers["idempotency-key"] == "fu-1"


def test_sandbox_mode_marks_every_send(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted())
    messenger(server, sandbox=True).send_text(text())
    assert server.sent("POST", "/v3/messages")[0].body["sandbox"] is True


def test_build_messenger_gives_the_app_a_working_messenger(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted("msg_3"))
    app_side: Messenger = build_messenger(KEY, False, server.url)
    assert app_side.send_text(text()).message_id == "msg_3"


# --- error mapping ---------------------------------------------------------------------------

CASES: list[tuple[int, str, ErrorKind, bool]] = [
    (401, "AUTH_002", "auth", False),
    (403, "AUTH_006", "auth", False),
    (403, "SOMETHING_NEW", "auth", False),
    (429, "BUSINESS_002", "rate_limit", False),
    (429, "LIMIT_001", "rate_limit", False),
    (400, "BUSINESS_004", "opted_out", False),
    (400, "ERR_CONSENT_BLOCKED", "opted_out", False),
    (400, "WHATSAPP_TEMPLATE_REQUIRED", "window_closed", False),
    (400, "CONVERSATION_TEMPLATE_REQUIRED", "window_closed", False),
    (400, "BUSINESS_005", "template_missing", False),
    (400, "BUSINESS_012", "template_missing", False),
    (404, "RESOURCE_002", "template_missing", False),
    (404, "RESOURCE_013", "template_missing", False),
    (400, "VALIDATION_001", "rejected", False),
    (400, "VALIDATION_002", "rejected", False),
    (402, "BUSINESS_003", "rejected", False),
    (422, "CONFLICT_005", "rejected", False),
    (500, "INTERNAL_001", "unavailable", True),
    (503, "INTERNAL_005", "unavailable", True),
    (504, "INTERNAL_004", "unavailable", True),
    (408, "TIMEOUT", "unavailable", True),
    (409, "CONFLICT_001", "unavailable", True),
]


@pytest.mark.parametrize(("status", "code", "kind", "ambiguous"), CASES)
def test_every_error_is_mapped_to_a_kind_and_an_ambiguity_flag(
    server: StandIn, status: int, code: str, kind: ErrorKind, ambiguous: bool
) -> None:
    server.on("POST", "/v3/messages", failure(status, code, "Sent said no."))
    with pytest.raises(MessengerError) as caught:
        messenger(server).send_text(text())
    assert (caught.value.kind, caught.value.ambiguous, caught.value.code) == (kind, ambiguous, code)
    assert len(server.sent("POST", "/v3/messages")) == 1  # the SDK does not retry: the service does, under one key


def test_a_conflict_other_than_an_idempotent_request_in_flight_is_a_rejection(server: StandIn) -> None:
    server.on("POST", "/v3/messages", failure(409, "RESOURCE_007", "Exists."))
    with pytest.raises(MessengerError) as caught:
        messenger(server).send_text(text())
    assert (caught.value.kind, caught.value.ambiguous) == ("rejected", False)


def test_a_gateway_page_that_is_not_json_is_unavailable_and_ambiguous(server: StandIn) -> None:
    server.on("POST", "/v3/messages", Reply(502, raw=b"<html>Bad gateway</html>"))
    with pytest.raises(MessengerError) as caught:
        messenger(server).send_text(text())
    assert (caught.value.kind, caught.value.ambiguous) == ("unavailable", True)


def test_an_accepted_answer_without_a_message_id_is_ambiguous(server: StandIn) -> None:
    server.on("POST", "/v3/messages", ok({"recipients": [], "status": "QUEUED"}, 202))
    with pytest.raises(MessengerError) as caught:
        messenger(server).send_text(text())
    assert (caught.value.kind, caught.value.ambiguous, caught.value.code) == ("unknown", True, "no_message_id")


def test_a_slow_answer_is_a_timeout_that_may_have_reached_sent(server: StandIn) -> None:
    server.on("POST", "/v3/messages", Reply(202, accepted().body, delay=0.6))
    with pytest.raises(MessengerError) as caught:
        messenger(server, timeout=0.15).send_text(text())
    assert (caught.value.kind, caught.value.ambiguous, caught.value.code) == ("unavailable", True, "timeout")
    assert len(server.sent("POST", "/v3/messages")) == 1


def test_a_refused_connection_is_unavailable_and_ambiguous() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(MessengerError) as caught:
        SentMessenger(KEY, base_url=f"http://127.0.0.1:{port}", timeout=1.0).send_text(text())
    assert (caught.value.kind, caught.value.ambiguous, caught.value.code) == ("unavailable", True, "connection")


def test_a_phone_number_in_sents_error_text_is_masked(server: StandIn) -> None:
    server.on(
        "POST",
        "/v3/messages",
        failure(400, "VALIDATION_002", f"{PHONE} is not valid", {"to": [f"Cannot send to {PHONE}"]}),
    )
    with pytest.raises(MessengerError) as caught:
        messenger(server).send_text(text())
    assert PHONE not in str(caught.value)
    assert "+1***0123" in str(caught.value)


# --- reading a message back ------------------------------------------------------------------


def test_status_reports_the_lower_case_word_the_price_and_the_reason_code(server: StandIn) -> None:
    server.on(
        "GET",
        "/v3/messages/msg_1",
        ok(
            {
                "id": "msg_1",
                "status": "FAILED",
                "price": 0.0079,
                "reason_code": "WHATSAPP_TEMPLATE_REQUIRED",
                "reason": f"Free text is closed for {PHONE}.",
            }
        ),
    )
    status = messenger(server).status("msg_1")
    assert status.status == "failed"
    assert status.price == 0.0079
    assert status.reason == "WHATSAPP_TEMPLATE_REQUIRED: Free text is closed for +1***0123."
    assert failure_kind(status.reason) == "window_closed"


def test_status_falls_back_to_the_reason_on_the_latest_event(server: StandIn) -> None:
    server.on(
        "GET",
        "/v3/messages/msg_2",
        ok(
            {
                "status": "BLOCKED",
                "events": [
                    {"status": "QUEUED", "timestamp": "2026-12-01T10:00:00Z"},
                    {
                        "status": "BLOCKED",
                        "timestamp": "2026-12-01T10:00:01Z",
                        "reason_code": "CONVERSATION_TEMPLATE_REQUIRED",
                    },
                ],
            }
        ),
    )
    status = messenger(server).status("msg_2")
    assert (status.status, status.reason) == ("blocked", "CONVERSATION_TEMPLATE_REQUIRED")
    assert status.price is None


def test_a_delivered_message_has_no_reason(server: StandIn) -> None:
    server.on("GET", "/v3/messages/msg_3", ok({"status": "DELIVERED"}))
    status = messenger(server).status("msg_3")
    assert (status.status, status.reason) == ("delivered", None)


def test_an_unknown_message_is_a_rejection_not_an_ambiguity(server: StandIn) -> None:
    server.on("GET", "/v3/messages/nope", failure(404, "RESOURCE_003", "Message not found"))
    with pytest.raises(MessengerError) as caught:
        messenger(server).status("nope")
    assert (caught.value.kind, caught.value.ambiguous) == ("rejected", False)


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        ("BUSINESS_004: The contact opted out.", "opted_out"),
        ("WHATSAPP_TEMPLATE_REQUIRED", "window_closed"),
        ("CONVERSATION_TEMPLATE_REQUIRED: No open conversation.", "window_closed"),
        ("BUSINESS_005: Not approved.", "template_missing"),
        ("DELIVERY_013: carrier", None),
        ("free sentence without a code", None),
        (None, None),
        ("", None),
    ],
)
def test_failure_kind_classifies_the_reason_a_status_carries(reason: str | None, kind: ErrorKind | None) -> None:
    assert failure_kind(reason) == kind


# --- against the mock: Sent's own rules ------------------------------------------------------


def live(mock: MockSent, **options: object) -> SentMessenger:
    return SentMessenger(mock.api_key, base_url=mock.base_url, **options)  # type: ignore[arg-type]


def test_the_same_idempotency_key_sends_once(mock: MockSent) -> None:
    mock.inbound(PHONE, "hello", deliver=False)
    client = live(mock)
    first = client.send_text(text("same-key"))
    again = client.send_text(text("same-key"))
    other = client.send_text(text("other-key"))
    assert first.message_id == again.message_id != other.message_id
    assert len(mock.messages) == 2


def test_a_retry_after_a_timeout_that_followed_the_send_does_not_send_twice(mock: MockSent) -> None:
    mock.inbound(PHONE, "hello", deliver=False)
    mock.timeout_after_acting(seconds=0.8)
    client = live(mock, timeout=0.2)
    with pytest.raises(MessengerError) as caught:
        client.send_text(text("retry-key"))
    assert caught.value.ambiguous
    assert len(mock.messages) == 1  # Sent acted before the client gave up
    retried = client.send_text(text("retry-key"))
    assert retried.message_id == mock.messages[0].id
    assert len(mock.messages) == 1


def test_the_same_key_for_a_different_message_is_a_rejection(mock: MockSent) -> None:
    mock.inbound(PHONE, "hello", deliver=False)
    client = live(mock)
    client.send_text(text("reused", body="first"))
    with pytest.raises(MessengerError) as caught:
        client.send_text(text("reused", body="second"))
    assert (caught.value.kind, caught.value.code, caught.value.ambiguous) == ("rejected", "CONFLICT_005", False)


def test_a_rate_limited_send_is_not_ambiguous(mock: MockSent) -> None:
    mock.rate_limit()
    with pytest.raises(MessengerError) as caught:
        live(mock).send_text(text())
    assert (caught.value.kind, caught.value.ambiguous) == ("rate_limit", False)
    assert mock.messages == []


def test_a_server_error_after_sent_acted_is_ambiguous_and_the_key_replays_it(mock: MockSent) -> None:
    mock.inbound(PHONE, "hello", deliver=False)
    mock.server_error(after_effect=True)
    client = live(mock)
    with pytest.raises(MessengerError) as caught:
        client.send_text(text("k-5xx"))
    assert (caught.value.kind, caught.value.ambiguous) == ("unavailable", True)
    assert len(mock.messages) == 1
    assert client.send_text(text("k-5xx")).message_id == mock.messages[0].id
    assert len(mock.messages) == 1


def test_a_wrong_api_key_is_an_auth_error(mock: MockSent) -> None:
    with pytest.raises(MessengerError) as caught:
        SentMessenger("wrong-key", base_url=mock.base_url).send_text(text())
    assert caught.value.kind == "auth"


def test_free_text_on_whatsapp_outside_the_window_ends_failed_with_a_window_reason(
    mock: MockSent, clock: ManualClock
) -> None:
    client = live(mock)
    mock.inbound(PHONE, "hello", "whatsapp", deliver=False)
    clock.advance(24 * 3600 + 1)
    status = client.status(client.send_text(text("wa-late", "whatsapp")).message_id)
    assert status.status == "failed"
    assert failure_kind(status.reason) == "window_closed"


def test_free_text_on_whatsapp_inside_the_window_goes_out(mock: MockSent, clock: ManualClock) -> None:
    client = live(mock)
    mock.inbound(PHONE, "hello", "whatsapp", deliver=False)
    clock.advance(24 * 3600 - 1)
    status = client.status(client.send_text(text("wa-ok", "whatsapp")).message_id)
    assert status.status == "queued"
    assert status.reason is None
    clock.advance(10)
    assert client.status(mock.messages[0].id).status == "delivered"


def test_free_text_to_a_contact_who_opted_out_ends_filtered(mock: MockSent) -> None:
    client = live(mock)
    mock.inbound(PHONE, "hello", deliver=False)
    mock.inbound(PHONE, "STOP", deliver=False)
    status = client.status(client.send_text(text("after-stop")).message_id)
    assert status.status == "filtered"
    assert failure_kind(status.reason) == "opted_out"


def test_a_template_send_to_an_unapproved_template_is_template_missing(mock: MockSent) -> None:
    mock.add_template("support_follow_up", status="PENDING")
    request = OutboundTemplate(PHONE, "support_follow_up", {"customer_name": "Maria", "business_name": "Harbor"}, "fu")
    with pytest.raises(MessengerError) as caught:
        live(mock).send_template(request)
    assert (caught.value.kind, caught.value.code) == ("template_missing", "BUSINESS_005")


def test_a_template_send_fills_the_follow_up_wording(mock: MockSent) -> None:
    admin = SentAdmin(mock.api_key, base_url=mock.base_url)
    created = admin.create_template(FOLLOW_UP)
    admin.submit_template(created.id, FOLLOW_UP)
    request = OutboundTemplate(
        PHONE, "support_follow_up", {"customer_name": "Maria", "business_name": "Harbor Coffee"}, "fu-2"
    )
    live(mock).send_template(request)
    assert mock.messages[0].body == (
        "Hi Maria, this is Harbor Coffee. We are following up on your message. Reply here and a person will answer."
    )


# --- admin -----------------------------------------------------------------------------------


def admin_for(mock: MockSent, **options: object) -> SentAdmin:
    return SentAdmin(mock.api_key, base_url=mock.base_url, **options)  # type: ignore[arg-type]


def test_a_template_create_carries_an_idempotency_key(mock: MockSent) -> None:
    admin_for(mock).create_template(FOLLOW_UP, idempotency_key="tpl-key")
    create = next(r for r in mock.requests if r.method == "POST" and r.path == "/v3/templates")
    assert create.headers["idempotency-key"] == "tpl-key"
    assert create.body["submit_for_review"] is False


def test_the_same_template_key_creates_one_template(mock: MockSent) -> None:
    admin = admin_for(mock)
    first = admin.create_template(FOLLOW_UP, idempotency_key="tpl-key")
    second = admin.create_template(FOLLOW_UP, idempotency_key="tpl-key")
    assert first.id == second.id
    assert len(mock.templates) == 1


def test_a_create_that_times_out_after_sent_saved_it_returns_that_template_instead_of_a_duplicate(
    mock: MockSent,
) -> None:
    mock.timeout_after_acting("/v3/templates", seconds=0.8)
    created = admin_for(mock, timeout=0.2).create_template(FOLLOW_UP)
    assert len(mock.templates) == 1
    assert created.id == mock.templates[0].id


def test_a_create_that_fails_before_sent_saved_anything_raises(mock: MockSent) -> None:
    mock.server_error("/v3/templates")
    with pytest.raises(MessengerError) as caught:
        admin_for(mock).create_template(FOLLOW_UP)
    assert (caught.value.kind, caught.value.ambiguous) == ("unavailable", True)
    assert mock.templates == []


def test_the_name_is_set_in_a_second_step_when_sent_derives_it_from_the_content(clock: ManualClock) -> None:
    with start_mock_sent(clock=clock, derive_template_names=True) as derived:
        created = admin_for(derived).create_template(FOLLOW_UP)
        assert created.name == "support_follow_up"
        assert [t.name for t in derived.templates] == ["support_follow_up"]
        assert [t.name for t in admin_for(derived).list_templates("support_follow_up")] == ["support_follow_up"]


def test_listing_by_name_returns_exact_matches_only(mock: MockSent) -> None:
    mock.add_template("support_follow_up")
    mock.add_template("support_follow_up_old")
    mock.add_template("support_follow_up")
    admin = admin_for(mock)
    assert [t.name for t in admin.list_templates("support_follow_up")] == ["support_follow_up"] * 2
    assert len(admin.list_templates()) == 3


def test_template_statuses_prefer_an_approved_duplicate(mock: MockSent) -> None:
    mock.add_template("a", status="REJECTED")
    mock.add_template("a", status="APPROVED")
    mock.add_template("b", status="PENDING")
    assert admin_for(mock).template_statuses() == {"a": "APPROVED", "b": "PENDING"}


def test_validating_a_template_creates_nothing(mock: MockSent) -> None:
    admin_for(mock).validate_template(FOLLOW_UP)
    assert mock.templates == []
    assert next(r for r in mock.requests if r.path == "/v3/templates").body["sandbox"] is True


def test_a_template_with_no_words_after_its_last_variable_is_refused_by_validation(mock: MockSent) -> None:
    bad = TemplateFile(
        "bad",
        "UTILITY",
        "en_US",
        {
            "body": {
                "multiChannel": {
                    "type": "text",
                    "template": "Hello {{0:variable}}.",
                    "variables": [{"id": 0, "name": "customer_name", "type": "variable", "props": {}}],
                }
            }
        },
    )
    with pytest.raises(MessengerError) as caught:
        admin_for(mock).validate_template(bad)
    assert caught.value.kind == "rejected"
    assert "after the last variable" in str(caught.value) or "words" in str(caught.value)


def test_a_webhook_is_created_with_a_secret_and_listed_without_one(mock: MockSent) -> None:
    admin = admin_for(mock)
    hook, secret = admin.create_webhook("Support bot", "https://bot.example.com/webhooks/sent", ["message"], "wh-key")
    assert secret.startswith("whsec_")
    assert [h.endpoint_url for h in admin.list_webhooks()] == [hook.endpoint_url]
    assert all("signing_secret" not in str(h) for h in admin.list_webhooks())


def test_the_numbers_and_channels_of_the_account_are_read(mock: MockSent) -> None:
    admin = admin_for(mock)
    assert [(n.channel, n.status) for n in admin.numbers()] == [("sms", "ACTIVE"), ("whatsapp", "ACTIVE")]
    channels = admin.channels()
    assert channels.sms[0].number_type == "TEN_DLC"
    assert channels.whatsapp.status == "ACTIVE"
    assert admin.account_name() == "Harbor Coffee Roasters Demo"


def test_recent_messages_show_both_directions_newest_first_with_masked_numbers(
    mock: MockSent, clock: ManualClock
) -> None:
    mock.inbound(PHONE, "where is my order", deliver=False)
    clock.advance(5)
    live(mock).send_text(text("hist", body="It ships today."))
    history = admin_for(mock).recent_messages()
    assert [(m.direction, m.body) for m in history] == [
        ("outbound", "It ships today."),
        ("inbound", "where is my order"),
    ]
    assert all(PHONE not in m.phone for m in history)


# --- sender profiles -------------------------------------------------------------------------------


def me_reply(account_id: str | None = "acct_org") -> Reply:
    return ok({"id": account_id, "name": "Harbor", "type": "organization", "profiles": []})


def sent_profile(server: StandIn) -> str | None:
    return server.sent("POST", "/v3/messages")[-1].profile_id


def test_a_thread_on_another_profile_sends_as_that_profile(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted())
    server.on("GET", "/v3/me", me_reply())
    box = messenger(server)
    box.send_text(OutboundText(PHONE, "Hi", "k1", "whatsapp", "profile-1234"))
    assert sent_profile(server) == "profile-1234"
    box.send_template(OutboundTemplate(PHONE, "support_follow_up", {}, "k2", "whatsapp", "profile-1234"))
    assert sent_profile(server) == "profile-1234"
    assert box.sender_profile("profile-1234") == "profile-1234"


def test_a_thread_on_the_organization_account_sends_without_the_header(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted())
    server.on("GET", "/v3/me", me_reply())
    box = messenger(server)
    box.send_text(OutboundText(PHONE, "Hi", "k1", "sms", "acct_org"))
    assert sent_profile(server) is None
    assert box.sender_profile("acct_org") is None


def test_a_thread_without_an_account_never_asks_sent_who_the_organization_is(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted())
    messenger(server).send_text(text())
    assert sent_profile(server) is None
    assert server.sent("GET", "/v3/me") == []


def test_the_organization_account_is_read_once(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted())
    server.on("GET", "/v3/me", me_reply())
    box = messenger(server)
    for key in ("k1", "k2", "k3"):
        box.send_text(OutboundText(PHONE, "Hi", key, "sms", "profile-1234"))
    assert len(server.sent("GET", "/v3/me")) == 1


def test_the_setting_names_the_organization_without_asking_sent(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted())
    box = messenger(server, account_id="acct_set")
    box.send_text(OutboundText(PHONE, "Hi", "k1", "sms", "acct_set"))
    assert sent_profile(server) is None
    box.send_text(OutboundText(PHONE, "Hi", "k2", "sms", "profile-1234"))
    assert sent_profile(server) == "profile-1234"
    assert server.sent("GET", "/v3/me") == []


def test_when_sent_reports_no_account_id_no_profile_is_sent(server: StandIn) -> None:
    server.on("POST", "/v3/messages", accepted())
    server.on("GET", "/v3/me", me_reply(None))
    messenger(server).send_text(OutboundText(PHONE, "Hi", "k1", "sms", "profile-1234"))
    assert sent_profile(server) is None


def test_an_unreadable_account_fails_the_send_without_sending_and_is_not_asked_again_at_once(
    server: StandIn,
) -> None:
    now = [100.0]
    server.on("GET", "/v3/me", failure(500, "INTERNAL_001", "down"), me_reply())
    server.on("POST", "/v3/messages", accepted())
    box = messenger(server, clock=lambda: now[0])
    request = OutboundText(PHONE, "Hi", "k1", "whatsapp", "profile-1234")
    with pytest.raises(MessengerError) as first:
        box.send_text(request)
    assert first.value.kind == "unavailable"
    assert server.sent("POST", "/v3/messages") == []
    with pytest.raises(MessengerError) as second:
        box.send_text(request)
    assert (second.value.kind, second.value.ambiguous) == ("unavailable", False)
    assert len(server.sent("GET", "/v3/me")) == 1
    assert box.sender_profile("profile-1234") is None  # the console never raises
    now[0] += 31
    box.send_text(request)
    assert sent_profile(server) == "profile-1234"


def test_the_status_read_carries_the_profile_too(server: StandIn) -> None:
    server.on("GET", "/v3/me", me_reply())
    server.on("GET", "/v3/messages/msg_1", ok({"id": "msg_1", "status": "DELIVERED"}))
    messenger(server).status("msg_1", "profile-1234")
    assert server.sent("GET", "/v3/messages/msg_1")[0].profile_id == "profile-1234"


def test_the_admin_reports_the_account_and_the_profile_count(server: StandIn) -> None:
    profiles = [{"id": "p1", "name": "One"}, {"id": "p2", "name": "Two"}]
    server.on("GET", "/v3/me", ok({"id": "acct_org", "name": "Harbor", "profiles": profiles}))
    info = SentAdmin(KEY, base_url=server.url).account()
    assert (info.id, info.name, info.profile_count) == ("acct_org", "Harbor", 2)

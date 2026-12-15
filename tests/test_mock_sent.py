from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import mock_sent
from scripts.mock_sent import ManualClock, MockSent, start_mock_sent, template_errors
from support_bot.sentclient import SentAdmin, TemplateFile
from support_bot.verify import HeaderError, sign, verify

from .standin import Reply, StandIn

A = "+14155550123"
B = "+14155550124"
DAY = 24 * 3600
FOLLOW_UP = json.loads(Path("templates/follow_up.json").read_text())


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def mock(clock: ManualClock) -> Iterator[MockSent]:
    running = start_mock_sent(clock=clock)
    yield running
    running.close()


@pytest.fixture
def app() -> Iterator[StandIn]:
    standin = StandIn().start()
    standin.on("POST", "/webhooks/sent", Reply(200, {"ok": True}))
    yield standin
    standin.stop()


def call(
    mock: MockSent, method: str, path: str, body: Any = None, key: str | None = None, **headers: str
) -> tuple[int, Any]:
    sent = {"content-type": "application/json", "x-api-key": mock.api_key, **headers}
    if key:
        sent["idempotency-key"] = key
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(mock.base_url + path, data=data, headers=sent, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def send(mock: MockSent, to: str = A, **fields: Any) -> str:
    status, body = call(mock, "POST", "/v3/messages", {"to": [to], **fields})
    assert status == 202, body
    return str(body["data"]["recipients"][0]["message_id"])


def state(mock: MockSent, message_id: str) -> tuple[str, str | None]:
    _, body = call(mock, "GET", f"/v3/messages/{message_id}")
    data = body["data"]
    return data["status"], data.get("reason_code")


# --- the rules of free text ------------------------------------------------------------------


def test_whatsapp_free_text_is_refused_until_the_contact_writes_on_whatsapp(mock: MockSent) -> None:
    assert state(mock, send(mock, text="hello", channel=["whatsapp"])) == ("FAILED", "WHATSAPP_TEMPLATE_REQUIRED")


def test_whatsapp_free_text_follows_the_24_hour_window_to_the_second(mock: MockSent, clock: ManualClock) -> None:
    mock.inbound(A, "hi", "whatsapp", deliver=False)
    clock.advance(DAY)
    assert state(mock, send(mock, text="exactly 24h", channel=["whatsapp"]))[1] is None
    clock.advance(1)
    assert state(mock, send(mock, text="one second late", channel=["whatsapp"])) == (
        "FAILED",
        "WHATSAPP_TEMPLATE_REQUIRED",
    )


def test_each_new_inbound_message_reopens_the_whatsapp_window(mock: MockSent, clock: ManualClock) -> None:
    mock.inbound(A, "hi", "whatsapp", deliver=False)
    clock.advance(DAY - 10)
    mock.inbound(A, "still there?", "whatsapp", deliver=False)
    clock.advance(DAY - 10)
    assert state(mock, send(mock, text="reply", channel=["whatsapp"]))[1] is None


def test_an_sms_reply_does_not_open_the_whatsapp_window(mock: MockSent) -> None:
    mock.inbound(A, "hi", "sms", deliver=False)
    assert state(mock, send(mock, text="reply", channel=["whatsapp"]))[1] == "WHATSAPP_TEMPLATE_REQUIRED"


def test_a_template_never_opens_the_whatsapp_window(mock: MockSent) -> None:
    mock.add_template("hello_tpl")
    send(mock, template={"name": "hello_tpl"}, channel=["whatsapp"])
    assert state(mock, send(mock, text="reply", channel=["whatsapp"]))[1] == "WHATSAPP_TEMPLATE_REQUIRED"


def test_sms_free_text_needs_a_reply_or_a_template_in_the_last_seven_days(mock: MockSent, clock: ManualClock) -> None:
    assert state(mock, send(mock, text="hello", channel=["sms"])) == ("BLOCKED", "CONVERSATION_TEMPLATE_REQUIRED")
    mock.add_template("hello_tpl")
    send(mock, template={"name": "hello_tpl"})
    clock.advance(7 * DAY)
    assert state(mock, send(mock, text="day seven", channel=["sms"]))[1] is None
    clock.advance(1)
    assert (
        state(mock, send(mock, text="day seven and a second", channel=["sms"]))[1] == "CONVERSATION_TEMPLATE_REQUIRED"
    )


def test_once_a_contact_has_replied_sms_free_text_stays_open_for_good(mock: MockSent, clock: ManualClock) -> None:
    mock.inbound(A, "hi", deliver=False)
    clock.advance(90 * DAY)
    assert state(mock, send(mock, text="months later", channel=["sms"]))[1] is None


def test_stop_closes_the_contact_and_start_reopens_it(mock: MockSent) -> None:
    mock.inbound(A, "hi", deliver=False)
    mock.inbound(A, " stop ", deliver=False)
    assert A in mock.opted_out
    assert state(mock, send(mock, text="after stop")) == ("FILTERED", "BUSINESS_004")
    mock.inbound(A, "START", deliver=False)
    assert state(mock, send(mock, text="after start"))[1] is None


def test_a_stop_message_does_not_count_as_a_reply_but_start_does(mock: MockSent) -> None:
    mock.inbound(A, "STOP", deliver=False)
    mock.opted_out.discard(A)  # consent restored by other means, so only the conversation rule is left
    assert state(mock, send(mock, text="hello", channel=["sms"]))[1] == "CONVERSATION_TEMPLATE_REQUIRED"
    mock.inbound(A, "START", deliver=False)
    assert state(mock, send(mock, text="hello again", channel=["sms"]))[1] is None


def test_opt_out_beats_every_other_rule_for_a_template_too(mock: MockSent) -> None:
    mock.add_template("hello_tpl")
    mock.opted_out.add(A)
    assert state(mock, send(mock, template={"name": "hello_tpl"})) == ("FILTERED", "BUSINESS_004")


def test_free_text_that_is_not_allowed_is_still_accepted_with_202_as_in_sent(mock: MockSent) -> None:
    status, body = call(mock, "POST", "/v3/messages", {"to": [A], "text": "hi", "channel": ["whatsapp"]})
    assert status == 202
    assert body["data"]["status"] == "QUEUED"


# --- the request rules -----------------------------------------------------------------------


def test_a_request_without_the_api_key_is_refused(mock: MockSent) -> None:
    status, body = call(mock, "GET", "/v3/me", **{"x-api-key": "wrong"})
    assert (status, body["error"]["code"]) == (401, "AUTH_002")


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"to": [A]}, 400, "VALIDATION_001"),
        ({"to": [A], "text": "x", "template": {"name": "y"}}, 400, "VALIDATION_001"),
        ({"to": ["0415"], "text": "x"}, 400, "VALIDATION_002"),
        ({"to": [], "text": "x"}, 400, "VALIDATION_001"),
        ({"to": [A], "text": "x", "channel": ["fax"]}, 400, "VALIDATION_006"),
        ({"to": [A], "template": {"name": "missing"}}, 404, "RESOURCE_002"),
    ],
)
def test_malformed_sends_are_refused_as_sent_refuses_them(
    mock: MockSent, body: dict[str, Any], status: int, code: str
) -> None:
    got, answer = call(mock, "POST", "/v3/messages", body)
    assert (got, answer["error"]["code"]) == (status, code)
    assert mock.messages == []


def test_a_template_that_is_not_approved_or_misses_a_variable_is_refused(mock: MockSent) -> None:
    template = TemplateFile.from_json(FOLLOW_UP)
    admin = SentAdmin(mock.api_key, base_url=mock.base_url)
    created = admin.create_template(template)
    full = {"customer_name": "Maria", "business_name": "Harbor"}
    assert (
        call(mock, "POST", "/v3/messages", {"to": [A], "template": {"name": template.name, "parameters": full}})[1][
            "error"
        ]["code"]
        == "BUSINESS_005"
    )
    mock.set_template_status(created.id, "APPROVED")
    partial = {"to": [A], "template": {"name": template.name, "parameters": {"customer_name": "Maria"}}}
    assert call(mock, "POST", "/v3/messages", partial)[1]["error"]["code"] == "VALIDATION_008"
    assert (
        call(mock, "POST", "/v3/messages", {"to": [A], "template": {"name": template.name, "parameters": full}})[0]
        == 202
    )


def test_the_same_key_and_body_replays_the_first_answer_and_sends_once(mock: MockSent) -> None:
    mock.inbound(A, "hi", deliver=False)
    body = {"to": [A], "text": "one"}
    first = call(mock, "POST", "/v3/messages", body, key="k")
    second = call(mock, "POST", "/v3/messages", body, key="k")
    assert first == second
    assert len(mock.messages) == 1


def test_the_same_key_with_a_different_body_is_refused(mock: MockSent) -> None:
    call(mock, "POST", "/v3/messages", {"to": [A], "text": "one"}, key="k")
    status, answer = call(mock, "POST", "/v3/messages", {"to": [A], "text": "two"}, key="k")
    assert (status, answer["error"]["code"]) == (422, "CONFLICT_005")


def test_a_sandbox_send_is_validated_and_stores_nothing(mock: MockSent) -> None:
    status, _ = call(mock, "POST", "/v3/messages", {"to": [A], "text": "x", "sandbox": True})
    assert status == 202
    assert mock.messages == []


def test_a_message_moves_from_queued_to_sent_to_delivered_on_the_clock(mock: MockSent, clock: ManualClock) -> None:
    mock.inbound(A, "hi", deliver=False)
    message_id = send(mock, text="x")
    seen = [state(mock, message_id)[0]]
    clock.advance(1)
    seen.append(state(mock, message_id)[0])
    clock.advance(2)
    seen.append(state(mock, message_id)[0])
    assert seen == ["QUEUED", "SENT", "DELIVERED"]


def test_a_forced_status_overrides_the_clock(mock: MockSent) -> None:
    mock.inbound(A, "hi", deliver=False)
    message_id = send(mock, text="x")
    mock.set_message_status(message_id, "failed", "DELIVERY_007", "Carrier refused.")
    assert state(mock, message_id) == ("FAILED", "DELIVERY_007")


def test_two_recipients_make_two_messages_and_the_unknown_message_is_a_404(mock: MockSent) -> None:
    status, body = call(mock, "POST", "/v3/messages", {"to": [A, B], "text": "x"})
    assert status == 202
    assert len(body["data"]["recipients"]) == 2
    assert call(mock, "GET", "/v3/messages/none")[0] == 404


# --- templates -------------------------------------------------------------------------------


def test_the_shipped_follow_up_template_passes_the_mock_and_the_documented_rules() -> None:
    assert template_errors(FOLLOW_UP["category"], FOLLOW_UP["definition"]) == {}


@pytest.mark.parametrize(
    ("template", "fragment"),
    [
        ("{{0:variable}} is here", "letter before the first"),
        ("Hello {{0:variable}}.", "after the last"),
        ("Hi {{0:variable}} {{1:variable}} ok", "adjacent"),
        ("Hi {{0:variable}} ok", "at least 3 words"),
        ("Hi {{0:message}} there you are friend", "unsupported type"),
        ("Hi there {{0:variable}}\n\n\n\nfriend of ours", "line breaks"),
    ],
)
def test_template_bodies_that_break_sents_rules_are_refused(template: str, fragment: str) -> None:
    variables = [{"id": i, "name": f"v{i}", "type": "variable", "props": {}} for i in range(2)]
    definition = {"body": {"multiChannel": {"type": "text", "template": template, "variables": variables}}}
    problems = " ".join(m for messages in template_errors("UTILITY", definition).values() for m in messages)
    assert fragment in problems


def test_a_body_that_mixes_the_two_strategies_is_refused() -> None:
    content = {"type": "text", "template": "Hello {{0:variable}} and welcome", "variables": []}
    definition = {"body": {"multiChannel": content, "sms": content}}
    assert "body" in template_errors("UTILITY", definition)


def test_a_template_in_review_cannot_be_submitted_again_and_review_sets_the_outcome(clock: ManualClock) -> None:
    with start_mock_sent(clock=clock) as pending:
        admin = SentAdmin(pending.api_key, base_url=pending.base_url)
        file = TemplateFile.from_json(FOLLOW_UP)
        created = admin.create_template(file)
        assert created.status == "DRAFT"
        assert admin.submit_template(created.id, file).status == "PENDING"
        status, answer = call(pending, "PUT", f"/v3/templates/{created.id}", {"submit_for_review": True})
        assert (status, answer["error"]["code"]) == (409, "CONFLICT_006")
        pending.set_template_status("support_follow_up", "APPROVED")
        assert admin.template_statuses() == {"support_follow_up": "APPROVED"}


# --- signed webhook delivery -----------------------------------------------------------------


def register(mock: MockSent, app: StandIn) -> str:
    _, secret = SentAdmin(mock.api_key, base_url=mock.base_url).create_webhook(
        "Support bot", f"{app.url}/webhooks/sent", ["message"]
    )
    return secret


def test_an_inbound_message_reaches_the_registered_webhook_signed_with_its_secret(
    mock: MockSent, app: StandIn, clock: ManualClock
) -> None:
    secret = register(mock, app)
    request = mock.inbound(A, "What are your hours?", "whatsapp")
    received = app.sent("POST", "/webhooks/sent")
    assert [d.status for d in request.deliveries] == [200]
    assert len(received) == 1
    delivery = verify(secret, received[0].headers, received[0].raw, clock())
    assert delivery.event_id == received[0].headers["webhook-id"]
    event = json.loads(received[0].raw)
    assert (event["field"], event["event"]) == ("message", "message.received")
    assert event["payload"] == {
        "message_id": event["payload"]["message_id"],
        "updated_at": event["payload"]["updated_at"],
        "account_id": "acct_mock_1",
        "inbound_number": A,
        "outbound_number": "+14155550101",
        "text": "What are your hours?",
        "channel": "whatsapp",
        "received_at": event["payload"]["received_at"],
    }


def test_the_request_can_be_returned_for_a_test_to_post_itself(mock: MockSent, clock: ManualClock) -> None:
    secret = "whsec_" + "QUJD" * 8
    request = mock.inbound(A, "hello", deliver=False, secret=secret, legacy_headers=True)
    assert request.deliveries == []
    assert mock.deliveries == []
    assert verify(secret, request.headers, request.body, clock()).version == 1


def test_a_request_built_without_any_webhook_still_verifies_with_the_secret_it_reports(
    mock: MockSent, clock: ManualClock
) -> None:
    request = mock.inbound(A, "hello", deliver=False)
    assert verify(request.secret, request.headers, request.body, clock())


def test_a_tampered_copy_of_the_signed_request_is_refused(mock: MockSent, clock: ManualClock) -> None:
    request = mock.inbound(A, "hello", deliver=False)
    with pytest.raises(HeaderError):
        verify(request.secret, request.headers, request.body.replace(b"hello", b"refund"), clock())


def test_the_signature_goes_stale_with_the_mock_clock(mock: MockSent, clock: ManualClock) -> None:
    request = mock.inbound(A, "hello", deliver=False)
    with pytest.raises(HeaderError) as caught:
        verify(request.secret, request.headers, request.body, clock() + 301)
    assert caught.value.code == "timestamp_out_of_range"


def test_each_inbound_message_has_its_own_message_id(mock: MockSent) -> None:
    first = json.loads(mock.inbound(A, "one", deliver=False).body)["payload"]["message_id"]
    second = json.loads(mock.inbound(A, "two", deliver=False).body)["payload"]["message_id"]
    assert first != second


def test_a_status_event_carries_the_reason_code_of_a_failed_message(
    mock: MockSent, app: StandIn, clock: ManualClock
) -> None:
    secret = register(mock, app)
    message_id = send(mock, text="hello", channel=["whatsapp"])
    request = mock.deliver_status(message_id)
    received = app.sent("POST", "/webhooks/sent")[0]
    verify(secret, received.headers, received.raw, clock())
    event = json.loads(received.raw)
    assert event["event"] == "message.failed"
    assert event["payload"]["message_status"] == "FAILED"
    assert event["payload"]["reason_code"] == "WHATSAPP_TEMPLATE_REQUIRED"
    assert event["payload"]["message_id"] == message_id
    assert request.deliveries[0].status == 200


def test_a_delivery_to_an_endpoint_that_is_down_is_recorded_as_status_zero(mock: MockSent) -> None:
    request = mock.inbound(A, "hello", url="http://127.0.0.1:9/webhooks/sent")
    assert [d.status for d in request.deliveries] == [0]


def test_an_endpoint_that_refuses_is_recorded_with_its_status(mock: MockSent, app: StandIn) -> None:
    app.on("POST", "/webhooks/sent", Reply(401, {"error": "bad signature"}))
    register(mock, app)
    assert [d.status for d in mock.inbound(A, "hello").deliveries] == [401]


def test_the_webhook_test_route_posts_a_signed_event_and_reports_the_endpoints_answer(
    mock: MockSent, app: StandIn
) -> None:
    secret = register(mock, app)
    admin = SentAdmin(mock.api_key, base_url=mock.base_url)
    hook_id = admin.list_webhooks()[0].id
    assert admin.test_webhook(hook_id) == (True, "Delivered.")
    received = app.sent("POST", "/webhooks/sent")[0]
    verify(secret, received.headers, received.raw, mock.clock())
    app.on("POST", "/webhooks/sent", Reply(500, {}))
    assert admin.test_webhook(hook_id) == (False, "The endpoint answered 500.")


def test_a_webhook_over_plain_http_to_a_public_host_is_refused(mock: MockSent) -> None:
    status, answer = call(
        mock, "POST", "/v3/webhooks", {"display_name": "x", "endpoint_url": "http://example.com/hook"}
    )
    assert (status, answer["error"]["code"]) == (400, "VALIDATION_001")


def test_a_person_can_play_a_customer_through_the_control_route(mock: MockSent, app: StandIn) -> None:
    register(mock, app)
    status, answer = call(mock, "POST", "/_mock/inbound", {"from": A, "text": "hi", "channel": "sms"})
    assert status == 200
    assert answer["data"]["deliveries"] == [{"url": f"{app.url}/webhooks/sent", "status": 200}]


# --- running it by hand ----------------------------------------------------------------------

HAND_SECRET = "whsec_" + "QUJD" * 8
HAND_KEY = "hand-run-key-4711"


class Started:
    """Wraps start_mock_sent so a test can reach the mock that `main` starts, and makes main return at once."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.mocks: list[MockSent] = []
        real = mock_sent.start_mock_sent

        def start(**options: Any) -> MockSent:
            running = real(**options)
            self.mocks.append(running)
            return running

        def stop(_seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(mock_sent, "start_mock_sent", start)
        monkeypatch.setattr(mock_sent, "time", SimpleNamespace(sleep=stop))


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> Started:
    return Started(monkeypatch)


def test_run_by_hand_registers_the_webhook_with_the_given_secret_and_prints_neither_secret_nor_key(
    started: Started, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "http://127.0.0.1:9/webhooks/sent"
    code = mock_sent.main(["--port", "0", "--api-key", HAND_KEY, "--webhook-url", url, "--webhook-secret", HAND_SECRET])
    out = capsys.readouterr()
    assert code == 0
    assert [(h.endpoint_url, h.signing_secret) for h in started.mocks[0].webhooks] == [(url, HAND_SECRET)]
    assert started.mocks[0].api_key == HAND_KEY
    assert "Mock Sent is running at http://127.0.0.1:" in out.out
    assert f"Webhook registered: {url}" in out.out
    assert "passed on the command line" in out.out
    for secret in (HAND_SECRET, HAND_KEY, mock_sent.API_KEY, "QUJDQUJD"):
        assert secret not in out.out + out.err


def test_run_by_hand_without_a_webhook_does_not_print_the_default_key(
    started: Started, capsys: pytest.CaptureFixture[str]
) -> None:
    assert mock_sent.main(["--port", "0"]) == 0
    out = capsys.readouterr().out
    assert started.mocks[0].webhooks == []
    assert mock_sent.API_KEY not in out


def test_a_webhook_url_without_a_secret_is_an_argument_error_and_starts_nothing(
    started: Started, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        mock_sent.main(["--webhook-url", "http://127.0.0.1:9/webhooks/sent"])
    assert caught.value.code == 2
    assert "--webhook-url needs --webhook-secret" in capsys.readouterr().err
    assert started.mocks == []


def test_a_secret_that_is_not_whsec_base64_is_an_argument_error(
    started: Started, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        mock_sent.main(["--webhook-url", "http://127.0.0.1:9/hook", "--webhook-secret", "whsec_%%%"])
    assert caught.value.code == 2
    assert "must be 'whsec_' followed by base64" in capsys.readouterr().err
    assert started.mocks == []


def test_the_command_in_the_help_makes_a_secret_the_mock_accepts(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        mock_sent.main(["--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    command = re.search(r'python -c "(.*?)"', help_text)
    assert command is not None
    made = subprocess.run([sys.executable, "-c", command.group(1)], capture_output=True, text=True, check=True)
    assert made.stdout.startswith("whsec_")
    assert sign(made.stdout.strip(), "id", 1, b"").startswith("v1,")


# --- sender profiles ---------------------------------------------------------------------------

PROFILE = "profile-aaaa-1111"


def test_a_send_records_the_profile_header_and_the_whatsapp_window_belongs_to_the_account_that_received(
    mock: MockSent,
) -> None:
    mock.inbound(A, "hello", "whatsapp", deliver=False, account_id=PROFILE)
    body = {"to": [A], "text": "Hi", "channel": ["whatsapp"]}
    _, as_org = call(mock, "POST", "/v3/messages", body, key="k1")
    _, as_profile = call(mock, "POST", "/v3/messages", body, key="k2", **{"x-profile-id": PROFILE})
    org, profile = mock.messages
    assert (org.profile_id, profile.profile_id) == (None, PROFILE)
    assert mock.status_of(org)[:2] == ("FAILED", "WHATSAPP_TEMPLATE_REQUIRED")
    assert mock.status_of(profile)[0] != "FAILED"
    assert as_org["data"]["recipients"][0]["message_id"] != as_profile["data"]["recipients"][0]["message_id"]


def test_a_profiles_inbound_event_reaches_only_an_inheritable_webhook(mock: MockSent, app: StandIn) -> None:
    mock.register_webhook(f"{app.url}/webhooks/sent", "whsec_" + "QUJD" * 8)
    request = mock.inbound(A, "hello", "whatsapp", account_id=PROFILE)
    assert request.deliveries == []
    mock.inbound(A, "hello", "whatsapp")
    assert len(app.sent("POST", "/webhooks/sent")) == 1
    mock.webhooks.clear()
    mock.register_webhook(f"{app.url}/webhooks/sent", "whsec_" + "QUJD" * 8, inheritable=True)
    mock.inbound(A, "again", "whatsapp", account_id=PROFILE)
    received = app.sent("POST", "/webhooks/sent")
    assert len(received) == 2
    assert json.loads(received[1].raw)["payload"]["account_id"] == PROFILE


def test_a_webhook_can_be_created_inheritable_and_switched_by_an_update(mock: MockSent) -> None:
    admin = SentAdmin(mock.api_key, base_url=mock.base_url)
    hook, _ = admin.create_webhook("Support bot", "https://bot.example.com/webhooks/sent", ["message"])
    assert hook.inheritable is False
    changed = admin.set_webhook_inheritable(hook, True)
    assert changed.inheritable is True
    assert [h.inheritable for h in admin.list_webhooks()] == [True]
    created, _ = admin.create_webhook("Other", "https://other.example.com/webhooks/sent", ["message"], inheritable=True)
    assert created.inheritable is True


def test_the_account_lists_its_sender_profiles(mock: MockSent) -> None:
    mock.profile_ids = [PROFILE, "profile-bbbb-2222"]
    assert SentAdmin(mock.api_key, base_url=mock.base_url).profile_count() == 2

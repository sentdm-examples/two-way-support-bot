from __future__ import annotations

import base64
import json
import re
import stat
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from scripts.mock_sent import MockSent, start_mock_sent
from support_bot import cli
from support_bot.config import Settings
from support_bot.verify import verify

from .standin import Reply, StandIn

SECRET = "whsec_" + base64.b64encode(b"cli-test-webhook-key-0123456789ab").decode()
CUSTOMER = "+14155550142"
TEMPLATE_NAME = "support_follow_up"


@pytest.fixture
def mock() -> Iterator[MockSent]:
    running = start_mock_sent()
    yield running
    running.close()


@pytest.fixture
def app() -> Iterator[StandIn]:
    standin = StandIn().start()
    standin.on("POST", "/webhooks/sent", Reply(200, {"ok": True}))
    yield standin
    standin.stop()


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    return tmp_path / ".env"


def make_settings(mock: MockSent, tmp_path: Path, **overrides: Any) -> Settings:
    knowledge = tmp_path / "harbor.yaml"
    knowledge.write_text("topics: []\n")
    values: dict[str, Any] = {
        "sent_dm_api_key": mock.api_key,
        "sent_base_url": mock.base_url,
        "webhook_secret": SECRET,
        "host": "127.0.0.1",
        "database_url": "sqlite://",
        "knowledge_file": str(knowledge),
        "admin_password": "correct horse battery",
        "session_secret": "s" * 40,
        **overrides,
    }
    return Settings(**values)


def run(
    settings: Settings, *argv: str, capsys: pytest.CaptureFixture[str], env_file: Path | None = None
) -> tuple[int, str, str]:
    code = cli.main(list(argv), settings=settings, env_file=env_file)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def posted(mock: MockSent, path: str) -> list[Any]:
    return [r for r in mock.requests if r.method == "POST" and r.path == path]


# --- templates -------------------------------------------------------------------------------


def test_templates_run_twice_creates_each_template_once(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = make_settings(mock, tmp_path)
    first = run(settings, "templates", capsys=capsys)
    second = run(settings, "templates", capsys=capsys)
    assert first[0] == second[0] == 0
    assert [t.name for t in mock.templates] == [TEMPLATE_NAME]
    assert len(posted(mock, "/v3/templates")) == 1
    assert f"{TEMPLATE_NAME}: created, submitted for review, status PENDING" in first[1]
    assert f"{TEMPLATE_NAME}: already exists, status PENDING" in second[1]
    assert "Waiting for review" in second[1]


def test_templates_do_not_duplicate_when_sent_derives_the_name_from_the_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with start_mock_sent(derive_template_names=True) as derived:
        settings = make_settings(derived, tmp_path)
        run(settings, "templates", capsys=capsys)
        run(settings, "templates", capsys=capsys)
        assert [t.name for t in derived.templates] == [TEMPLATE_NAME]


def test_a_draft_left_by_an_interrupted_run_is_submitted_not_recreated(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mock.add_template(TEMPLATE_NAME, status="DRAFT")
    code, out, _ = run(make_settings(mock, tmp_path), "templates", capsys=capsys)
    assert code == 0
    assert "submitted for review, status PENDING" in out
    assert len(mock.templates) == 1
    assert posted(mock, "/v3/templates") == []


def test_an_approved_template_is_left_alone(mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mock.add_template(TEMPLATE_NAME, status="APPROVED")
    code, out, _ = run(make_settings(mock, tmp_path), "templates", capsys=capsys)
    assert code == 0
    assert f"{TEMPLATE_NAME}: already exists, status APPROVED" in out
    assert [r for r in mock.requests if r.method in {"POST", "PUT"}] == []


def test_a_rejected_template_fails_the_command_with_a_fix(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mock.add_template(TEMPLATE_NAME, status="REJECTED")
    code, out, _ = run(make_settings(mock, tmp_path), "templates", capsys=capsys)
    assert code == 1
    assert "Fix: Sent rejected the template" in out
    assert len(mock.templates) == 1


def test_templates_check_validates_in_sandbox_mode_and_creates_nothing(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(make_settings(mock, tmp_path), "templates", "--check", capsys=capsys)
    assert code == 0
    assert f"{TEMPLATE_NAME}: valid" in out
    assert mock.templates == []
    assert posted(mock, "/v3/templates")[0].body["sandbox"] is True


def test_templates_in_sandbox_mode_never_create_anything(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(make_settings(mock, tmp_path, sent_sandbox=True), "templates", capsys=capsys)[0] == 0
    assert mock.templates == []


def test_templates_report_a_refused_wording_in_plain_words(
    mock: MockSent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "templates"
    folder.mkdir()
    bad = json.loads(Path(cli.templates_dir(), "follow_up.json").read_text())
    bad["definition"]["body"]["multiChannel"]["template"] = "Hi {{0:variable}}, this is {{1:variable}}."
    (folder / "bad.json").write_text(json.dumps(bad))
    monkeypatch.setenv("TEMPLATES_DIR", str(folder))
    code, _, err = run(make_settings(mock, tmp_path), "templates", "--check", capsys=capsys)
    assert code == 1
    assert "Sent rejected the request" in err
    assert "after the last variable" in err


def test_a_missing_api_key_stops_before_any_request(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(make_settings(mock, tmp_path, sent_dm_api_key=""), "templates", capsys=capsys)
    assert code == 1
    assert "SENT_DM_API_KEY is not set" in err
    assert mock.requests == []


# --- webhook ---------------------------------------------------------------------------------


def test_webhook_register_saves_the_secret_privately_and_never_prints_it(
    mock: MockSent, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file.write_text("ADMIN_PASSWORD=keep-me-here\n")
    code, out, err = run(
        make_settings(mock, tmp_path),
        "webhook",
        "register",
        "https://bot.example.com",
        capsys=capsys,
        env_file=env_file,
    )
    assert code == 0
    assert [h.endpoint_url for h in mock.webhooks] == ["https://bot.example.com/webhooks/sent"]
    saved = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
    assert saved["ADMIN_PASSWORD"] == "keep-me-here"
    assert saved["WEBHOOK_SECRET"] == mock.webhooks[0].signing_secret
    assert saved["WEBHOOK_SECRET"] not in out + err
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert mock.webhooks[0].event_types == ["message", "contact"]


def test_registering_twice_registers_once_and_keeps_the_saved_secret(
    mock: MockSent, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = make_settings(mock, tmp_path)
    run(settings, "webhook", "register", "https://bot.example.com/", capsys=capsys, env_file=env_file)
    saved = env_file.read_text()
    code, out, _ = run(
        settings, "webhook", "register", "https://bot.example.com/webhooks/sent", capsys=capsys, env_file=env_file
    )
    assert code == 0
    assert "Already registered" in out
    assert len(mock.webhooks) == 1
    assert env_file.read_text() == saved


def test_registering_after_a_lost_answer_reuses_the_key_and_gets_the_same_secret(
    mock: MockSent, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mock.server_error("/v3/webhooks", after_effect=True)
    code, _, _ = run(
        make_settings(mock, tmp_path),
        "webhook",
        "register",
        "https://bot.example.com",
        capsys=capsys,
        env_file=env_file,
    )
    assert code == 0
    assert len(mock.webhooks) == 1
    assert env_file.read_text() == f"WEBHOOK_SECRET={mock.webhooks[0].signing_secret}\n"


@pytest.mark.parametrize("address", ["http://bot.example.com", "ftp://bot.example.com", "bot.example.com"])
def test_a_webhook_address_that_is_not_https_is_refused(
    mock: MockSent, tmp_path: Path, env_file: Path, address: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(make_settings(mock, tmp_path), "webhook", "register", address, capsys=capsys, env_file=env_file)
    assert code == 1
    assert "must start with https://" in err
    assert mock.webhooks == []
    assert not env_file.exists()


def test_webhook_test_reports_what_the_app_answered(
    mock: MockSent, app: StandIn, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = make_settings(mock, tmp_path)
    run(settings, "webhook", "register", app.url, capsys=capsys, env_file=env_file)
    code, out, _ = run(settings, "webhook", "test", capsys=capsys)
    assert code == 0
    assert "delivered" in out
    app.on("POST", "/webhooks/sent", Reply(401, {}))
    code, out, err = run(settings, "webhook", "test", capsys=capsys)
    assert code == 1
    assert "failed. The endpoint answered 401." in out
    assert "WEBHOOK_SECRET matches" in err


def test_webhook_test_without_a_registered_webhook_says_how_to_register_one(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(make_settings(mock, tmp_path), "webhook", "test", capsys=capsys)
    assert code == 1
    assert "Fix: python -m support_bot.cli webhook register" in err


# --- number ----------------------------------------------------------------------------------


def test_number_list_masks_the_numbers(mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(make_settings(mock, tmp_path), "number", "list", capsys=capsys)
    assert code == 0
    assert "sms" in out
    assert "+1***0100" in out
    assert "+1***0101" in out
    assert "+14155550100" not in out


# --- doctor ----------------------------------------------------------------------------------


def full_setup(
    mock: MockSent, app: StandIn, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> Settings:
    """Everything a real setup does: approved template, registered webhook, saved secret."""
    mock.review = lambda _template: "APPROVED"
    settings = make_settings(mock, tmp_path)
    assert run(settings, "templates", capsys=capsys)[0] == 0
    assert run(settings, "webhook", "register", app.url, capsys=capsys, env_file=env_file)[0] == 0
    secret = env_file.read_text().split("=", 1)[1].strip()
    return make_settings(mock, tmp_path, webhook_secret=secret)


def test_doctor_passes_on_a_full_setup(
    mock: MockSent, app: StandIn, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = full_setup(mock, app, tmp_path, env_file, capsys)
    code, out, _ = run(settings, "doctor", capsys=capsys)
    assert code == 0, out
    assert "All checks passed." in out
    assert "[FAIL]" not in out
    assert "Fix:" not in out
    for line in (
        "API key: set",
        "Account: connected as Harbor Coffee Roasters Demo",
        f"Template {TEMPLATE_NAME}: approved",
        "Webhook: registered at",
        "Webhook secret: WEBHOOK_SECRET is set",
        "Number: SMS can receive in US",
        "Database: sqlite database reachable",
    ):
        assert line in out


def test_doctor_fails_with_a_fix_line_when_the_webhook_is_missing(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mock.add_template(TEMPLATE_NAME, status="APPROVED")
    code, out, _ = run(make_settings(mock, tmp_path), "doctor", capsys=capsys)
    assert code == 1
    lines = out.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("[FAIL] Webhook:"))
    assert "no active webhook" in lines[index]
    assert lines[index + 1].strip().startswith("Fix: Run `python -m support_bot.cli webhook register")
    assert "1 check(s) failed." in out
    assert "[ok  ] Account" in out


def test_doctor_fails_when_the_webhook_secret_is_not_set(
    mock: MockSent, app: StandIn, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    full_setup(mock, app, tmp_path, env_file, capsys)
    code, out, _ = run(make_settings(mock, tmp_path, webhook_secret=""), "doctor", capsys=capsys)
    assert code == 1
    assert "[FAIL] Webhook secret: WEBHOOK_SECRET is not set" in out
    assert "Fix: Run `python -m support_bot.cli webhook register" in out


def test_doctor_fails_when_the_webhook_secret_is_not_a_whsec_value(
    mock: MockSent, app: StandIn, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    full_setup(mock, app, tmp_path, env_file, capsys)
    code, out, _ = run(make_settings(mock, tmp_path, webhook_secret="whsec_%%%"), "doctor", capsys=capsys)
    assert code == 1
    assert "WEBHOOK_SECRET is not a whsec_ value" in out


@pytest.mark.parametrize(
    ("status", "detail", "fix"),
    [
        ("PENDING", "waiting for review", "Wait for the review"),
        ("DRAFT", "saved but not submitted", "templates` to submit it"),
        ("REJECTED", "rejected", "Sent rejected the template"),
    ],
)
def test_doctor_fails_for_a_template_that_cannot_send_yet(
    mock: MockSent, tmp_path: Path, status: str, detail: str, fix: str, capsys: pytest.CaptureFixture[str]
) -> None:
    mock.add_template(TEMPLATE_NAME, status=status)
    code, out, _ = run(make_settings(mock, tmp_path), "doctor", capsys=capsys)
    assert code == 1
    assert f"[FAIL] Template {TEMPLATE_NAME}: {detail}" in out
    assert fix in out


def test_doctor_fails_for_a_template_that_does_not_exist(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(make_settings(mock, tmp_path, follow_up_template="other_name"), "doctor", capsys=capsys)
    assert code == 1
    assert "[FAIL] Template other_name: missing" in out
    assert "Fix: Run `python -m support_bot.cli templates`" in out


def test_doctor_fails_when_no_active_number_can_receive(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mock.sms_number_type = "ALPHANUMERIC"
    mock.whatsapp_number = None
    code, out, _ = run(make_settings(mock, tmp_path), "doctor", capsys=capsys)
    assert code == 1
    assert "[FAIL] Number: no active number can receive texts" in out
    assert "Fix: Add a long code or toll free number" in out


def test_doctor_accepts_whatsapp_as_the_way_to_receive(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mock.sms_status = "PENDING_REVIEW"
    _, out, _ = run(make_settings(mock, tmp_path), "doctor", capsys=capsys)
    assert "[ok  ] Number: WhatsApp can receive" in out


def test_doctor_names_a_wrong_key_without_printing_it(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(make_settings(mock, tmp_path, sent_dm_api_key="sk-wrong-key-123456"), "doctor", capsys=capsys)
    assert code == 1
    assert "[FAIL] Account:" in out
    assert "Fix: Check SENT_DM_API_KEY" in out
    assert "sk-wrong-key-123456" not in out + err
    assert "Template" not in out  # nothing else is asked of an account that refused the key


def test_doctor_without_a_key_still_checks_the_database(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(make_settings(mock, tmp_path, sent_dm_api_key=""), "doctor", capsys=capsys)
    assert code == 1
    assert "[FAIL] API key: SENT_DM_API_KEY is not set" in out
    assert "Fix: Add SENT_DM_API_KEY to .env." in out
    assert "[ok  ] Database" in out
    assert mock.requests == []


def test_doctor_fails_when_sent_cannot_be_reached(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mock = start_mock_sent()
    settings = make_settings(mock, tmp_path)
    mock.close()
    code, out, _ = run(settings, "doctor", capsys=capsys)
    assert code == 1
    assert "[FAIL] Account: Sent could not be reached" in out
    assert "Fix: Check the network and SENT_BASE_URL" in out


def test_doctor_fails_when_the_database_cannot_be_opened_and_hides_the_password(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "postgresql://bot:hunter2-password@127.0.0.1:9/support"
    code, out, err = run(make_settings(mock, tmp_path, database_url=url), "doctor", capsys=capsys)
    assert code == 1
    assert "[FAIL] Database: could not connect to the postgresql database" in out
    assert "hunter2-password" not in out + err
    assert "Fix: Set DATABASE_URL" in out


def test_doctor_fails_when_the_knowledge_file_is_missing(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(
        make_settings(mock, tmp_path, knowledge_file=str(tmp_path / "missing.yaml")), "doctor", capsys=capsys
    )
    assert code == 1
    assert "[FAIL] Knowledge file" in out


def test_doctor_warns_about_sandbox_mode_without_failing_on_it(
    mock: MockSent, app: StandIn, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = full_setup(mock, app, tmp_path, env_file, capsys)
    sandboxed = make_settings(mock, tmp_path, webhook_secret=settings.webhook_secret, sent_sandbox=True)
    code, out, _ = run(sandboxed, "doctor", capsys=capsys)
    assert code == 0
    assert "[warn] Settings: SENT_SANDBOX is true" in out


# --- simulate --------------------------------------------------------------------------------


def test_simulate_posts_a_request_the_verifier_accepts(
    mock: MockSent, app: StandIn, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(
        make_settings(mock, tmp_path),
        "simulate",
        "--from",
        CUSTOMER,
        "--text",
        "What are your hours?",
        "--url",
        app.url,
        capsys=capsys,
    )
    assert code == 0
    request = app.sent("POST", "/webhooks/sent")[0]
    delivery = verify(SECRET, request.headers, request.raw, time.time())
    assert delivery.event_id == request.headers["webhook-id"]
    event = json.loads(request.raw)
    assert (event["event"], event["payload"]["inbound_number"], event["payload"]["text"]) == (
        "message.received",
        CUSTOMER,
        "What are your hours?",
    )
    assert event["payload"]["channel"] == "sms"
    assert CUSTOMER not in out
    assert "+1***0142" in out
    assert "answered 200" in out


def test_each_simulated_message_is_a_new_event(
    mock: MockSent, app: StandIn, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = make_settings(mock, tmp_path)
    for _ in range(2):
        run(settings, "simulate", "--text", "hi", "--url", app.url, capsys=capsys)
    first, second = (json.loads(r.raw)["payload"]["message_id"] for r in app.sent("POST", "/webhooks/sent"))
    assert re.fullmatch(r"sim_[0-9a-f]{32}", first)
    assert first != second


def test_simulate_can_sign_with_the_older_headers_and_for_whatsapp(
    mock: MockSent, app: StandIn, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = run(
        make_settings(mock, tmp_path),
        "simulate",
        "--text",
        "hi",
        "--channel",
        "whatsapp",
        "--legacy-headers",
        "--url",
        f"{app.url}/webhooks/sent",
        capsys=capsys,
    )
    request = app.sent("POST", "/webhooks/sent")[0]
    assert code == 0
    assert verify(SECRET, request.headers, request.raw, time.time()).version == 1
    assert json.loads(request.raw)["payload"]["channel"] == "whatsapp"


def test_simulate_without_a_secret_does_not_post_and_says_how_to_fix_it(
    mock: MockSent, app: StandIn, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(
        make_settings(mock, tmp_path, webhook_secret=""), "simulate", "--text", "hi", "--url", app.url, capsys=capsys
    )
    assert code == 1
    assert "Fix: set WEBHOOK_SECRET" in err
    assert app.requests == []


def test_simulate_exits_non_zero_when_the_app_refuses_the_request(
    mock: MockSent, app: StandIn, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app.on("POST", "/webhooks/sent", Reply(401, {"error": "invalid_signature"}))
    code, out, _ = run(make_settings(mock, tmp_path), "simulate", "--text", "hi", "--url", app.url, capsys=capsys)
    assert code == 1
    assert "answered 401" in out


def test_simulate_says_how_to_start_the_app_when_nothing_is_listening(
    mock: MockSent, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(
        make_settings(mock, tmp_path), "simulate", "--text", "hi", "--url", "http://127.0.0.1:9", capsys=capsys
    )
    assert code == 1
    assert "Could not reach http://127.0.0.1:9/webhooks/sent" in err
    assert "Fix: start the app first" in err


def test_the_env_file_keeps_other_values_and_replaces_its_own(env_file: Path) -> None:
    env_file.write_text("A=1\nWEBHOOK_SECRET=old\nB=2")
    cli.set_env_value("WEBHOOK_SECRET", "new", env_file)
    cli.set_env_value("C", "3", env_file)
    assert env_file.read_text() == "A=1\nWEBHOOK_SECRET=new\nB=2\nC=3\n"


# --- sender profiles -------------------------------------------------------------------------


def test_registering_with_inheritable_sets_it_and_still_saves_the_secret(
    mock: MockSent, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(
        make_settings(mock, tmp_path),
        "webhook",
        "register",
        "https://bot.example.com",
        "--inheritable",
        capsys=capsys,
        env_file=env_file,
    )
    assert code == 0
    assert mock.webhooks[0].is_inheritable is True
    assert env_file.read_text() == f"WEBHOOK_SECRET={mock.webhooks[0].signing_secret}\n"
    assert mock.webhooks[0].signing_secret not in out + err
    assert "sender profiles" in out
    create = posted(mock, "/v3/webhooks")[0]
    assert create.body["is_inheritable"] is True


def test_registering_without_the_flag_does_not_send_the_setting(
    mock: MockSent, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(
        make_settings(mock, tmp_path),
        "webhook",
        "register",
        "https://bot.example.com",
        capsys=capsys,
        env_file=env_file,
    )
    assert "is_inheritable" not in posted(mock, "/v3/webhooks")[0].body
    assert mock.webhooks[0].is_inheritable is False


def test_the_flag_on_an_already_registered_webhook_updates_it_and_keeps_the_saved_secret(
    mock: MockSent, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = make_settings(mock, tmp_path)
    run(settings, "webhook", "register", "https://bot.example.com", capsys=capsys, env_file=env_file)
    saved = env_file.read_text()
    code, out, _ = run(
        settings, "webhook", "register", "https://bot.example.com", "--inheritable", capsys=capsys, env_file=env_file
    )
    assert code == 0
    assert "Already registered" in out
    assert "Turned on inheritance" in out
    assert len(mock.webhooks) == 1
    assert mock.webhooks[0].is_inheritable is True
    assert env_file.read_text() == saved
    code, out, _ = run(
        settings, "webhook", "register", "https://bot.example.com", "--inheritable", capsys=capsys, env_file=env_file
    )
    assert code == 0
    assert "already receives" in out


def test_doctor_warns_about_a_webhook_that_is_not_inheritable_when_the_account_has_several_profiles(
    mock: MockSent, app: StandIn, tmp_path: Path, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = full_setup(mock, app, tmp_path, env_file, capsys)
    mock.profile_ids = ["profile-aaaa-1111", "profile-bbbb-2222"]
    code, out, _ = run(settings, "doctor", capsys=capsys)
    assert code == 0, out  # a warning does not fail the check
    assert "[warn] Webhook: The webhook is not inheritable and the account has 2 sender profiles" in out
    assert "Fix: Run `python -m support_bot.cli webhook register https://your-address --inheritable`" in out
    assert "[FAIL]" not in out
    run(settings, "webhook", "register", app.url, "--inheritable", capsys=capsys, env_file=env_file)
    code, out, _ = run(settings, "doctor", capsys=capsys)
    assert code == 0
    assert "[ok  ] Webhook: registered at" in out
    assert "inheritable" not in out

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from support_bot.messenger_types import MessengerError
from support_bot.readiness import Check, Readiness, build_readiness
from support_bot.sentclient import Channels, ChannelStatus, SmsMarket, WebhookInfo

from .apphelp import staff_client
from .conftest import KNOWLEDGE, Env

Make = Callable[..., Env]
PUBLIC = "https://support.example.com"
ENDPOINT = f"{PUBLIC}/webhooks/sent"


@dataclass
class FakeAccount:
    statuses: dict[str, str] = field(default_factory=lambda: {"support_follow_up": "APPROVED"})
    hooks: list[WebhookInfo] = field(
        default_factory=lambda: [WebhookInfo("wh_1", "Support bot", ENDPOINT, ["message"], True)]
    )
    channel_state: Channels = field(
        default_factory=lambda: Channels(
            [SmsMarket("US", "TEN_DLC", "ACTIVE", [("+14155550100", "ACTIVE")])],
            ChannelStatus(False, ""),
            ChannelStatus(False, ""),
        )
    )
    profiles: int = 1
    error: MessengerError | None = None
    calls: list[str] = field(default_factory=list)

    def _enter(self, name: str) -> None:
        self.calls.append(name)
        if self.error:
            raise self.error

    def template_statuses(self) -> dict[str, str]:
        self._enter("templates")
        return self.statuses

    def list_webhooks(self) -> list[WebhookInfo]:
        self._enter("webhooks")
        return self.hooks

    def channels(self) -> Channels:
        self._enter("channels")
        return self.channel_state

    def profile_count(self) -> int:
        self._enter("profiles")
        return self.profiles


def run(env: Env, account: FakeAccount | None, public: str = PUBLIC) -> Readiness:
    return build_readiness(env.state, account, public)


def by_id(report: Readiness) -> dict[str, Check]:
    return {check.id: check for check in report.checks}


def test_a_complete_setup_is_ok_and_no_check_asks_for_a_fix(env: Env) -> None:
    report = run(env, FakeAccount())
    assert report.status == "ok"
    assert {check.status for check in report.checks} == {"ok"}
    assert [check.id for check in report.checks] == [
        "api_key",
        "webhook_secret",
        "webhook",
        "template",
        "number",
        "database",
        "knowledge",
        "admin_password",
        "public_address",
        "quiet_hours",
    ]
    assert all(check.fix is None for check in report.checks)


def test_every_problem_comes_with_a_fix_hint(make_env: Make) -> None:
    env = make_env(sent_dm_api_key="", webhook_secret="", host="127.0.0.1", admin_password="", quiet_hours="off")
    report = run(env, None, "")
    problems = [check for check in report.checks if check.status in {"fail", "warn"}]
    assert {check.id for check in problems} == {
        "api_key",
        "webhook_secret",
        "admin_password",
        "public_address",
        "quiet_hours",
    }
    assert all(check.fix for check in problems)
    assert report.status == "fail"


def test_without_the_api_key_sent_is_never_called(make_env: Make) -> None:
    env = make_env(sent_dm_api_key="")
    account = FakeAccount()
    report = run(env, account)
    assert account.calls == []
    checks = by_id(report)
    assert checks["api_key"].status == "fail"
    assert "SENT_DM_API_KEY" in checks["api_key"].detail
    assert [checks[name].status for name in ("webhook", "template", "number")] == ["skipped"] * 3
    assert all("API key" in checks[name].detail for name in ("webhook", "template", "number"))


def test_the_webhook_secret_must_be_set_and_usable(make_env: Make) -> None:
    missing = by_id(run(make_env(webhook_secret=""), FakeAccount()))["webhook_secret"]
    assert missing.status == "fail"
    assert "WEBHOOK_SECRET" in missing.detail
    assert "webhook register" in (missing.fix or "")
    wrong = by_id(run(make_env(webhook_secret="not-a-secret"), FakeAccount()))["webhook_secret"]
    assert wrong.status == "fail"
    assert "whsec_" in wrong.detail


def test_a_missing_webhook_is_a_failure_and_one_at_another_address_a_warning(env: Env) -> None:
    none = by_id(run(env, FakeAccount(hooks=[])))["webhook"]
    assert none.status == "fail"
    assert "webhook register" in (none.fix or "")
    elsewhere = FakeAccount(
        hooks=[WebhookInfo("wh_2", "Old", "https://old.example.com/webhooks/sent", ["message"], True)]
    )
    warned = by_id(run(env, elsewhere))["webhook"]
    assert warned.status == "warn"
    assert "old.example.com" in warned.detail
    inactive = FakeAccount(hooks=[WebhookInfo("wh_3", "Off", ENDPOINT, ["message"], False)])
    assert by_id(run(env, inactive))["webhook"].status == "fail"
    only_status = FakeAccount(hooks=[WebhookInfo("wh_4", "Status", ENDPOINT, ["template"], True)])
    assert by_id(run(env, only_status))["webhook"].status == "fail"


def test_several_sender_profiles_with_a_webhook_that_is_not_inheritable_is_a_warning_with_the_fix(env: Env) -> None:
    check = by_id(run(env, FakeAccount(profiles=3)))["webhook"]
    assert check.status == "warn"
    assert "3 sender profiles" in check.detail
    assert "webhook register https://your-address --inheritable" in (check.fix or "")


def test_the_inheritable_warning_needs_several_profiles_and_goes_away_when_the_webhook_inherits(env: Env) -> None:
    assert by_id(run(env, FakeAccount(profiles=1)))["webhook"].status == "ok"
    assert by_id(run(env, FakeAccount(profiles=0)))["webhook"].status == "ok"
    inheriting = FakeAccount(
        profiles=3, hooks=[WebhookInfo("wh_5", "Support bot", ENDPOINT, ["message"], True, inheritable=True)]
    )
    assert by_id(run(env, inheriting))["webhook"].status == "ok"


def test_not_knowing_the_profile_count_does_not_warn(env: Env) -> None:
    @dataclass
    class NoCount(FakeAccount):
        def profile_count(self) -> int:
            raise MessengerError("unavailable", "Sent could not be reached", ambiguous=True)

    assert by_id(run(env, NoCount(profiles=3)))["webhook"].status == "ok"


@pytest.mark.parametrize(
    ("statuses", "level", "words"),
    [
        ({}, "fail", "does not exist"),
        ({"support_follow_up": "PENDING"}, "warn", "pending"),
        ({"support_follow_up": "REJECTED"}, "fail", "rejected"),
        ({"support_follow_up": "DRAFT"}, "fail", "draft"),
    ],
)
def test_the_follow_up_template_must_be_approved(env: Env, statuses: dict[str, str], level: str, words: str) -> None:
    check = by_id(run(env, FakeAccount(statuses=statuses)))["template"]
    assert check.status == level
    assert words in check.detail
    assert "support_follow_up" in check.detail
    assert check.fix


def test_the_configured_template_name_is_the_one_checked(make_env: Make) -> None:
    env = make_env(follow_up_template="custom_follow_up")
    assert by_id(run(env, FakeAccount()))["template"].status == "fail"
    approved = FakeAccount(statuses={"custom_follow_up": "APPROVED"})
    assert by_id(run(env, approved))["template"].status == "ok"


def test_a_number_that_can_receive_is_needed(env: Env) -> None:
    alpha = Channels(
        [SmsMarket("US", "ALPHANUMERIC", "ACTIVE", [])], ChannelStatus(False, ""), ChannelStatus(False, "")
    )
    check = by_id(run(env, FakeAccount(channel_state=alpha)))["number"]
    assert check.status == "fail"
    assert "alphanumeric" in check.detail
    whatsapp = Channels([], ChannelStatus(True, "ACTIVE"), ChannelStatus(False, ""))
    assert by_id(run(env, FakeAccount(channel_state=whatsapp)))["number"].detail == "WhatsApp can receive."


def test_a_sent_error_becomes_a_failed_check_with_its_own_hint(env: Env) -> None:
    account = FakeAccount(error=MessengerError("auth", "Sent rejected the API key."))
    checks = by_id(run(env, account))
    for name in ("webhook", "template", "number"):
        assert checks[name].status == "fail"
        assert "rejected the API key" in checks[name].detail
        assert "SENT_DM_API_KEY" in (checks[name].fix or "")


def test_an_unreachable_database_fails(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(env.state.db, "ping", lambda: False)
    check = by_id(run(env, FakeAccount()))["database"]
    assert check.status == "fail"
    assert "DATABASE_URL" in (check.fix or "")


def test_sqlite_is_fine_but_the_detail_says_where_it_stops(make_env: Make, tmp_path: Path) -> None:
    # Built on its own SQLite file, so the answer does not depend on TEST_DATABASE_URL.
    env = make_env(database_url=f"sqlite:///{tmp_path}/readiness.db")
    assert not env.state.settings.uses_postgres
    detail = by_id(run(env, FakeAccount()))["database"].detail
    assert "SQLite" in detail
    assert "Postgres" in detail


def test_an_invalid_knowledge_file_names_what_is_wrong(make_env: Make, tmp_path: Path) -> None:
    copy = tmp_path / "broken.yaml"
    copy.write_text(Path(KNOWLEDGE).read_text())
    env = make_env(knowledge_file=str(copy))
    # The file is edited while the app runs, and the page reads it again.
    copy.write_text("business_name: Harbor\nintents: []\n")
    check = by_id(run(env, FakeAccount()))["knowledge"]
    assert check.status == "fail"
    assert "broken.yaml" in check.detail
    assert "KNOWLEDGE_FILE" in (check.fix or "")
    good = by_id(run(make_env(), FakeAccount()))["knowledge"]
    assert good.status == "ok"
    assert "answers" in good.detail


@pytest.mark.parametrize(
    ("password", "level"),
    [
        ("", "fail"),
        ("abc", "warn"),
        ("aaaaaaaaaaaaaaaaaaaa", "warn"),
        ("password1234", "warn"),
        ("a long passphrase of words", "ok"),
    ],
)
def test_the_admin_password_is_judged(make_env: Make, password: str, level: str) -> None:
    env = make_env(host="127.0.0.1", admin_password=password)
    check = by_id(run(env, FakeAccount()))["admin_password"]
    assert check.status == level
    if level != "ok":
        assert check.fix
    assert password not in check.detail + (check.fix or "") or password == ""


def test_the_password_check_mentions_the_session_secret_only_when_it_is_missing(make_env: Make) -> None:
    without = by_id(run(make_env(host="127.0.0.1", session_secret=""), FakeAccount()))["admin_password"]
    with_secret = by_id(run(make_env(session_secret="a-session-secret-0123456789"), FakeAccount()))["admin_password"]
    assert "SESSION_SECRET" in without.detail
    assert "SESSION_SECRET" not in with_secret.detail


@pytest.mark.parametrize(
    ("public", "level", "words"),
    [
        ("", "warn", "PUBLIC_BASE_URL is not set"),
        ("http://support.example.com", "warn", "not https"),
        ("http://127.0.0.1:8080", "warn", "local address"),
        ("https://support.example.com", "ok", "public address"),
    ],
)
def test_the_public_address(env: Env, public: str, level: str, words: str) -> None:
    check = by_id(run(env, FakeAccount(), public))["public_address"]
    assert check.status == level
    assert words in check.detail
    assert (check.fix is not None) == (level != "ok")


def test_quiet_hours_off_is_a_warning_and_on_is_described(make_env: Make) -> None:
    off = by_id(run(make_env(quiet_hours="off"), FakeAccount()))["quiet_hours"]
    assert (off.status, "QUIET_HOURS" in (off.fix or "")) == ("warn", True)
    on = by_id(run(make_env(), FakeAccount()))["quiet_hours"]
    assert on.status == "ok"
    assert "21:00 and 08:00 America/New_York" in on.detail


def test_sandbox_mode_is_called_out(make_env: Make) -> None:
    check = by_id(run(make_env(sent_sandbox=True), FakeAccount()))["sandbox"]
    assert check.status == "warn"
    assert "SENT_SANDBOX=false" in (check.fix or "")
    assert "sandbox" not in by_id(run(make_env(), FakeAccount()))


def test_vercel_warns_when_cron_secret_is_missing(make_env: Make) -> None:
    env = make_env(vercel="1", cron_secret="")
    check = by_id(run(env, FakeAccount()))["vercel_cron"]
    assert check.status == "warn"
    assert "CRON_SECRET" in (check.fix or "")

    env = make_env(vercel="1", cron_secret="example-test-secret")
    assert "vercel_cron" not in by_id(run(env, FakeAccount()))

    env = make_env(vercel="", cron_secret="")
    assert "vercel_cron" not in by_id(run(env, FakeAccount()))


# ---- the page's endpoint --------------------------------------------------------------------------------------------


def test_the_endpoint_reports_the_checks_and_caches_them_until_refreshed(make_env: Make) -> None:
    env = make_env(public_base_url=PUBLIC)
    account = FakeAccount()
    client = staff_client(env, account=account)
    first = client.get("/api/readiness")
    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "ok"
    assert [check["id"] for check in body["checks"]][:3] == ["api_key", "webhook_secret", "webhook"]
    assert set(body["checks"][0]) == {"id", "label", "status", "detail", "fix"}
    client.get("/api/readiness")
    assert account.calls.count("channels") == 1
    client.get("/api/readiness?refresh=true")
    assert account.calls.count("channels") == 2


def test_the_endpoint_never_reaches_sent_without_a_key(make_env: Make) -> None:
    env = make_env(sent_dm_api_key="")
    account = FakeAccount()
    body = staff_client(env, account=account).get("/api/readiness").json()
    assert account.calls == []
    assert {check["id"]: check["status"] for check in body["checks"]}["template"] == "skipped"
    assert body["status"] == "fail"

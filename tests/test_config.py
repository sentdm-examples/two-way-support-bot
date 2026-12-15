from __future__ import annotations

from datetime import time

import pytest
from pydantic import ValidationError

from support_bot.config import ConfigError, Settings, load_settings, parse_quiet_hours

GOOD = {"ADMIN_PASSWORD": "a long enough password", "SESSION_SECRET": "s" * 32}


def problems(env: dict[str, str]) -> list[str]:
    with pytest.raises(ConfigError) as caught:
        load_settings(env)
    return caught.value.problems


def test_defaults_describe_the_demo_shop() -> None:
    settings = load_settings(GOOD)
    assert settings.business_name == "Harbor Coffee Roasters"
    assert settings.business_timezone == "America/New_York"
    assert settings.quiet_window == (time(21, 0), time(8, 0))
    assert settings.bot_replies_per_contact_per_hour == 20
    assert settings.staff_sends_per_minute == 20
    assert settings.max_message_chars == 1000
    assert settings.handoff_after_misses == 2
    assert settings.resolved_database_url == "sqlite:///data/support.db"


def test_values_are_read_from_the_mapping_and_not_from_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUSINESS_NAME", "Leaked From The Process")
    settings = load_settings({**GOOD, "BUSINESS_NAME": "Dock Street Tea", "HANDOFF_AFTER_MISSES": "3"})
    assert settings.business_name == "Dock Street Tea"
    assert settings.handoff_after_misses == 3
    assert Settings.model_validate(
        {"admin_password": GOOD["ADMIN_PASSWORD"], "session_secret": "s" * 32}
    ).business_name == ("Harbor Coffee Roasters")


def test_blank_values_fall_back_to_the_default() -> None:
    settings = load_settings({**GOOD, "BUSINESS_NAME": "  ", "QUIET_HOURS": ""})
    assert settings.business_name == "Harbor Coffee Roasters"
    assert settings.quiet_hours == "21:00-08:00"


@pytest.mark.parametrize(
    ("env", "variable"),
    [
        ({"BUSINESS_TIMEZONE": "Mars/Olympus"}, "BUSINESS_TIMEZONE"),
        ({"QUIET_HOURS": "9pm to 8am"}, "QUIET_HOURS"),
        ({"QUIET_HOURS": "25:00-08:00"}, "QUIET_HOURS"),
        ({"BOT_REPLIES_PER_CONTACT_PER_HOUR": "0"}, "BOT_REPLIES_PER_CONTACT_PER_HOUR"),
        ({"STAFF_SENDS_PER_MINUTE": "many"}, "STAFF_SENDS_PER_MINUTE"),
        ({"MAX_MESSAGE_CHARS": "5000"}, "MAX_MESSAGE_CHARS"),
        ({"HANDOFF_AFTER_MISSES": "0"}, "HANDOFF_AFTER_MISSES"),
        ({"REFUND_HANDOFF_CENTS": "-1"}, "REFUND_HANDOFF_CENTS"),
        ({"SESSION_SECRET": "short"}, "SESSION_SECRET"),
        ({"DATABASE_URL": "mysql://db/app"}, "DATABASE_URL"),
        ({"SENT_SANDBOX": "maybe"}, "SENT_SANDBOX"),
    ],
)
def test_a_bad_value_names_its_variable(env: dict[str, str], variable: str) -> None:
    found = problems({**GOOD, **env})
    assert [item.split(":")[0] for item in found] == [variable]


def test_every_bad_variable_is_listed_at_once() -> None:
    found = problems({"BUSINESS_TIMEZONE": "Nowhere/Land", "QUIET_HOURS": "late", "ADMIN_PASSWORD": "pw"})
    assert sorted(item.split(":")[0] for item in found) == [
        "ADMIN_PASSWORD",
        "BUSINESS_TIMEZONE",
        "QUIET_HOURS",
        "SESSION_SECRET",
    ]


def test_a_short_admin_password_is_refused_unless_the_host_is_loopback() -> None:
    assert problems({"ADMIN_PASSWORD": "short"})[0].startswith("ADMIN_PASSWORD")
    assert problems({})[0].startswith("ADMIN_PASSWORD")
    assert problems({"ADMIN_PASSWORD": "short", "HOST": "0.0.0.0"})[0].startswith("ADMIN_PASSWORD")  # noqa: S104
    assert load_settings({"ADMIN_PASSWORD": "short", "HOST": "127.0.0.1"}).admin_password == "short"
    assert load_settings({"HOST": "localhost"}).admin_password == ""


def test_quiet_hours_can_be_turned_off() -> None:
    assert load_settings({**GOOD, "QUIET_HOURS": "off"}).quiet_window is None
    assert parse_quiet_hours("08:00-08:00") is None


def test_database_selection_prefers_the_url_and_normalizes_the_scheme() -> None:
    assert (
        load_settings({**GOOD, "DATABASE_URL": "postgres://u:p@db.example.com/app"}).resolved_database_url
        == "postgresql+psycopg://u:p@db.example.com/app"
    )
    assert (
        load_settings({**GOOD, "POSTGRES_URL": "postgresql://u:p@db.example.com/app"}).resolved_database_url
        == "postgresql+psycopg://u:p@db.example.com/app"
    )
    assert load_settings({**GOOD, "DATABASE_PATH": "/tmp/x.db"}).resolved_database_url == "sqlite:////tmp/x.db"  # noqa: S108
    url = load_settings({**GOOD, "DATABASE_URL": "postgresql://u:p@h/db", "DATABASE_PATH": "/tmp/x.db"})  # noqa: S108
    assert url.uses_postgres


def test_the_webhook_secret_is_read_under_either_name() -> None:
    assert load_settings({**GOOD, "WEBHOOK_SECRET": "whsec_a"}).webhook_secret == "whsec_a"
    assert load_settings({**GOOD, "SENT_DM_WEBHOOK_SECRET": "whsec_b"}).webhook_secret == "whsec_b"
    both = load_settings({**GOOD, "WEBHOOK_SECRET": "whsec_a", "SENT_DM_WEBHOOK_SECRET": "whsec_b"})
    assert both.webhook_secret == "whsec_a"


@pytest.mark.parametrize(
    ("value", "hops"), [("", 0), ("false", 0), ("0", 0), ("true", 1), ("2", 2), ("yes", 1), ("weird", 1)]
)
def test_trust_proxy_counts_hops(value: str, hops: int) -> None:
    assert load_settings({**GOOD, "TRUST_PROXY": value}).proxy_hops == hops


def test_warnings_never_contain_a_secret() -> None:
    settings = load_settings({**GOOD, "SENT_DM_API_KEY": "sk_test_abcdef123456"})
    text = " ".join(settings.startup_warnings())
    assert "sk_test_abcdef123456" not in text
    assert "a long enough password" not in text
    assert "WEBHOOK_SECRET" in text


def test_a_session_secret_is_required_unless_the_host_is_loopback() -> None:
    found = problems({"ADMIN_PASSWORD": "a long enough password"})
    assert [item.split(":")[0] for item in found] == ["SESSION_SECRET"]
    assert "HOST" in found[0]
    assert problems({"ADMIN_PASSWORD": "a long enough password", "HOST": "0.0.0.0"})[0].startswith(  # noqa: S104
        "SESSION_SECRET"
    )
    local = load_settings({"HOST": "127.0.0.1"})
    assert local.session_secret == ""
    assert local.signing_secret == ""


def test_the_signing_key_is_the_session_secret_and_never_the_admin_password() -> None:
    settings = load_settings({**GOOD, "SESSION_SECRET": "x" * 32})
    assert settings.signing_secret == "x" * 32
    assert GOOD["ADMIN_PASSWORD"] not in settings.signing_secret
    assert load_settings({"ADMIN_PASSWORD": "a long enough password", "HOST": "::1"}).signing_secret == ""


SECRETS = {
    "SENT_DM_API_KEY": "sk_live_very_secret_key_1",
    "WEBHOOK_SECRET": "whsec_very_secret_value_2",
    "ADMIN_PASSWORD": "very secret password 3",
    "SESSION_SECRET": "very-secret-session-value-4",
    "CRON_SECRET": "very-secret-cron-value-5",
    "DATABASE_URL": "postgresql://app:very-secret-db-password-6@db.example.com/support",
}


def test_secrets_never_appear_in_repr_str_or_a_validation_error() -> None:
    settings = load_settings({**GOOD, **SECRETS})
    shown = repr(settings) + str(settings)
    for value in SECRETS.values():
        assert value not in shown
    with pytest.raises(ValidationError) as caught:
        Settings.model_validate(
            {**{key.lower(): value for key, value in SECRETS.items()}, "business_timezone": "Nope/Nope"}
        )
    for value in SECRETS.values():
        assert value not in str(caught.value)
    with pytest.raises(ValidationError) as short:
        Settings.model_validate({"admin_password": "tiny pw", "session_secret": "s" * 32})
    assert "tiny pw" not in str(short.value)


def test_a_config_error_never_repeats_a_secret_value() -> None:
    found = problems(
        {
            **SECRETS,
            "SESSION_SECRET": "tiny",
            "ADMIN_PASSWORD": "tiny pw",
            "DATABASE_URL": "mysql://u:very-secret-db-password-6@h/db",
        }
    )
    text = " ".join(found)
    assert "tiny" not in text
    assert "very-secret-db-password-6" not in text


def test_the_new_caps_and_the_country_list_have_safe_defaults() -> None:
    settings = load_settings(GOOD)
    assert settings.max_bot_replies_per_hour == 300
    assert settings.max_bot_replies_per_day == 2000
    assert settings.bot_replies_per_contact_per_day == 60
    assert settings.max_inbound_per_contact_per_hour == 200
    assert settings.retention_days == 0
    assert settings.country_codes == ("+1",)
    assert settings.allows_number("+14155550101") is True
    assert settings.allows_number("+442079460958") is False


@pytest.mark.parametrize(
    ("value", "codes"), [("+1,+44", ("+1", "+44")), ("1, 44 ,+353", ("+1", "+44", "+353")), (" +1 ", ("+1",))]
)
def test_the_country_list_is_normalized(value: str, codes: tuple[str, ...]) -> None:
    settings = load_settings({**GOOD, "ALLOWED_COUNTRY_CODES": value})
    assert settings.country_codes == codes
    assert settings.allows_number("+442079460958") is ("+44" in codes)


@pytest.mark.parametrize("value", ["+0", "usa", "+12345", "+1,,x"])
def test_a_bad_country_code_names_its_variable(value: str) -> None:
    assert [item.split(":")[0] for item in problems({**GOOD, "ALLOWED_COUNTRY_CODES": value})] == [
        "ALLOWED_COUNTRY_CODES"
    ]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_BOT_REPLIES_PER_HOUR", "0"),
        ("MAX_BOT_REPLIES_PER_DAY", "x"),
        ("BOT_REPLIES_PER_CONTACT_PER_DAY", "0"),
        ("MAX_INBOUND_PER_CONTACT_PER_HOUR", "0"),
        ("RETENTION_DAYS", "-5"),
    ],
)
def test_the_new_limits_are_validated(name: str, value: str) -> None:
    assert [item.split(":")[0] for item in problems({**GOOD, name: value})] == [name]


def test_the_organization_account_id_is_optional_and_trimmed() -> None:
    assert load_settings(GOOD).sent_account_id == ""
    assert load_settings({**GOOD, "SENT_ACCOUNT_ID": "  acct_x  "}).sent_account_id == "acct_x"

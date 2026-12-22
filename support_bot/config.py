"""Settings read from the environment, checked once at startup. Every problem names the variable to fix."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values
from pydantic import Field, ValidationError, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

MIN_ADMIN_LENGTH = 10
MIN_SESSION_SECRET_LENGTH = 16
MAX_STAFF_NAME_LENGTH = 60
DEFAULT_DATABASE_PATH = "data/support.db"
COUNTRY_CODE = re.compile(r"\+?[1-9][0-9]{0,3}")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
QUIET_HOURS_PATTERN = re.compile(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})")
OFF_WORDS = frozenset({"off", "none", "never"})
REPO_ROOT = Path(__file__).resolve().parent.parent

# Variables accepted under a second name, first match wins. The field name in upper case is always tried first.
ENV_ALIASES: dict[str, tuple[str, ...]] = {
    "webhook_secret": ("SENT_DM_WEBHOOK_SECRET",),
    "postgres_url": ("POSTGRES_URL",),
}


class ConfigError(Exception):
    """The environment holds a value the app cannot start with. The message names each variable."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("Invalid configuration:\n" + "\n".join(f"  {problem}" for problem in problems))
        self.problems = problems


def normalize_database_url(url: str) -> str:
    url = url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    return url


def parse_quiet_hours(value: str) -> tuple[time, time] | None:
    """Parse `21:00-08:00` into a start and an end. `off` returns None. Raises ValueError on anything else."""
    text = value.strip().lower()
    if text in OFF_WORDS:
        return None
    match = QUIET_HOURS_PATTERN.fullmatch(text)
    if match is None:
        raise ValueError("use the form HH:MM-HH:MM, for example 21:00-08:00, or off")
    start_hour, start_minute, end_hour, end_minute = (int(part) for part in match.groups())
    if start_hour > 23 or end_hour > 23 or start_minute > 59 or end_minute > 59:
        raise ValueError("hours must be 0 to 23 and minutes 0 to 59")
    start, end = time(start_hour, start_minute), time(end_hour, end_minute)
    return None if start == end else (start, end)


class Settings(BaseSettings):
    """Built from keyword arguments only. `load_settings` reads the environment and passes the values in."""

    model_config = SettingsConfigDict(extra="forbid", frozen=True, validate_default=True, hide_input_in_errors=True)

    # Secrets use repr=False so they never appear in repr(), str() or a log line. Errors hide their input values too.
    sent_dm_api_key: str = Field(default="", repr=False)
    webhook_secret: str = Field(default="", repr=False)
    sent_sandbox: bool = False
    sent_base_url: str = ""
    #: The organization's own Sent account id. Empty reads it from Sent. See `SentMessenger`.
    sent_account_id: str = ""

    business_name: str = "Harbor Coffee Roasters"
    business_timezone: str = "America/New_York"
    quiet_hours: str = "21:00-08:00"
    support_hours: str = "Monday to Friday, 9am to 5pm Eastern"
    knowledge_file: str = "knowledge/harbor.yaml"
    follow_up_template: str = "support_follow_up"

    database_url: str = Field(default="", repr=False)
    postgres_url: str = Field(default="", repr=False)
    database_path: str = DEFAULT_DATABASE_PATH

    host: str = ""
    admin_password: str = Field(default="", repr=False)
    session_secret: str = Field(default="", repr=False)
    trust_proxy: str = ""

    bot_replies_per_contact_per_hour: int = Field(default=20, ge=1, le=1000)
    staff_sends_per_minute: int = Field(default=20, ge=1, le=1000)
    max_message_chars: int = Field(default=1000, ge=20, le=1600)
    handoff_after_misses: int = Field(default=2, ge=1, le=10)
    refund_handoff_cents: int = Field(default=5000, ge=0)
    bot_replies_per_contact_per_day: int = Field(default=60, ge=1, le=10000)
    max_bot_replies_per_hour: int = Field(default=300, ge=1, le=1_000_000)
    max_bot_replies_per_day: int = Field(default=2000, ge=1, le=10_000_000)
    max_inbound_per_contact_per_hour: int = Field(default=200, ge=1, le=100_000)
    allowed_country_codes: str = "+1"
    #: Days to keep thread events of closed threads. 0 keeps everything. Messages are never removed by retention.
    retention_days: int = Field(default=0, ge=0, le=3650)

    public_base_url: str = ""
    vercel: str = ""
    cron_secret: str = Field(default="", repr=False)
    staff_name: str = ""
    port: int = Field(default=8080, ge=1, le=65535)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)

    @field_validator("business_name", "support_hours", "follow_up_template", "knowledge_file")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value

    @field_validator("business_timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"{value!r} is not a time zone name such as America/New_York") from exc
        return value

    @field_validator("quiet_hours")
    @classmethod
    def _quiet_hours_form(cls, value: str) -> str:
        parse_quiet_hours(value)
        return value

    @field_validator("database_url", "postgres_url")
    @classmethod
    def _database_scheme(cls, value: str) -> str:
        value = value.strip()
        if value and not normalize_database_url(value).startswith(("postgresql+psycopg://", "sqlite:")):
            raise ValueError("must start with postgresql:// or sqlite:///")
        return value

    @field_validator("admin_password")
    @classmethod
    def _admin_password(cls, value: str, info: ValidationInfo) -> str:
        loopback = str(info.data.get("host", "")).strip().lower() in LOOPBACK_HOSTS
        if not loopback and len(value) < MIN_ADMIN_LENGTH:
            raise ValueError(
                f"must be at least {MIN_ADMIN_LENGTH} characters unless HOST is a loopback address such as 127.0.0.1"
            )
        return value

    @field_validator("session_secret")
    @classmethod
    def _session_secret(cls, value: str, info: ValidationInfo) -> str:
        loopback = str(info.data.get("host", "")).strip().lower() in LOOPBACK_HOSTS
        if not value and not loopback:
            raise ValueError(
                f"must be set to a random string of at least {MIN_SESSION_SECRET_LENGTH} characters "
                "unless HOST is a loopback address such as 127.0.0.1"
            )
        if value and len(value) < MIN_SESSION_SECRET_LENGTH:
            raise ValueError(f"must be at least {MIN_SESSION_SECRET_LENGTH} characters when set")
        return value

    @field_validator("allowed_country_codes")
    @classmethod
    def _country_codes(cls, value: str) -> str:
        codes = [part.strip() for part in value.split(",") if part.strip()]
        if not codes:
            raise ValueError("must list at least one calling code, for example +1")
        for code in codes:
            if not COUNTRY_CODE.fullmatch(code):
                raise ValueError(f"{code!r} is not a calling code such as +1 or +44")
        return ",".join(code if code.startswith("+") else "+" + code for code in codes)

    @field_validator("public_base_url")
    @classmethod
    def _public_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value and not value.startswith(("http://", "https://")):
            raise ValueError("must be empty or start with http:// or https://")
        return value

    @field_validator("staff_name")
    @classmethod
    def _staff_name(cls, value: str) -> str:
        value = value.strip()
        if len(value) > MAX_STAFF_NAME_LENGTH:
            raise ValueError(f"must be at most {MAX_STAFF_NAME_LENGTH} characters")
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.business_timezone)

    @property
    def quiet_window(self) -> tuple[time, time] | None:
        return parse_quiet_hours(self.quiet_hours)

    @property
    def resolved_database_url(self) -> str:
        explicit = self.database_url.strip() or self.postgres_url.strip()
        if explicit:
            return normalize_database_url(explicit)
        return f"sqlite:///{self.database_path}"

    @property
    def uses_postgres(self) -> bool:
        return self.resolved_database_url.startswith("postgresql")

    @property
    def knowledge_path(self) -> Path:
        path = Path(self.knowledge_file).expanduser()
        if path.is_absolute() or path.exists():
            return path
        return REPO_ROOT / path

    @property
    def proxy_hops(self) -> int:
        value = self.trust_proxy.strip().lower()
        if value in {"", "false", "0", "no", "off"}:
            return 0
        if value in {"true", "yes", "on"}:
            return 1
        return int(value) if value.isascii() and value.isdigit() else 1

    @property
    def signing_secret(self) -> str:
        """The key that signs console sessions: SESSION_SECRET and nothing else. It is empty only on a loopback host."""
        return self.session_secret

    @property
    def country_codes(self) -> tuple[str, ...]:
        return tuple(self.allowed_country_codes.split(","))

    def allows_number(self, phone: str) -> bool:
        """True when `phone` starts with one of ALLOWED_COUNTRY_CODES."""
        return phone.startswith(self.country_codes)

    def startup_warnings(self) -> list[str]:
        warnings: list[str] = []
        if not self.sent_dm_api_key:
            warnings.append("SENT_DM_API_KEY is not set. Threads are stored but no text can be sent.")
        if not self.webhook_secret:
            warnings.append("WEBHOOK_SECRET is not set. Inbound texts and delivery updates are rejected.")
        if not self.admin_password:
            warnings.append("ADMIN_PASSWORD is not set. Anyone who can open the console can read threads and reply.")
        if not self.session_secret:
            warnings.append("SESSION_SECRET is not set. Console sessions last only until the app restarts.")
        if self.sent_sandbox:
            warnings.append("SENT_SANDBOX is true. Requests are validated but nothing is delivered.")
        if not self.uses_postgres and self.proxy_hops:
            warnings.append("TRUST_PROXY is set while the database is a local SQLite file. Check the deployment.")
        return warnings


def _collect(env: Mapping[str, str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for name in Settings.model_fields:
        for variable in (name.upper(), *ENV_ALIASES.get(name, ())):
            raw = env.get(variable)
            if raw is not None and raw.strip() != "":
                values[name] = raw.strip()
                break
    return values


def _problem(error: Any) -> str:
    location = error.get("loc") or ()
    variable = str(location[0]).upper() if location else "SETTINGS"
    message = str(error.get("msg", "is invalid")).removeprefix("Value error, ")
    return f"{variable}: {message}"


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Read settings from `env`. Without one, the process environment applies over a `.env` file in the cwd."""
    if env is None:
        file_values = {key: value for key, value in dotenv_values(".env").items() if value is not None}
        env = {**file_values, **os.environ}
    try:
        return Settings.model_validate(_collect(env))
    except ValidationError as exc:
        raise ConfigError([_problem(error) for error in exc.errors()]) from None

"""What is ready and what is not, each with a hint to fix it. Nothing calls Sent when the API key is missing."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from urllib.parse import urlsplit

from .config import LOOPBACK_HOSTS, Settings
from .knowledge import KnowledgeError, load_knowledge
from .messenger_types import ErrorKind, MessengerError
from .sentclient import INHERITABLE_DETAIL, INHERITABLE_FIX, Channels, WebhookInfo, profile_events_missing
from .state import AppState
from .verify import sign

CheckStatus = Literal["ok", "warn", "fail", "skipped"]
WEBHOOK_PATH = "/webhooks/sent"
MIN_PASSWORD_LENGTH = 12
MIN_PASSWORD_VARIETY = 5
WEAK_PASSWORDS = frozenset({"password1234", "123456789012", "administrator", "changemechangeme", "letmeinletmein"})

SENT_FIXES: dict[ErrorKind, str] = {
    "auth": "Check SENT_DM_API_KEY. A key comes from API keys in the Sent dashboard.",
    "rate_limit": "Wait a minute and check again.",
    "rejected": "Check the setting named above and check again.",
    "opted_out": "",
    "window_closed": "",
    "template_missing": "Create and approve the follow up template, then check again.",
    "unavailable": "Check the network and SENT_BASE_URL, then check again.",
    "unknown": "Check again. If it repeats, look at the Sent dashboard.",
}


class SentAccount(Protocol):
    """The four account reads readiness needs. `sentclient.SentAdmin` provides them."""

    def template_statuses(self) -> dict[str, str]: ...

    def list_webhooks(self) -> list[WebhookInfo]: ...

    def channels(self) -> Channels: ...

    def profile_count(self) -> int: ...


@dataclass(frozen=True)
class Check:
    id: str
    label: str
    status: CheckStatus
    detail: str
    fix: str | None = None


@dataclass(frozen=True)
class Readiness:
    status: Literal["ok", "warn", "fail"]
    checks: list[Check]
    checked_at: datetime


def _secret_usable(secret: str) -> bool:
    try:
        sign(secret, "check", 0, b"")
    except ValueError:
        return False
    return True


def _sent_failure(check_id: str, label: str, error: MessengerError) -> Check:
    return Check(check_id, label, "fail", str(error), SENT_FIXES[error.kind] or None)


def check_api_key(settings: Settings) -> Check:
    if settings.sent_dm_api_key:
        return Check("api_key", "Sent API key", "ok", "SENT_DM_API_KEY is set.")
    return Check(
        "api_key",
        "Sent API key",
        "fail",
        "SENT_DM_API_KEY is not set, so no text can be sent.",
        "Create an API key in the Sent dashboard and set SENT_DM_API_KEY.",
    )


def check_webhook_secret(settings: Settings) -> Check:
    if not settings.webhook_secret:
        return Check(
            "webhook_secret",
            "Webhook secret",
            "fail",
            "WEBHOOK_SECRET is not set, so every inbound text is rejected.",
            "Run `python -m support_bot.cli webhook register https://your-address` or copy the signing secret "
            "Sent showed when the webhook was created.",
        )
    if not _secret_usable(settings.webhook_secret):
        return Check(
            "webhook_secret",
            "Webhook secret",
            "fail",
            "WEBHOOK_SECRET is not a whsec_ value, so every inbound text is rejected.",
            "Copy the signing secret exactly as Sent shows it.",
        )
    return Check("webhook_secret", "Webhook secret", "ok", "WEBHOOK_SECRET is set.")


def check_webhook(settings: Settings, account: SentAccount | None, public_base_url: str) -> Check:
    label = "Webhook registered"
    if account is None:
        return Check("webhook", label, "skipped", "Needs the API key.")
    try:
        hooks = [
            hook
            for hook in account.list_webhooks()
            if hook.active
            and hook.endpoint_url.endswith(WEBHOOK_PATH)
            and (not hook.event_types or "message" in hook.event_types)
        ]
    except MessengerError as error:
        return _sent_failure("webhook", label, error)
    expected = public_base_url.rstrip("/") + WEBHOOK_PATH if public_base_url else ""
    if not hooks:
        return Check(
            "webhook",
            label,
            "fail",
            f"No active webhook for message events ends with {WEBHOOK_PATH}.",
            "Run `python -m support_bot.cli webhook register https://your-address`.",
        )
    if expected and all(hook.endpoint_url != expected for hook in hooks):
        return Check(
            "webhook",
            label,
            "warn",
            f"A webhook exists at {hooks[0].endpoint_url}, which is not this app's address {expected}.",
            "Register this app's address, or set PUBLIC_BASE_URL to the address the webhook points at.",
        )
    try:
        profiles = account.profile_count()
    except MessengerError:
        profiles = 0  # not knowing the count must not turn a working webhook into a warning
    if profile_events_missing(hooks, profiles):
        return Check("webhook", label, "warn", INHERITABLE_DETAIL.format(count=profiles), INHERITABLE_FIX)
    return Check("webhook", label, "ok", f"Registered at {hooks[0].endpoint_url}.")


def check_template(settings: Settings, account: SentAccount | None) -> Check:
    label = "Follow up template"
    name = settings.follow_up_template
    if account is None:
        return Check("template", label, "skipped", "Needs the API key.")
    try:
        status = account.template_statuses().get(name)
    except MessengerError as error:
        return _sent_failure("template", label, error)
    if status == "APPROVED":
        return Check("template", label, "ok", f"The template {name} is approved.")
    if status is None:
        return Check(
            "template",
            label,
            "fail",
            f"The template {name} does not exist on the Sent account, so a closed WhatsApp window cannot be reopened.",
            "Run `python -m support_bot.cli templates`, then wait for the review to finish.",
        )
    return Check(
        "template",
        label,
        "warn" if status == "PENDING" else "fail",
        f"The template {name} is {status.lower()}.",
        "Wait for the review to finish." if status == "PENDING" else "Open the template in the Sent dashboard.",
    )


def check_number(account: SentAccount | None) -> Check:
    label = "Number that receives texts"
    if account is None:
        return Check("number", label, "skipped", "Needs the API key.")
    try:
        channels = account.channels()
    except MessengerError as error:
        return _sent_failure("number", label, error)
    receiving = [m for m in channels.sms if m.status == "ACTIVE" and m.number_type != "ALPHANUMERIC"]
    if receiving:
        countries = ", ".join(sorted({m.country for m in receiving}))
        return Check("number", label, "ok", f"SMS can receive in {countries}.")
    if channels.whatsapp.status == "ACTIVE":
        return Check("number", label, "ok", "WhatsApp can receive.")
    return Check(
        "number",
        label,
        "fail",
        "No active number can receive texts. An alphanumeric sender ID cannot.",
        "Add a long code or toll free number, or connect WhatsApp, under Channels in the Sent dashboard.",
    )


def check_database(state: AppState) -> Check:
    kind = "Postgres" if state.settings.uses_postgres else "SQLite"
    if not state.db.ping():
        return Check(
            "database",
            "Database",
            "fail",
            f"The {kind} database cannot be reached.",
            "Set DATABASE_URL (or DATABASE_PATH for SQLite) to a database the app can reach and write to.",
        )
    if state.settings.uses_postgres:
        return Check("database", "Database", "ok", "Postgres is reachable.")
    return Check(
        "database",
        "Database",
        "ok",
        "SQLite is reachable. It fits one machine. Use Postgres to run several instances or on Vercel.",
    )


def check_knowledge(settings: Settings) -> Check:
    label = "Knowledge file"
    try:
        knowledge = load_knowledge(settings.knowledge_path, max_chars=settings.max_message_chars)
    except KnowledgeError as error:
        shown = "; ".join(error.problems[:3])
        return Check(
            "knowledge",
            label,
            "fail",
            f"{settings.knowledge_file} has problems: {shown}.",
            "Correct the file, or set KNOWLEDGE_FILE to another one, then restart the app.",
        )
    return Check(
        "knowledge",
        label,
        "ok",
        f"{settings.knowledge_file} is valid with {len(knowledge.intent_ids())} answers.",
    )


def check_admin_password(settings: Settings) -> Check:
    label = "Console password"
    password = settings.admin_password
    if not password:
        return Check(
            "admin_password",
            label,
            "fail",
            "ADMIN_PASSWORD is not set. Anyone who can open the console can read threads and reply.",
            f"Set ADMIN_PASSWORD to a passphrase of {MIN_PASSWORD_LENGTH} or more characters.",
        )
    weak = (
        len(password) < MIN_PASSWORD_LENGTH
        or len(set(password)) < MIN_PASSWORD_VARIETY
        or password.lower() in WEAK_PASSWORDS
    )
    if weak:
        return Check(
            "admin_password",
            label,
            "warn",
            "ADMIN_PASSWORD is short or easy to guess.",
            f"Use a passphrase of {MIN_PASSWORD_LENGTH} or more characters with a mix of words or symbols.",
        )
    if not settings.session_secret:
        return Check(
            "admin_password",
            label,
            "ok",
            "ADMIN_PASSWORD is strong. SESSION_SECRET is not set, so sessions end whenever the app restarts.",
        )
    return Check("admin_password", label, "ok", "ADMIN_PASSWORD is strong and sessions have their own secret.")


def check_public_address(public_base_url: str) -> Check:
    label = "Public address"
    if not public_base_url:
        return Check(
            "public_address",
            label,
            "warn",
            "PUBLIC_BASE_URL is not set, so the webhook address cannot be compared.",
            "Set PUBLIC_BASE_URL to the https address that reaches this app, such as https://support.example.com.",
        )
    parts = urlsplit(public_base_url)
    if parts.scheme != "https" and (parts.hostname or "") not in LOOPBACK_HOSTS:
        return Check(
            "public_address",
            label,
            "warn",
            f"{public_base_url} is not https. Sent delivers webhooks to https addresses.",
            "Put the app behind https and set PUBLIC_BASE_URL to that address.",
        )
    if (parts.hostname or "") in LOOPBACK_HOSTS:
        return Check(
            "public_address",
            label,
            "warn",
            f"{public_base_url} is a local address, which Sent cannot reach.",
            "Use a tunnel or a deployed address for the webhook, and set PUBLIC_BASE_URL to it.",
        )
    return Check("public_address", label, "ok", f"{public_base_url} is the public address.")


def check_quiet_hours(settings: Settings) -> Check:
    label = "Quiet hours"
    window = settings.quiet_window
    if window is None:
        return Check(
            "quiet_hours",
            label,
            "warn",
            "Quiet hours are off, so staff texts can go out at any hour.",
            "Set QUIET_HOURS, for example 21:00-08:00, to hold SMS replies overnight.",
        )
    start, end = window
    return Check(
        "quiet_hours",
        label,
        "ok",
        f"SMS replies wait between {start:%H:%M} and {end:%H:%M} {settings.business_timezone}.",
    )


def check_sandbox(settings: Settings) -> Check | None:
    if not settings.sent_sandbox:
        return None
    return Check(
        "sandbox",
        "Sandbox mode",
        "warn",
        "SENT_SANDBOX is true. Sent validates requests and delivers nothing.",
        "Set SENT_SANDBOX=false to send real texts.",
    )


def build_readiness(
    state: AppState,
    account: SentAccount | None,
    public_base_url: str = "",
    now: Callable[[], datetime] | None = None,
) -> Readiness:
    """Run every check. With no `account` (no API key) the checks that need Sent are skipped, not attempted."""
    settings = state.settings
    api_key = check_api_key(settings)
    reachable = account if settings.sent_dm_api_key else None
    checks = [
        api_key,
        check_webhook_secret(settings),
        check_webhook(settings, reachable, public_base_url),
        check_template(settings, reachable),
        check_number(reachable),
        check_database(state),
        check_knowledge(settings),
        check_admin_password(settings),
        check_public_address(public_base_url),
        check_quiet_hours(settings),
    ]
    sandbox = check_sandbox(settings)
    if sandbox is not None:
        checks.append(sandbox)
    if settings.vercel and not settings.cron_secret.strip():
        checks.append(
            Check(
                "vercel_cron",
                "Vercel cron",
                "warn",
                "CRON_SECRET is missing, so the scheduled job cannot release held replies.",
                "Set CRON_SECRET in the Vercel project and redeploy.",
            )
        )
    statuses = {check.status for check in checks}
    overall: Literal["ok", "warn", "fail"] = "fail" if "fail" in statuses else "warn" if "warn" in statuses else "ok"
    return Readiness(overall, checks, (now or state.clock)())

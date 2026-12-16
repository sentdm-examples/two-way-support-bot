"""Setup and checks for the Sent account. Run it as `python -m support_bot.cli <command>`.

Commands:
  templates [--check]                  create the templates in templates/*.json once, submit them, report status
  webhook register <https address>     register the webhook and save its signing secret in .env
                                       (--inheritable also receives the events of sender profiles)
  webhook test                         ask Sent to deliver a test event to the registered webhook
  number list                          the numbers the account sends and receives on
  doctor                               check key, account, templates, webhook, number, database and settings
  simulate --from <number> --text <t>  post a signed inbound message to a running local app, for the demo
  orders import <file.json|file.csv>   load orders into the database, all rows or none (upsert by order number)
  orders list                          show the orders, with masked numbers
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import text

from .config import ConfigError, Settings, load_settings
from .db import Database, make_engine
from .knowledge import KnowledgeError, load_knowledge
from .messenger_types import ErrorKind, MessengerError
from .orderimport import OrderFileError, list_orders, read_rows, upsert_orders, validate_rows
from .phone import mask_phone
from .sentclient import (
    INHERITABLE_DETAIL,
    INHERITABLE_FIX,
    AccountInfo,
    SentAdmin,
    TemplateFile,
    TemplateInfo,
    WebhookInfo,
    profile_events_missing,
)
from .verify import encode_event, inbound_event, sign, signed_headers

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = Path(".env")
WEBHOOK_PATH = "/webhooks/sent"
WEBHOOK_NAME = "Support bot"
WEBHOOK_EVENTS = ["message", "contact"]
DEFAULT_APP_URL = "http://127.0.0.1:8080"
OK_TEMPLATE_STATES = frozenset({"APPROVED", "PENDING"})
FIXES: dict[ErrorKind, str] = {
    "auth": "Check SENT_DM_API_KEY. A key comes from API keys in the Sent dashboard, and setup must be finished.",
    "rate_limit": "Wait a minute and run the command again.",
    "rejected": "Read the message above, correct the input and run the command again.",
    "opted_out": "",
    "window_closed": "",
    "template_missing": "Run `python -m support_bot.cli templates`, then wait for the review to finish.",
    "unavailable": "Check the network and SENT_BASE_URL, then run the command again. The command is safe to repeat.",
    "unknown": "Run the command again. If it repeats, read the message above.",
}


def templates_dir() -> Path:
    override = os.environ.get("TEMPLATES_DIR", "").strip()
    return Path(override) if override else REPO_ROOT / "templates"


def load_template_files(directory: Path) -> list[TemplateFile]:
    files: list[TemplateFile] = []
    for path in sorted(directory.glob("*.json")):
        try:
            files.append(TemplateFile.from_json(json.loads(path.read_text(encoding="utf-8"))))
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{path.name} is not a template file: {type(exc).__name__} {exc}") from None
    return files


def set_env_value(key: str, value: str, path: Path = ENV_FILE) -> None:
    """Writes `KEY=value` into the env file, replacing a line for the same key. The file is private to the user."""
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    line = f"{key}={value}"
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
    if pattern.search(current):
        updated = pattern.sub(lambda _match: line, current, count=1)
    else:
        separator = "" if not current or current.endswith("\n") else "\n"
        updated = f"{current}{separator}{line}\n"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(updated)
    path.chmod(0o600)


def webhook_endpoint(address: str) -> str:
    base = address.strip().rstrip("/")
    return base if base.endswith(WEBHOOK_PATH) else base + WEBHOOK_PATH


def _loopback(host: str | None) -> bool:
    return host in {"127.0.0.1", "localhost", "::1"}


def _fail(error: MessengerError) -> None:
    print(str(error), file=sys.stderr)
    fix = FIXES[error.kind]
    if fix:
        print(f"Fix: {fix}", file=sys.stderr)


def make_admin(settings: Settings) -> SentAdmin:
    return SentAdmin(settings.sent_dm_api_key, sandbox=settings.sent_sandbox, base_url=settings.sent_base_url)


# ---------------------------------------------------------------------------------------------
# templates


def _usable(found: list[TemplateInfo]) -> TemplateInfo | None:
    """The template to keep when several share a name: approved, then pending, then draft, then anything."""
    for status in ("APPROVED", "PENDING", "DRAFT"):
        for template in found:
            if template.status == status:
                return template
    return found[0] if found else None


def run_templates(settings: Settings, admin: SentAdmin, *, check: bool) -> int:
    directory = templates_dir()
    files = load_template_files(directory) if directory.is_dir() else []
    if not files:
        print(f"No template files in {directory}.", file=sys.stderr)
        return 1
    if check or settings.sent_sandbox:
        for template in files:
            admin.validate_template(template)
            print(f"{template.name}: valid. Sent checked it in sandbox mode and created nothing.")
        return 0
    code = 0
    for template in files:
        found = admin.list_templates(template.name)
        current = _usable(found)
        notes: list[str] = []
        if len(found) > 1:
            notes.append(f"{len(found)} templates share this name, using {current.id if current else ''}")
        if current is None:
            current = admin.create_template(template, idempotency_key=_template_key(template))
            notes.append("created")
        if current.status == "DRAFT":
            current = admin.submit_template(current.id, template)
            notes.append("submitted for review")
        if not notes:
            notes.append("already exists")
        print(f"{template.name}: {', '.join(notes)}, status {current.status or 'unknown'}")
        if current.status not in OK_TEMPLATE_STATES:
            code = 1
            print(f"  Fix: {_template_fix(current.status)}")
        elif current.status == "PENDING":
            print("  Waiting for review. Texts that use this template are blocked until it is APPROVED.")
    if settings.follow_up_template not in {template.name for template in files}:
        print(f"Note: FOLLOW_UP_TEMPLATE is {settings.follow_up_template}, which has no file in {directory.name}/.")
    return code


def _template_key(template: TemplateFile) -> str:
    digest = hashlib.sha256(
        json.dumps([template.definition, template.category, template.language], sort_keys=True).encode()
    )
    return f"support-bot-template-{template.name}-{digest.hexdigest()[:16]}"


def _template_fix(status: str) -> str:
    if status == "REJECTED":
        return (
            "Sent rejected the template. Change its wording in templates/, delete the rejected one in the "
            "dashboard and run templates again."
        )
    return f"The template is {status or 'in an unknown state'}. Open it in the Sent dashboard and read the reason."


# ---------------------------------------------------------------------------------------------
# webhook


def _find_webhooks(admin: SentAdmin, endpoint: str | None = None) -> list[WebhookInfo]:
    found = []
    for hook in admin.list_webhooks():
        if not hook.active:
            continue
        matches = hook.endpoint_url == endpoint if endpoint else hook.endpoint_url.endswith(WEBHOOK_PATH)
        if matches:
            found.append(hook)
    return found


def run_webhook_register(admin: SentAdmin, address: str, env_file: Path, *, inheritable: bool = False) -> int:
    parts = urlsplit(address)
    if parts.scheme != "https" and not (parts.scheme == "http" and _loopback(parts.hostname)):
        print("The webhook address must start with https://", file=sys.stderr)
        return 1
    endpoint = webhook_endpoint(address)
    existing = _find_webhooks(admin, endpoint)
    if existing:
        print(f"Already registered: {endpoint} (id {existing[0].id}).")
        if inheritable and not existing[0].inheritable:
            admin.set_webhook_inheritable(existing[0], True)
            print("Turned on inheritance, so the events of the organization's sender profiles reach this webhook.")
        elif inheritable:
            print("It already receives the events of the organization's sender profiles.")
        print(
            "Sent shows the signing secret only when it creates a webhook. Keep the WEBHOOK_SECRET saved at that time."
        )
        return 0
    # The key follows the request, so a repeat with another setting is not answered from the first request's record.
    key = (
        "support-bot-webhook-"
        + hashlib.sha256((endpoint + ("|inheritable" if inheritable else "")).encode()).hexdigest()[:24]
    )
    try:
        hook, secret = admin.create_webhook(
            WEBHOOK_NAME, endpoint, WEBHOOK_EVENTS, idempotency_key=key, inheritable=inheritable
        )
    except MessengerError as error:
        if not error.ambiguous:
            raise
        hook, secret = admin.create_webhook(
            WEBHOOK_NAME, endpoint, WEBHOOK_EVENTS, idempotency_key=key, inheritable=inheritable
        )
    set_env_value("WEBHOOK_SECRET", secret, env_file)
    print(f"Webhook registered: {hook.endpoint_url}")
    if inheritable:
        print("It also receives the events of the organization's sender profiles.")
    print(f"The signing secret was saved to {env_file} as WEBHOOK_SECRET. Restart the app to load it.")
    return 0


def run_webhook_test(admin: SentAdmin) -> int:
    hooks = _find_webhooks(admin)
    if not hooks:
        print("No active webhook ends with " + WEBHOOK_PATH + ".", file=sys.stderr)
        print("Fix: python -m support_bot.cli webhook register https://your-address", file=sys.stderr)
        return 1
    success, message = admin.test_webhook(hooks[0].id, "message.received")
    print(f"Test delivery to {hooks[0].endpoint_url}: {'delivered' if success else 'failed'}. {message}".strip())
    if not success:
        print(
            "Fix: confirm the app is running at that address and WEBHOOK_SECRET matches the registered webhook.",
            file=sys.stderr,
        )
    return 0 if success else 1


# ---------------------------------------------------------------------------------------------
# number


def run_number_list(admin: SentAdmin) -> int:
    numbers = admin.numbers()
    if not numbers:
        print("No sending number is set up on this account.", file=sys.stderr)
        print("Fix: add an SMS number or connect WhatsApp under Channels in the Sent dashboard.", file=sys.stderr)
        return 1
    for item in numbers:
        number = mask_phone(item.number) if item.number.startswith("+") else item.number
        print(f"{item.channel:<9}{number:<16}{item.status}")
    return 0


# ---------------------------------------------------------------------------------------------
# doctor


@dataclass
class Check:
    level: str  # ok, warn or FAIL
    name: str
    detail: str
    fix: str = ""


def _secret_usable(secret: str) -> bool:
    try:
        sign(secret, "check", 0, b"")
    except ValueError:
        return False
    return True


def _check_database(settings: Settings) -> Check:
    url = settings.resolved_database_url
    kind = url.split(":", 1)[0].split("+", 1)[0]
    try:
        engine = make_engine(url)  # creates the folder of a SQLite file, as the app does
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        finally:
            engine.dispose()
    except Exception as exc:
        return Check(
            "FAIL",
            "Database",
            f"could not connect to the {kind} database ({type(exc).__name__})",
            "Set DATABASE_URL (or DATABASE_PATH for SQLite) to a database the app can reach and write to.",
        )
    return Check("ok", "Database", f"{kind} database reachable")


def _check_settings(settings: Settings) -> list[Check]:
    checks: list[Check] = []
    if not settings.knowledge_path.is_file():
        checks.append(
            Check(
                "FAIL",
                "Knowledge file",
                f"{settings.knowledge_file} was not found",
                "Set KNOWLEDGE_FILE to the answers file.",
            )
        )
    ignored = ("SENT_DM_API_KEY", "WEBHOOK_SECRET")
    warnings = [line for line in settings.startup_warnings() if not line.startswith(ignored)]
    for line in warnings:
        checks.append(Check("warn", "Settings", line))
    if not checks:
        checks.append(Check("ok", "Settings", "knowledge file found, no warnings"))
    return checks


def _check_account(admin: SentAdmin) -> tuple[Check, AccountInfo | None]:
    try:
        info = admin.account()
    except MessengerError as error:
        return Check("FAIL", "Account", str(error), FIXES[error.kind]), None
    return Check("ok", "Account", f"connected as {info.name}"), info


def _check_templates(settings: Settings, admin: SentAdmin) -> list[Check]:
    directory = templates_dir()
    names = {template.name for template in load_template_files(directory)} if directory.is_dir() else set()
    names.add(settings.follow_up_template)
    try:
        statuses = admin.template_statuses()
    except MessengerError as error:
        return [Check("FAIL", "Templates", str(error), FIXES[error.kind])]
    checks: list[Check] = []
    for name in sorted(names):
        status = statuses.get(name)
        if status == "APPROVED":
            checks.append(Check("ok", f"Template {name}", "approved"))
        elif status is None:
            checks.append(
                Check(
                    "FAIL",
                    f"Template {name}",
                    "missing",
                    "Run `python -m support_bot.cli templates` to create and submit it.",
                )
            )
        elif status == "PENDING":
            checks.append(
                Check(
                    "FAIL",
                    f"Template {name}",
                    "waiting for review",
                    "Wait for the review to finish, then run doctor again.",
                )
            )
        elif status == "DRAFT":
            checks.append(
                Check(
                    "FAIL",
                    f"Template {name}",
                    "saved but not submitted",
                    "Run `python -m support_bot.cli templates` to submit it.",
                )
            )
        else:
            checks.append(Check("FAIL", f"Template {name}", status.lower(), _template_fix(status)))
    return checks


def _check_webhook(settings: Settings, admin: SentAdmin, profiles: int = 0) -> list[Check]:
    checks: list[Check] = []
    try:
        hooks = [h for h in _find_webhooks(admin) if "message" in h.event_types or not h.event_types]
    except MessengerError as error:
        checks.append(Check("FAIL", "Webhook", str(error), FIXES[error.kind]))
    else:
        if hooks and profile_events_missing(hooks, profiles):
            checks.append(Check("warn", "Webhook", INHERITABLE_DETAIL.format(count=profiles), INHERITABLE_FIX))
        elif hooks:
            checks.append(Check("ok", "Webhook", f"registered at {hooks[0].endpoint_url}"))
        else:
            checks.append(
                Check(
                    "FAIL",
                    "Webhook",
                    f"no active webhook for message events ends with {WEBHOOK_PATH}",
                    "Run `python -m support_bot.cli webhook register https://your-address`.",
                )
            )
    if settings.webhook_secret and _secret_usable(settings.webhook_secret):
        checks.append(Check("ok", "Webhook secret", "WEBHOOK_SECRET is set"))
    elif settings.webhook_secret:
        checks.append(
            Check(
                "FAIL",
                "Webhook secret",
                "WEBHOOK_SECRET is not a whsec_ value",
                "Copy the signing secret Sent showed when the webhook was created.",
            )
        )
    else:
        checks.append(
            Check(
                "FAIL",
                "Webhook secret",
                "WEBHOOK_SECRET is not set, so every inbound text is rejected",
                "Run `python -m support_bot.cli webhook register https://your-address` to save the secret to .env.",
            )
        )
    return checks


def _check_number(admin: SentAdmin) -> Check:
    try:
        channels = admin.channels()
    except MessengerError as error:
        return Check("FAIL", "Number", str(error), FIXES[error.kind])
    receiving = [m for m in channels.sms if m.status == "ACTIVE" and m.number_type != "ALPHANUMERIC"]
    if receiving:
        return Check("ok", "Number", f"SMS can receive in {', '.join(sorted({m.country for m in receiving}))}")
    if channels.whatsapp.status == "ACTIVE":
        return Check("ok", "Number", "WhatsApp can receive")
    return Check(
        "FAIL",
        "Number",
        "no active number can receive texts (an alphanumeric sender ID cannot)",
        "Add a long code or toll free number, or connect WhatsApp, under Channels in the Sent dashboard.",
    )


def run_doctor(settings: Settings, admin: SentAdmin | None) -> int:
    checks: list[Check] = []
    if not settings.sent_dm_api_key or admin is None:
        checks.append(Check("FAIL", "API key", "SENT_DM_API_KEY is not set", "Add SENT_DM_API_KEY to .env."))
    else:
        checks.append(Check("ok", "API key", "set"))
        account, info = _check_account(admin)
        checks.append(account)
        if info is not None:
            checks.extend(_check_templates(settings, admin))
            checks.extend(_check_webhook(settings, admin, info.profile_count))
            checks.append(_check_number(admin))
    checks.append(_check_database(settings))
    checks.extend(_check_settings(settings))
    for check in checks:
        print(f"[{check.level:<4}] {check.name}: {check.detail}")
        if check.level != "ok" and check.fix:
            print(f"       Fix: {check.fix}")
    failed = sum(1 for check in checks if check.level == "FAIL")
    print(f"{failed} check(s) failed." if failed else "All checks passed.")
    return 1 if failed else 0


# ---------------------------------------------------------------------------------------------
# simulate


def run_simulate(settings: Settings, args: argparse.Namespace) -> int:
    if not settings.webhook_secret or not _secret_usable(settings.webhook_secret):
        print("WEBHOOK_SECRET is not set to a whsec_ value, so the app would refuse the request.", file=sys.stderr)
        print(
            "Fix: set WEBHOOK_SECRET in .env to the secret of the registered webhook, then restart the app.",
            file=sys.stderr,
        )
        return 1
    now = int(time.time())
    event = inbound_event(
        message_id=f"sim_{uuid.uuid4().hex}",
        from_phone=args.sender,
        to_phone=args.to,
        text=args.text,
        channel=args.channel,
        now=now,
    )
    body = encode_event(event)
    headers = signed_headers(settings.webhook_secret, body, now=now, legacy=args.legacy_headers)
    url = webhook_endpoint(args.url)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            status = int(response.status)
    except urllib.error.HTTPError as error:
        status = int(error.code)
    except (urllib.error.URLError, OSError) as error:
        print(f"Could not reach {url}: {type(error).__name__}", file=sys.stderr)
        print("Fix: start the app first, for example `uvicorn support_bot.main:app`, or pass --url.", file=sys.stderr)
        return 1
    print(f"Posted a signed {args.channel} message from {mask_phone(args.sender)} to {url}. The app answered {status}.")
    return 0 if 200 <= status < 300 else 1


# ---------------------------------------------------------------------------------------------
# orders


def _open_database(settings: Settings) -> Database | None:
    try:
        return Database(settings.resolved_database_url)
    except Exception as exc:
        print(f"Could not open the database ({type(exc).__name__}).", file=sys.stderr)
        print(
            "Fix: set DATABASE_URL (or DATABASE_PATH for SQLite) to a database the app can reach and write to.",
            file=sys.stderr,
        )
        return None


def run_orders_import(settings: Settings, file: Path) -> int:
    try:
        knowledge = load_knowledge(settings.knowledge_path, max_chars=settings.max_message_chars)
        rows = read_rows(file)
    except (KnowledgeError, OrderFileError) as error:
        print(error, file=sys.stderr)
        return 1
    records, errors = validate_rows(rows, knowledge.order_prefix, knowledge.order_statuses)
    if errors:
        for problem in errors:
            print(f"row {problem.row}: {problem.message}", file=sys.stderr)
        bad = len({problem.row for problem in errors})
        print(f"Nothing was imported. {bad} of {len(rows)} rows have errors.", file=sys.stderr)
        return 1
    database = _open_database(settings)
    if database is None:
        return 1
    try:
        result = upsert_orders(database, records)
    except Exception as exc:
        print(f"The import failed and nothing was written ({type(exc).__name__}).", file=sys.stderr)
        return 1
    finally:
        database.engine.dispose()
    print(f"Imported {len(records)} orders ({result.created} new, {result.updated} updated) from {file.name}.")
    return 0


def run_orders_list(settings: Settings) -> int:
    database = _open_database(settings)
    if database is None:
        return 1
    try:
        orders = list_orders(database)
    finally:
        database.engine.dispose()
    if not orders:
        print("No orders. Load some with `python -m support_bot.cli orders import FILE`.")
        return 0
    for order in orders:
        eta = order.eta.isoformat() if order.eta else "-"
        items = order.items if len(order.items) <= 50 else order.items[:47] + "..."
        print(f"{order.number:<10}{mask_phone(order.phone):<12}{order.status:<11}{eta:<12}{items}")
    print(f"{len(orders)} order(s).")
    return 0


# ---------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m support_bot.cli", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    templates = commands.add_parser("templates", help="create and submit the templates in templates/")
    templates.add_argument("--check", action="store_true", help="only validate them with Sent's sandbox mode")
    webhook = commands.add_parser("webhook", help="register or test the webhook")
    webhook_commands = webhook.add_subparsers(dest="action", required=True)
    register = webhook_commands.add_parser("register", help="register a public https address")
    register.add_argument("address")
    register.add_argument(
        "--inheritable",
        action="store_true",
        help="also receive the events of the organization's sender profiles; use it when several profiles share "
        "a WhatsApp number or when profiles own the number",
    )
    webhook_commands.add_parser("test", help="send a test event to the registered webhook")
    number = commands.add_parser("number", help="the account's numbers")
    number_commands = number.add_subparsers(dest="action", required=True)
    number_commands.add_parser("list", help="list sending numbers")
    commands.add_parser("doctor", help="check the whole setup")
    simulate = commands.add_parser("simulate", help="post a signed inbound message to a running local app")
    simulate.add_argument("--from", dest="sender", default="+14155550142", help="the customer's number")
    simulate.add_argument("--text", required=True)
    simulate.add_argument("--channel", choices=["sms", "whatsapp", "rcs"], default="sms")
    simulate.add_argument("--to", default="+14155550100", help="the business number that receives it")
    simulate.add_argument("--url", default=os.environ.get("APP_URL", DEFAULT_APP_URL), help="the app's address")
    simulate.add_argument("--legacy-headers", action="store_true", help="sign with the older x-webhook-* header set")
    orders = commands.add_parser("orders", help="load or show the orders the bot can look up")
    orders_commands = orders.add_subparsers(dest="action", required=True)
    orders_import = orders_commands.add_parser("import", help="load orders from a .json or .csv file, all or none")
    orders_import.add_argument("file")
    orders_commands.add_parser("list", help="list the orders, with masked numbers")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    admin: SentAdmin | None = None,
    env_file: Path | None = None,
) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        settings = settings or load_settings()
    except ConfigError as error:
        print(error, file=sys.stderr)
        print("Fix: correct the variables named above in .env or the environment.", file=sys.stderr)
        return 1
    if args.command == "simulate":
        return run_simulate(settings, args)
    if args.command == "orders":
        return run_orders_import(settings, Path(args.file)) if args.action == "import" else run_orders_list(settings)
    if admin is None and settings.sent_dm_api_key:
        admin = make_admin(settings)
    if args.command == "doctor":
        return run_doctor(settings, admin)
    if admin is None:
        print("SENT_DM_API_KEY is not set. Add it to .env first.", file=sys.stderr)
        return 1
    try:
        if args.command == "templates":
            return run_templates(settings, admin, check=args.check)
        if args.command == "webhook" and args.action == "register":
            return run_webhook_register(admin, args.address, env_file or ENV_FILE, inheritable=args.inheritable)
        if args.command == "webhook":
            return run_webhook_test(admin)
        return run_number_list(admin)
    except MessengerError as error:
        _fail(error)
        return 1


if __name__ == "__main__":
    sys.exit(main())

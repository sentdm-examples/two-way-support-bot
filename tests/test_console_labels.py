"""The console words every code the backend can send, and shows times in the business zone."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import typing
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from support_bot import bot, messenger_types, outbound
from support_bot.errors import REFUSALS
from support_bot.main import STATIC_DIR

from .apphelp import client_for
from .conftest import Env

Make = Callable[..., Env]
BACKEND = Path(bot.__file__).parent
FORMAT_JS = STATIC_DIR / "js" / "format.js"
NODE = shutil.which("node")


def backend_text() -> str:
    return "\n".join(path.read_text() for path in sorted(BACKEND.glob("*.py")))


def keys_of(name: str) -> set[str]:
    """The keys of one object literal in format.js, such as REASONS or EVENTS."""
    source = FORMAT_JS.read_text()
    body = re.search(rf"^const {name} = \{{\n(.*?)^\}};", source, re.S | re.M)
    assert body, f"{name} is not in format.js"
    return set(re.findall(r"^\s{2}([a-z_]+):", body.group(1), re.M))


# ---- every code the backend can emit has words -----------------------------------------------------------------------


def reason_codes() -> set[str]:
    text = backend_text()
    found = set(REFUSALS)
    found |= set(typing.get_args(bot.HandoffReason))
    found |= set(typing.get_args(messenger_types.ErrorKind))
    found |= set(re.findall(r'reason="([a-z_]+)"', text))
    found |= set(re.findall(r'_outcome\(\s*"[a-z]+",\s*"([a-z_]+)"', text))
    found |= set(outbound.FAILED_STATUSES)
    return found


def event_kinds() -> set[str]:
    text = backend_text()
    found = set(re.findall(r'add_event\(\s*(?:session,\s*)?[\w.]+,\s*"([a-z_]+)"', text))
    found |= set(re.findall(r'\.log\(\s*[\w.]+,\s*"([a-z_]+)"', text))
    found |= set(re.findall(r'\bkind="([a-z_]+)"', text))
    for first, second in re.findall(r'kind = "([a-z_]+)" if [^\n]+ else "([a-z_]+)"', text):
        found |= {first, second}
    return found


def message_statuses() -> set[str]:
    return set(outbound.STATUS_RANK) | {"received", "cancelled"}


def test_the_collectors_find_the_codes_this_test_is_about() -> None:
    # If these fail, the patterns above stopped matching the backend, not the labels.
    assert {"refund_amount_unclear", "daily_limit", "global_limit", "key_conflict", "country_blocked"} <= reason_codes()
    assert {"inbound_limit", "misses", "quiet_hours", "window_closed"} <= reason_codes()
    assert {
        "retry_cancelled",
        "inbound_dropped",
        "country_blocked",
        "send_refused",
        "handoff",
        "opened",
    } <= event_kinds()
    assert {"queued", "delivered", "failed"} <= message_statuses()


def test_every_reason_code_has_a_plain_label() -> None:
    missing = sorted(code for code in reason_codes() if code not in keys_of("REASONS") | {"misses"})
    assert missing == [], f"add a label in format.js REASONS for: {missing}"


def test_every_timeline_kind_has_a_plain_label() -> None:
    missing = sorted(kind for kind in event_kinds() if kind not in keys_of("EVENTS"))
    assert missing == [], f"add a label in format.js EVENTS for: {missing}"


def test_every_message_status_has_a_tick_and_a_word() -> None:
    missing = sorted(status for status in message_statuses() if status not in keys_of("DELIVERY"))
    assert missing == [], f"add a view in format.js DELIVERY for: {missing}"


def test_no_reason_label_is_just_its_own_code() -> None:
    source = FORMAT_JS.read_text()
    body = re.search(r"^const REASONS = \{\n(.*?)^\};", source, re.S | re.M)
    assert body
    for code, words in re.findall(r"^\s{2}([a-z_]+): '([^']*)'", body.group(1), re.M):
        assert words.lower() != code.replace("_", " "), f"REASONS.{code} says nothing more than the code"
        assert "_" not in words


# ---- run the real functions in node ---------------------------------------------------------------------------------


def run_js(script: str, *, tz: str = "UTC") -> Any:
    assert NODE
    program = f"import * as f from {json.dumps(FORMAT_JS.as_uri())};\n{script}"
    result = subprocess.run(
        [NODE, "--input-type=module", "-e", program],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={**os.environ, "TZ": tz},
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


@needs_node
@pytest.mark.parametrize(("count", "words"), [(None, "twice"), (3, "3 times"), (1, "once"), (5, "5 times")])
def test_the_misses_label_follows_the_setting(count: int | None, words: str) -> None:
    configure = "" if count is None else f"f.configure({{ handoffAfterMisses: {count} }});"
    text = run_js(f"{configure} console.log(JSON.stringify(f.reasonLabel('misses')));")
    if count is None:
        assert "2 times" in text
    else:
        assert words in text
    assert "twice" not in text


@needs_node
def test_every_label_the_console_can_show_is_a_real_sentence_in_node() -> None:
    codes = sorted(reason_codes() | {"misses"})
    kinds = sorted(event_kinds())
    script = (
        f"console.log(JSON.stringify({{ r: {json.dumps(codes)}.map(c => f.reasonLabel(c)), "
        f"e: {json.dumps(kinds)}.map(k => f.eventLabel(k)) }}));"
    )
    out = run_js(script)
    for code, label in zip(codes, out["r"], strict=True):
        assert label
        assert "_" not in label, f"{code} shows as {label!r}"
    for kind, label in zip(kinds, out["e"], strict=True):
        assert label
        assert "_" not in label, f"{kind} shows as {label!r}"


@needs_node
@pytest.mark.parametrize("host_zone", ["UTC", "Asia/Tokyo", "America/Los_Angeles"])
def test_times_show_in_the_business_zone_with_its_abbreviation_whatever_the_browser_zone(host_zone: str) -> None:
    out = run_js(
        """
        f.configure({ timezone: 'America/New_York' });
        console.log(JSON.stringify({
          winter: f.clock('2026-12-14T15:00:00Z'),
          summer: f.clock('2026-07-14T15:00:00Z'),
          date: f.dateTime('2026-12-14T03:30:00Z'),
        }));
        """,
        tz=host_zone,
    )
    assert out["winter"] == "10:00 AM EST"
    assert out["summer"] == "11:00 AM EDT"
    # 03:30 UTC is still the evening of the 13th in New York.
    assert out["date"].startswith("Sun, Dec 13")
    assert out["date"].endswith("10:30 PM EST")


@needs_node
def test_another_business_zone_is_used_when_the_session_says_so() -> None:
    out = run_js(
        """
        f.configure({ timezone: 'Europe/London' });
        console.log(JSON.stringify(f.clock('2026-12-14T15:00:00Z')));
        """
    )
    assert out == "3:00 PM GMT"


def test_the_console_reads_the_zone_and_the_miss_count_from_the_session() -> None:
    app_js = (STATIC_DIR / "js" / "app.js").read_text()
    assert "configure({ timezone: session.timezone, handoffAfterMisses: session.handoff_after_misses })" in app_js
    for name in ("thread.js", "board.js"):
        assert "toLocale" not in (STATIC_DIR / "js" / name).read_text()
    assert "Intl.DateTimeFormat(undefined" not in FORMAT_JS.read_text()


def test_the_session_carries_the_miss_count_and_the_zone(make_env: Make) -> None:
    env = make_env(handoff_after_misses=4, business_timezone="Europe/London")
    session = client_for(env).get("/api/session").json()
    assert session["handoff_after_misses"] == 4
    assert session["timezone"] == "Europe/London"


@needs_node
def test_the_profile_note_names_only_the_first_characters() -> None:
    assert (
        run_js("console.log(JSON.stringify(f.profileNote('7c1f0a52')));")
        == "Replies go out as sender profile 7c1f0a52."
    )

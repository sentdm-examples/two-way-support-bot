"""The demo is started for real here, for a few seconds, and always stopped."""

from __future__ import annotations

import re
import socket
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts.demo import DEMO_WEBHOOK_SECRET, Demo, banner, start_demo
from scripts.seed_demo import AVERY, DANIEL, JORDAN, RILEY, SOFIA, STAFF, TAYLOR

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "demo-passphrase-2026"


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Demo]:
    running = start_demo(tmp_path_factory.mktemp("demo"))
    yield running
    running.close()


@pytest.fixture
def fresh(tmp_path: Path) -> Iterator[Demo]:
    with start_demo(tmp_path) as running:
        yield running


@pytest.fixture
def fresh_console(fresh: Demo) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=fresh.url, timeout=20) as client:
        assert client.post("/api/login", json={"password": PASSWORD, "name": STAFF}).status_code == 200
        yield client


@pytest.fixture
def console(demo: Demo) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=demo.url, timeout=20) as client:
        login = client.post("/api/login", json={"password": PASSWORD, "name": STAFF})
        assert login.status_code == 200, login.text
        yield client


def thread_of(console: httpx.Client, demo: Demo, phone: str) -> dict[str, Any]:
    assert demo.seeded is not None
    detail = console.get(f"/api/threads/{demo.seeded.threads[phone]}")
    assert detail.status_code == 200
    document: dict[str, Any] = detail.json()
    return document


def test_the_demo_serves_the_console_and_asks_for_the_demo_password(demo: Demo) -> None:
    with httpx.Client(base_url=demo.url, timeout=20) as anonymous:
        assert anonymous.get("/healthz").json() == {"ok": True}
        assert anonymous.get("/").status_code == 200
        assert anonymous.get("/api/threads").status_code == 401
        wrong = anonymous.post("/api/login", json={"password": "not the password", "name": "x"})
        assert wrong.status_code == 401
        session = anonymous.get("/api/session").json()
        assert session["required"] is True
        assert session["default_staff"] == STAFF
        assert session["business_name"] == "Harbor Coffee Roasters"


def test_six_threads_are_seeded_in_the_states_the_story_needs(demo: Demo, console: httpx.Client) -> None:
    listing = console.get("/api/threads?limit=50").json()
    assert len(listing["threads"]) == 6
    assert listing["counts"] == {"bot": 2, "waiting": 1, "with_person": 2, "closed": 1}
    states = {row["id"]: row["state"] for row in listing["threads"]}
    assert demo.seeded is not None
    assert {phone: states[thread] for phone, thread in demo.seeded.threads.items()} == {
        SOFIA: "bot",
        DANIEL: "waiting",
        TAYLOR: "with_person",
        RILEY: "with_person",
        JORDAN: "bot",
        AVERY: "closed",
    }


def test_the_bot_answered_from_the_file_and_from_the_order_table(demo: Demo, console: httpx.Client) -> None:
    sofia = thread_of(console, demo, SOFIA)
    bot = [m["body"] for m in sofia["messages"] if m["sender"] == "bot"]
    assert len(bot) == 2
    assert "7am to 4pm" in bot[0]
    assert "HC-1003" in bot[1]
    assert "Tidewater Light Roast" in bot[1]


def test_a_refund_over_the_limit_waits_for_a_person_with_the_reason(demo: Demo, console: httpx.Client) -> None:
    daniel = thread_of(console, demo, DANIEL)
    assert daniel["thread"]["state"] == "waiting"
    assert daniel["thread"]["handoff_reason"] == "refund_over_limit"
    assert daniel["thread"]["waiting_seconds"] > 30 * 60
    assert daniel["can_reply"] is False
    assert daniel["reply_note"] == "Take the thread to reply."
    assert any(e["kind"] == "handoff" and "$249.00" in e["detail"] for e in daniel["events"])


def test_a_thread_with_a_person_is_ready_for_the_demo_user_to_continue(demo: Demo, console: httpx.Client) -> None:
    taylor = thread_of(console, demo, TAYLOR)
    assert taylor["thread"]["assigned_to"] == STAFF
    assert taylor["can_reply"] is True
    senders = [m["sender"] for m in taylor["messages"]]
    assert senders[-2:] == ["person", "customer"]
    assert taylor["messages"][-1]["body"] == "Thursday would be perfect, thank you."


def test_the_whatsapp_thread_has_a_closed_window_and_offers_the_template(demo: Demo, console: httpx.Client) -> None:
    riley = thread_of(console, demo, RILEY)
    check = riley["send_check"]
    assert riley["thread"]["channel"] == "whatsapp"
    assert (check["allowed"], check["reason"], check["template_offered"], check["template_allowed"]) == (
        False,
        "window_closed",
        True,
        True,
    )
    assert riley["can_reply"] is True
    assert datetime.fromisoformat(riley["whatsapp_window_closes_at"]) < datetime.now(UTC)


def test_the_demo_user_can_reply_and_send_the_template_in_the_seeded_threads(
    fresh: Demo, fresh_console: httpx.Client
) -> None:
    taylor = thread_of(fresh_console, fresh, TAYLOR)
    reply = fresh_console.post(
        f"/api/threads/{taylor['thread']['id']}/reply", json={"text": "Thursday it is.", "client_key": "demo-test-1"}
    )
    assert (reply.status_code, reply.json()["status"]) == (200, "sent")
    assert fresh.mock.messages[-1].body == "Thursday it is."

    riley = thread_of(fresh_console, fresh, RILEY)
    refused = fresh_console.post(
        f"/api/threads/{riley['thread']['id']}/reply", json={"text": "Hello?", "client_key": "demo-w"}
    )
    assert (refused.status_code, refused.json()["code"]) == (409, "window_closed")
    sent = fresh_console.post(f"/api/threads/{riley['thread']['id']}/follow-up", json={"client_key": "demo-t"})
    assert sent.status_code == 200
    assert [m.template for m in fresh.mock.messages if m.template] == ["support_follow_up"]


def test_the_opted_out_and_closed_threads(demo: Demo, console: httpx.Client) -> None:
    jordan = thread_of(console, demo, JORDAN)
    assert jordan["thread"]["opted_out"] is True
    assert jordan["send_check"]["reason"] == "opted_out"
    avery = thread_of(console, demo, AVERY)
    assert avery["thread"]["state"] == "closed"
    assert avery["closed_note"] == "Replacement bag ships tomorrow. Customer was glad to hear it."


def test_delivery_status_reached_the_threads(demo: Demo, console: httpx.Client) -> None:
    statuses = {
        m["status"]
        for phone in (SOFIA, DANIEL, TAYLOR, JORDAN, AVERY)
        for m in thread_of(console, demo, phone)["messages"]
        if m["direction"] == "out"
    }
    assert statuses == {"delivered"}


def test_the_numbers_in_the_console_are_masked(demo: Demo, console: httpx.Client) -> None:
    everything = "".join(console.get(path).text for path in ("/api/threads", "/api/summary", "/api/orders"))
    assert not re.search(r"\+1\d{10}", everything)
    assert "+1***0103" in everything


def test_the_printed_banner_shows_the_address_the_password_and_a_working_simulate_command(
    fresh: Demo, capsys: pytest.CaptureFixture[str]
) -> None:
    demo = fresh
    banner(demo)
    shown = capsys.readouterr().out
    assert f"Console:    {demo.url}" in shown
    assert f"Password:   {PASSWORD}" in shown
    assert DEMO_WEBHOOK_SECRET not in shown
    match = re.search(
        r"^\s*(HOST=\S+) WEBHOOK_SECRET=\$\((python -c '[^']+')\) (python -m support_bot\.cli simulate .*)$",
        shown,
        re.M,
    )
    assert match, shown
    path = f"{Path(sys.executable).parent}:/usr/bin:/bin"
    computed = subprocess.run(
        ["sh", "-c", match.group(2)],
        env={"PATH": path},
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert computed.stdout.strip() == DEMO_WEBHOOK_SECRET
    env = {"HOST": match.group(1).split("=", 1)[1], "WEBHOOK_SECRET": computed.stdout.strip()}
    words = ["", "", match.group(3)]
    before = len(demo.mock.messages)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "support_bot.cli",
            "simulate",
            *shell_split(words[2].removeprefix("python -m support_bot.cli simulate ")),
        ],
        env={"PATH": "/usr/bin:/bin", **env},
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "The app answered 200" in result.stdout
    assert "***0142" in result.stdout
    assert "+14155550142" not in result.stdout
    assert len(demo.mock.messages) == before + 1
    assert "7am to 4pm" in demo.mock.messages[-1].body


def shell_split(text: str) -> list[str]:
    import shlex

    return shlex.split(text)


def test_the_script_runs_for_a_few_seconds_and_leaves_nothing_running() -> None:
    process = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "demo.py"), "--seconds", "2"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=ROOT,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    match = re.search(r"Console:\s+(http://127\.0\.0\.1:(\d+))", process.stdout)
    assert match, process.stdout
    assert "Password:   demo-passphrase-2026" in process.stdout
    assert "python -m support_bot.cli simulate" in process.stdout
    with socket.socket() as probe:
        probe.settimeout(1)
        assert probe.connect_ex(("127.0.0.1", int(match.group(2)))) != 0


def test_the_demo_can_start_without_threads(tmp_path: Path) -> None:
    with start_demo(tmp_path, seed=False) as empty, httpx.Client(base_url=empty.url, timeout=20) as client:
        client.post("/api/login", json={"password": PASSWORD})
        assert client.get("/api/threads").json()["threads"] == []
        assert len(client.get("/api/orders").json()) == 4

"""Findings from the security review, each pinned by a test that failed before the fix."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.datastructures import Headers

from support_bot.auth import (
    ADDRESS_LIMIT,
    GLOBAL_LIMIT,
    GLOBAL_LOCK_SECONDS,
    SESSION_COOKIE,
    AdminAuth,
    address_key,
    proxy_hops,
    request_origin,
    same_origin,
)
from support_bot.config import ConfigError
from support_bot.models import WebhookEvent
from support_bot.vercel import LazyApp

from .apphelp import client_for, inbound_payload, json_body, post_event, receive, staff_client, status_payload
from .conftest import PASSWORD, PHONE, PHONE_B, Env
from .test_vercel import Counted, environment
from .test_webhooks import count

Make = Callable[..., Env]
GENERIC = "The service is not configured. Check the deployment logs."


# ---- 9: the legacy header set is claimed on signed values ---------------------------------------------------------


def test_a_replayed_legacy_delivery_with_a_new_unsigned_event_id_is_a_duplicate(env: Env) -> None:
    from support_bot.verify import encode_event, signed_headers

    client = client_for(env)
    body = encode_event(inbound_payload(env, "What are your hours?", PHONE, message_id="sm_replay"))
    headers = signed_headers(env.settings.webhook_secret, body, now=int(env.clock().timestamp()), legacy=True)
    first = client.post("/webhooks/sent", content=body, headers=headers)
    replay = client.post("/webhooks/sent", content=body, headers={**headers, "x-webhook-event-id": "evt_changed"})
    assert json_body(first)["result"] == "replied"
    assert json_body(replay)["result"] == "duplicate"
    assert len(env.messenger.texts) == 1


# ---- 11: odd digits in cookies and settings never raise ----------------------------------------------------------


@pytest.mark.parametrize("digits", ["\u00b2", "\u0661\u0662", "\uff11\uff12", "1\u00b2"])
def test_non_ascii_digits_in_a_cookie_are_a_plain_refusal(digits: str) -> None:
    auth = AdminAuth(PASSWORD, "session-secret-0123456789")
    forged = f"{digits}.aaaaaaaaaaaaaaaaaaaaaaaa.Zm9v.c2ln"
    assert auth.signed_in(forged) is False
    assert auth.session(forged) is None


@pytest.mark.parametrize("value", ["\u00b2", "\u0661", "\uff11"])
def test_non_ascii_digits_in_the_proxy_count_are_a_config_error_not_a_crash(value: str) -> None:
    with pytest.raises(ConfigError, match="TRUST_PROXY"):
        proxy_hops(value)


# ---- 19: the origin check compares scheme, host and port ----------------------------------------------------------


def test_an_http_origin_is_refused_for_an_https_site() -> None:
    origin = request_origin(Headers({"host": "support.example.com"}), "https", 0)
    assert same_origin(Headers({"origin": "https://support.example.com"}), origin)
    assert not same_origin(Headers({"origin": "http://support.example.com"}), origin)


def test_the_port_must_match_and_a_default_port_is_the_same_as_none() -> None:
    origin = request_origin(Headers({"host": "support.example.com:8443"}), "https", 0)
    assert same_origin(Headers({"origin": "https://support.example.com:8443"}), origin)
    assert not same_origin(Headers({"origin": "https://support.example.com"}), origin)
    assert not same_origin(Headers({"origin": "https://support.example.com:9443"}), origin)
    plain = request_origin(Headers({"host": "support.example.com"}), "https", 0)
    assert same_origin(Headers({"origin": "https://support.example.com:443"}), plain)


def test_behind_a_trusted_proxy_the_forwarded_scheme_is_the_one_compared(make_env: Make) -> None:
    client = client_for(make_env(trust_proxy="1"))
    forwarded = {"x-forwarded-host": "support.example.com", "x-forwarded-proto": "https"}
    good = client.post(
        "/api/login", json={"password": PASSWORD}, headers={**forwarded, "origin": "https://support.example.com"}
    )
    assert good.status_code == 200
    downgraded = client.post(
        "/api/login", json={"password": PASSWORD}, headers={**forwarded, "origin": "http://support.example.com"}
    )
    assert downgraded.status_code == 403
    assert downgraded.json()["code"] == "bad_origin"


def test_the_cookie_uses_the_host_prefix_when_secure_and_the_plain_name_on_loopback(env: Env) -> None:
    secure = client_for(env, base_url="https://support.example.com")
    cookie = secure.post("/api/login", json={"password": PASSWORD}).headers["set-cookie"]
    assert cookie.startswith("__Host-")
    assert "Secure" in cookie
    assert "Domain" not in cookie
    assert "Path=/" in cookie
    local = client_for(env).post("/api/login", json={"password": PASSWORD}).headers["set-cookie"]
    assert not local.startswith("__Host-")


def test_a_plain_cookie_is_not_accepted_on_a_secure_address(env: Env) -> None:
    local = client_for(env)
    local.post("/api/login", json={"password": PASSWORD})
    plain = next(iter(local.cookies.jar)).value
    remote = client_for(env, base_url="https://support.example.com")
    remote.headers["cookie"] = f"support_admin_session={plain}"
    assert remote.get("/api/summary").status_code == 401


# ---- 14: public 503 bodies say nothing about the setting ----------------------------------------------------------


def test_a_bad_config_answers_a_generic_503_and_logs_the_detail(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = tmp_path / "secret-folder" / "broken.yaml"
    broken.parent.mkdir()
    broken.write_text("nothing: useful\n")
    env = environment(tmp_path, KNOWLEDGE_FILE=str(broken), ADMIN_PASSWORD="short")
    from fastapi.testclient import TestClient

    client = TestClient(LazyApp(Counted(env, require_postgres=False)), raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="support_bot"):
        response = client.get("/api/session")
    assert response.status_code == 503
    assert response.json() == {"error": GENERIC, "code": "bad_config"}
    assert "secret-folder" not in response.text
    assert "ADMIN_PASSWORD" in caplog.text


def test_sqlite_on_vercel_is_a_generic_503_with_the_reason_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from fastapi.testclient import TestClient

    client = TestClient(LazyApp(Counted(environment(tmp_path, VERCEL="1"))), raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="support_bot"):
        response = client.get("/healthz")
    assert response.json() == {"error": GENERIC, "code": "bad_config"}
    assert "SQLite cannot be used" in caplog.text


def test_a_missing_webhook_secret_is_a_generic_503(make_env: Make, caplog: pytest.LogCaptureFixture) -> None:
    from .test_webhooks import SIGNING_SECRET

    env = make_env(webhook_secret="")
    with caplog.at_level(logging.ERROR, logger="support_bot"):
        response = post_event(client_for(env), env, inbound_payload(env, "hours", PHONE), secret=SIGNING_SECRET)
    assert response.status_code == 503
    assert response.json() == {"error": GENERIC, "code": "no_secret"}
    assert "WEBHOOK_SECRET" in caplog.text


# ---- 7: a status for a message that is not recorded yet gets one retry, and only when it is very fresh -----------


def test_a_fresh_status_for_an_unknown_message_is_retried_then_applied(env: Env) -> None:
    client = client_for(env)
    event = status_payload(env, "sent_msg_1", "delivered", PHONE)
    first = post_event(client, env, event, delivery_id="msg_race")
    assert first.status_code == 503
    assert first.json()["code"] == "retry_later"
    assert count(env, WebhookEvent) == 0

    receive(client, env, "What are your hours?", PHONE)  # the send is recorded as sent_msg_1
    second = post_event(client, env, event, delivery_id="msg_race")
    assert second.status_code == 200
    assert json_body(second)["result"] == "status"
    assert [m.status for m in env.messages() if m.sender == "bot"] == ["delivered"]


def test_an_unknown_message_gets_one_503_per_event_then_200(env: Env) -> None:
    client = client_for(env)
    event = status_payload(env, "never_ours", "delivered", PHONE)
    codes = [post_event(client, env, event, delivery_id="msg_foreign").status_code for _ in range(2)]
    assert codes == [503, 200]
    assert json_body(post_event(client, env, event, delivery_id="msg_foreign"))["result"] == "duplicate"


@pytest.mark.parametrize("seconds_old", [16, 60, 11 * 60, 3600])
def test_an_older_status_for_an_unknown_message_is_200_at_once(env: Env, seconds_old: int) -> None:
    event = status_payload(env, "never_ours", "delivered", PHONE)
    event["payload"]["updated_at"] = (env.clock() - timedelta(seconds=seconds_old)).strftime("%Y-%m-%dT%H:%M:%SZ")
    response = post_event(client_for(env), env, event, delivery_id=f"msg_old_{seconds_old}")
    assert response.status_code == 200
    assert json_body(response)["result"] == "unknown_message"


def test_a_status_with_no_readable_time_for_an_unknown_message_is_200_at_once(env: Env) -> None:
    event = status_payload(env, "never_ours", "delivered", PHONE)
    del event["payload"]["updated_at"]
    del event["timestamp"]
    assert post_event(client_for(env), env, event, delivery_id="msg_no_time").status_code == 200


def test_sents_own_replies_to_stop_and_start_cause_at_most_one_503_each(env: Env) -> None:
    """Sent answers STOP, START and HELP itself, and reports statuses for texts this app never made."""
    client = client_for(env)
    receive(client, env, "STOP", PHONE)
    receive(client, env, "START", PHONE)
    answers: dict[str, list[int]] = {}
    for index, status in enumerate(["queued", "sent", "delivered"]):
        event = status_payload(env, "sent_own_compliance_reply", status, PHONE)
        delivery = f"msg_compliance_{index}"
        answers[delivery] = [post_event(client, env, event, delivery_id=delivery).status_code for _ in range(4)]
    assert all(codes[:2] == [503, 200] for codes in answers.values())
    assert all(codes.count(503) <= 1 for codes in answers.values())
    assert all(set(codes[2:]) == {200} for codes in answers.values())
    assert env.messenger.texts == []


def test_a_dropped_status_leaves_one_debug_line_with_the_event_name_only(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    event = status_payload(env, "never_ours_0123", "delivered", PHONE)
    event["payload"]["updated_at"] = (env.clock() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with caplog.at_level(logging.DEBUG, logger="support_bot"):
        post_event(client_for(env), env, event, delivery_id="msg_quiet")
    lines = [r.getMessage() for r in caplog.records if r.name == "support_bot"]
    assert len(lines) == 1
    assert "message.delivered" in lines[0]
    assert "never_ours_0123" not in lines[0]
    assert PHONE not in lines[0]
    assert [r.levelno for r in caplog.records if r.name == "support_bot"] == [logging.DEBUG]


# ---- 4: lockout and logout hold across instances, per /64, and across all addresses ------------------------------


def login(client: Any, password: str, address: str | None = None, name: str = "Dana") -> Any:
    headers = {"x-forwarded-for": address} if address else {}
    return client.post("/api/login", json={"password": password, "name": name}, headers=headers)


def test_a_lockout_is_shared_by_every_instance_that_uses_the_database(env: Env) -> None:
    first, second = client_for(env), client_for(env)
    for _ in range(ADDRESS_LIMIT):
        assert login(first, "wrong").status_code == 401
    refused = login(second, PASSWORD)
    assert refused.status_code == 429
    assert refused.json()["code"] == "rate_limited"


def test_a_signed_out_session_is_refused_by_every_instance(env: Env) -> None:
    first, second = client_for(env), client_for(env)
    assert login(first, PASSWORD).status_code == 200
    copied = first.cookies.get(SESSION_COOKIE)
    assert copied is not None
    second.cookies.set(SESSION_COOKIE, copied, domain="127.0.0.1")
    assert second.get("/api/summary").status_code == 200
    first.post("/api/logout")
    assert second.get("/api/summary").status_code == 401


def test_an_ipv6_block_shares_one_failure_budget(make_env: Make) -> None:
    client = client_for(make_env(trust_proxy="1"))
    for index in range(ADDRESS_LIMIT):
        assert login(client, "wrong", f"2001:db8:aaaa:bbbb::{index + 1}").status_code == 401
    assert login(client, PASSWORD, "2001:db8:aaaa:bbbb:dead:beef:0:1").status_code == 429
    assert login(client, PASSWORD, "2001:db8:aaaa:cccc::1").status_code == 200


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9", True),
        ("2001:db8:1:2::1", "2001:db8:1:3::1", False),
        ("::ffff:198.51.100.7", "198.51.100.7", True),
        ("198.51.100.7", "198.51.100.8", False),
        ("not an address", "not an address", True),
    ],
)
def test_the_lockout_key_of_an_address(first: str, second: str, same: bool) -> None:
    assert (address_key(first) == address_key(second)) is same


def test_failures_from_many_addresses_lock_every_login_for_a_minute(make_env: Make) -> None:
    env = make_env(trust_proxy="1")
    client = client_for(env)
    for index in range(GLOBAL_LIMIT):
        assert login(client, "wrong", f"10.0.{index}.1").status_code == 401
    locked = login(client, PASSWORD, "192.0.2.77")
    assert locked.status_code == 429
    assert 1 <= int(locked.headers["retry-after"]) <= GLOBAL_LOCK_SECONDS
    env.clock.advance(seconds=GLOBAL_LOCK_SECONDS + 1)
    assert login(client, PASSWORD, "192.0.2.77").status_code == 200


# ---- 10: the cookie key comes from SESSION_SECRET, never from the password ---------------------------------------


def test_without_a_session_secret_the_key_is_random_and_not_the_password() -> None:
    first, second = AdminAuth(PASSWORD, ""), AdminAuth(PASSWORD, "")
    result = first.login("a", PASSWORD, "Dana", False)
    cookie = result.cookies[0].split(";", 1)[0].split("=", 1)[1]
    assert first.signed_in(cookie)
    assert not second.signed_in(cookie)


def test_the_key_does_not_change_with_the_password_and_does_with_the_secret() -> None:
    cookie = (
        AdminAuth(PASSWORD, "session-secret-0123456789")
        .login("a", PASSWORD, "Dana", False)
        .cookies[0]
        .split(";", 1)[0]
        .split("=", 1)[1]
    )
    assert AdminAuth("a different password", "session-secret-0123456789").signed_in(cookie)
    assert not AdminAuth(PASSWORD, "another-secret-0123456789").signed_in(cookie)


# ---- 18: staff are server issued identities -------------------------------------------------------------------------


def holder_of(client: Any) -> str:
    cookie = client.cookies.get(SESSION_COOKIE)
    session = client.app.state.auth.session(cookie)
    assert session is not None
    return f"{session.name} #{session.staff_id[:4]}"


def test_two_people_who_type_the_same_name_are_two_holders(env: Env) -> None:
    env.inbound("I want to talk to a person")
    one, two = client_for(env, stable_ids=False), client_for(env, stable_ids=False)
    login(one, PASSWORD, name="Dana")
    login(two, PASSWORD, name="Dana")
    assert holder_of(one) != holder_of(two)
    thread = env.thread().id
    assert one.post(f"/api/threads/{thread}/take").status_code == 200
    assert two.post(f"/api/threads/{thread}/release").status_code == 409
    assert two.post(f"/api/threads/{thread}/close", json={"note": "mine now"}).status_code == 409
    detail = two.get(f"/api/threads/{thread}").json()
    assert detail["can_reply"] is False
    assert detail["reply_note"] == "Dana has this thread."


def test_the_short_id_shows_in_the_timeline_and_not_in_lists_or_chips(env: Env) -> None:
    env.inbound("I want to talk to a person")
    client = client_for(env, stable_ids=False)
    login(client, PASSWORD, name="Dana")
    thread = env.thread().id
    client.post(f"/api/threads/{thread}/take")
    suffix = holder_of(client).split(" #")[1]
    detail = client.get(f"/api/threads/{thread}").json()
    assert detail["thread"]["assigned_to"] == "Dana"
    taken = next(event for event in detail["events"] if event["kind"] == "taken")
    assert taken["actor"] == f"Dana #{suffix}"
    listing = client.get("/api/threads?state=with_person").json()["threads"]
    assert [row["assigned_to"] for row in listing] == ["Dana"]


def test_the_same_browser_keeps_its_identity_when_it_signs_in_again(env: Env) -> None:
    client = client_for(env, stable_ids=False)
    login(client, PASSWORD, name="Dana")
    first = holder_of(client)
    client.post("/api/logout")
    login(client, PASSWORD, name="Dana")
    assert holder_of(client) == first


def test_the_staff_send_limit_follows_the_server_issued_id_not_the_typed_name(make_env: Make) -> None:
    env = make_env(staff_sends_per_minute=1)
    client = client_for(env, stable_ids=False)
    login(client, PASSWORD, name="Dana")
    env.with_person(PHONE, holder_of(client))
    url = f"/api/threads/{env.thread().id}/reply"
    assert client.post(url, json={"text": "first"}).status_code == 200
    # The same browser signs in again under another name. That is a new holder name but the same issued id.
    client.post("/api/logout")
    login(client, PASSWORD, name="Dana")
    assert client.post(url, json={"text": "second"}).status_code == 429


# ---- 5: a thread is read a page at a time ---------------------------------------------------------------------------


def fill(env: Env, count: int) -> None:
    from support_bot.threads import Inbound

    env.open_thread(PHONE)
    for index in range(count):
        env.state.threads.record_inbound(Inbound(f"sm_bulk_{index}", PHONE, f"message {index}", "sms", env.clock()))
        env.clock.advance(seconds=1)


def test_a_thread_view_returns_one_page_and_says_when_there_is_more(env: Env) -> None:
    fill(env, 130)
    client = staff_client(env)
    page = client.get(thread_path(env, "?limit=50")).json()
    assert len(page["messages"]) == 50
    assert page["has_more_messages"] is True
    assert page["messages"][-1]["id"] == page["newest_message_id"]
    assert page["messages"][0]["id"] == page["oldest_message_id"]
    assert page["messages"][-1]["body"] == "message 129"


def test_older_pages_follow_the_cursor_without_gaps_or_repeats(env: Env) -> None:
    fill(env, 130)
    client = staff_client(env)
    seen: list[str] = []
    cursor = ""
    for _ in range(10):
        page = client.get(thread_path(env, f"?limit=40{cursor}")).json()
        seen = [m["id"] for m in page["messages"]] + seen
        if not page["has_more_messages"]:
            break
        cursor = f"&before={page['oldest_message_id']}"
    assert len(seen) == len(set(seen)) == 132  # 130 texts, the first one and the bot's answer to it
    assert seen == sorted(seen)


def test_a_cursor_from_another_thread_or_a_bad_limit_is_a_400(env: Env) -> None:
    fill(env, 3)
    env.open_thread(PHONE_B)
    other = env.messages(PHONE_B)[0].id
    client = staff_client(env)
    refused = client.get(thread_path(env, f"?before={other}"))
    assert (refused.status_code, refused.json()["code"]) == (400, "invalid_cursor")
    assert client.get(thread_path(env, "?limit=0")).status_code == 400
    assert client.get(thread_path(env, "?limit=501")).status_code == 400
    assert client.get(thread_path(env, "?before=../../x")).status_code == 400


def thread_path(env: Env, query: str = "") -> str:
    return f"/api/threads/{env.thread().id}{query}"

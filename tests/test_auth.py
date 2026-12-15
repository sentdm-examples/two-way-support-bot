from __future__ import annotations

import threading
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from support_bot.auth import (
    ADDRESS_LIMIT,
    SESSION_COOKIE,
    SESSION_SECONDS,
    AdminAuth,
    MemoryCounters,
    MemoryRevocations,
    client_address,
    proxy_hops,
    request_origin,
    same_origin,
)
from support_bot.config import ConfigError
from support_bot.main import create_app

from .apphelp import BASE_URL, client_for, sign_in
from .conftest import PASSWORD, Env

Make = Callable[..., Env]
SECRET = "session-secret-0123456789"


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def cookie_value(set_cookie: str) -> str:
    return set_cookie.split(";", 1)[0].split("=", 1)[1]


def auth_with(clock: Clock | None = None, **options: object) -> AdminAuth:
    return AdminAuth(PASSWORD, SECRET, clock=clock or Clock(), **options)  # type: ignore[arg-type]


def login_cookie(auth: AdminAuth, name: str = "Dana") -> str:
    result = auth.login("198.51.100.1", PASSWORD, name, secure=False)
    assert result.ok
    assert result.cookies
    return cookie_value(result.cookies[0])


# ---- the cookie -------------------------------------------------------------------------------------------------


def test_login_sets_a_hardened_cookie_on_loopback_http(env: Env) -> None:
    response = client_for(env).post("/api/login", json={"password": PASSWORD, "name": "Dana"})
    cookie = response.headers["set-cookie"]
    lowered = cookie.lower()
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "httponly" in lowered
    assert "samesite=strict" in lowered
    assert f"max-age={SESSION_SECONDS}" in lowered
    assert "path=/" in lowered
    assert "secure" not in lowered


def test_the_cookie_is_secure_for_any_address_that_is_not_loopback(env: Env) -> None:
    client = client_for(env, base_url="http://support.example.com")
    response = client.post("/api/login", json={"password": PASSWORD})
    assert "; secure" in response.headers["set-cookie"].lower()


def test_the_cookie_is_secure_behind_a_trusted_proxy_that_speaks_https(make_env: Make) -> None:
    env = make_env(trust_proxy="1")
    client = client_for(env)
    plain = client.post("/api/login", json={"password": PASSWORD})
    assert "; secure" not in plain.headers["set-cookie"].lower()
    proxied = client.post("/api/login", json={"password": PASSWORD}, headers={"x-forwarded-proto": "https"})
    assert "; secure" in proxied.headers["set-cookie"].lower()


def test_proxy_headers_are_ignored_without_trust_proxy(env: Env) -> None:
    response = client_for(env).post(
        "/api/login",
        json={"password": PASSWORD},
        headers={"x-forwarded-proto": "https", "x-forwarded-host": "x.example"},
    )
    assert "; secure" not in response.headers["set-cookie"].lower()


def test_a_session_lasts_twelve_hours(env: Env) -> None:
    clock = Clock()
    auth = auth_with(clock)
    cookie = login_cookie(auth)
    clock.now += SESSION_SECONDS - 1
    assert auth.signed_in(cookie)
    clock.now += 2
    assert not auth.signed_in(cookie)


def test_the_staff_name_comes_from_the_session_and_is_tidied(env: Env) -> None:
    client = client_for(env)
    sign_in(client, name="  Dana \n  Reyes\x07 ")
    session = client.get("/api/session").json()
    assert session["staff"] == "Dana Reyes"
    assert session["signed_in"] is True


def test_a_blank_name_falls_back_to_staff_name_then_staff(make_env: Make) -> None:
    named = client_for(make_env(staff_name="Sam Rivera"))
    sign_in(named, name="   ")
    assert named.get("/api/session").json()["staff"] == "Sam Rivera"
    default = client_for(make_env())
    sign_in(default, name="")
    assert default.get("/api/session").json()["staff"] == "Staff"


def test_the_name_in_the_cookie_cannot_be_changed(env: Env) -> None:
    auth = auth_with()
    expires, session_id, staff_id, name, signature = login_cookie(auth, "Dana").split(".")
    other = "Um9vdA"  # "Root"
    staff = auth.staff(".".join([expires, session_id, staff_id, name, signature]))
    assert staff is not None
    assert staff.name == "Dana"
    assert auth.staff(".".join([expires, session_id, staff_id, other, signature])) is None
    assert auth.staff(".".join([expires, session_id, "ffffffff", name, signature])) is None


@pytest.mark.parametrize("cookie", ["", "garbage", "1.2.3", "9999999999999.abc.def.ghi", "....", "a.b.c.d", None])
def test_forged_cookies_are_rejected(cookie: str | None) -> None:
    assert not auth_with().signed_in(cookie)


def test_a_cookie_from_another_secret_is_rejected_and_the_password_plays_no_part_in_the_key() -> None:
    clock = Clock()
    cookie = login_cookie(auth_with(clock))
    assert not AdminAuth(PASSWORD, "a different session secret", clock=clock).signed_in(cookie)
    # The key comes from SESSION_SECRET only, so the password cannot be brute forced out of a cookie.
    assert AdminAuth("another password!", SECRET, clock=clock).signed_in(cookie)


# ---- logout ----------------------------------------------------------------------------------------------------


def test_logout_revokes_the_session_so_a_copied_cookie_stops_working(env: Env) -> None:
    client = client_for(env)
    sign_in(client)
    copied = client.cookies.get(SESSION_COOKIE)
    assert copied is not None
    assert client.get("/api/summary").status_code == 200
    out = client.post("/api/logout")
    assert out.status_code == 200
    assert "max-age=0" in out.headers["set-cookie"].lower()

    replay = TestClient(client.app, base_url=BASE_URL)
    replay.cookies.set(SESSION_COOKIE, copied, domain="127.0.0.1")
    assert replay.get("/api/summary").status_code == 401


def test_logout_revokes_only_that_session_and_the_set_is_cleaned_when_it_expires() -> None:
    clock = Clock()
    revocations = MemoryRevocations(clock)
    auth = auth_with(clock, revocations=revocations)
    first, second = login_cookie(auth, "Dana"), login_cookie(auth, "Sam")
    auth.revoke(first)
    assert not auth.signed_in(first)
    assert auth.signed_in(second)
    assert len(revocations) == 1
    clock.now += SESSION_SECONDS + 1
    assert len(revocations) == 0


def test_revoking_a_cookie_that_is_not_valid_changes_nothing() -> None:
    revocations = MemoryRevocations(Clock())
    auth = auth_with(revocations=revocations)
    auth.revoke("not.a.valid.cookie")
    assert len(revocations) == 0


# ---- lockout ----------------------------------------------------------------------------------------------------


def test_five_wrong_passwords_lock_the_address_even_for_the_right_one(env: Env) -> None:
    client = client_for(env)
    for _ in range(ADDRESS_LIMIT):
        assert client.post("/api/login", json={"password": "wrong"}).status_code == 401
    locked = client.post("/api/login", json={"password": PASSWORD})
    assert locked.status_code == 429
    assert locked.json()["code"] == "rate_limited"
    assert int(locked.headers["retry-after"]) >= 1
    assert client.get("/api/summary").status_code == 401


def test_a_right_password_clears_the_count() -> None:
    auth = auth_with()
    for _ in range(ADDRESS_LIMIT - 1):
        assert auth.login("a", "wrong", "", False).status == 401
    assert auth.login("a", PASSWORD, "", False).ok
    for _ in range(ADDRESS_LIMIT - 1):
        assert auth.login("a", "wrong", "", False).status == 401
    assert auth.login("a", PASSWORD, "", False).ok


def test_the_window_ends_and_the_address_can_try_again() -> None:
    clock = Clock()
    auth = auth_with(clock)
    for _ in range(ADDRESS_LIMIT):
        auth.login("a", "wrong", "", False)
    assert auth.login("a", PASSWORD, "", False).status == 429
    clock.now += 301
    assert auth.login("a", PASSWORD, "", False).ok


def test_an_attempt_is_counted_before_its_password_is_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    auth = auth_with()

    def boom(password: str) -> bytes:
        raise RuntimeError("the check died halfway")

    monkeypatch.setattr(auth, "_derive", boom)
    for _ in range(ADDRESS_LIMIT):
        with pytest.raises(RuntimeError):
            auth.login("a", "guess", "", False)
    assert auth.login("a", "guess", "", False).code == "rate_limited"


def test_lockout_is_per_address(env: Env) -> None:
    auth = auth_with()
    for _ in range(ADDRESS_LIMIT):
        auth.login("198.51.100.1", "wrong", "", False)
    assert auth.login("198.51.100.1", PASSWORD, "", False).status == 429
    assert auth.login("198.51.100.2", PASSWORD, "", False).ok


def test_behind_one_proxy_the_address_is_the_one_the_proxy_added(make_env: Make) -> None:
    env = make_env(trust_proxy="1")
    client = client_for(env)
    # A client can write anything at the left of the header. Only the rightmost entry is the proxy's own.
    for spoof in ("1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4", "5.5.5.5"):
        client.post("/api/login", json={"password": "x"}, headers={"x-forwarded-for": f"{spoof}, 198.51.100.9"})
    locked = client.post(
        "/api/login", json={"password": PASSWORD}, headers={"x-forwarded-for": "6.6.6.6, 198.51.100.9"}
    )
    assert locked.status_code == 429
    other = client.post(
        "/api/login", json={"password": PASSWORD}, headers={"x-forwarded-for": "6.6.6.6, 198.51.100.77"}
    )
    assert other.status_code == 200


def test_without_trust_proxy_a_forwarded_address_does_not_choose_the_counter(env: Env) -> None:
    client = client_for(env)
    for index in range(ADDRESS_LIMIT):
        client.post("/api/login", json={"password": "x"}, headers={"x-forwarded-for": f"10.0.0.{index}"})
    locked = client.post("/api/login", json={"password": PASSWORD}, headers={"x-forwarded-for": "10.9.9.9"})
    assert locked.status_code == 429


def test_the_address_helper_reads_from_the_right() -> None:
    headers = Headers({"x-forwarded-for": "9.9.9.9, 8.8.8.8, 7.7.7.7"})
    assert client_address(headers, "10.0.0.1", 0) == "10.0.0.1"
    assert client_address(headers, "10.0.0.1", 1) == "7.7.7.7"
    assert client_address(headers, "10.0.0.1", 2) == "8.8.8.8"
    assert client_address(headers, "10.0.0.1", 9) == "9.9.9.9"
    assert client_address(Headers({}), None, 1) == "unknown"


def test_the_memory_counter_forgets_the_oldest_key_at_its_cap() -> None:
    counters = MemoryCounters(Clock(), max_keys=2)
    assert counters.add("a", 300) == 1
    assert counters.add("b", 300) == 1
    assert counters.add("c", 300) == 1
    assert counters.count("a", 300) == 0  # dropped to make room, as the one added longest ago
    assert counters.count("c", 300) == 1


# ---- the cap on concurrent checks -------------------------------------------------------------------------------


def test_only_a_few_password_checks_run_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    auth = auth_with(max_checks=1)
    entered, release = threading.Event(), threading.Event()
    real = auth._derive

    def slow(password: str) -> bytes:
        entered.set()
        assert release.wait(5)
        return real(password)

    monkeypatch.setattr(auth, "_derive", slow)
    results: list[object] = []
    worker = threading.Thread(target=lambda: results.append(auth.login("a", PASSWORD, "", False)))
    worker.start()
    assert entered.wait(5)
    busy = auth.login("b", PASSWORD, "", False)
    assert (busy.ok, busy.status, busy.code, busy.retry_after) == (False, 429, "busy", 1)
    release.set()
    worker.join(5)
    assert results
    assert getattr(results[0], "ok", False)
    # The slot is free again, and the busy attempt was not counted against its address.
    assert auth.login("b", PASSWORD, "", False).ok


def test_a_very_long_password_is_refused_without_being_hashed(monkeypatch: pytest.MonkeyPatch) -> None:
    auth = auth_with()
    calls: list[str] = []
    real = auth._derive

    def counting(password: str) -> bytes:
        calls.append(password)
        return real(password)

    monkeypatch.setattr(auth, "_derive", counting)
    result = auth.login("a", "x" * 5000, "", False)
    assert result.status == 401
    assert calls == []


def test_the_password_is_never_kept_as_text_for_comparing() -> None:
    auth = auth_with()
    assert PASSWORD not in repr(vars(auth))
    assert auth._expected != PASSWORD.encode()


# ---- the origin and host rules ----------------------------------------------------------------------------------


def test_a_post_from_another_origin_is_refused(env: Env) -> None:
    client = client_for(env)
    sign_in(client)
    refused = client.post("/api/threads/abc/take", headers={"origin": "https://evil.example"})
    assert refused.status_code == 403
    assert refused.json()["code"] == "bad_origin"
    login = client.post("/api/login", json={"password": PASSWORD}, headers={"origin": "https://evil.example"})
    assert login.status_code == 403


def test_a_post_from_the_same_origin_or_with_no_origin_is_allowed(env: Env) -> None:
    client = client_for(env)
    assert client.post("/api/login", json={"password": PASSWORD}, headers={"origin": BASE_URL}).status_code == 200
    assert client.post("/api/logout").status_code == 200


def test_fetch_metadata_from_another_site_is_refused_when_there_is_no_origin(env: Env) -> None:
    client = client_for(env)
    refused = client.post("/api/login", json={"password": PASSWORD}, headers={"sec-fetch-site": "cross-site"})
    assert refused.status_code == 403
    same = client.post("/api/login", json={"password": PASSWORD}, headers={"sec-fetch-site": "same-origin"})
    assert same.status_code == 200


def test_the_origin_is_compared_with_the_forwarded_host_only_behind_a_trusted_proxy(make_env: Make) -> None:
    headers = {
        "origin": "https://support.example.com",
        "x-forwarded-host": "support.example.com",
        "x-forwarded-proto": "https",
    }
    trusted = client_for(make_env(trust_proxy="1"))
    assert trusted.post("/api/login", json={"password": PASSWORD}, headers=headers).status_code == 200
    untrusted = client_for(make_env())
    assert untrusted.post("/api/login", json={"password": PASSWORD}, headers=headers).status_code == 403


def test_the_origin_helper_rejects_odd_values() -> None:
    origin = request_origin(Headers({"host": "support.example.com"}), "https", 0)
    for value in (
        "null",
        "ftp://support.example.com",
        "support.example.com",
        "https://support.example.com.evil.example",
    ):
        assert not same_origin(Headers({"origin": value}), origin)
    assert same_origin(Headers({"origin": "https://SUPPORT.example.com/"}), origin)


def test_the_webhook_and_cron_paths_skip_the_origin_check(env: Env) -> None:
    client = client_for(env)
    # They answer for their own reasons (a signature, a secret), never with the origin refusal.
    hook = client.post("/webhooks/sent", content=b"{}", headers={"origin": "https://sent.example"})
    assert hook.json()["code"] == "missing_headers"


def test_a_console_without_a_password_only_answers_on_loopback(make_env: Make) -> None:
    env = make_env(admin_password="", host="127.0.0.1")
    local = client_for(env)
    assert local.get("/api/session").json()["required"] is False
    assert local.get("/api/summary").status_code == 200
    assert local.get("/").status_code == 200
    remote = client_for(env, base_url="http://support.example.com")
    for path in ("/api/summary", "/api/session", "/"):
        refused = remote.get(path)
        assert refused.status_code == 403
        assert refused.json()["code"] == "loopback_only"
    assert remote.get("/healthz").status_code == 200


def test_the_staff_name_without_a_password_is_the_configured_one(make_env: Make) -> None:
    env = make_env(admin_password="", host="127.0.0.1", staff_name="Sam Rivera")
    assert client_for(env).get("/api/session").json()["staff"] == "Sam Rivera"


def test_a_password_console_still_asks_for_the_password_on_every_address(env: Env) -> None:
    remote = client_for(env, base_url="http://support.example.com")
    assert remote.get("/api/summary").status_code == 401


@pytest.mark.parametrize(
    ("value", "hops"), [("", 0), ("false", 0), ("0", 0), ("off", 0), ("true", 1), ("1", 1), ("3", 3)]
)
def test_the_proxy_count_is_read_exactly(value: str, hops: int) -> None:
    assert proxy_hops(value) == hops


@pytest.mark.parametrize("value", ["banana", "-1", "2.5", "11", "1,2"])
def test_a_proxy_count_that_is_not_usable_stops_the_app_from_starting(make_env: Make, value: str) -> None:
    env = make_env()
    settings = env.settings.model_copy(update={"trust_proxy": value})
    with pytest.raises(ConfigError, match="TRUST_PROXY"):
        create_app(settings, flush_interval=None, warn=False)


# ---- headers ----------------------------------------------------------------------------------------------------


def headers_of(client: TestClient, path: str) -> dict[str, str]:
    return {name.lower(): value for name, value in client.get(path).headers.items()}


def test_every_answer_carries_the_security_headers(env: Env) -> None:
    client = client_for(env)
    for path in ("/", "/login", "/api/session", "/healthz", "/static/css/app.css", "/nothing-here"):
        headers = headers_of(client, path)
        policy = headers["content-security-policy"]
        assert "script-src 'self'" in policy
        assert "unsafe-inline" not in policy
        assert "unsafe-eval" not in policy
        assert "frame-ancestors 'none'" in policy
        assert "object-src 'none'" in policy
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["x-frame-options"] == "DENY"
        assert headers["referrer-policy"] == "no-referrer"


def test_api_answers_are_never_cached_and_pages_may_be(env: Env) -> None:
    client = client_for(env)
    assert headers_of(client, "/api/session")["cache-control"] == "no-store"
    assert headers_of(client, "/api/summary")["cache-control"] == "no-store"
    assert "no-store" not in headers_of(client, "/static/css/app.css").get("cache-control", "")


def test_hsts_is_sent_for_addresses_that_are_not_loopback(env: Env) -> None:
    assert "strict-transport-security" not in headers_of(client_for(env), "/healthz")
    remote = headers_of(client_for(env, base_url="https://support.example.com"), "/healthz")
    assert remote["strict-transport-security"].startswith("max-age=")


def test_a_body_over_the_cap_is_413_with_a_json_error(env: Env) -> None:
    client = client_for(env)
    sign_in(client)
    response = client.post("/api/threads/abc/close", content=b'{"note":"' + b"x" * 70_000 + b'"}')
    assert response.status_code == 413
    assert response.json()["code"] == "too_large"


def test_a_body_without_a_length_header_is_capped_while_it_streams(env: Env) -> None:
    client = client_for(env)
    sign_in(client)

    def chunks() -> object:
        for _ in range(80):
            yield b"x" * 1024

    response = client.post("/api/threads/abc/close", content=chunks())
    assert response.status_code == 413

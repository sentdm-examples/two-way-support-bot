"""Console login: a scrypt password check, a signed session cookie, lockout by address and a staff identity.

The session cookie is `<expiry>.<session id>.<staff id>.<staff name>.<signature>`, signed with a key made from
SESSION_SECRET (never from the password). The staff id is issued by the server and kept in a second, long lived cookie
so the same browser keeps the same id after signing in again. A thread is held by `<name> #<first 4 of the id>`, so two
people who type the same name are two holders.

Login failures are counted in the database (`DbCounter`), per address and across all addresses, and a signed out
session is recorded in the database until its cookie would have expired, so both hold across instances and restarts.
Without a database (unit tests) the same counters run in memory.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from fastapi import Request
from starlette.datastructures import Headers

from .config import LOOPBACK_HOSTS, ConfigError, Settings
from .db import Database
from .errors import ApiError
from .threads import MAX_STAFF_CHARS

SESSION_COOKIE = "support_admin_session"
STAFF_COOKIE = "support_staff"
SESSION_SECONDS = 12 * 60 * 60
STAFF_COOKIE_SECONDS = 365 * 24 * 60 * 60
ADDRESS_LIMIT = 5
ADDRESS_WINDOW_SECONDS = 5 * 60
GLOBAL_LIMIT = 50
GLOBAL_WINDOW_SECONDS = 5 * 60
GLOBAL_LOCK_SECONDS = 60
MAX_CONCURRENT_CHECKS = 4
MAX_PASSWORD_CHARS = 1024
MAX_TRACKED_KEYS = 10_000
MAX_PROXY_HOPS = 10
DEFAULT_STAFF = "Staff"
LOCAL_STAFF_ID = "00000000"
SUFFIX_CHARS = 4
#: The name leaves room for ` #` and the short id inside the 60 characters a thread keeps for its holder.
MAX_NAME_CHARS = MAX_STAFF_CHARS - SUFFIX_CHARS - 2
SCRYPT_N, SCRYPT_R, SCRYPT_P, KEY_BYTES = 16_384, 8, 1, 32
_FALSE = frozenset({"", "false", "0", "no", "off"})
_TRUE = frozenset({"true", "yes", "on"})
_DIGITS = re.compile(r"[0-9]{1,12}")
_HOPS = re.compile(r"[0-9]{1,2}")
_HEX24 = re.compile(r"[0-9a-f]{24}")
_HEX8 = re.compile(r"[0-9a-f]{8}")
_DISPLAY = re.compile(rf"^(.*) #[0-9a-f]{{{SUFFIX_CHARS}}}$")
_DEFAULT_PORTS = {"http": "80", "https": "443"}


def cookie_name(base: str, secure: bool) -> str:
    """Over https the `__Host-` prefix makes the browser refuse a cookie set by a sibling domain or without Secure."""
    return f"__Host-{base}" if secure else base


def display_name(holder: str | None) -> str | None:
    """A holder as `Name #ab12` without its short id, for lists and chips. The timeline keeps the full form."""
    if holder is None:
        return None
    found = _DISPLAY.match(holder)
    return found.group(1) if found else holder


def proxy_hops(trust_proxy: str) -> int:
    """How many proxy hops to believe. Anything but a switch or a whole number is refused, never guessed."""
    value = trust_proxy.strip().lower()
    if value in _FALSE:
        return 0
    if value in _TRUE:
        return 1
    if _HOPS.fullmatch(value) and 0 < int(value) <= MAX_PROXY_HOPS:
        return int(value)
    raise ConfigError([f"TRUST_PROXY: use true, false or a number of proxy hops from 1 to {MAX_PROXY_HOPS}"])


def validated_hops(settings: Settings) -> int:
    return proxy_hops(settings.trust_proxy)


def client_address(headers: Headers, remote: str | None, hops: int) -> str:
    """The address of the client. With a trusted proxy it is the entry of X-Forwarded-For the nearest hop added."""
    forwarded = headers.get("x-forwarded-for") if hops else None
    if forwarded:
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        if parts:
            return parts[max(0, len(parts) - hops)]
    return remote or "unknown"


def address_key(address: str) -> str:
    """What the lockout counts by. An IPv6 address counts as its /64, since one subscriber holds the whole block."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return address[:64]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


@dataclass(frozen=True)
class Origin:
    protocol: str  # "http" or "https"
    host: str  # as the browser addressed it, lower case, with the port


def request_origin(headers: Headers, scheme: str, hops: int) -> Origin:
    """The address the browser used. Proxy headers count only when a proxy is trusted."""
    protocol = scheme if scheme in {"http", "https"} else "http"
    host = headers.get("host", "").strip().lower()
    if hops:
        forwarded_proto = headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        forwarded_host = headers.get("x-forwarded-host", "").split(",")[0].strip().lower()
        if forwarded_proto in {"http", "https"}:
            protocol = forwarded_proto
        if forwarded_host:
            host = forwarded_host
    return Origin(protocol, host)


def host_name(host: str) -> str:
    """The host name of a Host value without its port. An IPv6 address loses its brackets."""
    if host.startswith("["):
        return host[1 : host.find("]")] if "]" in host else host[1:]
    return host.split(":", 1)[0]


def _without_default_port(scheme: str, host: str) -> str:
    name, separator, port = host.rpartition(":")
    if separator and port == _DEFAULT_PORTS.get(scheme) and not name.endswith(":") and "]" not in port:
        return name
    return host


def is_loopback(origin: Origin) -> bool:
    return host_name(origin.host) in LOOPBACK_HOSTS


def is_secure(origin: Origin) -> bool:
    """True over TLS, and for any address that is not plain http to a loopback name. Cookies use it."""
    return origin.protocol == "https" or not is_loopback(origin)


def same_origin(headers: Headers, origin: Origin) -> bool:
    """A browser sends Origin on a cross site POST. It must match scheme, host and port of the address in use.

    Without an Origin header the request passes unless Fetch Metadata says it came from another site.
    """
    declared = headers.get("origin")
    if declared is None:
        site = headers.get("sec-fetch-site")
        return site is None or site in {"same-origin", "none"}
    scheme, separator, rest = declared.partition("://")
    scheme = scheme.lower()
    if not separator or scheme not in {"http", "https"}:
        return False
    return scheme == origin.protocol and _without_default_port(scheme, rest.rstrip("/").lower()) == (
        _without_default_port(origin.protocol, origin.host)
    )


# ---- counters and revocations ----------------------------------------------------------------------------------


class Counters(Protocol):
    """Fixed window counters. `DbCounter` keeps them in the database, `MemoryCounters` in this process."""

    def add(self, key: str, window_seconds: int) -> int: ...

    def count(self, key: str, window_seconds: int) -> int: ...

    def reset(self, key: str) -> None: ...

    def retry_after(self, window_seconds: int) -> int: ...


class Revocations(Protocol):
    def revoke(self, session_id: str, expires: int) -> None: ...

    def revoked(self, session_id: str) -> bool: ...


class MemoryCounters:
    def __init__(self, clock: Callable[[], float] = time.time, max_keys: int = MAX_TRACKED_KEYS) -> None:
        self._clock = clock
        self._max_keys = max_keys
        self._rows: dict[str, tuple[int, int]] = {}
        self._lock = threading.Lock()

    def _start(self, window_seconds: int) -> int:
        now = int(self._clock())
        return now - now % window_seconds

    def add(self, key: str, window_seconds: int) -> int:
        with self._lock:
            start = self._start(window_seconds)
            row = self._rows.pop(key, None)
            total = row[1] + 1 if row and row[0] == start else 1
            while len(self._rows) >= self._max_keys:
                del self._rows[next(iter(self._rows))]
            self._rows[key] = (start, total)
            return total

    def count(self, key: str, window_seconds: int) -> int:
        with self._lock:
            row = self._rows.get(key)
            return row[1] if row and row[0] == self._start(window_seconds) else 0

    def reset(self, key: str) -> None:
        with self._lock:
            self._rows.pop(key, None)

    def retry_after(self, window_seconds: int) -> int:
        return max(1, self._start(window_seconds) + window_seconds - int(self._clock()))


class MemoryRevocations:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._ids: dict[str, int] = {}
        self._lock = threading.Lock()

    def revoke(self, session_id: str, expires: int) -> None:
        with self._lock:
            now = self._clock()
            for old, until in list(self._ids.items()):
                if until <= now:
                    del self._ids[old]
            self._ids[session_id] = expires

    def revoked(self, session_id: str) -> bool:
        with self._lock:
            until = self._ids.get(session_id)
            return until is not None and until > self._clock()

    def __len__(self) -> int:
        with self._lock:
            return sum(1 for until in self._ids.values() if until > self._clock())


class DbRevocations:
    def __init__(self, db: Database) -> None:
        self.db = db

    def revoke(self, session_id: str, expires: int) -> None:
        self.db.revoke_session(session_id, datetime.fromtimestamp(expires, UTC))

    def revoked(self, session_id: str) -> bool:
        return self.db.session_revoked(session_id)


# ---- sessions and staff ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Staff:
    """Who is acting. `holder` is what a thread stores, `limit_key` is what the send limiter counts by."""

    name: str
    staff_id: str
    session_id: str

    @property
    def holder(self) -> str:
        return f"{self.name} #{self.staff_id[:SUFFIX_CHARS]}"

    @property
    def limit_key(self) -> str:
        return self.staff_id


@dataclass(frozen=True)
class Session:
    expires: int
    id: str
    staff_id: str
    name: str


@dataclass(frozen=True)
class LoginResult:
    ok: bool
    status: int = 200
    error: str = ""
    code: str = ""
    retry_after: int | None = None
    #: The Set-Cookie header values to send, session cookie first.
    cookies: tuple[str, ...] = ()
    staff: str | None = None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def clean_login_name(name: str, fallback: str) -> str:
    cleaned = " ".join("".join(ch for ch in name if ch.isprintable()).split())[:MAX_NAME_CHARS].strip()
    return cleaned or fallback


def stable_staff_id(name: str) -> str:
    """An id that depends only on the name. For the demo and the tests, where a seeded thread must match a login."""
    return hashlib.sha256(f"stable-staff:{name}".encode()).hexdigest()[:8]


def stable_holder(name: str) -> str:
    return f"{name} #{stable_staff_id(name)[:SUFFIX_CHARS]}"


class AdminAuth:
    """The admin password and the session cookie. With an empty password every request counts as signed in."""

    def __init__(
        self,
        password: str,
        session_secret: str,
        *,
        hops: int = 0,
        clock: Callable[[], float] = time.time,
        max_checks: int = MAX_CONCURRENT_CHECKS,
        default_staff: str = DEFAULT_STAFF,
        counters: Counters | None = None,
        revocations: Revocations | None = None,
        stable_staff_ids: bool = False,
    ) -> None:
        self.hops = hops
        self.default_staff = clean_login_name(default_staff, DEFAULT_STAFF)
        self._stable = stable_staff_ids
        self._required = password != ""
        self._clock = clock
        self._max_checks = max_checks
        # The key comes from SESSION_SECRET only. Without one (a laptop) it is random, so sessions end with the process.
        self._key = hmac.new(
            (session_secret or secrets.token_hex(32)).encode(), b"support-console-session", hashlib.sha256
        ).digest()
        self.counters: Counters = MemoryCounters(clock) if counters is None else counters
        self.revocations: Revocations = MemoryRevocations(clock) if revocations is None else revocations
        self._lock = threading.Lock()
        self._checking = 0
        # Both sides of a check are scrypt keys made with a salt that is new for each process.
        self._salt = secrets.token_bytes(16)
        self._expected = self._derive(password) if password else b""

    @property
    def required(self) -> bool:
        return self._required

    def _derive(self, password: str) -> bytes:
        return hashlib.scrypt(password.encode(), salt=self._salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=KEY_BYTES)

    def _sign(self, label: str, *parts: str) -> str:
        message = f"{label}:{'.'.join(parts)}".encode()
        return _b64(hmac.new(self._key, message, hashlib.sha256).digest())

    # -- reading cookies

    def _read(self, cookie: str | None) -> Session | None:
        parts = (cookie or "").split(".")
        if len(parts) != 5:
            return None
        expires, session_id, staff_id, name, signature = parts
        shaped = _DIGITS.fullmatch(expires) and _HEX24.fullmatch(session_id) and _HEX8.fullmatch(staff_id)
        if not (shaped and signature):
            return None
        expected = self._sign("session", expires, session_id, staff_id, name)
        if int(expires) <= self._clock() or not safe_equal(signature, expected):
            return None
        try:
            display = _unb64(name).decode()
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
        return Session(int(expires), session_id, staff_id, display)

    def session(self, cookie: str | None) -> Session | None:
        """The live session in a cookie, or None. Without a password there is no session and every request is let in."""
        session = self._read(cookie)
        if session is None or self.revocations.revoked(session.id):
            return None
        return session

    def signed_in(self, cookie: str | None) -> bool:
        return not self.required or self.session(cookie) is not None

    def staff(self, cookie: str | None) -> Staff | None:
        """The staff member of a request: from the session, or the default one when the console has no password."""
        if not self.required:
            return Staff(self.default_staff, LOCAL_STAFF_ID, "local")
        session = self.session(cookie)
        return Staff(session.name, session.staff_id, session.id) if session else None

    def require(self, cookie: str | None) -> Staff:
        staff = self.staff(cookie)
        if staff is None:
            raise ApiError(401, "Sign in to continue.", "unauthorized")
        return staff

    def revoke(self, cookie: str | None) -> None:
        """End the session in a cookie. A cookie that is not valid changes nothing."""
        session = self._read(cookie)
        if session is not None:
            self.revocations.revoke(session.id, session.expires)

    def _staff_id(self, staff_cookie: str | None, name: str) -> str:
        """The staff id this browser already has, or a new one. The demo and the tests derive it from the name."""
        if self._stable:
            return stable_staff_id(name)
        staff_id, _, signature = (staff_cookie or "").partition(".")
        if _HEX8.fullmatch(staff_id) and safe_equal(signature, self._sign("staff", staff_id)):
            return staff_id
        return secrets.token_hex(4)

    # -- cookies to send

    def cookie_header(self, name: str, value: str, max_age: int, secure: bool) -> str:
        suffix = "; Secure" if secure else ""
        return f"{cookie_name(name, secure)}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{suffix}"

    def logout_cookie(self, secure: bool) -> str:
        return self.cookie_header(SESSION_COOKIE, "", 0, secure)

    # -- login

    def _enter(self) -> bool:
        with self._lock:
            if self._checking >= self._max_checks:
                return False
            self._checking += 1
            return True

    def _leave(self) -> None:
        with self._lock:
            self._checking -= 1

    def _refused(self, window: int, message: str = "Too many attempts. Try again in a few minutes.") -> LoginResult:
        return LoginResult(False, 429, message, "rate_limited", self.counters.retry_after(window))

    def login(
        self, address: str, password: str, name: str, secure: bool, staff_cookie: str | None = None
    ) -> LoginResult:
        """Check a password. An attempt is counted against the address before its password is compared.

        A right password clears that address's count. Failures are also counted across all addresses, and past
        the global limit every login is refused for a minute. At most a few checks run at once, and an attempt
        beyond that is turned away, because each one spends memory and time on the hash.
        """
        if not self.required:
            return LoginResult(True, staff=self.default_staff)
        key = f"login:{address_key(address)}"
        if self.counters.count("login-lock", GLOBAL_LOCK_SECONDS) > 0:
            return self._refused(GLOBAL_LOCK_SECONDS, "Too many failed sign ins. Try again in a minute.")
        if self.counters.count(key, ADDRESS_WINDOW_SECONDS) >= ADDRESS_LIMIT:
            return self._refused(ADDRESS_WINDOW_SECONDS)
        if not self._enter():
            return LoginResult(False, 429, "The server is busy checking passwords. Try again in a moment.", "busy", 1)
        try:
            if self.counters.add(key, ADDRESS_WINDOW_SECONDS) > ADDRESS_LIMIT:
                return self._refused(ADDRESS_WINDOW_SECONDS)
            matches = len(password) <= MAX_PASSWORD_CHARS and hmac.compare_digest(
                self._derive(password), self._expected
            )
        finally:
            self._leave()
        if not matches:
            if self.counters.add("login-failures", GLOBAL_WINDOW_SECONDS) >= GLOBAL_LIMIT:
                self.counters.add("login-lock", GLOBAL_LOCK_SECONDS)
            return LoginResult(False, 401, "That password is not right.", "bad_password")
        self.counters.reset(key)
        staff = clean_login_name(name, self.default_staff)
        staff_id = self._staff_id(staff_cookie, staff)
        expires = str(int(self._clock()) + SESSION_SECONDS)
        session_id = secrets.token_hex(12)
        encoded = _b64(staff.encode())
        signature = self._sign("session", expires, session_id, staff_id, encoded)
        value = ".".join((expires, session_id, staff_id, encoded, signature))
        staff_value = f"{staff_id}.{self._sign('staff', staff_id)}"
        return LoginResult(
            True,
            cookies=(
                self.cookie_header(SESSION_COOKIE, value, SESSION_SECONDS, secure),
                self.cookie_header(STAFF_COOKIE, staff_value, STAFF_COOKIE_SECONDS, secure),
            ),
            staff=staff,
        )


def auth_of(request: Request) -> AdminAuth:
    auth: AdminAuth = request.app.state.auth
    return auth


def request_is_secure(request: Request) -> bool:
    return is_secure(request_origin(request.headers, request.url.scheme, auth_of(request).hops))


def session_cookie(request: Request) -> str | None:
    """The session cookie under the name that fits this address. A plain cookie is never read over https."""
    return request.cookies.get(cookie_name(SESSION_COOKIE, request_is_secure(request)))


def staff_cookie(request: Request) -> str | None:
    return request.cookies.get(cookie_name(STAFF_COOKIE, request_is_secure(request)))


def require_staff(request: Request) -> Staff:
    """A route dependency: the signed in staff member, or a 401."""
    return auth_of(request).require(session_cookie(request))

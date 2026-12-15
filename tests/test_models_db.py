from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from support_bot.db import Database
from support_bot.models import Base, Contact, Message, Thread, new_id
from support_bot.ratelimit import DbCounter, DbRateLimiter, RateLimiter

from .conftest import Env, FakeClock

Make = Callable[..., Env]


def add_thread(env: Env, phone: str = "+14155550150") -> tuple[Contact, Thread]:
    with env.state.db.session() as session:
        contact = Contact(phone=phone)
        session.add(contact)
        session.flush()
        thread = Thread(contact_id=contact.id)
        session.add(thread)
        session.commit()
        return contact, thread


def test_every_table_is_created(env: Env) -> None:
    names = set(inspect(env.state.db.engine).get_table_names())
    assert set(Base.metadata.tables) <= names


def test_a_phone_number_has_one_contact_and_one_thread(env: Env) -> None:
    contact, _ = add_thread(env)
    with env.state.db.session() as session:
        session.add(Contact(phone=contact.phone))
        with pytest.raises(IntegrityError):
            session.commit()
    with env.state.db.session() as session:
        session.add(Thread(contact_id=contact.id))
        with pytest.raises(IntegrityError):
            session.commit()


def test_a_thread_state_outside_the_machine_is_refused_by_the_database(env: Env) -> None:
    contact = Contact(phone="+14155550151")
    with env.state.db.session() as session:
        session.add(contact)
        session.flush()
        session.add(Thread(contact_id=contact.id, state="paused"))
        with pytest.raises(IntegrityError):
            session.commit()


def message(thread: Thread, **fields: object) -> Message:
    values: dict[str, object] = {"thread_id": thread.id, "direction": "in", "sender": "customer", "body": "hi"}
    return Message(**{**values, **fields})


def test_an_inbound_id_and_an_idempotency_key_are_unique_but_empty_values_are_not(env: Env) -> None:
    _, thread = add_thread(env)
    with env.state.db.session() as session:
        session.add_all([message(thread), message(thread)])  # no ids, no keys: any number is fine
        session.add_all([message(thread, inbound_message_id="sm_1"), message(thread, idempotency_key="k1")])
        session.commit()
    for field in ("inbound_message_id", "idempotency_key", "sent_message_id"):
        with env.state.db.session() as session:
            session.add(message(thread, **{field: "dup"}))
            session.commit()
        with env.state.db.session() as session:
            session.add(message(thread, **{field: "dup"}))
            with pytest.raises(IntegrityError):
                session.commit()


def test_times_come_back_as_aware_utc_whatever_zone_they_were_saved_in(env: Env) -> None:
    plus_five = timezone(timedelta(hours=5))
    saved = datetime(2026, 12, 14, 12, 30, tzinfo=plus_five)
    with env.state.db.session() as session:
        contact = Contact(phone="+14155550152", last_inbound_at=saved)
        session.add(contact)
        session.commit()
        contact_id = contact.id
    with env.state.db.session() as session:
        loaded = session.get(Contact, contact_id)
        assert loaded is not None
        assert loaded.last_inbound_at == datetime(2026, 12, 14, 7, 30, tzinfo=UTC)
        assert loaded.last_inbound_at.tzinfo is UTC


def test_a_naive_time_is_refused_instead_of_guessed(env: Env) -> None:
    with env.state.db.session() as session:
        session.add(Contact(phone="+14155550153", last_inbound_at=datetime(2026, 12, 14, 12, 30)))
        with pytest.raises(Exception, match="naive"):
            session.commit()


def test_ids_sort_in_creation_order() -> None:
    ids = [new_id() for _ in range(200)]
    assert ids == sorted(ids)
    assert len(set(ids)) == 200
    assert all(len(item) == 32 for item in ids)


def test_an_older_database_is_upgraded_in_place_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE contacts (id VARCHAR(32) PRIMARY KEY, phone VARCHAR(20) NOT NULL UNIQUE)")
    old.execute("INSERT INTO contacts (id, phone) VALUES ('c1', '+14155550160')")
    old.commit()
    old.close()

    db = Database(f"sqlite:///{path}")
    try:
        assert {"contacts.name", "contacts.opted_out", "contacts.channel", "contacts.last_inbound_at"} <= set(
            db.upgraded
        )
        with db.session() as session:
            row = session.get(Contact, "c1")
            assert row is not None
            assert (row.phone, row.opted_out, row.channel, row.name) == ("+14155550160", False, "unknown", None)
        assert "threads" in inspect(db.engine).get_table_names()
    finally:
        db.dispose()

    again = Database(f"sqlite:///{path}")
    try:
        assert again.upgraded == []
    finally:
        again.dispose()


def test_an_event_id_is_claimed_once_even_when_deliveries_race(env: Env) -> None:
    db = env.state.db
    assert db.claim_event("evt_1", "message.received") is True
    assert db.claim_event("evt_1", "message.received") is False
    db.release_event("evt_1")
    assert db.claim_event("evt_1", "message.received") is True

    barrier = threading.Barrier(8)

    def claim() -> bool:
        barrier.wait()
        return db.claim_event("evt_race", "message.received")

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: claim(), range(8)))
    assert results.count(True) == 1


def test_the_database_answers_a_ping(env: Env) -> None:
    assert env.state.db.ping() is True


# ---- limiters ---------------------------------------------------------------------------------------------------


def test_db_limiter_allows_the_limit_then_refuses_until_the_window_ends(env: Env) -> None:
    clock = FakeClock(datetime(2026, 12, 14, 15, 0, 5, tzinfo=UTC))
    limiter = DbRateLimiter(env.state.db, 3, 60, clock, scope="t:")
    assert [limiter.allow("t:a") for _ in range(5)] == [True, True, True, False, False]
    assert limiter.allow("t:b") is True
    clock.set(datetime(2026, 12, 14, 15, 0, 59, tzinfo=UTC))
    assert limiter.allow("t:a") is False
    assert limiter.retry_after() == 1
    clock.set(datetime(2026, 12, 14, 15, 1, 0, tzinfo=UTC))
    assert [limiter.allow("t:a") for _ in range(4)] == [True, True, True, False]


def test_db_limiter_is_shared_by_every_instance_on_the_same_database(env: Env) -> None:
    clock = FakeClock()
    other = Database(env.settings.resolved_database_url)
    try:
        first = DbRateLimiter(env.state.db, 2, 3600, clock, scope="t:")
        second = DbRateLimiter(other, 2, 3600, clock, scope="t:")
        assert [first.allow("t:k"), second.allow("t:k"), first.allow("t:k"), second.allow("t:k")] == [
            True,
            True,
            False,
            False,
        ]
    finally:
        other.dispose()


def test_db_limiter_never_lets_a_race_past_the_limit(env: Env) -> None:
    limiter = DbRateLimiter(env.state.db, 5, 3600, FakeClock(), scope="t:")
    barrier = threading.Barrier(16)

    def hit() -> bool:
        barrier.wait()
        return limiter.allow("t:burst")

    with ThreadPoolExecutor(16) as pool:
        results = list(pool.map(lambda _: hit(), range(16)))
    assert results.count(True) == 5


def test_db_limiter_count_joins_the_callers_transaction(env: Env) -> None:
    limiter = DbRateLimiter(env.state.db, 1, 3600, FakeClock(), scope="t:")
    with env.state.db.session() as session:
        assert limiter.allow("t:tx", session) is True
        session.rollback()
    assert limiter.allow("t:tx") is True  # the rolled back use was not counted
    assert limiter.allow("t:tx") is False


def test_old_windows_are_removed_when_a_new_one_starts(env: Env) -> None:
    clock = FakeClock()
    limiter = DbRateLimiter(env.state.db, 5, 60, clock, scope="t:")
    limiter.allow("t:old")
    clock.advance(hours=3)
    limiter.allow("t:new")
    with env.state.db.session() as session:
        keys = set(session.execute(text("SELECT key FROM rate_counters")).scalars())
    assert keys == {"t:new"}


def test_memory_limiter_slides() -> None:
    now = [0.0]
    limiter = RateLimiter(2, 10, lambda: now[0])
    assert limiter.allow("k") is True
    assert limiter.allow("k") is True
    assert limiter.blocked("k") is True
    assert limiter.allow("k") is False
    now[0] = 9.9
    assert limiter.allow("k") is False
    now[0] = 10.1
    assert limiter.allow("k") is True  # the first two hits have aged out
    limiter.clear("k")
    assert limiter.blocked("k") is False


def test_a_limiter_needs_a_scope_and_refuses_keys_outside_it(env: Env) -> None:
    with pytest.raises(ValueError, match="scope"):
        DbRateLimiter(env.state.db, 1, 60, FakeClock())
    limiter = DbRateLimiter(env.state.db, 1, 60, FakeClock(), scope="t:")
    with pytest.raises(ValueError, match="outside the scope"):
        limiter.allow("other:key")


def test_staff_sends_do_not_reset_the_bots_hourly_count(env: Env) -> None:
    """The hourly bot window and the per minute staff window share a table. One must never prune the other."""
    clock = FakeClock()
    bot = DbRateLimiter(env.state.db, 3, 3600, clock, scope="bot:")
    staff = DbRateLimiter(env.state.db, 20, 60, clock, scope="staff:")
    assert [bot.allow("bot:c1") for _ in range(4)] == [True, True, True, False]
    for minute in range(1, 6):
        clock.advance(minutes=1)
        assert staff.allow("staff:dana") is True  # a new minute row each time, each one prunes old staff rows
        assert bot.allow("bot:c1") is False, f"the bot cap was wiped after {minute} minutes"
    clock.advance(hours=1)
    assert bot.allow("bot:c1") is True


def test_pruning_stays_inside_the_scope_of_the_limiter(env: Env) -> None:
    clock = FakeClock()
    staff = DbRateLimiter(env.state.db, 5, 60, clock, scope="staff:")
    staff.allow("staff:a")
    other = DbRateLimiter(env.state.db, 5, 3600, clock, scope="bot:")
    other.allow("bot:x")
    clock.advance(hours=3)
    staff.allow("staff:b")
    with env.state.db.session() as session:
        keys = set(session.execute(text("SELECT key FROM rate_counters")).scalars())
    assert keys == {"staff:b", "bot:x"}


def test_a_counter_counts_in_windows_and_resets(env: Env) -> None:
    clock = FakeClock(datetime(2026, 12, 14, 15, 0, 5, tzinfo=UTC))
    counter = DbCounter(env.state.db, clock)
    assert [counter.add("login:ip1", 300) for _ in range(3)] == [1, 2, 3]
    assert counter.count("login:ip1", 300) == 3
    assert counter.count("login:ip2", 300) == 0
    assert counter.retry_after(300) == 295
    clock.advance(minutes=5)
    assert counter.count("login:ip1", 300) == 0
    assert counter.add("login:ip1", 300) == 1
    counter.reset("login:ip1")
    assert counter.count("login:ip1", 300) == 0


def test_a_counter_never_removes_another_keys_rows(env: Env) -> None:
    clock = FakeClock()
    counter = DbCounter(env.state.db, clock)
    counter.add("hourly", 3600)
    counter.add("minutely", 60)
    clock.advance(minutes=30)
    counter.add("minutely", 60)  # starts a new row and prunes only its own old one
    with env.state.db.session() as session:
        rows = session.execute(text("SELECT key, count FROM rate_counters ORDER BY key")).all()
    assert [tuple(row) for row in rows] == [("hourly", 1), ("minutely", 1)]


def test_concurrent_counter_adds_are_all_counted(env: Env) -> None:
    counter = DbCounter(env.state.db, FakeClock())
    barrier = threading.Barrier(10)

    def bump(_: int) -> int:
        barrier.wait()
        return counter.add("burst", 3600)

    with ThreadPoolExecutor(10) as pool:
        results = sorted(pool.map(bump, range(10)))
    assert results == list(range(1, 11))


def test_a_signed_out_session_stays_revoked_until_it_expires(env: Env) -> None:
    db = env.state.db
    assert db.session_revoked("s1") is False
    db.revoke_session("s1", datetime.now(UTC) + timedelta(hours=12))
    db.revoke_session("s1", datetime.now(UTC) + timedelta(hours=12))  # twice is fine
    assert db.session_revoked("s1") is True
    assert db.session_revoked("s2") is False
    db.revoke_session("old", datetime.now(UTC) - timedelta(hours=1))
    db.revoke_session("s3", datetime.now(UTC) + timedelta(hours=1))  # also removes expired rows
    assert db.session_revoked("old") is False
    assert db.session_revoked("s1") is True


def test_database_errors_do_not_print_sql_parameters(env: Env) -> None:
    from sqlalchemy.exc import IntegrityError

    add_thread(env, "+14155550199")
    with env.state.db.session() as session:
        session.add(Contact(phone="+14155550199", name="Visible Name"))
        with pytest.raises(IntegrityError) as caught:
            session.commit()
    text = str(caught.value)
    assert "[parameters:" not in text
    assert "Visible Name" not in text


def test_a_sqlite_file_in_a_folder_that_does_not_exist_yet_is_created(tmp_path: Path) -> None:
    path = tmp_path / "data" / "nested" / "support.db"
    assert not path.parent.exists()
    db = Database(f"sqlite:///{path}")
    try:
        assert path.parent.is_dir()
        assert db.ping() is True
        assert path.is_file()
    finally:
        db.dispose()


def test_an_in_memory_sqlite_database_creates_no_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    db = Database("sqlite:///:memory:")
    try:
        assert db.ping() is True
    finally:
        db.dispose()
    assert list(tmp_path.iterdir()) == []


def test_the_doctor_database_check_creates_the_folder_like_the_app_does(tmp_path: Path) -> None:
    from support_bot.cli import _check_database
    from support_bot.config import Settings

    settings = Settings.model_validate(
        {
            "admin_password": "a long enough password",
            "session_secret": "s" * 32,
            "database_path": str(tmp_path / "data" / "x.db"),
        }
    )
    check = _check_database(settings)
    assert (check.level, check.detail) == ("ok", "sqlite database reachable")
    assert (tmp_path / "data").is_dir()


def test_a_threads_table_from_before_sender_profiles_gains_the_account_column(tmp_path: Path) -> None:
    path = tmp_path / "old-threads.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE contacts (id VARCHAR(32) PRIMARY KEY, phone VARCHAR(20) NOT NULL UNIQUE)")
    old.execute(
        "CREATE TABLE threads (id VARCHAR(32) PRIMARY KEY, contact_id VARCHAR(32) NOT NULL UNIQUE, "
        "state VARCHAR(16) NOT NULL, misses INTEGER NOT NULL DEFAULT 0, opened_at DATETIME, "
        "state_changed_at DATETIME, last_message_at DATETIME)"
    )
    old.execute("INSERT INTO contacts (id, phone) VALUES ('c1', '+14155550161')")
    old.execute("INSERT INTO threads (id, contact_id, state) VALUES ('t1', 'c1', 'bot')")
    old.commit()
    old.close()

    db = Database(f"sqlite:///{path}")
    try:
        assert "threads.sent_account_id" in db.upgraded
        with db.session() as session:
            row = session.get(Thread, "t1")
            assert row is not None
            assert row.sent_account_id is None
            row.sent_account_id = "acct_profile_1"
            session.commit()
    finally:
        db.dispose()
    again = Database(f"sqlite:///{path}")
    try:
        assert again.upgraded == []
    finally:
        again.dispose()


def test_the_account_column_is_added_with_a_type_both_sqlite_and_postgres_accept() -> None:
    from sqlalchemy.dialects import postgresql, sqlite

    column = Thread.__table__.c.sent_account_id
    assert column.nullable
    assert column.type.compile(dialect=postgresql.dialect()) == "VARCHAR(80)"  # type: ignore[no-untyped-call]
    assert column.type.compile(dialect=sqlite.dialect()) == "VARCHAR(80)"

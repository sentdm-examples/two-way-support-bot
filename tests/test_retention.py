from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from support_bot.models import Message, RateCounter, RevokedSession, ThreadEvent, WebhookEvent

from .conftest import PHONE, PHONE_B, Env

Make = Callable[..., Env]


def count(env: Env, column: object) -> int:
    with env.state.db.session() as session:
        return session.scalar(select(func.count()).select_from(column)) or 0  # type: ignore[arg-type]


def test_webhook_claims_older_than_a_day_are_removed_and_newer_ones_kept(env: Env) -> None:
    now = env.clock()
    with env.state.db.session() as session:
        session.add_all(
            [
                WebhookEvent(id="old", event="message.received", received_at=now - timedelta(days=1, minutes=1)),
                WebhookEvent(id="recent", event="message.received", received_at=now - timedelta(hours=23)),
            ]
        )
        session.commit()
    result = env.state.retention.prune()
    assert result.webhook_events == 1
    with env.state.db.session() as session:
        assert set(session.scalars(select(WebhookEvent.id))) == {"recent"}


def test_rate_counters_older_than_two_days_go_but_failure_counters_stay(env: Env) -> None:
    now = env.clock()
    with env.state.db.session() as session:
        session.add_all(
            [
                RateCounter(key="bot:old", window_start=now - timedelta(days=2, hours=1), count=4),
                RateCounter(key="bot:fresh", window_start=now - timedelta(days=1), count=4),
                RateCounter(key="webhook_failures:evt_1", window_start=datetime(2100, 1, 1, tzinfo=UTC), count=1),
            ]
        )
        session.commit()
    assert env.state.retention.prune().rate_counters == 1
    with env.state.db.session() as session:
        assert set(session.scalars(select(RateCounter.key))) == {"bot:fresh", "webhook_failures:evt_1"}


def test_expired_sign_outs_are_removed(env: Env) -> None:
    now = env.clock()
    with env.state.db.session() as session:
        session.add_all(
            [
                RevokedSession(id="gone", expires_at=now - timedelta(minutes=1)),
                RevokedSession(id="live", expires_at=now + timedelta(hours=5)),
            ]
        )
        session.commit()
    assert env.state.retention.prune().revoked_sessions == 1
    assert env.state.db.session_revoked("live") is True


def test_nothing_in_a_thread_is_removed_unless_retention_days_is_set(env: Env) -> None:
    env.inbound("agent")
    env.state.threads.take(env.thread().id, "Dana")
    env.state.threads.close(env.thread().id, "Dana", "done")
    before = (count(env, ThreadEvent), count(env, Message))
    env.clock.advance(days=400)
    assert env.state.retention.prune().thread_events == 0
    assert (count(env, ThreadEvent), count(env, Message)) == before


def test_old_events_of_closed_threads_are_removed_when_retention_is_set(make_env: Make) -> None:
    env = make_env(retention_days=90)
    env.inbound("agent", phone=PHONE)
    env.state.threads.take(env.thread(PHONE).id, "Dana")
    env.state.threads.close(env.thread(PHONE).id, "Dana", "done")
    env.inbound("agent", phone=PHONE_B)  # stays open
    messages = count(env, Message)
    env.clock.advance(days=89)
    assert env.state.retention.prune().thread_events == 0
    env.clock.advance(days=2)
    result = env.state.retention.prune()
    assert result.thread_events >= 3  # opened, handoff, taken, closed for the closed thread
    assert env.events(PHONE) == []
    assert len(env.events(PHONE_B)) >= 2  # an open thread keeps its whole timeline
    assert count(env, Message) == messages


def test_a_closed_thread_keeps_events_newer_than_the_cutoff(make_env: Make) -> None:
    env = make_env(retention_days=30)
    env.inbound("agent")
    env.state.threads.take(env.thread().id, "Dana")
    env.state.threads.close(env.thread().id, "Dana", "done")
    env.clock.advance(days=20)
    env.state.threads.log(env.thread().id, "note", detail="recent note")
    env.clock.advance(days=15)  # the first events are 35 days old, the note 15
    env.state.retention.prune()
    assert [event.detail for event in env.events()] == ["recent note"]


def test_the_housekeeping_runs_at_most_once_an_hour(env: Env) -> None:
    retention = env.state.retention
    assert retention.run_if_due() is not None
    assert retention.run_if_due() is None
    env.clock.advance(minutes=59)
    assert retention.run_if_due() is None
    env.clock.advance(minutes=2)
    assert retention.run_if_due() is not None

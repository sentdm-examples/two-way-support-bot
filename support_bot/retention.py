"""Housekeeping: remove rows that have no use any more, so the tables do not grow without limit."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select

from .config import Settings
from .db import Database, affected
from .models import Clock, RateCounter, RevokedSession, Thread, ThreadEvent, WebhookEvent, utcnow
from .ratelimit import DbCounter

WEBHOOK_EVENT_DAYS = 1
RATE_COUNTER_DAYS = 2
RUN_EVERY_SECONDS = 3600
#: Failure counters use a window start far in the future. Only fixed windows that ended long ago are removed here.
FIXED_WINDOW_LIMIT_YEAR = 2090


@dataclass(frozen=True)
class PruneResult:
    webhook_events: int = 0
    rate_counters: int = 0
    revoked_sessions: int = 0
    thread_events: int = 0


def prune(db: Database, settings: Settings, now: datetime) -> PruneResult:
    """Delete webhook claims older than a day, rate counters older than two days and sign-outs that have expired.

    When RETENTION_DAYS is set, also delete the timeline events of closed threads older than that. Messages are kept.
    """
    far_future = now.replace(year=FIXED_WINDOW_LIMIT_YEAR)
    with db.session() as session:
        events = affected(
            session.execute(
                delete(WebhookEvent).where(WebhookEvent.received_at < now - timedelta(days=WEBHOOK_EVENT_DAYS))
            )
        )
        counters = affected(
            session.execute(
                delete(RateCounter).where(
                    RateCounter.window_start < now - timedelta(days=RATE_COUNTER_DAYS),
                    RateCounter.window_start < far_future,
                )
            )
        )
        revoked = affected(session.execute(delete(RevokedSession).where(RevokedSession.expires_at < now)))
        timeline = 0
        if settings.retention_days > 0:
            cutoff = now - timedelta(days=settings.retention_days)
            closed = select(Thread.id).where(Thread.state == "closed", Thread.state_changed_at < cutoff)
            timeline = affected(
                session.execute(delete(ThreadEvent).where(ThreadEvent.at < cutoff, ThreadEvent.thread_id.in_(closed)))
            )
        session.commit()
    return PruneResult(events, counters, revoked, timeline)


class Retention:
    def __init__(self, db: Database, settings: Settings, clock: Clock = utcnow) -> None:
        self.db = db
        self.settings = settings
        self.clock = clock
        self.counter = DbCounter(db, clock)

    def prune(self, now: datetime | None = None) -> PruneResult:
        return prune(self.db, self.settings, now or self.clock())

    def run_if_due(self) -> PruneResult | None:
        """Prune at most once an hour across all instances. Cheap to call from every flush step."""
        if self.counter.add("retention:run", RUN_EVERY_SECONDS) != 1:
            return None
        return self.prune()

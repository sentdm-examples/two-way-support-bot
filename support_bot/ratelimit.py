"""Limiters. `RateLimiter` lives in one process. `DbRateLimiter` counts in the database, so every instance shares it."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import Database, affected
from .models import Clock, RateCounter, utcnow


class RateLimiter:
    """A sliding window per key, held in memory. Fits login lockouts and other per process limits."""

    def __init__(self, limit: int, window_seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window = window_seconds
        self._clock = clock
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [at for at in self._hits.get(key, []) if now - at < self.window]
        if recent:
            self._hits[key] = recent
        else:
            self._hits.pop(key, None)
        return recent

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key, self._clock())) >= self.limit

    def record(self, key: str) -> None:
        with self._lock:
            now = self._clock()
            self._hits[key] = [*self._recent(key, now), now]

    def allow(self, key: str) -> bool:
        with self._lock:
            now = self._clock()
            recent = self._recent(key, now)
            if len(recent) >= self.limit:
                return False
            self._hits[key] = [*recent, now]
            return True

    def clear(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


def window_start(now: datetime, window_seconds: int) -> datetime:
    """The start of the fixed window of `window_seconds` that holds `now`, aligned to the Unix epoch."""
    seconds = int(now.timestamp())
    return datetime.fromtimestamp(seconds - seconds % window_seconds, tz=UTC)


def _bump(session: Session, key: str, start: datetime, limit: int | None) -> bool:
    """Add one to a window row. With a `limit`, only while the row is below it. False when no row was changed."""
    condition = [RateCounter.key == key, RateCounter.window_start == start]
    if limit is not None:
        condition.append(RateCounter.count < limit)
    bumped = update(RateCounter).where(*condition).values(count=RateCounter.count + 1)
    return affected(session.execute(bumped)) == 1


def _first_use(session: Session, key: str, start: datetime) -> bool:
    """Create the window row with a count of one. False when another writer created it first."""
    try:
        with session.begin_nested():
            session.execute(insert(RateCounter).values(key=key, window_start=start, count=1))
    except IntegrityError:
        return False
    return True


class DbRateLimiter:
    """A fixed window per key kept in the database. A burst of up to twice the limit is possible across a boundary.

    Every key of one limiter must start with its `scope`, for example `bot:`. Old windows are pruned within the
    scope only, so two limiters with different windows never delete each other's rows.
    """

    def __init__(
        self, db: Database, limit: int, window_seconds: int, clock: Clock = utcnow, *, scope: str = ""
    ) -> None:
        if not scope:
            raise ValueError("A limiter needs a key scope such as 'bot:' so that pruning stays within its own rows.")
        self.db = db
        self.limit = limit
        self.window = window_seconds
        self.scope = scope
        self._clock = clock

    def allow(self, key: str, session: Session | None = None) -> bool:
        """Count one use of `key`. False when the window is already full, and nothing is counted then.

        With a `session` the count joins the caller's transaction, so it is kept or undone together with the
        caller's own writes. Without one the count is committed at once.
        """
        if not key.startswith(self.scope):
            raise ValueError(f"The key {key!r} is outside the scope {self.scope!r} of this limiter.")
        if session is not None:
            return self._count(session, key)
        with self.db.session() as own:
            allowed = self._count(own, key)
            own.commit()
            return allowed

    def _count(self, session: Session, key: str) -> bool:
        start = window_start(self._clock(), self.window)
        if _bump(session, key, start, self.limit):
            return True
        present = session.scalar(
            select(func.count())
            .select_from(RateCounter)
            .where(RateCounter.key == key, RateCounter.window_start == start)
        )
        if present:
            return False
        stale = start - timedelta(seconds=self.window)
        session.execute(
            delete(RateCounter).where(
                RateCounter.key.startswith(self.scope, autoescape=True), RateCounter.window_start < stale
            )
        )
        if _first_use(session, key, start):
            return True
        return _bump(session, key, start, self.limit)

    def retry_after(self) -> int:
        """Seconds until the current window ends."""
        now = self._clock()
        return max(1, int((window_start(now, self.window) + timedelta(seconds=self.window) - now).total_seconds()))


class DbCounter:
    """Counts events per key in fixed windows in the database, shared by every instance. It never refuses anything.

    Old windows are pruned for the same key only, so a counter never touches another key's rows. Rows of keys that
    stop being used are removed by the retention job.
    """

    def __init__(self, db: Database, clock: Clock = utcnow) -> None:
        self.db = db
        self._clock = clock

    def add(self, key: str, window_seconds: int, session: Session | None = None) -> int:
        """Count one event for `key` in the current window and return the new count.

        With a `session` the count joins the caller's transaction and the caller commits it.
        """
        if session is not None:
            return self._add(session, key, window_seconds)
        with self.db.session() as own:
            total = self._add(own, key, window_seconds)
            own.commit()
            return total

    def _add(self, session: Session, key: str, window_seconds: int) -> int:
        start = window_start(self._clock(), window_seconds)
        if not _bump(session, key, start, None):
            stale = start - timedelta(seconds=window_seconds)
            session.execute(delete(RateCounter).where(RateCounter.key == key, RateCounter.window_start < stale))
            if not _first_use(session, key, start):
                _bump(session, key, start, None)
        total = session.scalar(
            select(RateCounter.count).where(RateCounter.key == key, RateCounter.window_start == start)
        )
        return int(total or 0)

    def count(self, key: str, window_seconds: int) -> int:
        """The count of `key` in the current window. Nothing is written."""
        start = window_start(self._clock(), window_seconds)
        with self.db.session() as session:
            total = session.scalar(
                select(RateCounter.count).where(RateCounter.key == key, RateCounter.window_start == start)
            )
            session.rollback()
            return int(total or 0)

    def reset(self, key: str) -> None:
        """Forget every window of `key`."""
        with self.db.session() as session:
            session.execute(delete(RateCounter).where(RateCounter.key == key))
            session.commit()

    def retry_after(self, window_seconds: int) -> int:
        """Seconds until the current window ends."""
        now = self._clock()
        end = window_start(now, window_seconds) + timedelta(seconds=window_seconds)
        return max(1, int((end - now).total_seconds()))

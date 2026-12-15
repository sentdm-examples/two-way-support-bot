"""Sends held texts when quiet hours end and retries unconfirmed ones, from a timer or at the end of a request."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable

from fastapi.concurrency import run_in_threadpool

from .outbound import FlushResult, OutboundService
from .retention import Retention

log = logging.getLogger("support_bot")

STEP_LIMIT = 10
MANUAL_LIMIT = 50
MIN_GAP_SECONDS = 2.0


class Flusher:
    """Runs `OutboundService.flush` without ever overlapping itself in one process.

    `step` is the bounded background step that serverless hosting needs: it handles a few messages, at most once every
    couple of seconds, and skips when another step is running. `run` is the full pass for a cron call or a button.
    """

    def __init__(
        self,
        outbound: OutboundService,
        retention: Retention,
        *,
        after_requests: bool = False,
        interval: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.outbound = outbound
        self.retention = retention
        self.after_requests = after_requests
        self.interval = interval
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._last = float("-inf")

    def _prune(self) -> None:
        """Old rows are removed about once an hour across all instances. A failure here never stops the flush."""
        try:
            self.retention.run_if_due()
        except Exception as exc:
            log.warning("The retention job failed with %s.", type(exc).__name__)

    def run(self, limit: int = MANUAL_LIMIT) -> FlushResult:
        with self._lock:
            self._prune()
            result = self.outbound.flush(limit)
            self._last = self._monotonic()
            return result

    def step(self) -> FlushResult | None:
        """One bounded pass. Returns None when it was skipped or failed. Never raises."""
        if self._monotonic() - self._last < MIN_GAP_SECONDS or not self._lock.acquire(blocking=False):
            return None
        try:
            self._last = self._monotonic()
            self._prune()
            return self.outbound.flush(STEP_LIMIT)
        except Exception as exc:
            log.warning("A background flush failed with %s.", type(exc).__name__)
            return None
        finally:
            self._lock.release()

    async def loop(self) -> None:
        """Flush on a timer until cancelled. Used by the long running server."""
        assert self.interval is not None
        while True:
            await asyncio.sleep(self.interval)
            await run_in_threadpool(self.step)

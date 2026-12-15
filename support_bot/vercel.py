"""The app for Vercel. The real app is built on the first request, so a cold start never fails at import.

Vercel has no disk that lasts, so a database that is not Postgres is refused. A bad setting answers 503 with a message
that names it, instead of crashing the function. Held texts are flushed at the end of each webhook and console request,
and by the cron route.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Mapping

from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from .config import ConfigError, load_settings
from .knowledge import KnowledgeError
from .main import create_app
from .state import AppState
from .webhooks import NOT_CONFIGURED

log = logging.getLogger("support_bot")

SQLITE_REFUSED = (
    "DATABASE_URL: Vercel has no disk that lasts between requests, so SQLite cannot be used. "
    "Set DATABASE_URL or POSTGRES_URL to a Postgres address."
)


def build_vercel_app(
    env: Mapping[str, str] | None = None, *, state: AppState | None = None, require_postgres: bool | None = None
) -> FastAPI:
    """Settings from the environment with the defaults Vercel needs, then the app.

    On Vercel (`VERCEL` is set) the proxy count defaults to 1, the public address comes from
    `VERCEL_PROJECT_PRODUCTION_URL` and Postgres is required. Elsewhere the same entry works with any database.
    """
    values = dict(os.environ if env is None else env)
    on_vercel = bool(values.get("VERCEL"))
    if on_vercel and not values.get("TRUST_PROXY", "").strip():
        values["TRUST_PROXY"] = "1"
    production = values.get("VERCEL_PROJECT_PRODUCTION_URL", "").strip().removeprefix("https://").strip("/")
    if production and not values.get("PUBLIC_BASE_URL", "").strip():
        values["PUBLIC_BASE_URL"] = f"https://{production}"
    settings = load_settings(values)
    if (on_vercel if require_postgres is None else require_postgres) and not settings.uses_postgres:
        raise ConfigError([SQLITE_REFUSED])
    return create_app(settings, state, flush_interval=None, flush_after_requests=on_vercel)


class LazyApp(FastAPI):
    """A FastAPI object that builds the real app when the first request arrives and hands every request to it."""

    def __init__(self, factory: Callable[[], FastAPI]) -> None:
        super().__init__(docs_url=None, redoc_url=None, openapi_url=None)
        self._factory = factory
        self._built: FastAPI | None = None
        self._build_lock = threading.Lock()

    def _get(self) -> FastAPI:
        with self._build_lock:
            if self._built is None:
                self._built = self._factory()
            return self._built

    @staticmethod
    def _detail(exc: Exception) -> str:
        """What goes to the log. Never the public answer."""
        if isinstance(exc, ConfigError | KnowledgeError):
            return str(exc)
        # Other errors, such as a refused database connection, can carry an address with a password. Name the type only.
        return (
            f"The app could not start ({type(exc).__name__}). "
            "Check DATABASE_URL, KNOWLEDGE_FILE and the other settings in the Vercel project."
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        try:
            built = await run_in_threadpool(self._get)
        except Exception as exc:
            log.error("The app could not be built. %s", self._detail(exc))
            if scope["type"] != "http":
                return
            response = JSONResponse({"error": NOT_CONFIGURED, "code": "bad_config"}, status_code=503)
            await response(scope, receive, send)
            return
        await built(scope, receive, send)


app = LazyApp(build_vercel_app)

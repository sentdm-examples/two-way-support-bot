"""The FastAPI app. `create_app` serves uvicorn and the tests, `run` is the `python -m support_bot` entry."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import api, webhooks
from .auth import AdminAuth, DbRevocations, validated_hops
from .config import ConfigError, Settings, load_settings
from .errors import ApiError
from .flusher import Flusher
from .knowledge import KnowledgeError
from .middleware import HardeningMiddleware
from .ratelimit import DbCounter
from .readiness import SentAccount
from .state import AppState, build_state

log = logging.getLogger("support_bot")

STATIC_DIR = Path(__file__).resolve().parent / "static"
SHUTDOWN_SECONDS = 10
FLUSH_INTERVAL_SECONDS = 30.0


def _page(name: str) -> FileResponse:
    path = STATIC_DIR / name
    if not path.is_file():
        raise ApiError(404, "That page is not available.", "not_found")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


def _error(status: int, message: str, code: str | None = None) -> JSONResponse:
    return JSONResponse({"error": message, **({"code": code} if code else {})}, status_code=status)


def default_account(settings: Settings) -> SentAccount | None:
    if not settings.sent_dm_api_key:
        return None
    from .sentclient import SentAdmin

    return SentAdmin(settings.sent_dm_api_key, sandbox=settings.sent_sandbox, base_url=settings.sent_base_url)


def create_app(
    settings: Settings | None = None,
    state: AppState | None = None,
    *,
    account: SentAccount | None = None,
    flush_interval: float | None = FLUSH_INTERVAL_SECONDS,
    flush_after_requests: bool = False,
    warn: bool = True,
    stable_staff_ids: bool = False,
) -> FastAPI:
    """Build the app. Without `state` the services are built from `settings`, and closed when the app shuts down.

    `flush_interval` runs a timer that sends held texts, for a server that stays up. `flush_after_requests` runs a small
    flush step at the end of each webhook and console request, for hosting without a timer. `account` replaces the
    Sent account reader that the readiness page uses.
    """
    owns_state = state is None
    settings = settings or (state.settings if state is not None else load_settings())
    hops = validated_hops(settings)
    state = state or build_state(settings)
    auth = AdminAuth(
        settings.admin_password,
        settings.session_secret,
        hops=hops,
        clock=lambda: state.clock().timestamp(),
        default_staff=settings.staff_name or "Staff",
        counters=DbCounter(state.db, state.clock),
        revocations=DbRevocations(state.db),
        stable_staff_ids=stable_staff_ids,
    )
    flusher = Flusher(state.outbound, state.retention, after_requests=flush_after_requests, interval=flush_interval)
    account_factory: Callable[[], SentAccount | None] = (
        (lambda: account) if account is not None else (lambda: default_account(settings))
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if warn:
            for warning in settings.startup_warnings():
                print(f"Warning: {warning}", file=sys.stderr, flush=True)
        timer = asyncio.create_task(flusher.loop()) if flusher.interval else None
        try:
            yield
        finally:
            if timer is not None:
                timer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await timer
            if owns_state:
                state.close()

    app = FastAPI(title="Two way support bot", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.services = state
    app.state.auth = auth
    app.state.flusher = flusher
    app.state.account_factory = account_factory
    app.state.readiness_cache = {}
    app.add_middleware(HardeningMiddleware, hops=hops, password_required=auth.required)

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status, exc.message, exc.code)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if exc.status_code == 413:
            return _error(413, "The request is too large.", "too_large")
        if exc.status_code == 404:
            return _error(404, "Not found.", "not_found")
        detail = exc.detail if isinstance(exc.detail, str) else HTTPStatus(exc.status_code).phrase
        return _error(exc.status_code, detail)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return _error(400, "The request is not valid. Check the fields and try again.", "invalid_input")

    @app.exception_handler(Exception)
    async def unexpected(_request: Request, exc: Exception) -> JSONResponse:
        log.error("Unhandled %s in a request.", type(exc).__name__)
        return _error(500, "Something went wrong on the server. Try again.", "server_error")

    app.include_router(api.public)
    app.include_router(api.admin)
    app.include_router(webhooks.router)

    @app.get("/", include_in_schema=False)
    def console() -> FileResponse:
        return _page("index.html")

    @app.get("/login", include_in_schema=False)
    def login_page() -> FileResponse:
        return _page("login.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def __getattr__(name: str) -> FastAPI:
    """`uvicorn support_bot.main:app` builds the app from the environment on first use."""
    if name == "app":
        created = create_app()
        globals()["app"] = created
        return created
    raise AttributeError(name)


def run() -> int:
    """Start the server. A bad setting is printed with the variable to fix and the exit code is 1."""
    import uvicorn

    try:
        settings = load_settings()
        app = create_app(settings)
    except (ConfigError, KnowledgeError) as error:
        print(error, file=sys.stderr)
        print("Fix: correct the settings named above in .env or the environment.", file=sys.stderr)
        return 1
    uvicorn.run(
        app,
        host=settings.host or "127.0.0.1",
        port=settings.port,
        proxy_headers=False,
        server_header=False,
        timeout_graceful_shutdown=SHUTDOWN_SECONDS,
        log_level="info",
    )
    return 0

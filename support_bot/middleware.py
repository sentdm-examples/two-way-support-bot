"""Security headers, the body size cap, the origin check on writes and the loopback rule without a password."""

from __future__ import annotations

from fastapi import HTTPException
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import Origin, is_loopback, request_origin, same_origin

MAX_BODY_BYTES = 65_536
TOO_LARGE = "The request is too large."
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
#: Paths that other machines call with their own proof: a signature, a bearer secret or nothing to protect.
MACHINE_PATHS = frozenset({"/webhooks/sent", "/api/cron/flush", "/healthz"})
HSTS = "max-age=31536000; includeSubDomains"

CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)

SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
}


class BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(413, TOO_LARGE)


class HardeningMiddleware:
    """Pure ASGI, so it can refuse a request before any route runs and add headers to every answer."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        hops: int = 0,
        password_required: bool = True,
        max_body: int = MAX_BODY_BYTES,
    ) -> None:
        self.app = app
        self.hops = hops
        self.password_required = password_required
        self.max_body = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        origin = request_origin(headers, str(scope.get("scheme", "http")), self.hops)
        path = str(scope["path"])
        no_store = path.startswith("/api/")
        hsts = not is_loopback(origin)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    out.setdefault(name, value)
                if hsts:
                    out.setdefault("Strict-Transport-Security", HSTS)
                if no_store:
                    out.setdefault("Cache-Control", "no-store")
            await send(message)

        refusal = self._refusal(scope, headers, origin, path)
        if refusal is not None:
            await refusal(scope, receive, send_with_headers)
            return

        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_body:
            too_large = JSONResponse({"error": TOO_LARGE, "code": "too_large"}, status_code=413)
            await too_large(scope, receive, send_with_headers)
            return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message: Message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body:
                    raise BodyTooLarge
            return message

        await self.app(scope, limited_receive, send_with_headers)

    def _refusal(self, scope: Scope, headers: Headers, origin: Origin, path: str) -> JSONResponse | None:
        if path in MACHINE_PATHS:
            return None
        if not self.password_required and not is_loopback(origin):
            return JSONResponse(
                {
                    "error": "The console has no password, so it only answers on localhost. "
                    "Set ADMIN_PASSWORD to use it from another address.",
                    "code": "loopback_only",
                },
                status_code=403,
            )
        if str(scope["method"]) in UNSAFE_METHODS and not same_origin(headers, origin):
            return JSONResponse(
                {"error": "The request came from another site.", "code": "bad_origin"},
                status_code=403,
            )
        return None

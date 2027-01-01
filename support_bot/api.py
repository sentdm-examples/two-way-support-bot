"""The console API. Every route but login, the session check, health and cron needs a signed in staff member."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from datetime import time as day_time
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select

from .auth import (
    Staff,
    auth_of,
    client_address,
    display_name,
    request_is_secure,
    require_staff,
    safe_equal,
    session_cookie,
    staff_cookie,
)
from .errors import ApiError
from .flusher import Flusher
from .models import Message, Order, Thread
from .outbound import FAILED_STATUSES, SendOutcome
from .phone import mask_phone, zone_for_phone
from .readiness import Readiness, SentAccount, build_readiness
from .schemas import (
    CloseBody,
    FlushOut,
    FollowUpBody,
    LoginBody,
    OrderOut,
    ReadinessOut,
    ReplyBody,
    ReplyOut,
    SessionView,
    SummaryView,
    ThreadDetailOut,
    ThreadList,
    WaitingLongest,
    event_out,
    mask_text,
    message_out,
    outcome_body,
    readiness_out,
    send_check_out,
    thread_row,
)
from .state import AppState, get_state
from .threads import DETAIL_PAGE, MAX_DETAIL_PAGE
from .windows import can_send_template

READINESS_TTL_SECONDS = 30.0
PROFILE_SHOWN_CHARS = 8
SECONDS_PER_DAY = 86_400

State = Annotated[AppState, Depends(get_state)]
Who = Annotated[Staff, Depends(require_staff)]
ThreadId = Annotated[str, Path(max_length=64)]


def after_request(request: Request, background: BackgroundTasks) -> None:
    """On serverless hosting there is no timer, so each console request ends with a small flush step."""
    flusher: Flusher = request.app.state.flusher
    if flusher.after_requests:
        background.add_task(flusher.step)


public = APIRouter()
admin = APIRouter(prefix="/api", dependencies=[Depends(require_staff), Depends(after_request)])


# ---- session -------------------------------------------------------------------------------------------------------


@public.get("/healthz")
def healthz(state: State) -> JSONResponse:
    ok = state.db.ping()
    return JSONResponse({"ok": ok}, status_code=200 if ok else 503)


@public.get("/api/session")
def get_session(request: Request, state: State) -> SessionView:
    auth = auth_of(request)
    cookie = session_cookie(request)
    settings = state.settings
    staff = auth.staff(cookie)
    return SessionView(
        required=auth.required,
        signed_in=auth.signed_in(cookie),
        staff=staff.name if staff else None,
        default_staff=auth.default_staff,
        business_name=settings.business_name,
        timezone=settings.business_timezone,
        sandbox=settings.sent_sandbox,
        max_message_chars=settings.max_message_chars,
        handoff_after_misses=settings.handoff_after_misses,
    )


def _error_response(
    status: int, message: str, code: str, headers: dict[str, str] | None = None, **extra: object
) -> JSONResponse:
    return JSONResponse({"error": message, "code": code, **extra}, status_code=status, headers=headers)


@public.post("/api/login")
def login(body: LoginBody, request: Request) -> JSONResponse:
    auth = auth_of(request)
    address = client_address(request.headers, request.client.host if request.client else None, auth.hops)
    result = auth.login(address, body.password, body.name, request_is_secure(request), staff_cookie(request))
    if not result.ok:
        headers = {"Retry-After": str(result.retry_after)} if result.retry_after else None
        return _error_response(result.status, result.error, result.code, headers)
    response = JSONResponse({"ok": True, "staff": result.staff})
    for cookie in result.cookies:
        response.headers.append("set-cookie", cookie)
    return response


@public.post("/api/logout")
def logout(request: Request) -> JSONResponse:
    auth = auth_of(request)
    auth.revoke(session_cookie(request))
    response = JSONResponse({"ok": True})
    response.headers.append("set-cookie", auth.logout_cookie(request_is_secure(request)))
    return response


# ---- summary and lists -----------------------------------------------------------------------------------------------


def build_summary(state: AppState) -> SummaryView:
    now = state.clock()
    tz = state.settings.tz
    midnight = datetime.combine(now.astimezone(tz).date(), day_time.min, tzinfo=tz)
    not_sent = [*FAILED_STATUSES, "cancelled", "held", "pending", "unconfirmed"]
    with state.db.session() as session:
        oldest = session.execute(
            select(Thread.id, Thread.state_changed_at)
            .where(Thread.state == "waiting")
            .order_by(Thread.state_changed_at, Thread.id)
            .limit(1)
        ).first()
        replies = session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.direction == "out",
                Message.sender == "bot",
                Message.created_at >= midnight,
                Message.status.notin_(not_sent),
            )
        )
        failed = session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.direction == "out",
                Message.updated_at >= now - timedelta(days=1),
                Message.status.in_([*FAILED_STATUSES, "unconfirmed"]),
            )
        )
        held = session.scalar(select(func.count()).select_from(Message).where(Message.status == "held"))
    longest = (
        WaitingLongest(thread_id=oldest[0], seconds=max(0, int((now - oldest[1]).total_seconds()))) if oldest else None
    )
    return SummaryView(
        counts=state.threads.counts(),
        waiting_longest=longest,
        bot_replies_today=int(replies or 0),
        failed_sends=int(failed or 0),
        held_texts=int(held or 0),
    )


@admin.get("/summary")
def get_summary(state: State) -> SummaryView:
    return build_summary(state)


@admin.get("/threads")
def list_threads(
    state: State,
    thread_state: Annotated[str | None, Query(alias="state", max_length=20)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> ThreadList:
    wanted = None if thread_state in {None, "", "all"} else thread_state
    if wanted is not None and wanted not in {"bot", "waiting", "with_person", "closed"}:
        raise ApiError(400, "The state must be bot, waiting, with_person, closed or all.", "invalid_state")
    now = state.clock()
    rows = state.threads.list_threads(wanted, limit=limit, offset=offset, oldest_first=wanted == "waiting")
    return ThreadList(
        state=wanted,
        counts=state.threads.counts(),
        threads=[thread_row(summary, now) for summary in rows],
    )


def _detail(
    state: AppState, thread_id: str, who: Staff, *, before: str | None = None, limit: int = DETAIL_PAGE
) -> ThreadDetailOut:
    detail = state.threads.detail(thread_id, before=before, limit=limit)
    thread = state.threads.get_thread(thread_id)
    contact = state.threads.get_contact(thread.contact_id) if thread else None
    if thread is None or contact is None:
        raise ApiError(404, "That thread does not exist.", "thread_not_found")
    now = state.clock()
    template = can_send_template(contact.channel, contact, now, state.settings)
    current, holder = detail.thread.state, detail.thread.assigned_to
    mine = current == "with_person" and holder == who.holder
    note: str | None = None
    if not mine:
        if current == "closed":
            note = "The thread is closed. It reopens when the customer writes again."
        elif current == "with_person":
            note = f"{display_name(holder)} has this thread."
        else:
            note = "Take the thread to reply."
    profile = state.messenger.sender_profile(thread.sent_account_id)
    return ThreadDetailOut(
        thread=thread_row(detail.thread, now),
        messages=[message_out(message) for message in detail.messages],
        events=[event_out(event) for event in detail.events],
        closed_note=mask_text(detail.closed_note) if detail.closed_note else None,
        send_check=send_check_out(detail.send_check, template, zone_for_phone(contact.phone, state.settings.tz)),
        whatsapp_window_closes_at=detail.whatsapp_window_closes_at,
        can_reply=mine,
        reply_note=note,
        you=who.name,
        has_more_messages=detail.has_more_messages,
        has_more_events=detail.has_more_events,
        oldest_message_id=detail.oldest_message_id,
        newest_message_id=detail.newest_message_id,
        sender_profile=profile[:PROFILE_SHOWN_CHARS] if profile else None,
    )


@admin.get("/threads/{thread_id}")
def get_thread(
    thread_id: ThreadId,
    state: State,
    who: Who,
    before: Annotated[str | None, Query(max_length=64, pattern=r"^[A-Za-z0-9]+$")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_DETAIL_PAGE)] = DETAIL_PAGE,
) -> ThreadDetailOut:
    """The newest `limit` messages, or the page before the message id `before`."""
    return _detail(state, thread_id, who, before=before, limit=limit)


@admin.post("/threads/{thread_id}/take")
def take(thread_id: ThreadId, state: State, who: Who) -> ThreadDetailOut:
    state.threads.take(thread_id, who.holder)
    return _detail(state, thread_id, who)


@admin.post("/threads/{thread_id}/release")
def release(thread_id: ThreadId, state: State, who: Who) -> ThreadDetailOut:
    state.threads.release(thread_id, who.holder)
    return _detail(state, thread_id, who)


@admin.post("/threads/{thread_id}/close")
def close(thread_id: ThreadId, state: State, who: Who, body: CloseBody | None = None) -> ThreadDetailOut:
    state.threads.close(thread_id, who.holder, body.note if body else "")
    return _detail(state, thread_id, who)


# ---- sending ------------------------------------------------------------------------------------------------------

REFUSAL_STATUS = {
    "thread_not_found": 404,
    "empty": 400,
    "too_long": 400,
    "rate_limited": 429,
    "internal": 500,
}


def _outcome_response(state: AppState, outcome: SendOutcome) -> JSONResponse:
    if outcome.status in {"sent", "held", "duplicate"}:
        status: Literal["sent", "held", "duplicate"] = outcome.status
        return JSONResponse(
            ReplyOut(
                status=status, message=outcome.message, message_id=outcome.message_id, send_after=outcome.send_after
            ).model_dump(mode="json")
        )
    default = 502 if outcome.status in {"failed", "unconfirmed"} else 409
    code = REFUSAL_STATUS.get(outcome.reason or "", default)
    headers = {"Retry-After": str(state.outbound.staff_limiter.retry_after())} if code == 429 else None
    return JSONResponse(outcome_body(outcome), status_code=code, headers=headers)


@admin.post("/threads/{thread_id}/reply")
def reply(thread_id: ThreadId, body: ReplyBody, state: State, who: Who) -> JSONResponse:
    outcome = state.outbound.reply_as_person(
        thread_id, who.holder, body.text, client_key=body.client_key, limit_key=who.limit_key
    )
    return _outcome_response(state, outcome)


@admin.post("/threads/{thread_id}/follow-up")
def follow_up(thread_id: ThreadId, state: State, who: Who, body: FollowUpBody | None = None) -> JSONResponse:
    outcome = state.outbound.send_follow_up_template(
        thread_id, who.holder, client_key=body.client_key if body else None, limit_key=who.limit_key
    )
    return _outcome_response(state, outcome)


@admin.post("/flush")
def flush(request: Request) -> FlushOut:
    flusher: Flusher = request.app.state.flusher
    result = flusher.run()
    return FlushOut(sent=result.sent, cancelled=result.cancelled, held_again=result.held_again, failed=result.failed)


@public.get("/api/cron/flush")
def cron_flush(request: Request, state: State) -> FlushOut:
    secret = state.settings.cron_secret
    if not secret:
        raise ApiError(404, "Not found.", "not_found")
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not safe_equal(token.strip(), secret):
        raise ApiError(401, "A bearer token is required.", "unauthorized")
    return flush(request)


# ---- readiness and orders ----------------------------------------------------------------------------------------


@admin.get("/readiness")
def get_readiness(request: Request, state: State, refresh: Annotated[bool, Query()] = False) -> ReadinessOut:
    cache: dict[str, tuple[float, Readiness]] = request.app.state.readiness_cache
    cached = cache.get("report")
    if not refresh and cached is not None and time.monotonic() - cached[0] < READINESS_TTL_SECONDS:
        return readiness_out(cached[1])
    account: SentAccount | None = request.app.state.account_factory()
    report = build_readiness(state, account, state.settings.public_base_url)
    cache["report"] = (time.monotonic(), report)
    return readiness_out(report)


@admin.get("/orders")
def list_orders(state: State) -> list[OrderOut]:
    with state.db.session() as session:
        rows = session.scalars(select(Order).order_by(Order.number)).all()
        return [
            OrderOut(
                number=row.number,
                customer_name=row.customer_name,
                phone=mask_phone(row.phone),
                status=row.status,
                items=row.items,
                eta=row.eta,
                total_cents=row.total_cents,
            )
            for row in rows
        ]

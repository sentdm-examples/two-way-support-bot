from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from support_bot.db import Database
from support_bot.errors import ApiError
from support_bot.models import Message, Thread
from support_bot.threads import INBOUND_LEASE_SECONDS, Actor, ThreadConflict, ThreadService, ThreadState, clean_staff

from .conftest import PHONE, PHONE_B, Env

Make = Callable[..., Env]


def force(env: Env, state: str, *, assigned_to: str | None = None, misses: int = 0, phone: str = PHONE) -> str:
    thread = env.thread(phone)
    with env.state.db.session() as session:
        session.execute(
            update(Thread).where(Thread.id == thread.id).values(state=state, assigned_to=assigned_to, misses=misses)
        )
        session.commit()
    return thread.id


@pytest.fixture
def started(env: Env) -> Env:
    env.open_thread()
    return env


# ---- the state machine ------------------------------------------------------------------------------------------

OPERATIONS: dict[str, Callable[[ThreadService, str], object]] = {
    "handoff": lambda svc, tid: svc.handoff(tid, "misses", "test"),
    "take": lambda svc, tid: svc.take(tid, "Dana"),
    "release": lambda svc, tid: svc.release(tid, "Dana"),
    "close": lambda svc, tid: svc.close(tid, "Dana", "done"),
}
# (operation, starting state, the staff member who holds the thread) -> the state afterwards, or None when refused.
MATRIX = [
    ("handoff", "bot", None, "waiting"),
    ("handoff", "waiting", None, None),
    ("handoff", "with_person", "Dana", None),
    ("handoff", "closed", None, None),
    ("take", "bot", None, "with_person"),
    ("take", "waiting", None, "with_person"),
    ("take", "with_person", "Dana", None),
    ("take", "with_person", "Sam", None),
    ("take", "closed", None, None),
    ("release", "bot", None, None),
    ("release", "waiting", None, "bot"),
    ("release", "with_person", "Dana", "bot"),
    ("release", "with_person", "Sam", None),
    ("release", "closed", None, None),
    ("close", "bot", None, "closed"),
    ("close", "waiting", None, "closed"),
    ("close", "with_person", "Dana", "closed"),
    ("close", "with_person", "Sam", None),
    ("close", "closed", None, None),
]


@pytest.mark.parametrize(("operation", "start", "holder", "after"), MATRIX)
def test_each_move_is_allowed_only_from_the_states_the_machine_names(
    started: Env, operation: str, start: str, holder: str | None, after: str | None
) -> None:
    thread_id = force(started, start, assigned_to=holder)
    service = started.state.threads
    if after is None:
        with pytest.raises(ThreadConflict) as refused:
            OPERATIONS[operation](service, thread_id)
        assert refused.value.status == 409
        assert refused.value.current == start
        assert started.thread().state == start
    else:
        OPERATIONS[operation](service, thread_id)
        assert started.thread().state == after


@pytest.mark.parametrize(
    ("target", "actor", "expected"),
    [
        ("waiting", "staff", {"bot"}),
        ("with_person", "bot", {"bot", "waiting"}),
        ("with_person", "customer", {"bot", "waiting"}),
        ("closed", "customer", {"bot"}),
        ("closed", "bot", {"bot"}),
        ("bot", "bot", {"waiting", "with_person"}),
        ("bot", "customer", {"waiting"}),
    ],
)
def test_an_actor_outside_the_table_cannot_make_a_move(
    started: Env, target: ThreadState, actor: Actor, expected: set[str]
) -> None:
    with pytest.raises(ThreadConflict) as refused:
        started.state.threads._run(started.thread().id, target, actor, actor, "moved", kind="moved", expected=expected)
    assert refused.value.code == "not_allowed"
    assert started.thread().state == "bot"


def test_a_handoff_stores_its_reason_in_the_timeline(started: Env) -> None:
    thread_id = started.thread().id
    started.state.threads.handoff(thread_id, "needs_person", "The text is about an allergy question (allergy).")
    thread = started.thread()
    assert (thread.state, thread.handoff_reason, thread.assigned_to) == ("waiting", "needs_person", None)
    event = started.events()[-1]
    assert (event.kind, event.reason, event.actor) == ("handoff", "needs_person", "bot")
    assert "allergy" in event.detail


def test_two_staff_cannot_take_the_same_thread(started: Env) -> None:
    thread_id = force(started, "waiting")
    other = Database(started.settings.resolved_database_url)
    services = [started.state.threads, ThreadService(other, started.settings, started.clock)]
    barrier = threading.Barrier(6)

    def attempt(index: int) -> str:
        barrier.wait()
        name = f"Staff {index}"
        try:
            services[index % 2].take(thread_id, name)
        except ThreadConflict:
            return "lost"
        return name

    try:
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(attempt, range(6)))
    finally:
        other.dispose()
    winners = [name for name in results if name != "lost"]
    assert len(winners) == 1
    thread = started.thread()
    assert (thread.state, thread.assigned_to) == ("with_person", winners[0])
    assert started.event_kinds().count("taken") == 1


def test_the_loser_of_a_take_can_tell_who_won(started: Env) -> None:
    thread_id = force(started, "waiting")
    started.state.threads.take(thread_id, "Dana")
    with pytest.raises(ThreadConflict, match="with person"):
        started.state.threads.take(thread_id, "Sam")
    assert started.thread().assigned_to == "Dana"


def test_release_hands_the_thread_back_and_clears_the_misses(started: Env) -> None:
    thread_id = force(started, "with_person", assigned_to="Dana", misses=1)
    started.state.threads.release(thread_id, "Dana")
    thread = started.thread()
    assert (thread.state, thread.assigned_to, thread.misses) == ("bot", None, 0)
    assert started.events()[-1].kind == "released"


def test_a_waiting_thread_can_go_back_to_the_bot_by_any_staff(started: Env) -> None:
    thread_id = force(started, "waiting")
    started.state.threads.release(thread_id, "Sam")
    assert started.state_of() == "bot"


def test_close_keeps_the_note_and_it_is_trimmed(started: Env) -> None:
    thread_id = force(started, "with_person", assigned_to="Dana")
    started.state.threads.close(thread_id, "Dana", "  Sent a   replacement bag.  ")
    thread = started.thread()
    assert (thread.state, thread.closed_note) == ("closed", "Sent a replacement bag.")
    assert started.events()[-1].detail == "Sent a replacement bag."


def test_a_close_note_is_capped(started: Env) -> None:
    thread_id = force(started, "waiting")
    started.state.threads.close(thread_id, "Dana", "x" * 2000)
    assert len(started.thread().closed_note or "") == 500


def test_a_customer_writing_after_a_close_reopens_the_thread_to_the_bot(started: Env) -> None:
    thread_id = force(started, "with_person", assigned_to="Dana", misses=1)
    started.state.threads.close(thread_id, "Dana", "Resolved")
    result = started.inbound("what are your hours")
    thread = started.thread()
    assert (thread.state, thread.assigned_to, thread.misses, thread.handoff_reason) == ("bot", None, 0, None)
    assert result.action == "replied"
    kinds = started.event_kinds()
    assert kinds[-2:] == ["closed", "reopened"]


def test_an_unknown_thread_is_a_404_not_a_conflict(started: Env) -> None:
    with pytest.raises(ApiError) as missing:
        started.state.threads.take("nope", "Dana")
    assert missing.value.status == 404


def test_misses_are_counted_only_while_the_bot_holds_the_thread(started: Env) -> None:
    thread_id = started.thread().id
    assert started.state.threads.record_miss(thread_id) == 1
    assert started.state.threads.record_miss(thread_id) == 2
    force(started, "waiting", misses=2)
    assert started.state.threads.record_miss(thread_id) is None
    assert started.thread().misses == 2


@pytest.mark.parametrize(("raw", "clean"), [("  Dana   Reyes ", "Dana Reyes"), ("D" * 90, "D" * 60)])
def test_staff_names_are_tidied(raw: str, clean: str) -> None:
    assert clean_staff(raw) == clean


@pytest.mark.parametrize("raw", ["", "   ", "\n\t"])
def test_a_blank_staff_name_is_refused(raw: str) -> None:
    with pytest.raises(ApiError) as refused:
        clean_staff(raw)
    assert refused.value.status == 400


# ---- inbound recording ------------------------------------------------------------------------------------------


def count(env: Env, model: type[Message] | type[Thread]) -> int:
    with env.state.db.session() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def test_a_repeated_message_id_changes_nothing(env: Env) -> None:
    first = env.state.threads.record_inbound(env.inbound_message("hours", message_id="sm_1"))
    env.clock.advance(seconds=5)
    again = env.state.threads.record_inbound(env.inbound_message("hours", message_id="sm_1", channel="whatsapp"))
    assert (first.duplicate, first.claimed) == (False, True)
    assert (again.duplicate, again.claimed) == (True, False)
    assert first.message is not None
    assert again.message is not None
    assert again.message.id == first.message.id
    assert count(env, Message) == 1
    contact = env.contact()
    assert contact.channel == "sms"
    assert contact.last_inbound_at == first.message.created_at


def test_a_duplicate_whose_first_attempt_stalled_is_claimed_again_after_the_lease(env: Env) -> None:
    service = env.state.threads
    first = service.record_inbound(env.inbound_message("hours", message_id="sm_1"))
    assert first.message is not None
    env.clock.advance(seconds=INBOUND_LEASE_SECONDS - 1)
    assert service.record_inbound(env.inbound_message("hours", message_id="sm_1")).claimed is False
    env.clock.advance(seconds=2)
    assert service.record_inbound(env.inbound_message("hours", message_id="sm_1")).claimed is True
    service.finish_inbound(first.message.id)
    env.clock.advance(hours=5)
    assert service.record_inbound(env.inbound_message("hours", message_id="sm_1")).claimed is False


def test_an_older_message_arriving_late_does_not_move_the_contact_back(env: Env) -> None:
    service = env.state.threads
    newer = env.clock()
    service.record_inbound(env.inbound_message("later", message_id="sm_2", channel="whatsapp", at=newer))
    service.record_inbound(
        env.inbound_message("earlier", message_id="sm_1", channel="sms", at=newer - timedelta(hours=3))
    )
    contact = env.contact()
    assert (contact.channel, contact.last_inbound_at) == ("whatsapp", newer)
    assert count(env, Message) == 2


def test_a_timestamp_from_the_future_cannot_extend_the_whatsapp_window(env: Env) -> None:
    now = env.clock()
    env.state.threads.record_inbound(env.inbound_message("hi", channel="whatsapp", at=now + timedelta(hours=30)))
    assert env.contact().last_inbound_at == now


def test_the_contact_takes_a_name_once(env: Env) -> None:
    env.state.threads.record_inbound(env.inbound_message("a", message_id="sm_1", name="Ava Brooks"))
    env.state.threads.record_inbound(env.inbound_message("b", message_id="sm_2", name="Somebody Else"))
    assert env.contact().name == "Ava Brooks"


def test_simultaneous_first_messages_from_one_number_make_one_contact_and_thread(env: Env) -> None:
    barrier = threading.Barrier(5)

    def deliver(index: int) -> str:
        barrier.wait()
        return env.state.threads.record_inbound(env.inbound_message("hi", message_id=f"sm_{index}")).thread.id

    with ThreadPoolExecutor(5) as pool:
        thread_ids = set(pool.map(deliver, range(5)))
    assert len(thread_ids) == 1
    assert count(env, Message) == 5
    assert count(env, Thread) == 1


# ---- opt outs ---------------------------------------------------------------------------------------------------


def test_opt_out_changes_are_written_once_to_the_timeline(started: Env) -> None:
    contact = started.contact()
    assert started.state.threads.set_opted_out(contact.id, True, source="customer") is True
    assert started.state.threads.set_opted_out(contact.id, True, source="customer") is False
    assert started.state.threads.set_opted_out(contact.id, False, source="customer") is True
    assert started.event_kinds()[-2:] == ["opted_out", "opted_in"]


def test_a_number_sent_by_sent_before_it_ever_wrote_still_gets_its_flag(env: Env) -> None:
    assert env.state.threads.set_opted_out_by_phone(PHONE_B, True, source="sent") is True
    assert env.contact(PHONE_B).opted_out is True


# ---- what the console reads -------------------------------------------------------------------------------------


def test_lists_mask_the_number_and_filter_by_state(env: Env) -> None:
    env.inbound("hours", phone=PHONE)
    env.clock.advance(minutes=1)
    env.inbound("agent", phone=PHONE_B)
    rows = env.state.threads.list_threads()
    assert [row.phone for row in rows] == ["+1***0102", "+1***0101"]
    assert [row.state for row in rows] == ["waiting", "bot"]
    assert [row.state for row in env.state.threads.list_threads("waiting")] == ["waiting"]
    assert all(PHONE not in repr(row) and PHONE_B not in repr(row) for row in rows)
    assert env.state.threads.counts() == {"bot": 1, "waiting": 1, "with_person": 0, "closed": 0}


def test_a_long_preview_is_cut(env: Env) -> None:
    env.inbound("hours " + "x" * 300)
    row = env.state.threads.list_threads()[0]
    assert len(row.preview) == 80
    assert row.preview.endswith("...")


def test_the_detail_keeps_creation_order_when_the_clock_does_not_move(env: Env) -> None:
    env.inbound("hours")
    env.inbound("shipping")
    env.inbound("returns")
    detail = env.state.threads.detail(env.thread().id)
    assert [(m.sender, m.direction) for m in detail.messages] == [
        ("customer", "in"),
        ("bot", "out"),
        ("customer", "in"),
        ("bot", "out"),
        ("customer", "in"),
        ("bot", "out"),
    ]
    assert detail.thread.phone == "+1***0101"
    assert PHONE not in repr(detail)


def test_the_detail_says_what_a_reply_would_meet(make_env: Make) -> None:
    env = make_env()
    env.inbound("hi", channel="whatsapp")
    thread_id = env.thread().id
    open_detail = env.state.threads.detail(thread_id)
    assert open_detail.send_check.allowed is True
    assert open_detail.whatsapp_window_closes_at == env.clock() + timedelta(hours=24)
    env.clock.advance(hours=25)
    closed = env.state.threads.detail(thread_id)
    assert (closed.send_check.reason, closed.send_check.template_offered) == ("window_closed", True)
    env.clock.set(datetime(2026, 12, 16, 6, 0, tzinfo=UTC))  # 22:00 in California
    env.inbound("hi again", channel="sms")
    night = env.state.threads.detail(thread_id)
    assert night.send_check.reason == "quiet_hours"
    assert night.send_check.opens_at == datetime(2026, 12, 16, 16, 0, tzinfo=UTC)
    assert night.whatsapp_window_closes_at is None


def test_the_detail_of_a_missing_thread_is_a_404(env: Env) -> None:
    with pytest.raises(ApiError) as missing:
        env.state.threads.detail("nope")
    assert missing.value.status == 404


# ---- paging -----------------------------------------------------------------------------------------------------


def fill(env: Env, count: int) -> None:
    """A thread with `count` customer messages and no bot replies in between, one minute apart."""
    env.state.threads.record_inbound(env.inbound_message("first", message_id="sm_0"))
    for number in range(1, count):
        env.clock.advance(minutes=1)
        env.state.threads.record_inbound(env.inbound_message(f"text {number}", message_id=f"sm_{number}"))


def test_the_detail_returns_the_newest_page_and_says_when_older_ones_exist(env: Env) -> None:
    fill(env, 12)
    page = env.state.threads.detail(env.thread().id, limit=5)
    assert [m.body for m in page.messages] == [f"text {n}" for n in range(7, 12)]
    assert page.has_more_messages is True
    assert page.oldest_message_id == page.messages[0].id
    assert page.newest_message_id == page.messages[-1].id


def test_paging_back_with_the_cursor_covers_every_message_once(env: Env) -> None:
    fill(env, 12)
    thread_id = env.thread().id
    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        page = env.state.threads.detail(thread_id, before=cursor, limit=5)
        seen = [m.body for m in page.messages] + seen
        pages += 1
        if not page.has_more_messages:
            break
        cursor = page.oldest_message_id
    assert pages == 3
    assert seen == ["first", *[f"text {n}" for n in range(1, 12)]]


def test_a_thread_that_fits_one_page_has_nothing_more(env: Env) -> None:
    fill(env, 3)
    page = env.state.threads.detail(env.thread().id)
    assert (len(page.messages), page.has_more_messages, page.has_more_events) == (3, False, False)


def test_events_are_capped_to_the_page_and_older_ones_can_be_fetched(env: Env) -> None:
    thread_id = env.open_thread().id
    for number in range(8):
        env.clock.advance(minutes=1)
        env.state.threads.log(thread_id, "note", detail=f"note {number}")
    first = env.state.threads.detail(thread_id, limit=4)
    assert [e.detail for e in first.events] == [f"note {n}" for n in range(4, 8)]
    assert first.has_more_events is True
    assert len({e.id for e in first.events}) == 4


def test_messages_that_share_a_timestamp_are_paged_without_loss_or_repeats(env: Env) -> None:
    for number in range(7):
        env.state.threads.record_inbound(env.inbound_message(f"same {number}", message_id=f"sm_{number}"))
    thread_id = env.thread().id
    newest = env.state.threads.detail(thread_id, limit=3)
    older = env.state.threads.detail(thread_id, before=newest.oldest_message_id, limit=3)
    oldest = env.state.threads.detail(thread_id, before=older.oldest_message_id, limit=3)
    bodies = [m.body for m in (*oldest.messages, *older.messages, *newest.messages)]
    assert bodies == [f"same {n}" for n in range(7)]
    assert oldest.has_more_messages is False


def test_a_cursor_from_another_thread_is_refused(env: Env) -> None:
    env.inbound("hours", phone=PHONE)
    env.inbound("hours", phone=PHONE_B)
    other = env.state.threads.detail(env.thread(PHONE_B).id).oldest_message_id
    with pytest.raises(ApiError) as refused:
        env.state.threads.detail(env.thread(PHONE).id, before=other)
    assert (refused.value.status, refused.value.code) == (400, "invalid_cursor")
    with pytest.raises(ApiError):
        env.state.threads.messages_after(env.thread(PHONE).id, other)
    with pytest.raises(ApiError):
        env.state.threads.detail(env.thread(PHONE).id, before="nope")


def test_polling_gets_only_the_messages_after_the_last_one_seen(env: Env) -> None:
    fill(env, 4)
    thread_id = env.thread().id
    seen = env.state.threads.detail(thread_id).newest_message_id
    assert env.state.threads.messages_after(thread_id, seen) == []
    env.clock.advance(minutes=1)
    env.state.threads.record_inbound(env.inbound_message("fresh", message_id="sm_new"))
    env.state.threads.record_inbound(env.inbound_message("fresher", message_id="sm_newer"))
    assert [m.body for m in env.state.threads.messages_after(thread_id, seen)] == ["fresh", "fresher"]
    assert [m.body for m in env.state.threads.messages_after(thread_id, None, limit=2)] == ["fresh", "fresher"]
    with pytest.raises(ApiError) as missing:
        env.state.threads.messages_after("nope", None)
    assert missing.value.status == 404


def test_a_page_is_clamped_to_a_safe_size(env: Env) -> None:
    fill(env, 3)
    assert len(env.state.threads.detail(env.thread().id, limit=0).messages) == 1
    assert len(env.state.threads.detail(env.thread().id, limit=10**9).messages) == 3


def test_the_account_of_every_inbound_is_stored_and_the_latest_one_wins(env: Env) -> None:
    env.inbound("hi", account_id="acct_a")
    assert env.thread().sent_account_id == "acct_a"
    env.clock.advance(minutes=1)
    env.inbound("again", account_id="acct_b")
    assert env.thread().sent_account_id == "acct_b"
    env.clock.advance(minutes=1)
    env.inbound("no account in this event")
    assert env.thread().sent_account_id == "acct_b"


def test_an_older_message_arriving_late_does_not_move_the_thread_to_its_account(env: Env) -> None:
    env.inbound("new", account_id="acct_new")
    env.inbound("old", account_id="acct_old", at=env.clock() - timedelta(hours=2))
    assert env.thread().sent_account_id == "acct_new"

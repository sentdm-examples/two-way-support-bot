"""Six demo threads for the console, made through the same paths a real day uses.

Customers write through the mock Sent, which signs each text and posts it to the running app, so the webhook, the bot,
the hand off and the outbound sends all run for real. Staff actions call the same services the console API calls. A
`DemoClock` shared by the app and the mock moves time back while a thread is made, so the threads look like a morning
of traffic, and moves it forward again when the seeding ends.

Every name and number here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from scripts.mock_sent import MockSent
from support_bot.auth import stable_holder
from support_bot.models import Contact, Thread
from support_bot.outbound import SendOutcome
from support_bot.state import AppState

STAFF = "Sam Rivera"
#: What a thread stores for Sam. The demo app derives staff ids from names, so signing in as Sam matches it.
HOLDER = stable_holder(STAFF)

#: The customers. Each number is a fictional 555 01xx number. HC-1003 and HC-1004 belong to the first two.
SOFIA = "+14155550103"
DANIEL = "+14155550104"
TAYLOR = "+14155550105"
RILEY = "+14155550106"
JORDAN = "+14155550107"
AVERY = "+14155550108"


class DemoClock:
    """Real time plus an offset. The app calls it for datetimes, the mock calls `seconds` for a timestamp."""

    def __init__(self) -> None:
        self.offset = timedelta(0)

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def seconds(self) -> float:
        return self().timestamp()

    @contextmanager
    def ago(self, **delta: float) -> Iterator[None]:
        """Run a block as if it were `delta` earlier than now."""
        before = self.offset
        self.offset = -timedelta(**delta)
        try:
            yield
        finally:
            self.offset = before


@dataclass(frozen=True)
class Seeded:
    """What seeding made, for the banner and for tests. Thread ids are by customer number."""

    threads: dict[str, str]


def _must_send(outcome: SendOutcome) -> None:
    if not outcome.ok:
        raise RuntimeError(f"The demo could not send a staff text: {outcome.reason or outcome.status}.")


def seed_demo(state: AppState, mock: MockSent, clock: DemoClock) -> Seeded:
    """Make the six threads. The app must be running and registered with `mock`, so texts reach it as webhooks."""

    def customer(phone: str, text: str, channel: str = "sms") -> None:
        request = mock.inbound(phone, text, channel)
        if not request.deliveries or request.deliveries[0].status != 200:
            raise RuntimeError("The app did not accept a demo text. Is it running and registered with the mock?")

    def thread_of(phone: str) -> str:
        with state.db.session() as session:
            found = session.scalar(
                select(Thread.id).join(Contact, Contact.id == Thread.contact_id).where(Contact.phone == phone)
            )
        if found is None:
            raise RuntimeError("The demo thread was not created.")
        return found

    # 1. The bot answers an hours question and an order question on its own.
    with clock.ago(minutes=95):
        customer(SOFIA, "What are your hours?")
    with clock.ago(minutes=93):
        customer(SOFIA, "Where is my order HC-1003?")

    # 2. A refund above the limit waits for a person.
    with clock.ago(minutes=42):
        customer(DANIEL, "I would like a refund for order HC-1004, the $249 subscription box.")

    # 3. A person has the thread and is in the middle of a reply.
    with clock.ago(minutes=70):
        customer(TAYLOR, "Can I talk to a person about moving my subscription delivery day?")
    taylor = thread_of(TAYLOR)
    with clock.ago(minutes=65):
        state.threads.take(taylor, HOLDER)
    with clock.ago(minutes=64):
        _must_send(
            state.outbound.reply_as_person(
                taylor,
                HOLDER,
                "Hi, this is Sam at Harbor Coffee Roasters. I can move your delivery day. Which day suits you?",
                client_key="demo-taylor-1",
            )
        )
    with clock.ago(minutes=20):
        customer(TAYLOR, "Thursday would be perfect, thank you.")

    # 4. A WhatsApp customer silent for over a day: free text is refused and the template is offered.
    with clock.ago(hours=30):
        customer(RILEY, "Hi, I would like to talk to a person about my grinder order.", "whatsapp")
    riley = thread_of(RILEY)
    with clock.ago(hours=29, minutes=50):
        state.threads.take(riley, HOLDER)
    with clock.ago(hours=29, minutes=45):
        _must_send(
            state.outbound.reply_as_person(
                riley,
                HOLDER,
                "Sorry about that. Could you send a photo of the grinder box?",
                client_key="demo-riley-1",
            )
        )

    # 5. A customer who sent STOP. Nothing more goes out to them.
    with clock.ago(hours=3):
        customer(JORDAN, "What are your hours?")
    with clock.ago(hours=2, minutes=50):
        customer(JORDAN, "STOP")

    # 6. A closed thread with a note.
    with clock.ago(hours=5):
        customer(AVERY, "My bag arrived broken and the beans spilled everywhere.")
    avery = thread_of(AVERY)
    with clock.ago(hours=4, minutes=45):
        state.threads.take(avery, HOLDER)
    with clock.ago(hours=4, minutes=40):
        _must_send(
            state.outbound.reply_as_person(
                avery,
                HOLDER,
                "I am sorry the bag broke. A replacement ships tomorrow and there is nothing to return.",
                client_key="demo-avery-1",
            )
        )
    with clock.ago(hours=4, minutes=30):
        state.threads.close(avery, HOLDER, "Replacement bag ships tomorrow. Customer was glad to hear it.")

    # Sent reports a status for each text. The mock posts them as it would after a real delivery.
    for message in list(mock.messages):
        mock.deliver_status(message.id)

    return Seeded({phone: thread_of(phone) for phone in (SOFIA, DANIEL, TAYLOR, RILEY, JORDAN, AVERY)})

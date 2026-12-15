"""The services of one running app, built once at startup and handed to the routes."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request

from .bot import Bot, OrderBook
from .config import Settings
from .db import Database
from .handoff import InboundProcessor
from .knowledge import Knowledge, load_knowledge
from .messenger_types import Messenger
from .models import Clock, utcnow
from .outbound import OutboundService
from .retention import Retention
from .threads import ThreadService


@dataclass
class AppState:
    settings: Settings
    db: Database
    knowledge: Knowledge
    orders: OrderBook
    bot: Bot
    threads: ThreadService
    outbound: OutboundService
    inbound: InboundProcessor
    retention: Retention
    messenger: Messenger
    clock: Clock

    def close(self) -> None:
        self.db.dispose()


def _default_messenger(settings: Settings) -> Messenger:
    from .sentclient import build_messenger

    return build_messenger(
        settings.sent_dm_api_key, settings.sent_sandbox, settings.sent_base_url, settings.sent_account_id
    )


def build_state(settings: Settings, messenger: Messenger | None = None, clock: Clock | None = None) -> AppState:
    """Wire the services. Tests pass a fake `messenger` and a fixed `clock`. Raises on an invalid knowledge file."""
    clock = clock or utcnow
    db = Database(settings.resolved_database_url)
    try:
        knowledge = load_knowledge(settings.knowledge_path, max_chars=settings.max_message_chars)
        messenger = messenger or _default_messenger(settings)
    except Exception:
        db.dispose()
        raise
    orders = OrderBook(db)
    bot = Bot(knowledge, settings, orders)
    threads = ThreadService(db, settings, clock)
    outbound = OutboundService(db, settings, messenger, threads, clock)
    inbound = InboundProcessor(settings, bot, threads, outbound)
    retention = Retention(db, settings, clock)
    return AppState(settings, db, knowledge, orders, bot, threads, outbound, inbound, retention, messenger, clock)


def get_state(request: Request) -> AppState:
    state: AppState = request.app.state.services
    return state

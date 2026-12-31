from __future__ import annotations

import pytest
from sqlalchemy import text

from support_bot.db import Database
from support_bot.models import Contact, Message, Thread

from .conftest import Env


@pytest.mark.parametrize("channel_default", ["unknown", "shop's channel"])
def test_upgrade_preserves_existing_rows_and_string_defaults(
    env: Env, monkeypatch: pytest.MonkeyPatch, channel_default: str
) -> None:
    db = env.state.db
    with db.session() as session:
        contact = Contact(id="old_contact", phone="+14155550160")
        thread = Thread(id="old_thread", contact_id=contact.id)
        message = Message(id="old_message", thread_id=thread.id, direction="in", sender="customer", body="Hello")
        session.add(contact)
        session.flush()
        session.add(thread)
        session.flush()
        session.add(message)
        session.commit()

    # Simulate a deployment created before these three columns were added.
    with db.engine.begin() as connection:
        connection.execute(text("ALTER TABLE contacts DROP COLUMN channel"))
        connection.execute(text("ALTER TABLE messages DROP COLUMN kind"))
        connection.execute(text("ALTER TABLE threads DROP COLUMN sent_account_id"))

    monkeypatch.setattr(Contact.__table__.c.channel.server_default, "arg", channel_default)

    upgraded = Database(env.settings.resolved_database_url)
    try:
        assert set(upgraded.upgraded) == {"contacts.channel", "messages.kind", "threads.sent_account_id"}
        with upgraded.session() as session:
            contact = session.get(Contact, "old_contact")
            thread = session.get(Thread, "old_thread")
            message = session.get(Message, "old_message")
            assert contact is not None
            assert thread is not None
            assert message is not None
            assert (contact.phone, contact.channel) == ("+14155550160", channel_default)
            assert (thread.contact_id, thread.sent_account_id) == ("old_contact", None)
            assert (message.thread_id, message.body, message.kind) == ("old_thread", "Hello", "text")
    finally:
        upgraded.dispose()

    reopened = Database(env.settings.resolved_database_url)
    try:
        assert reopened.upgraded == []
    finally:
        reopened.dispose()

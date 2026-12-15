"""Helpers shared by the API tests: build the app over a test environment, sign in, post signed webhook events."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping
from typing import Any

from fastapi.testclient import TestClient

from support_bot.auth import stable_holder
from support_bot.config import Settings
from support_bot.main import create_app
from support_bot.readiness import SentAccount
from support_bot.state import AppState
from support_bot.verify import encode_event, inbound_event, signed_headers, status_event

from .conftest import PASSWORD, Env

BASE_URL = "http://127.0.0.1:8000"
BUSINESS_NUMBER = "+14155550100"
#: What a thread stores as its holder when `Dana` or `Sam` signs in to an app built with stable staff ids.
DANA = stable_holder("Dana")
SAM = stable_holder("Sam")


def make_client(
    settings: Settings,
    state: AppState,
    *,
    account: SentAccount | None = None,
    flush_after_requests: bool = False,
    base_url: str = BASE_URL,
    stable_ids: bool = True,
) -> TestClient:
    app = create_app(
        settings,
        state,
        account=account,
        flush_interval=None,
        flush_after_requests=flush_after_requests,
        warn=False,
        stable_staff_ids=stable_ids,
    )
    return TestClient(app, base_url=base_url, raise_server_exceptions=False)


def client_for(env: Env, **options: Any) -> TestClient:
    return make_client(env.settings, env.state, **options)


def sign_in(client: TestClient, name: str = "Dana", password: str = PASSWORD) -> TestClient:
    response = client.post("/api/login", json={"password": password, "name": name})
    assert response.status_code == 200, response.text
    return client


def staff_client(env: Env, name: str = "Dana", **options: Any) -> TestClient:
    return sign_in(client_for(env, **options), name)


def now_of(env: Env) -> int:
    return int(env.clock().timestamp())


def post_event(
    client: TestClient,
    env: Env,
    event: Mapping[str, Any],
    *,
    secret: str | None = None,
    delivery_id: str | None = None,
    legacy: bool = False,
    at: int | None = None,
) -> Any:
    body = encode_event(event)
    headers = signed_headers(
        secret or env.settings.webhook_secret,
        body,
        now=at if at is not None else now_of(env),
        delivery_id=delivery_id,
        legacy=legacy,
    )
    return client.post("/webhooks/sent", content=body, headers=headers)


def inbound_payload(
    env: Env, text: str, phone: str, *, channel: str = "sms", message_id: str | None = None
) -> dict[str, Any]:
    return inbound_event(
        message_id=message_id or f"sm_in_{uuid.uuid4().hex[:12]}",
        from_phone=phone,
        to_phone=BUSINESS_NUMBER,
        text=text,
        channel=channel,
        now=env.clock().timestamp(),
    )


def receive(
    client: TestClient,
    env: Env,
    text: str,
    phone: str,
    *,
    channel: str = "sms",
    message_id: str | None = None,
    delivery_id: str | None = None,
) -> Any:
    return post_event(
        client,
        env,
        inbound_payload(env, text, phone, channel=channel, message_id=message_id),
        delivery_id=delivery_id,
    )


def status_payload(env: Env, message_id: str, status: str, phone: str, *, reason: str | None = None) -> dict[str, Any]:
    return status_event(
        message_id=message_id,
        status=status,
        to_phone=phone,
        channel="sms",
        body=None,
        now=env.clock().timestamp(),
        reason_code="DELIVERY_001" if reason else None,
        reason=reason,
    )


def raw_post(client: TestClient, secret: str, body: bytes, *, at: int | None = None) -> Any:
    headers = signed_headers(secret, body, now=at if at is not None else int(time.time()))
    return client.post("/webhooks/sent", content=body, headers=headers)


def json_body(raw: Any) -> dict[str, Any]:
    document = json.loads(raw.text)
    assert isinstance(document, dict)
    return document

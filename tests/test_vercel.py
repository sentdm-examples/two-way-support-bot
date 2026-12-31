from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from support_bot.config import REPO_ROOT
from support_bot.vercel import LazyApp, build_vercel_app

from .apphelp import BASE_URL
from .conftest import KNOWLEDGE, PASSWORD
from .helpers import fake_whsec

GENERIC = "The service is not configured. Check the deployment logs."

LOCAL_SECRET = fake_whsec("test-webhook-key-0123456789")


def environment(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {
        "DATABASE_PATH": str(tmp_path / "support.db"),
        "ADMIN_PASSWORD": PASSWORD,
        "SENT_DM_API_KEY": "test-key",
        "WEBHOOK_SECRET": LOCAL_SECRET,
        "SESSION_SECRET": "session-secret-0123456789",
        "KNOWLEDGE_FILE": KNOWLEDGE,
        **extra,
    }


class Counted:
    """A factory that builds the app from a mutable environment and counts the builds."""

    def __init__(self, env: dict[str, str], **options: bool) -> None:
        self.env = env
        self.options = options
        self.builds = 0
        self.built: list[FastAPI] = []

    def __call__(self) -> FastAPI:
        self.builds += 1
        built = build_vercel_app(self.env, **self.options)  # type: ignore[arg-type]
        self.built.append(built)
        return built


def client_of(app: LazyApp) -> TestClient:
    return TestClient(app, base_url=BASE_URL, raise_server_exceptions=False)


# ---- a cold start ------------------------------------------------------------------------------------------------


def test_the_first_request_after_a_cold_start_builds_the_app_and_works(tmp_path: Path) -> None:
    factory = Counted(environment(tmp_path), require_postgres=False)
    app = LazyApp(factory)
    assert factory.builds == 0
    with client_of(app) as client:
        # Starting the server (the lifespan) builds nothing. A request does.
        assert factory.builds == 0
        first = client.get("/healthz")
        assert (first.status_code, first.json()) == (200, {"ok": True})
        assert factory.builds == 1
        assert client.get("/").status_code == 200
        assert client.post("/api/login", json={"password": PASSWORD, "name": "Dana"}).status_code == 200
        assert client.get("/api/summary").status_code == 200
        assert factory.builds == 1


def test_the_app_object_is_a_fastapi_app_so_the_platform_finds_it(tmp_path: Path) -> None:
    assert isinstance(LazyApp(Counted(environment(tmp_path))), FastAPI)


def test_the_root_entry_exports_the_lazy_app_and_builds_nothing_at_import() -> None:
    module = importlib.import_module("app")
    assert isinstance(module.app, LazyApp)
    assert module.app._built is None
    assert (REPO_ROOT / "app.py").is_file()


def test_requests_arriving_together_on_a_cold_start_build_one_app(tmp_path: Path) -> None:
    factory = Counted(environment(tmp_path), require_postgres=False)
    app = LazyApp(factory)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda _: client_of(app).get("/healthz").status_code, range(6)))
    assert codes == [200] * 6
    assert factory.builds == 1


# ---- bad settings -----------------------------------------------------------------------------------------------


def test_a_bad_setting_answers_a_generic_503_and_the_log_names_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env = environment(tmp_path, ADMIN_PASSWORD="short", SESSION_SECRET="tiny")
    client = client_of(LazyApp(Counted(env, require_postgres=False)))
    with caplog.at_level(logging.ERROR, logger="support_bot"):
        response = client.get("/api/session")
    assert response.status_code == 503
    assert response.json() == {"error": GENERIC, "code": "bad_config"}
    assert "ADMIN_PASSWORD" in caplog.text
    assert "SESSION_SECRET" in caplog.text
    assert client.get("/healthz").status_code == 503


def test_a_bad_proxy_count_is_logged_by_name(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    env = environment(tmp_path, TRUST_PROXY="lots")
    with caplog.at_level(logging.ERROR, logger="support_bot"):
        response = client_of(LazyApp(Counted(env, require_postgres=False))).get("/healthz")
    assert response.status_code == 503
    assert response.json()["error"] == GENERIC
    assert "TRUST_PROXY" in caplog.text


def test_a_bad_knowledge_file_is_logged_and_its_path_is_not_public(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = tmp_path / "broken.yaml"
    broken.write_text("nothing: useful\n")
    env = environment(tmp_path, KNOWLEDGE_FILE=str(broken))
    with caplog.at_level(logging.ERROR, logger="support_bot"):
        response = client_of(LazyApp(Counted(env, require_postgres=False))).get("/healthz")
    assert response.status_code == 503
    assert "broken.yaml" not in response.text
    assert "broken.yaml" in caplog.text


def test_the_app_comes_up_on_a_later_request_once_the_setting_is_fixed(tmp_path: Path) -> None:
    env = environment(tmp_path, ADMIN_PASSWORD="short")
    factory = Counted(env, require_postgres=False)
    client = client_of(LazyApp(factory))
    assert client.get("/healthz").status_code == 503
    env["ADMIN_PASSWORD"] = PASSWORD
    assert client.get("/healthz").status_code == 200
    assert client.get("/healthz").status_code == 200
    assert factory.builds == 2


def test_a_database_that_cannot_be_reached_is_503_without_the_address_or_password(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env = environment(tmp_path, POSTGRES_URL="postgres://support:hunter2-secret@127.0.0.1:1/support")
    del env["DATABASE_PATH"]
    with caplog.at_level(logging.ERROR, logger="support_bot"):
        response = client_of(LazyApp(Counted(env))).get("/healthz")
    assert response.status_code == 503
    assert response.json() == {"error": GENERIC, "code": "bad_config"}
    assert "hunter2-secret" not in response.text + caplog.text
    assert "127.0.0.1" not in response.text + caplog.text
    assert "OperationalError" in caplog.text


# ---- Vercel's own rules ---------------------------------------------------------------------------------------------


def test_sqlite_is_refused_on_vercel_and_the_log_says_why(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    env = environment(tmp_path, VERCEL="1")
    with caplog.at_level(logging.ERROR, logger="support_bot"):
        response = client_of(LazyApp(Counted(env))).get("/healthz")
    assert response.status_code == 503
    assert response.json() == {"error": GENERIC, "code": "bad_config"}
    assert "SQLite cannot be used" in caplog.text
    assert "DATABASE_URL" in caplog.text
    assert "POSTGRES_URL" in caplog.text
    assert not (tmp_path / "support.db").exists()


def test_sqlite_is_fine_when_not_on_vercel(tmp_path: Path) -> None:
    app = build_vercel_app(environment(tmp_path))
    with TestClient(app, base_url=BASE_URL) as client:
        assert client.get("/healthz").status_code == 200


def test_on_vercel_the_proxy_count_defaults_to_one_and_the_address_comes_from_the_project(tmp_path: Path) -> None:
    env = environment(tmp_path, VERCEL="1", VERCEL_PROJECT_PRODUCTION_URL="harbor-support.vercel.app")
    app = build_vercel_app(env, require_postgres=False)
    assert app.state.auth.hops == 1
    assert app.state.services.settings.public_base_url == "https://harbor-support.vercel.app"
    assert app.state.flusher.after_requests is True
    assert app.state.flusher.interval is None


def test_explicit_settings_beat_the_vercel_defaults(tmp_path: Path) -> None:
    env = environment(
        tmp_path,
        VERCEL="1",
        VERCEL_PROJECT_PRODUCTION_URL="harbor-support.vercel.app",
        PUBLIC_BASE_URL="https://support.example.com",
        TRUST_PROXY="2",
    )
    app = build_vercel_app(env, require_postgres=False)
    assert app.state.auth.hops == 2
    assert app.state.services.settings.public_base_url == "https://support.example.com"


def test_off_vercel_nothing_is_assumed(tmp_path: Path) -> None:
    app = build_vercel_app(environment(tmp_path))
    assert app.state.auth.hops == 0
    assert app.state.services.settings.public_base_url == ""
    assert app.state.flusher.after_requests is False


def test_the_cron_route_works_through_the_lazy_entry(tmp_path: Path) -> None:
    env = environment(tmp_path, CRON_SECRET="cron-secret-0123456789")
    client = client_of(LazyApp(Counted(env, require_postgres=False)))
    assert client.get("/api/cron/flush").status_code == 401
    config = json.loads((REPO_ROOT / "vercel.json").read_text(encoding="utf-8"))
    daily_job = next(job for job in config["crons"] if job["schedule"] == "0 13 * * *")
    ok = client.get(
        daily_job["path"],
        headers={"authorization": "Bearer cron-secret-0123456789"},
    )
    assert ok.status_code == 200
    assert ok.json() == {"sent": 0, "cancelled": 0, "held_again": 0, "failed": 0}


def test_the_webhook_route_works_through_the_lazy_entry_and_refuses_a_forgery(tmp_path: Path) -> None:
    client = client_of(LazyApp(Counted(environment(tmp_path), require_postgres=False)))
    response = client.post(
        "/webhooks/sent",
        content=b"{}",
        headers={"webhook-id": "msg_1", "webhook-timestamp": "1", "webhook-signature": "v1,AAAA"},
    )
    assert response.status_code in {400, 401}
    assert response.json()["code"] in {"timestamp_out_of_range", "invalid_signature"}


def test_the_static_files_are_served_from_the_package_by_the_lazy_entry(tmp_path: Path) -> None:
    client = client_of(LazyApp(Counted(environment(tmp_path), require_postgres=False)))
    assert client.get("/static/js/app.js").status_code == 200
    assert client.get("/login").status_code == 200


def test_vercel_schedules_daily_flush():
    import json
    from pathlib import Path

    repo_folder = Path(__file__).resolve().parents[1]
    config_file = repo_folder / "vercel.json"
    config = json.loads(config_file.read_text(encoding="utf-8"))

    expected_job = {
        "path": "/api/cron/flush",
        "schedule": "0 13 * * *",
    }

    assert expected_job in config.get("crons", [])

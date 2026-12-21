import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.main import create_app
from app.pricing import maintain_telemetry


@pytest.fixture(autouse=True)
def clear_settings_cache():
    yield
    get_settings.cache_clear()


def build_test_app(monkeypatch, tmp_path, retention_mode, pricing_enabled):
    database_url = (
        f"sqlite:///{tmp_path}/retention.db"
        if retention_mode == "application"
        else "postgresql://proxy@database.example.test/proxy"
    )
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("USAGE_RETENTION_MODE", retention_mode)
    monkeypatch.setenv("PRICING_ENABLED", str(pricing_enabled).lower())
    monkeypatch.setenv("UPSTREAM_ENGINE", "httpx")
    monkeypatch.setenv("ADMIN_API_KEY", "sk-admin-test")
    get_settings.cache_clear()

    purge = Mock()
    maintenance_calls = []

    async def fake_maintenance(update_prices, purge_usage):
        maintenance_calls.append((update_prices, purge_usage))
        await asyncio.Event().wait()

    monkeypatch.setattr("app.main.init_db", Mock())
    monkeypatch.setattr("app.main.purge_expired", purge)
    monkeypatch.setattr("app.main.maintain_telemetry", fake_maintenance)
    return create_app(), purge, maintenance_calls


@pytest.mark.parametrize(
    "retention_mode,pricing_enabled,startup_purges,maintenance_calls",
    [
        ("application", False, 1, [(False, True)]),
        ("application", True, 1, [(True, True)]),
        ("external", False, 0, []),
        ("external", True, 0, [(True, False)]),
    ],
)
def test_should_start_only_selected_maintenance(
    monkeypatch,
    tmp_path,
    retention_mode,
    pricing_enabled,
    startup_purges,
    maintenance_calls,
):
    app, purge, calls = build_test_app(monkeypatch, tmp_path, retention_mode, pricing_enabled)

    with TestClient(app) as test_client:
        assert test_client.get("/health").status_code == 200

    assert purge.call_count == startup_purges
    assert calls == maintenance_calls


@pytest.mark.parametrize(
    "database_url",
    [
        None,
        "sqlite:///explicit.db",
        "sqlite+pysqlite:///driver.db",
        "mysql://proxy@database.example.test/proxy",
    ],
)
def test_should_reject_external_retention_without_postgres(monkeypatch, tmp_path, database_url):
    monkeypatch.setenv("USAGE_RETENTION_MODE", "external")
    monkeypatch.setenv("CHATGPT_PROXY_HOME", str(tmp_path))
    if database_url is None:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("DATABASE_URL", database_url)

    with pytest.raises(ValidationError, match="external requires PostgreSQL"):
        Settings()


def test_should_hide_sensitive_settings_in_validation_error(monkeypatch, tmp_path):
    admin_key = "sk-admin-sensitive-retention-test"
    cookie_secret = "cookie-sensitive-retention-test"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/retention.db")
    monkeypatch.setenv("USAGE_RETENTION_MODE", "external")
    monkeypatch.setenv("ADMIN_API_KEY", admin_key)
    monkeypatch.setenv("COOKIE_SECRET", cookie_secret)

    with pytest.raises(ValidationError) as error:
        Settings()

    message = str(error.value)
    assert "external requires PostgreSQL" in message
    assert admin_key not in message
    assert cookie_secret not in message


@pytest.mark.parametrize(
    "database_url",
    [
        "postgres://proxy@database.example.test/proxy",
        "postgresql://proxy@database.example.test/proxy",
        "postgresql+psycopg://proxy@database.example.test/proxy",
    ],
)
def test_should_accept_external_retention_with_postgres(monkeypatch, database_url):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("USAGE_RETENTION_MODE", "external")

    assert Settings().usage_retention_mode == "external"


def test_should_reject_unknown_retention_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/retention.db")
    monkeypatch.setenv("USAGE_RETENTION_MODE", "unknown")

    with pytest.raises(ValidationError, match="usage_retention_mode"):
        Settings()


def test_should_default_to_application_retention(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/retention.db")
    monkeypatch.delenv("USAGE_RETENTION_MODE", raising=False)

    assert Settings().usage_retention_mode == "application"


@pytest.mark.parametrize(
    "update_prices,purge_usage,expected_purges,expected_refreshes",
    [(False, True, 1, 0), (True, False, 0, 1), (True, True, 1, 1)],
)
async def test_should_run_only_selected_maintenance_work(
    monkeypatch, update_prices, purge_usage, expected_purges, expected_refreshes
):
    purge = Mock()
    refresh = AsyncMock()
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr("app.telemetry.purge_expired", purge)
    monkeypatch.setattr("app.pricing.refresh_prices", refresh)
    monkeypatch.setattr("app.pricing.asyncio.sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await maintain_telemetry(update_prices, purge_usage)

    assert purge.call_count == expected_purges
    assert refresh.await_count == expected_refreshes
    assert sleep.await_count == 1


async def test_should_not_idle_when_maintenance_has_no_work():
    await maintain_telemetry(False, False)

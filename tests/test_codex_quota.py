"""Cota da assinatura nos headers ``x-codex-*`` de ``/v1/responses``."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
import respx
from conftest import create_api_key, create_user_with_credentials

from app.codex_quota import codex_quota_headers
from app.models import utcnow
from app.oauth import Credentials
from app.subscription import CACHE_SECONDS, MAX_STALE_SECONDS, SubscriptionService
from app.subscription_models import RateLimit, SubscriptionResult, SubscriptionUsage

CODEX_URL = "https://chatgpt.com/backend-api/codex/responses"
USAGE_URL = "https://usage.example.test/usage"
NOW = 1_800_000_000
FAR_FUTURE = 4_000_000_000
COMPLETED = {"type": "response.completed", "response": {"id": "r", "model": "gpt-6-sol"}}


def usage_body(percent=23):
    return {
        "plan_type": "plus",
        "rate_limit": {
            "primary_window": {
                "used_percent": percent,
                "limit_window_seconds": 18000,
                "reset_at": FAR_FUTURE,
            },
            "secondary_window": {"used_percent": 10, "limit_window_seconds": 604800},
        },
    }


def quota_result(**windows):
    return SubscriptionResult(
        available=True,
        fetched_at=datetime.fromtimestamp(NOW - 30, UTC),
        usage=SubscriptionUsage(rate_limit=RateLimit(**windows)),
    )


def quota_headers(response):
    return {name: value for name, value in response.headers.items() if name.startswith("x-codex-")}


def send(client, headers, stream):
    return client.post(
        "/v1/responses",
        headers=headers,
        json={"model": "gpt-6-sol", "input": "oi", "stream": stream},
    )


@pytest.fixture
def upstream(client):
    with respx.mock as mock:
        yield SimpleNamespace(
            usage=mock.get(USAGE_URL).mock(return_value=httpx.Response(200, json=usage_body())),
            model=mock.post(CODEX_URL).mock(
                return_value=httpx.Response(200, text=f"data: {json.dumps(COMPLETED)}\n\n")
            ),
        )


def test_should_translate_both_windows():
    result = quota_result(
        primary_window={"used_percent": 12.5, "limit_window_seconds": 18000, "reset_at": NOW + 60},
        secondary_window={
            "used_percent": 0,
            "limit_window_seconds": 604800,
            "reset_after_seconds": 90,
        },
    )
    assert codex_quota_headers(result, NOW) == {
        "x-codex-primary-used-percent": "12.5",
        "x-codex-primary-window-minutes": "300",
        "x-codex-primary-reset-at": str(NOW + 60),
        "x-codex-secondary-used-percent": "0.0",
        "x-codex-secondary-window-minutes": "10080",
        "x-codex-secondary-reset-at": str(NOW + 60),
    }


def test_should_omit_window_already_renewed():
    result = quota_result(
        primary_window={"used_percent": 99, "limit_window_seconds": 18000, "reset_at": NOW},
        secondary_window={"used_percent": 40, "limit_window_seconds": 604800},
    )
    assert codex_quota_headers(result, NOW) == {
        "x-codex-secondary-used-percent": "40.0",
        "x-codex-secondary-window-minutes": "10080",
    }


@pytest.mark.parametrize(
    "result",
    [
        None,
        SubscriptionResult(available=False, fetched_at=utcnow(), error="upstream_unavailable"),
        SubscriptionResult(available=True, fetched_at=utcnow(), usage=SubscriptionUsage()),
    ],
)
def test_should_omit_headers_when_quota_is_unknown(result):
    assert codex_quota_headers(result, NOW) == {}


@pytest.mark.parametrize("stream", [True, False])
def test_should_report_quota_on_first_call(client, auth_headers, upstream, monkeypatch, stream):
    subscription = client.app.state.subscription

    async def stream_after_quota(credentials, payload):
        await asyncio.wait(set(subscription._prefetches))
        yield COMPLETED

    monkeypatch.setattr(client.app.state.engine, "responses_stream", stream_after_quota)
    response = send(client, auth_headers, stream)
    assert response.status_code == 200
    assert quota_headers(response) == {
        "x-codex-primary-used-percent": "23.0",
        "x-codex-primary-window-minutes": "300",
        "x-codex-primary-reset-at": str(FAR_FUTURE),
        "x-codex-secondary-used-percent": "10.0",
        "x-codex-secondary-window-minutes": "10080",
    }
    request = upstream.usage.calls.last.request
    assert request.headers["authorization"] == "Bearer at-acc-alice"


@pytest.mark.parametrize("stream", [True, False])
def test_should_answer_without_headers_when_quota_fails(client, auth_headers, upstream, stream):
    upstream.usage.mock(return_value=httpx.Response(500))
    client.get("/v1/usage", headers=auth_headers)
    response = send(client, auth_headers, stream)
    assert response.status_code == 200
    assert "response.completed" in response.text or response.json()["id"] == "r"
    assert quota_headers(response) == {}


def test_should_report_only_the_quota_of_the_key_owner(client, auth_headers, upstream):
    client.get("/v1/usage", headers=auth_headers)
    bob = create_user_with_credentials(client, "bob", account_id="acc-bob")
    bob_headers = {"Authorization": f"Bearer {create_api_key(client, bob)}"}
    upstream.usage.mock(return_value=httpx.Response(200, json=usage_body(81)))
    client.get("/v1/usage", headers=bob_headers)
    for headers, percent in ((auth_headers, "23.0"), (bob_headers, "81.0")):
        response = send(client, headers, True)
        assert response.headers["x-codex-primary-used-percent"] == percent
    assert upstream.usage.call_count == 2


def test_should_return_upstream_status_when_stream_is_refused(client, auth_headers, upstream):
    upstream.model.mock(return_value=httpx.Response(429, text="usage limit"))
    response = send(client, auth_headers, True)
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "upstream_error"


@pytest.fixture
def quota_service(client, monkeypatch):
    service = SubscriptionService(client.app.state.settings)
    clock = [100.0]
    monkeypatch.setattr(service, "_clock", lambda: clock[0])
    user = SimpleNamespace(id=7, created_at=utcnow(), account_id="acc-synthetic")
    credentials = Credentials(
        access_token="synthetic-access",
        refresh_token="synthetic-refresh",
        account_id="acc-synthetic",
        expires_at=FAR_FUTURE * 1000,
    )
    return SimpleNamespace(service=service, clock=clock, user=user, credentials=credentials)


async def test_should_never_wait_for_slow_quota(quota_service, monkeypatch):
    release = asyncio.Event()
    fetched = quota_result()

    async def slow_fetch(credentials):
        await release.wait()
        return fetched

    monkeypatch.setattr(quota_service.service, "_fetch", slow_fetch)
    read = quota_service.service.prefetch(quota_service.user, quota_service.credentials)
    await asyncio.sleep(0)
    assert read() is None
    release.set()
    await asyncio.wait(set(quota_service.service._prefetches))
    assert read() == fetched


@pytest.mark.parametrize(
    "age,served",
    [
        (CACHE_SECONDS - 1, True),
        (CACHE_SECONDS + MAX_STALE_SECONDS, True),
        (CACHE_SECONDS + MAX_STALE_SECONDS + 1, False),
    ],
)
async def test_should_limit_age_of_stale_quota(quota_service, monkeypatch, age, served):
    async def unavailable(credentials):
        return SubscriptionResult(
            available=False, fetched_at=utcnow(), error="upstream_unavailable"
        )

    service = quota_service.service
    monkeypatch.setattr(service, "_fetch", unavailable)
    service._store(service._identity(quota_service.user), quota_result())
    quota_service.clock[0] += age
    read = service.prefetch(quota_service.user, quota_service.credentials)
    if service._prefetches:
        await asyncio.wait(set(service._prefetches))
    assert (read() is not None) is served

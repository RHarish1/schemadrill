"""The limit on all of a signed-in user's requests."""

import asyncio

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from app.auth import current_user
from app.config import Settings
from app.main import app
from app.models import AuthenticatedUser


@pytest.fixture
def provisioned(monkeypatch):
    """Sign in as the user named in a header, and record who reaches our database."""
    users: list[str] = []
    settings = Settings(_env_file=None, preload_embedding_model=False, rate_limit_requests=3)
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.api.deps.get_settings", lambda: settings)
    monkeypatch.setattr("app.main.reap_expired_and_stale_connections", lambda settings: None)
    monkeypatch.setattr(
        "app.api.deps.provision_user", lambda user_id, *args, **kwargs: users.append(user_id)
    )
    monkeypatch.setitem(app.dependency_overrides, current_user, _user_from_header)
    return users


def _user_from_header(request: Request) -> AuthenticatedUser:
    return AuthenticatedUser(user_id=request.headers["X-Test-User"])


def _get_datasets(client: TestClient, user: str):
    return client.get("/api/datasets", headers={"X-Test-User": user})


def test_requests_over_the_limit_never_reach_the_database(provisioned):
    with TestClient(app) as client:
        responses = [_get_datasets(client, "ana") for _ in range(5)]
        other_user = _get_datasets(client, "ben")

    assert [response.status_code for response in responses] == [200, 200, 200, 429, 429]
    assert responses[-1].json()["code"] == "rate_limited"
    assert 1 <= int(responses[-1].headers["Retry-After"]) <= 60
    assert other_user.status_code == 200
    assert provisioned == ["ana", "ana", "ana", "ben"]


def test_every_endpoint_that_uses_the_database_is_limited(provisioned):
    question = {"db": "chinook", "question": "List artists"}
    connection = {"label": "Mine", "schemas": ["public"]}
    requests = [
        ("GET", "/api/me", None),
        ("GET", "/api/datasets", None),
        ("POST", "/query", question),
        ("GET", "/api/connections", None),
        ("POST", "/api/connections", connection),
        ("POST", "/api/connections/inspect", None),
        ("POST", "/api/connections/c1/reingest", None),
        ("DELETE", "/api/connections/c1", None),
        ("GET", "/api/ingest-jobs/j1", None),
    ]
    with TestClient(app) as client:
        for _ in range(3):
            _get_datasets(client, "ana")
        statuses = {
            f"{method} {path}": client.request(
                method, path, json=body, headers={"X-Test-User": "ana"}
            ).status_code
            for method, path, body in requests
        }

    assert set(statuses.values()) == {429}, statuses
    assert len(provisioned) == 3


class _BrokenLimiter:
    async def check(self, *args):
        raise ConnectionError("redis is down")


class _HangingLimiter:
    async def check(self, *args):
        await asyncio.sleep(30)


@pytest.mark.parametrize("limiter", [_BrokenLimiter(), _HangingLimiter()])
def test_requests_pass_when_the_limiter_is_down_or_slow(monkeypatch, provisioned, limiter):
    monkeypatch.setattr("app.services.quota._REQUEST_LIMIT_TIMEOUT_SECONDS", 0.05)
    with TestClient(app) as client:
        app.state.rate_limiter = limiter
        statuses = [_get_datasets(client, "ana").status_code for _ in range(5)]

    assert statuses == [200] * 5

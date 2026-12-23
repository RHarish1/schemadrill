"""Every error response has a `detail` for people and a `code` for programs."""

import asyncio
import datetime
import time
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors

from app.config import Settings
from app.connections import (
    ConnectionLimitError,
    ConnectionMismatchError,
    ConnectionNotFoundError,
    CredentialsError,
    DatabaseTimeoutError,
    DatabaseUnreachableError,
    IdempotencyKeyReusedError,
    IngestInProgressError,
    TenantConnectionSummary,
    TooManyTablesError,
)
from app.main import app
from app.providers import ModelInfo
from app.reliability import RateLimitResult

PRIVATE_KEY = Ed25519PrivateKey.generate()
QUESTION = {"db": "chinook", "question": "List artists"}
USER_DB_QUESTION = {"db": "public", "question": "List artists", "connection_id": "c1"}
NEW_CONNECTION = {"label": "Mine", "schemas": ["public"]}
OWN_KEY = {"X-LLM-Api-Key": "AIzaSyByokKey123456"}
USER_DB = {**OWN_KEY, "X-DB-Url": "postgresql://reader:pw@h.neon.tech/db"}


def _token(**claims) -> dict[str, str]:
    now = int(time.time())
    payload = {"sub": "user-1", "iat": now - 60, "exp": now + 900, **claims}
    return {"Authorization": f"Bearer {jwt.encode(payload, PRIVATE_KEY, algorithm='EdDSA')}"}


def _raises(error: Exception):
    def fail(*args, **kwargs):
        raise error

    return fail


def _gemini_error(status: int, message: str = "failed") -> Exception:
    error_type = genai_errors.ClientError if status < 500 else genai_errors.ServerError
    body = {"error": {"code": status, "message": message, "status": message}}
    return error_type(status, body, httpx.Response(status))


def _connection(**changes) -> TenantConnectionSummary:
    now = datetime.datetime.now(datetime.UTC)
    fields = {
        "id": "c1",
        "label": "Mine",
        "host": "h.neon.tech",
        "database": "db",
        "role_name": "reader",
        "schemas": ["public"],
        "ingest_status": "ready",
        "table_count": 1,
        "ingested_at": now,
        "expires_at": now,
        "created_at": now,
        "is_expired": False,
    }
    return TenantConnectionSummary(**{**fields, **changes})


class _Limiter:
    def __init__(self, *, blocked: str | None = None, down: bool = False) -> None:
        self.blocked, self.down = blocked, down

    async def check(self, key: str, limit: int, window: int) -> RateLimitResult:
        if self.down:
            raise ConnectionError("redis is down")
        allowed = self.blocked is None or not key.startswith(self.blocked)
        return RateLimitResult(allowed=allowed, remaining=1, retry_after=5)


@pytest.fixture
def send(monkeypatch):
    """Send one request, with every database and Gemini call faked."""

    def _send(
        method, path, *, headers=None, json=None, limiter=None, full=None, settings=None, fakes=None
    ):
        app_settings = Settings(
            _env_file=None,
            neon_auth_jwks_url="https://auth.example/jwks",
            preload_embedding_model=False,
            concurrency_wait_seconds=0.01,
            **(settings or {}),
        )
        provider = SimpleNamespace(
            name="gemini", validate_key=lambda key: [ModelInfo(id="m", display_name="M")]
        )
        signing_key = SimpleNamespace(key=PRIVATE_KEY.public_key())
        jwks = SimpleNamespace(get_signing_key_from_jwt=lambda token: signing_key)
        patches = {
            "app.main.get_settings": lambda: app_settings,
            "app.api.deps.get_settings": lambda: app_settings,
            "app.auth.get_settings": lambda: app_settings,
            "app.auth._jwks_client": lambda: jwks,
            "app.main.reap_expired_and_stale_connections": lambda settings: None,
            "app.api.deps.provision_user": lambda *args, **kwargs: False,
            "app.services.models.get_llm_provider": lambda name: provider,
            "app.services.query.user_has_dataset": lambda *args: True,
            "app.services.query.get_connection": lambda *args: _connection(),
            "app.api.connections.parse_and_validate_db_url": lambda *args, **kwargs: None,
            **(fakes or {}),
        }
        for target, value in patches.items():
            monkeypatch.setattr(target, value)
        with TestClient(app) as client:
            app.state.rate_limiter = limiter or _Limiter()
            if full == "server":
                app.state.query_slots = asyncio.Semaphore(0)
            if full == "user":
                app.state.user_db_semaphores["user-1"] = asyncio.Semaphore(0)
            return client.request(method, path, headers=headers, json=json)

    return _send


PIPELINE = "app.services.query.run_pipeline"
CREATE = "app.api.connections.start_connection"
VALIDATE_KEY = "app.services.models.get_llm_provider"
SIGNED_IN = _token()
BYOK = {**SIGNED_IN, **OWN_KEY}
FULL = {**SIGNED_IN, **USER_DB}


def _query(headers=SIGNED_IN, json=QUESTION, **options):
    return ("POST", "/query", {"headers": headers, "json": json, **options})


def _pipeline_fails(error, headers=SIGNED_IN, json=QUESTION):
    return _query(headers, json, fakes={PIPELINE: _raises(error)})


def _validate(headers=BYOK, **options):
    return ("POST", "/api/llm/validate", {"headers": headers, **options})


def _create(error=None, headers=FULL, **options):
    fakes = {CREATE: _raises(error)} if error else None
    options = {"headers": headers, "json": NEW_CONNECTION, "fakes": fakes, **options}
    return ("POST", "/api/connections", options)


def _rejecting_provider(error):
    provider = SimpleNamespace(name="gemini", validate_key=_raises(error))
    return {VALIDATE_KEY: lambda name: provider}


def _real_provider():
    from app.providers import get_llm_provider

    return {VALIDATE_KEY: get_llm_provider}


NOT_READY = {"app.services.query.get_connection": lambda *args: _connection(ingest_status="failed")}
EXPIRED = {"app.services.query.get_connection": lambda *args: _connection(is_expired=True)}
GONE = {"app.services.query.get_connection": _raises(ConnectionNotFoundError())}
NO_DATASET = {"app.services.query.user_has_dataset": lambda *args: False}
NO_AUTH_SETUP = {"app.auth._jwks_client": _raises(RuntimeError("no JWKS URL"))}
SLOW = {PIPELINE: lambda *args, **kwargs: time.sleep(0.3)}
CRASH = {"app.api.deps.provision_user": _raises(ValueError("bug"))}
MODEL = {**QUESTION, "model": "m"}
OTHER_MODEL = {**QUESTION, "model": "other"}
OTHER_FALLBACK = {**QUESTION, "fallback_model": "other"}
UNKNOWN_PROVIDER = {**BYOK, "X-LLM-Provider": "nope"}

CASES = [
    (400, "llm_key_required", _validate(SIGNED_IN)),
    (400, "invalid_llm_provider", _validate(UNKNOWN_PROVIDER, fakes=_real_provider())),
    (400, "model_choice_requires_key", _query(json=MODEL)),
    (400, "model_not_available", _query(BYOK, OTHER_MODEL)),
    (400, "model_not_available", _query(BYOK, OTHER_FALLBACK)),
    (401, "auth_required", _query(None)),
    (401, "auth_required", _query({"Authorization": "Bearer "})),
    (401, "token_expired", _query(_token(exp=1))),
    (401, "invalid_token", _query({"Authorization": "Bearer nonsense"})),
    (401, "invalid_token", _query(_token(sub=" "))),
    (403, "byok_required", _query(json=USER_DB_QUESTION)),
    (403, "db_credentials_required", _query(BYOK, USER_DB_QUESTION)),
    (403, "db_credentials_required", _create(headers=SIGNED_IN)),
    (403, "db_credentials_rejected", _create(CredentialsError("bad login"))),
    (403, "connection_mismatch", _create(ConnectionMismatchError())),
    (403, "invalid_llm_key", _pipeline_fails(_gemini_error(400, "API key not valid"), BYOK)),
    (
        403,
        "invalid_llm_key",
        _validate(fakes=_rejecting_provider(_gemini_error(400, "API key not valid"))),
    ),
    (404, "not_found", ("GET", "/no-such-page", {})),
    (404, "not_found", _query(FULL, USER_DB_QUESTION, fakes=GONE)),
    (404, "not_found", _query(FULL, {**USER_DB_QUESTION, "db": "other"})),
    (404, "not_found", _create(ConnectionNotFoundError())),
    (404, "not_found", ("GET", "/api/ingest-jobs/not-a-uuid", {"headers": SIGNED_IN})),
    (404, "not_found", ("DELETE", "/api/connections/not-a-uuid", {"headers": SIGNED_IN})),
    (404, "dataset_not_found", _query(fakes=NO_DATASET)),
    (405, "method_not_allowed", ("PUT", "/health", {})),
    (409, "connection_limit", _create(ConnectionLimitError())),
    (409, "ingest_in_progress", _create(IngestInProgressError())),
    (409, "connection_not_ready", _query(FULL, USER_DB_QUESTION, fakes=NOT_READY)),
    (409, "schema_stale", _query(FULL, USER_DB_QUESTION, fakes=EXPIRED)),
    (422, "too_many_tables", _create(TooManyTablesError(200))),
    (422, "idempotency_key_reused", _create(IdempotencyKeyReusedError())),
    (422, "validation_error", _query(json={"question": ""})),
    (422, "validation_error", _create(headers={**FULL, "Idempotency-Key": ""})),
    (422, "validation_error", _create(headers={**FULL, "Idempotency-Key": "k" * 256})),
    (429, "free_tier_exhausted", _query(limiter=_Limiter(blocked="free:"))),
    (429, "rate_limited", _query(BYOK, limiter=_Limiter(blocked="byok:"))),
    (429, "rate_limited", _validate(limiter=_Limiter(blocked="validate:"))),
    (429, "rate_limited", _create(limiter=_Limiter(blocked="conn_mutation:"))),
    (429, "llm_rate_limited", _pipeline_fails(_gemini_error(429))),
    (429, "llm_quota_exceeded", _pipeline_fails(_gemini_error(429), BYOK)),
    (500, "internal_error", _pipeline_fails(ValueError("bug"))),
    (500, "internal_error", _create(ValueError("bug"))),
    (500, "internal_error", _query(fakes=CRASH)),
    (503, "auth_not_configured", _query(fakes=NO_AUTH_SETUP)),
    (503, "rate_limiter_unavailable", _query(limiter=_Limiter(down=True))),
    (503, "rate_limiter_unavailable", _query(BYOK, limiter=_Limiter(down=True))),
    (503, "rate_limiter_unavailable", _create(limiter=_Limiter(down=True))),
    (503, "capacity_busy", _query(full="server")),
    (503, "user_db_busy", _query(FULL, USER_DB_QUESTION, full="user")),
    (503, "llm_unavailable", _pipeline_fails(_gemini_error(503))),
    (503, "llm_unavailable", _validate(fakes=_rejecting_provider(ValueError("odd reply")))),
    (503, "user_db_unreachable", _create(DatabaseUnreachableError("down"))),
    (504, "user_db_timeout", _create(DatabaseTimeoutError("slow"))),
    (504, "query_timeout", _query(settings={"query_deadline_seconds": 0.05}, fakes=SLOW)),
]


@pytest.mark.parametrize(
    ("status", "code", "request_"), CASES, ids=[f"{case[0]}-{case[1]}" for case in CASES]
)
def test_error_has_a_detail_and_a_code(send, status, code, request_):
    method, path, options = request_

    response = send(method, path, **options)

    body = response.json()
    assert (response.status_code, body["code"]) == (status, code)
    assert body["detail"]
    assert isinstance(body["detail"], list if code == "validation_error" else str)

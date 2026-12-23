"""Credentials sent to the API never reach the logs.

Two layers are tested separately. Expected failures must not log credentials at all, so those tests
switch the filter off. The filter is for unexpected errors, whose message could contain anything.
"""

import datetime
import io
import logging
import socket
import threading
from types import SimpleNamespace
from urllib.parse import quote

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from uvicorn.logging import AccessFormatter

from app.config import Settings
from app.connections import (
    ParsedConnectionInfo,
    TenantConnectionSummary,
    connect_user_db,
)
from app.connections import validate as validate_module
from app.main import app
from app.providers import ModelInfo
from app.redaction import install_log_redaction, redact_secrets, remember_secrets

HOST = "ep-cool-1.us-east-2.aws.neon.tech"
PASSWORD = "Zebra/41'Kiwi\\9"
DB_URL = f"postgresql://reader:{quote(PASSWORD, safe='')}@{HOST}/db"
LLM_KEY = "custom-key-Mango55Lemon"
PRIVATE_KEY = Ed25519PrivateKey.generate()
TOKEN = jwt.encode({"sub": "user-1", "exp": 2_000_000_000}, PRIVATE_KEY, algorithm="EdDSA")

INSPECT = ("/api/connections/inspect", None)
CONNECT = ("/api/connections", {"label": "Mine", "schemas": ["public"]})
REINGEST = ("/api/connections/c1/reingest", None)
QUERY = ("/query", {"db": "public", "question": "List artists", "connection_id": "c1"})
CHECK_KEY = ("/api/llm/validate", None)
DATABASE_CALLS = [INSPECT, CONNECT, REINGEST, QUERY]
ALL_CALLS = [*DATABASE_CALLS, CHECK_KEY]


def _name(value):
    return value[0].rsplit("/", 1)[-1] if isinstance(value, tuple) else None


def _raises(error: Exception):
    def fail(*args, **kwargs):
        raise error

    return fail


@pytest.fixture
def log(monkeypatch):
    """Everything any logger writes, at the most detailed level."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root, level = logging.getLogger(), logging.getLogger().level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    formatters = [(each, each.formatter) for each in root.handlers]
    yield stream
    root.removeHandler(handler)
    root.setLevel(level)
    for each, formatter in formatters:
        each.setFormatter(formatter)


@pytest.fixture
def send(monkeypatch, log):
    """Send a request with real credentials in its headers, and no real database or Gemini."""
    settings = Settings(
        _env_file=None,
        neon_auth_jwks_url="https://auth.example/jwks",
        preload_embedding_model=False,
        query_deadline_seconds=0.2,
    )
    now = datetime.datetime.now(datetime.UTC)
    summary = TenantConnectionSummary(
        "c1", "Mine", HOST, "db", "reader", ["public"], "ready", 1, now, now, now, False
    )
    signing_key = SimpleNamespace(key=PRIVATE_KEY.public_key())
    provider = SimpleNamespace(
        name="gemini", validate_key=lambda key: [ModelInfo(id="m", display_name="M")]
    )

    def connect(info, settings):
        connect_user_db(info, settings)
        return summary

    address = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 5432))
    for target, value in {
        "app.main.get_settings": lambda: settings,
        "app.api.deps.get_settings": lambda: settings,
        "app.auth.get_settings": lambda: settings,
        "app.auth._jwks_client": lambda: SimpleNamespace(
            get_signing_key_from_jwt=lambda token: signing_key
        ),
        "app.main.reap_expired_and_stale_connections": lambda settings: None,
        "app.api.deps.provision_user": lambda *args, **kwargs: False,
        "app.services.models.get_llm_provider": lambda name: provider,
        "app.services.query.get_connection": lambda *args: summary,
        # Real parsing and connecting, without SchemaDrill's own database.
        "app.api.connections.start_connection": lambda user, label, schemas, info, settings, key: (
            connect(info, settings),
            True,
        ),
        "app.api.connections.start_reingest": lambda id_, user, info, settings: connect(
            info, settings
        ),
        "app.connections.validate.socket.getaddrinfo": lambda *args, **kwargs: [address],
        "app.connections.validate.time.sleep": lambda seconds: None,
    }.items():
        monkeypatch.setattr(target, value)

    def _send(call, db_url=DB_URL):
        path, body = call
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "X-LLM-Api-Key": LLM_KEY,
            "X-DB-Url": quote(db_url, safe=""),
        }
        with TestClient(app) as client:
            return client.post(path, headers=headers, json=body)

    return _send


@pytest.fixture
def filter_off(monkeypatch):
    monkeypatch.setattr("app.main.install_log_redaction", lambda: None)


def _assert_clean(text: str, *extra: str) -> None:
    whole = [PASSWORD, quote(PASSWORD, safe=""), repr(PASSWORD)[1:-1], DB_URL, LLM_KEY, TOKEN]
    pieces = ["Zebra", "Kiwi", "Mango55", *extra]
    assert [secret for secret in [*whole, *pieces] if secret.lower() in text.lower()] == []


# Layer 1: expected failures don't log credentials, even without the filter.


@pytest.mark.parametrize("call", DATABASE_CALLS, ids=_name)
@pytest.mark.parametrize(
    "db_url",
    [
        f"postgresql://reader:x@Zebra/Kiwi@{HOST}/db",
        f"postgresql://reader:x@Zebra#Kiwi@{HOST}/db",
        f"postgresql://reader:x@Zebra?Kiwi@{HOST}/db",
        f"postgresql://reader:Zebra[Kiwi@{HOST}/db",
        f"postgresql://reader@{HOST}:Zebra/db",
        f"Zebra:Kiwi@{HOST}/db",
        f"postgresql://reader@{HOST}/db?password=Zebra&Kiwi=1",
    ],
    ids=["slash", "hash", "question-mark", "bracket", "port", "no-scheme", "after-the-url"],
)
def test_a_malformed_connection_string_is_rejected_but_not_logged(
    send, log, filter_off, call, db_url
):
    response = send(call, db_url)

    assert (response.status_code, response.json()["code"]) == (403, "db_credentials_rejected")
    assert "connection_credentials_rejected" in log.getvalue()
    _assert_clean(log.getvalue())


@pytest.mark.parametrize("call", [INSPECT, CONNECT, REINGEST], ids=_name)
@pytest.mark.parametrize(
    ("message", "status"),
    [
        ('password authentication failed for user "reader"', 403),
        ("connection refused", 503),
        ("timeout expired", 504),
        (f"invalid dsn near {PASSWORD}", 503),
        (f"could not use {DB_URL}", 503),
    ],
    ids=["wrong-password", "unreachable", "timeout", "quotes-password", "quotes-url"],
)
def test_a_failed_connection_is_not_logged_with_credentials(
    monkeypatch, send, log, filter_off, call, message, status
):
    monkeypatch.setattr(validate_module.psycopg, "connect", _raises(psycopg.DatabaseError(message)))

    response = send(call)

    assert response.status_code == status
    _assert_clean(log.getvalue())
    _assert_clean(response.text)


@pytest.mark.parametrize("call", [INSPECT, CONNECT, REINGEST, CHECK_KEY], ids=_name)
def test_a_successful_request_is_not_logged_with_credentials(
    monkeypatch, send, log, filter_off, call
):
    monkeypatch.setattr("app.api.connections.inspect_connection", lambda info, settings: [])
    monkeypatch.setattr("tests.test_log_redaction.connect_user_db", lambda info, settings: None)

    assert send(call).is_success
    _assert_clean(log.getvalue())


# Layer 2: the filter cleans unexpected errors, and keeps the stack trace.

QUOTES = {
    "password": PASSWORD,
    "encoded password": quote(PASSWORD, safe=""),
    "password in a repr": repr({"password": PASSWORD}),
    "connection string": DB_URL,
    "encoded connection string": quote(DB_URL, safe=""),
    "gemini key": LLM_KEY,
    "sign-in token": TOKEN,
}
CRASH_POINTS = {
    INSPECT[0]: "app.api.connections.inspect_connection",
    CONNECT[0]: "app.api.connections.start_connection",
    REINGEST[0]: "app.api.connections.start_reingest",
    QUERY[0]: "app.services.query.run_pipeline",
    CHECK_KEY[0]: "app.api.llm.allowed_models",
}


@pytest.mark.parametrize("call", ALL_CALLS, ids=_name)
@pytest.mark.parametrize("quoted", QUOTES.values(), ids=QUOTES.keys())
def test_an_unexpected_error_is_logged_without_credentials(monkeypatch, send, log, call, quoted):
    monkeypatch.setattr(CRASH_POINTS[call[0]], _raises(ValueError(f"cannot use {quoted} here")))

    response = send(call)

    assert response.status_code == 500
    _assert_clean(log.getvalue())
    _assert_clean(response.text)
    assert "Traceback" in log.getvalue()
    assert "ValueError: cannot use " in log.getvalue()
    assert "[REDACTED]" in log.getvalue()


def test_an_error_outside_the_endpoints_own_handling_is_filtered_too(monkeypatch, send, log):
    monkeypatch.setattr("app.api.query.plan_models", _raises(ValueError(f"{PASSWORD} {LLM_KEY}")))

    assert send(QUERY).status_code == 500
    assert "unhandled_request_error" in log.getvalue()
    _assert_clean(log.getvalue())


def test_a_question_that_fails_after_its_deadline_is_filtered(monkeypatch, send, log):
    finished = threading.Event()

    def slow(*args, **kwargs):
        threading.Event().wait(0.5)  # The `send` fixture turns off time.sleep.
        logging.getLogger("some.library").warning("giving up on %s", PASSWORD)
        finished.set()
        raise ValueError(f"cannot use {DB_URL}")

    monkeypatch.setattr("app.services.query.run_pipeline", slow)

    assert send(QUERY).status_code == 504
    assert finished.wait(5)
    assert "giving up on [REDACTED]" in log.getvalue()
    _assert_clean(log.getvalue())


def test_uvicorns_own_handlers_are_filtered(monkeypatch):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(AccessFormatter("%(request_line)s %(status_code)s", use_colors=False))
    access_log = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access_log, "handlers", [handler])
    monkeypatch.setattr(access_log, "disabled", False)
    monkeypatch.setattr(logging.getLogger(), "handlers", [])

    install_log_redaction()
    installed = handler.formatter
    install_log_redaction()
    assert handler.formatter is installed  # A second time changes nothing.

    path = f"/x?url={quote(DB_URL, safe='')}"
    access_log.warning('%s - "%s %s HTTP/%s" %d', "1.2.3.4", "GET", path, "1.1", 404)
    assert stream.getvalue() == "GET /x?url=[REDACTED] HTTP/1.1 404 Not Found\n"


@pytest.mark.parametrize(
    "secret",
    [
        "rediss://default:Zebra41@cache.example:6379",
        "redis://:Zebra41@cache.example:6379",
        "postgresql://owner:Zebra41@db.example/app",
        "host=db password='Zebra 41 Kiwi' user=x",
        "Authorization: Bearer Zebra41",
    ],
)
def test_other_secrets_are_recognised_by_their_shape(secret):
    _assert_clean(redact_secrets(f"failed: {secret}"), "41")


def test_a_password_pasted_without_encoding_is_recognised_in_every_form():
    url = f"postgresql://reader:Zebra/41@Kiwi@{HOST}/db"
    with remember_secrets({"X-DB-Url": quote(url, safe="")}):
        assert redact_secrets("a Zebra/41@Kiwi b") == "a [REDACTED] b"
        assert redact_secrets("a Zebra%2F41%40Kiwi b") == "a [REDACTED] b"


def test_a_short_password_is_removed_only_inside_the_connection_string():
    url = f"postgresql://reader:abc@{HOST}/db"
    with remember_secrets({"X-DB-Url": quote(url, safe="")}):
        assert redact_secrets(f"abc failed for {url}") == "abc failed for [REDACTED]"


@pytest.mark.parametrize(
    "line",
    [
        f"connection_created request_id=ab12 user_id=user-1 connection_id=c1 host={HOST} job_id=j1",
        'password authentication failed for user "reader"',
        "connection_credentials_rejected request_id=ab12 code=db_credentials_rejected",
        "HTTP Request: POST https://generativelanguage.googleapis.com/v1beta/models/m:generate",
        "query_completed request_id=ab12 db=public tier=byok status=success attempts=1 rows=3",
    ],
)
def test_ordinary_lines_are_unchanged(line):
    with remember_secrets({"X-DB-Url": quote(DB_URL, safe=""), "X-LLM-Api-Key": LLM_KEY}):
        assert redact_secrets(line) == line


def test_the_parsed_connection_does_not_print_its_password():
    info = ParsedConnectionInfo(HOST, 5432, "db", "reader", PASSWORD, "8.8.8.8", False)
    assert "Zebra" not in repr(info)
    assert info.password == PASSWORD

"""Keep credentials out of log output.

Call sites must still not log text taken from a connection string. In a malformed one, a piece of
the password can end up as the host or port, and no filter can recognise that.
"""

import logging
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from urllib.parse import quote, unquote, urlsplit

from pydantic import SecretStr

from app.config import (
    get_active_db_url,
    get_active_llm_key,
    reset_active_db_url,
    reset_active_llm_key,
    set_active_db_url,
    set_active_llm_key,
)

REDACTED = "[REDACTED]"
_MIN_PASSWORD_LENGTH = 6  # Replacing a one-letter password would shred every log line.

_SECRET_PATTERNS = (
    (re.compile(r"(Bearer\s+)[^\s\"']+", re.IGNORECASE), rf"\1{REDACTED}"),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+"), REDACTED),  # Sign-in tokens (JWT).
    (re.compile(r"\b(?:AIza|AQ\.)[A-Za-z0-9._-]{8,}"), REDACTED),
    # Percent-encoded too: that is how clients send the URL in X-DB-Url.
    (re.compile(r"postgres(?:ql)?(?:://|%3A%2F%2F)[^\s\"']+", re.IGNORECASE), REDACTED),
    (re.compile(r"(://[^:/\s]*:)[^@/\s]+(@)"), rf"\1{REDACTED}\2"),
    (re.compile(r"password=(?:'[^']*'|\"[^\"]*\"|[^\s&\"']+)", re.IGNORECASE), REDACTED),
    (re.compile(r"(X-DB-Url['\"]?\s*:\s*['\"]?)[^\s\"']+", re.IGNORECASE), rf"\1{REDACTED}"),
)


def _password_forms(db_url: str) -> set[str]:
    """The password as typed, decoded, encoded, and as it looks inside a repr."""
    # Everything between the user name and the last "@", for a password with unencoded characters.
    found = {db_url.partition("://")[2].rpartition("@")[0].partition(":")[2]}
    try:
        found.add(urlsplit(db_url).password or "")
    except ValueError:
        pass
    forms: set[str] = set()
    for password in found:
        plain = unquote(password)
        if len(plain) >= _MIN_PASSWORD_LENGTH:
            forms |= {password, plain, quote(plain, safe=""), repr(plain)[1:-1]}
    return forms


def _active_secrets() -> list[str]:
    secrets: set[str] = set()
    if (llm_key := get_active_llm_key()) is not None:
        secrets.add(llm_key.get_secret_value())
    if (db_url := get_active_db_url()) is not None:
        raw = db_url.get_secret_value()
        secrets |= {raw, quote(raw), quote(raw, safe="")} | _password_forms(raw)
    # Longest first, so a password doesn't break up the URL that contains it.
    return sorted(filter(None, secrets), key=len, reverse=True)


def redact_secrets(text: str) -> str:
    """Remove this request's credentials, then anything that looks like one."""
    for secret in _active_secrets():
        text = text.replace(secret, REDACTED)
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


@contextmanager
def remember_secrets(headers: Mapping[str, str]) -> Iterator[None]:
    """Let redaction recognise the credentials in these request headers while the block runs."""
    llm_key = headers.get("X-LLM-Api-Key", "").strip()
    db_url = unquote(headers.get("X-DB-Url", "").strip())
    key_token = set_active_llm_key(SecretStr(llm_key) if llm_key else None)
    url_token = set_active_db_url(SecretStr(db_url) if db_url else None)
    try:
        yield
    finally:
        reset_active_db_url(url_token)
        reset_active_llm_key(key_token)


class RedactingFormatter(logging.Formatter):
    """Wraps another formatter and redacts its output, stack traces included."""

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(self.inner.format(record))


def install_log_redaction() -> None:
    """Wrap the formatter of every log handler configured so far, Uvicorn's included."""
    loggers = [logging.root, *logging.root.manager.loggerDict.values()]
    for logger in loggers:
        for handler in getattr(logger, "handlers", ()):  # Placeholders have none.
            if not isinstance(handler.formatter, RedactingFormatter):
                handler.setFormatter(RedactingFormatter(handler.formatter or logging.Formatter()))

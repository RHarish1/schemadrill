"""Ask Claude Haiku instead of Gemini, to see how much of the score comes from the model.

Only the benchmark uses this. The site runs on Gemini.
"""

from __future__ import annotations

from typing import Any

import httpx

from app.models import SqlResponse

MODEL = "claude-haiku-5-5"
URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
# It thinks before it answers, so it gets longer than the 30 seconds Gemini has.
TIMEOUT_SECONDS = 120.0
# Its thinking counts here too.
MAX_TOKENS = 16_000
# Dollars per million tokens, for prompts of up to 100,000 tokens. From December 2026.
INPUT_PRICE, OUTPUT_PRICE = 0.10, 0.50

# The fields of SqlResponse. Claude can only return JSON that fits.
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "sql": {"type": "string"},
        "intent": {"type": "string", "enum": ["read", "change", "irrelevant", "needs_detail"]},
        "message": {"type": ["string", "null"]},
    },
    "required": ["sql", "intent", "message"],
    "additionalProperties": False,
}


class StoppedEarly(Exception):
    """The answer isn't complete: it was too long, or Claude refused."""


def _error_text(response: httpx.Response) -> str:
    """Claude's own explanation, such as a wrong key or no credit left."""
    try:
        return f"{response.status_code}: {response.json()['error']['message']}"
    except (ValueError, KeyError, TypeError):  # Not from Claude, but from something in between.
        return str(response.status_code)


class ClaudeHaiku:
    """One request per call, like ask_gemini(). It also counts what the requests cost."""

    def __init__(self, api_key: str, transport: httpx.BaseTransport | None = None) -> None:
        self._client = httpx.Client(
            headers={"x-api-key": api_key, "anthropic-version": API_VERSION},
            timeout=TIMEOUT_SECONDS,
            transport=transport,
        )
        self.input_tokens = 0
        self.output_tokens = 0

    def __call__(self, messages: list[dict[str, str]]) -> SqlResponse:
        response = self._client.post(
            URL,
            json={
                "model": MODEL,
                "max_tokens": MAX_TOKENS,
                "system": "\n\n".join(m["content"] for m in messages if m["role"] == "system"),
                "messages": [m for m in messages if m["role"] != "system"],
                "output_config": {"format": {"type": "json_schema", "schema": ANSWER_SCHEMA}},
            },
        )
        if response.is_error:
            raise httpx.HTTPStatusError(
                _error_text(response), request=response.request, response=response
            )
        body: dict[str, Any] = response.json()
        self.input_tokens += body["usage"]["input_tokens"]
        self.output_tokens += body["usage"]["output_tokens"]
        if body["stop_reason"] != "end_turn":
            print(f"  Claude stopped early: {body['stop_reason']}", flush=True)
            raise StoppedEarly(body["stop_reason"])
        # Its thinking comes first, in blocks of its own.
        answers = [block["text"] for block in body["content"] if block["type"] == "text"]
        return SqlResponse.model_validate_json(answers[-1])

    def cost(self) -> str:
        dollars = (self.input_tokens * INPUT_PRICE + self.output_tokens * OUTPUT_PRICE) / 1_000_000
        return (
            f"This sitting used {self.input_tokens:,} input and {self.output_tokens:,} output "
            f"tokens, about ${dollars:.2f}."
        )

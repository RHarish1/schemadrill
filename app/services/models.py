"""Which Gemini models a request may use."""

import asyncio
from dataclasses import dataclass
from typing import Literal

from pydantic import SecretStr
from starlette.datastructures import State

from app.api.errors import INVALID_KEY_DETAIL, ApiError
from app.config import Settings
from app.providers import (
    ModelInfo,
    ProviderUnavailableError,
    UnknownProviderError,
    get_llm_provider,
)
from app.reliability import classify_provider_error, is_retryable_provider_error


@dataclass(frozen=True)
class LlmCredentials:
    """The provider and key named in the X-LLM-* headers."""

    provider_name: str
    provider_specified: bool
    api_key: SecretStr | None

    @property
    def tier(self) -> Literal["free", "byok"]:
        return "byok" if self.api_key is not None else "free"


def find_provider(name: str):
    try:
        return get_llm_provider(name)
    except (UnknownProviderError, ProviderUnavailableError) as error:
        raise ApiError(400, str(error)) from error


def _static_fallback_models(settings: Settings) -> list[ModelInfo]:
    names = [*settings.gemini_fallback_models, settings.model_name]
    unique = dict.fromkeys(name.strip() for name in names if name and name.strip())
    return [ModelInfo(id=name, display_name=name) for name in unique]


async def allowed_models(
    state: State, settings: Settings, provider, api_key: SecretStr
) -> list[ModelInfo]:
    """List the models this key can use, which also proves that the key works."""
    pepper = settings.llm_key_fingerprint_pepper
    cached = state.model_cache.get(provider.name, api_key, pepper)
    if cached is not None:
        return cached
    try:
        models = await asyncio.to_thread(provider.validate_key, api_key)
    except Exception as error:
        if classify_provider_error(error).category == "invalid_key":
            state.metrics.increment("invalid_key_errors")
            raise ApiError(403, INVALID_KEY_DETAIL, code="invalid_llm_key") from error
        if is_retryable_provider_error(error):
            return _static_fallback_models(settings)
        raise ApiError(
            503, "Could not validate API key with provider. Please try again."
        ) from error
    state.model_cache.set(provider.name, api_key, pepper, models)
    return models

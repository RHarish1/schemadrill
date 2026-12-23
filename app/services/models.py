"""Which Gemini models a request may use."""

import asyncio
from dataclasses import dataclass
from typing import Literal

from pydantic import SecretStr
from starlette.datastructures import State

from app.api.errors import INVALID_KEY_DETAIL, ApiError
from app.config import Settings
from app.models import QueryRequest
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
        raise ApiError(400, str(error), code="invalid_llm_provider") from error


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
            503,
            "Could not validate API key with provider. Please try again.",
            code="llm_unavailable",
        ) from error
    state.model_cache.set(provider.name, api_key, pepper, models)
    return models


@dataclass(frozen=True)
class ModelPlan:
    model: str
    fallback: str | None
    max_retries: int
    provider_max_attempts: int


async def plan_models(
    state: State,
    settings: Settings,
    payload: QueryRequest,
    llm: LlmCredentials,
    provider,
    quota_left: int,
) -> ModelPlan:
    chosen = payload.model is not None or payload.fallback_model is not None
    if llm.api_key is None:
        if chosen:
            raise ApiError(
                400, "Model selection requires your own API key.", code="model_choice_requires_key"
            )
        return ModelPlan(
            model=settings.free_tier_model or settings.model_name,
            fallback=None,
            max_retries=min(payload.max_retries, settings.free_tier_max_retries),
            provider_max_attempts=settings.free_tier_provider_max_attempts,
        )

    if chosen:
        try:
            models = await allowed_models(state, settings, provider, llm.api_key)
        except ApiError as error:
            if error.code == "invalid_llm_key":
                error.headers = {"X-RateLimit-Remaining": str(quota_left)}
            raise
        allowed = {model.id for model in models}
        if payload.model is not None and payload.model not in allowed:
            raise ApiError(
                400, "Selected model is not available for your API key.", code="model_not_available"
            )
        if payload.fallback_model is not None and payload.fallback_model not in allowed:
            raise ApiError(
                400,
                "Selected fallback model is not available for your API key.",
                code="model_not_available",
            )
    model = payload.model or settings.model_name
    fallback = payload.fallback_model
    return ModelPlan(
        model=model,
        fallback=fallback if fallback != model else None,
        max_retries=payload.max_retries,
        provider_max_attempts=settings.provider_max_attempts,
    )

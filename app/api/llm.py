from typing import Annotated

from fastapi import APIRouter, Depends, Request

from app.api.deps import AppSettings, LlmHeaders
from app.api.errors import ApiError
from app.auth import current_user
from app.config import reset_active_llm_key, set_active_llm_key
from app.models import AuthenticatedUser, ModelInfoResponse, ValidateKeyResponse
from app.services.models import allowed_models, find_provider
from app.services.quota import check_per_minute

router = APIRouter()


@router.post("/api/llm/validate", response_model=ValidateKeyResponse)
async def validate_llm_key(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(current_user)],
    settings: AppSettings,
    llm: LlmHeaders,
) -> ValidateKeyResponse:
    state = request.app.state
    key_token = set_active_llm_key(llm.api_key)
    try:
        if llm.api_key is None:
            raise ApiError(400, "Missing X-LLM-Api-Key header.", code="llm_key_required")
        provider = find_provider(llm.provider_name)
        limit = await check_per_minute(
            state, settings, f"validate:{user.user_id}", settings.key_validate_limit
        )
        if limit is not None and not limit.allowed:
            state.metrics.increment("key_validate_rejections")
            raise ApiError(
                429,
                "Too many key validation attempts. Please wait a minute and try again.",
                code="rate_limited",
                headers={"Retry-After": str(limit.retry_after)},
            )
        models = await allowed_models(state, settings, provider, llm.api_key)
        return ValidateKeyResponse(
            valid=True,
            models=[ModelInfoResponse(id=m.id, display_name=m.display_name) for m in models],
        )
    finally:
        reset_active_llm_key(key_token)

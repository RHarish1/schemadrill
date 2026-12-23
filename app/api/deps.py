"""What endpoints need from a request: settings, the signed-in user and the credential headers."""

from typing import Annotated
from urllib.parse import unquote

from fastapi import Depends, Request
from pydantic import SecretStr

from app.api.errors import ApiError
from app.auth import current_user
from app.config import Settings, get_settings
from app.models import AuthenticatedUser
from app.services.models import LlmCredentials
from app.services.quota import enforce_request_limit
from app.tenant import provision_user


def app_settings() -> Settings:
    return get_settings()


AppSettings = Annotated[Settings, Depends(app_settings)]


async def user_within_request_limit(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(current_user)],
    settings: AppSettings,
) -> AuthenticatedUser:
    await enforce_request_limit(request.app.state, settings, user.user_id)
    return user


# A plain function, so FastAPI runs its blocking database calls in a worker thread.
def signed_in_user(
    user: Annotated[AuthenticatedUser, Depends(user_within_request_limit)], settings: AppSettings
) -> AuthenticatedUser:
    provision_user(user.user_id, settings, email=user.email, display_name=user.display_name)
    return user


SignedInUser = Annotated[AuthenticatedUser, Depends(signed_in_user)]


# Credential headers are read from the request, not declared with Header(), to keep them out of
# the OpenAPI document.
def llm_credentials(request: Request) -> LlmCredentials:
    provider = (request.headers.get("X-LLM-Provider") or "").strip().lower()
    api_key = (request.headers.get("X-LLM-Api-Key") or "").strip()
    return LlmCredentials(
        provider_name=provider or "gemini",
        provider_specified=bool(provider),
        api_key=SecretStr(api_key) if api_key else None,
    )


LlmHeaders = Annotated[LlmCredentials, Depends(llm_credentials)]


def db_url_header(request: Request) -> SecretStr | None:
    value = (request.headers.get("X-DB-Url") or "").strip()
    return SecretStr(value) if value else None


def decoded_db_url_header(request: Request) -> SecretStr:
    db_url = db_url_header(request)
    if db_url is None:
        raise ApiError(403, "Missing X-DB-Url header", code="db_credentials_required")
    return SecretStr(unquote(db_url.get_secret_value()))

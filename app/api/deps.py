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
from app.tenant import provision_user


def app_settings() -> Settings:
    return get_settings()


AppSettings = Annotated[Settings, Depends(app_settings)]


# A plain function, so FastAPI runs its blocking database calls in a worker thread.
def signed_in_user(request: Request, settings: AppSettings) -> AuthenticatedUser:
    user = current_user(request)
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


def db_url_header(request: Request) -> SecretStr:
    value = (request.headers.get("X-DB-Url") or "").strip()
    if not value:
        raise ApiError(403, "Missing X-DB-Url header", code="db_credentials_required")
    return SecretStr(value)


def decoded_db_url_header(request: Request) -> SecretStr:
    return SecretStr(unquote(db_url_header(request).get_secret_value()))

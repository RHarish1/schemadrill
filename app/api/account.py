from fastapi import APIRouter

from app.api.deps import AppSettings, SignedInUser
from app.models import AuthenticatedUser
from app.tenant import get_user
from evaluation.datasets import dataset_catalog

router = APIRouter()


@router.get("/api/me", response_model=AuthenticatedUser)
def me(user: SignedInUser, settings: AppSettings) -> AuthenticatedUser:
    return get_user(user.user_id, settings) or user


@router.get("/api/datasets")
def datasets(_user: SignedInUser) -> dict[str, list[dict[str, object]]]:
    return {"datasets": dataset_catalog()}

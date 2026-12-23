from fastapi import APIRouter, Request

from app.auth import current_user_id
from app.llm_client import provider_metrics

router = APIRouter()


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/metrics")
def metrics(request: Request) -> dict[str, int]:
    current_user_id(request)
    values = provider_metrics.snapshot()
    values.update(request.app.state.metrics.snapshot())
    return values

from fastapi import APIRouter, Request, Response

from app.api.deps import AppSettings, LlmHeaders, SignedInUser, db_url_header
from app.config import reset_active_llm_key, set_active_llm_key
from app.models import QueryRequest, QueryResult
from app.services.models import find_provider, plan_models
from app.services.query import resolve_target, run_query
from app.services.quota import enforce_query_quota
from app.services.slots import query_slots

router = APIRouter()


@router.post("/query", response_model=QueryResult)
async def query(
    request: Request,
    payload: QueryRequest,
    response: Response,
    user: SignedInUser,
    settings: AppSettings,
    llm: LlmHeaders,
) -> QueryResult:
    state = request.app.state
    # Everything that can reject the request for free runs before the quota is counted.
    target = await resolve_target(settings, payload, user.user_id, llm.tier, db_url_header(request))
    key_token = set_active_llm_key(llm.api_key)
    try:
        provider = None
        if llm.api_key is not None or llm.provider_specified:
            provider = find_provider(llm.provider_name)
        quota_left = await enforce_query_quota(state, settings, user.user_id, llm.tier)
        response.headers["X-RateLimit-Remaining"] = str(quota_left)
        plan = await plan_models(state, settings, payload, llm, provider, quota_left)
        async with query_slots(
            state, settings, user.user_id, user_database=target.connection is not None
        ) as slots:
            return await run_query(
                state,
                settings,
                payload,
                user_id=user.user_id,
                llm=llm,
                target=target,
                plan=plan,
                slots=slots,
                quota_left=quota_left,
            )
    finally:
        reset_active_llm_key(key_token)

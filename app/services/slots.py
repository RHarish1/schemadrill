"""Limits on how many queries run at once: per user on their own database, and in total."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from starlette.datastructures import State

from app.api.errors import ApiError
from app.config import Settings, get_request_id

logger = logging.getLogger(__name__)


class HeldSlots:
    def __init__(self) -> None:
        self._held: list[asyncio.Semaphore] = []

    def add(self, slot: asyncio.Semaphore) -> None:
        self._held.append(slot)

    def release(self) -> None:
        while self._held:
            self._held.pop().release()

    def release_when_done(self, task: asyncio.Task) -> None:
        """Keep the slots until `task` ends, even after the response has been sent.

        A timed-out query keeps running in its thread, so it must keep counting as busy.
        """
        kept = HeldSlots()
        kept._held, self._held = self._held, []
        task.add_done_callback(lambda _: kept.release())


@asynccontextmanager
async def query_slots(
    state: State, settings: Settings, user_id: str, *, user_database: bool
) -> AsyncIterator[HeldSlots]:
    slots = HeldSlots()
    try:
        if user_database:
            user_slot = state.user_db_semaphores.setdefault(
                user_id, asyncio.Semaphore(settings.max_concurrent_user_db_queries_per_user)
            )
            if not await _acquire(user_slot, settings):
                state.metrics.increment("concurrency_rejections")
                logger.info("user_db_concurrency_rejected request_id=%s", get_request_id())
                raise ApiError(
                    503, "Too many concurrent queries for your database", code="user_db_busy"
                )
            slots.add(user_slot)
        if not await _acquire(state.query_slots, settings):
            state.metrics.increment("concurrency_rejections")
            logger.info("query_concurrency_rejected request_id=%s", get_request_id())
            raise ApiError(503, "Query capacity is busy", code="capacity_busy")
        slots.add(state.query_slots)
        yield slots
    finally:
        slots.release()


async def _acquire(slot: asyncio.Semaphore, settings: Settings) -> bool:
    try:
        await asyncio.wait_for(slot.acquire(), timeout=settings.concurrency_wait_seconds)
    except TimeoutError:
        return False
    return True

"""
Scheduler job lock (H1).

The FastAPI app embeds APScheduler in-process. Render is pinned to
--workers 1, so one asyncio.Lock() per job is sufficient to prevent the
same job from running twice concurrently (e.g. if APScheduler fires while
the previous instance is still running).

The previous implementation used pg_try_advisory_lock which held a DB
connection for the entire duration of each job. With max_size=5 and four
interval jobs firing simultaneously, each needing 2 connections (one for
the lock, one for actual work), the pool deadlocked — 8 connections against
a max of 5, all waiting for each other.

If workers are ever raised above 1, the asyncio.Lock() only guards within
a single process. Add a Postgres advisory lock check if that changes.
"""
from __future__ import annotations

import asyncio
import logging
from functools import wraps
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

_job_locks: dict[str, asyncio.Lock] = {}


def single_runner(job_name: str) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """
    Decorator: ensure at most one instance of a scheduler job runs at a time.

    Usage:
        @single_runner("payment_overdue_alerts")
        async def run_payment_overdue_alerts():
            ...
    """
    if job_name not in _job_locks:
        _job_locks[job_name] = asyncio.Lock()
    lock = _job_locks[job_name]

    def deco(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            if lock.locked():
                logger.debug("scheduler job '%s' still running — skipping this tick", job_name)
                return None
            async with lock:
                try:
                    return await fn(*args, **kwargs)
                except Exception as exc:
                    logger.exception("scheduler job '%s' crashed: %s", job_name, exc)
                    return None

        return wrapper

    return deco

"""
Notification outbox (H4).

Writes outbound emails and SMS to `notifications.outbox` rather than firing
asyncio.create_task() into the void. A scheduled drainer worker delivers each
message with bounded retries + exponential backoff.

Callers replace:
    asyncio.create_task(notification_service.send_x(...))
with:
    await outbox.enqueue_email(...)   /   await outbox.enqueue_sms(...)

The send happens later. For deal-OTP-style flows where the user is waiting on
the SMS, prefer the direct-send path and let the outbox handle the secondary
notification (e.g. the admin alert).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from app.db.client import get_pool

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
RETENTION_DAYS = 14
# Exponential backoff schedule in seconds; index = attempts after the current one
_BACKOFF_SECONDS = [30, 120, 600, 1800, 7200]


async def enqueue_email(
    *,
    recipient: str,
    subject: str,
    body: str,
    html: str | None = None,
    category: str | None = None,
    related_resource_type: str | None = None,
    related_resource_id: str | None = None,
    db: asyncpg.Connection | None = None,
) -> str:
    """Persist an email to the outbox. Returns the outbox row id."""
    return await _enqueue(
        kind="email",
        recipient=recipient,
        subject=subject,
        body=body,
        html=html,
        category=category,
        related_resource_type=related_resource_type,
        related_resource_id=related_resource_id,
        db=db,
    )


async def enqueue_sms(
    *,
    recipient: str,
    body: str,
    category: str | None = None,
    related_resource_type: str | None = None,
    related_resource_id: str | None = None,
    db: asyncpg.Connection | None = None,
) -> str:
    return await _enqueue(
        kind="sms",
        recipient=recipient,
        subject=None,
        body=body,
        html=None,
        category=category,
        related_resource_type=related_resource_type,
        related_resource_id=related_resource_id,
        db=db,
    )


async def _enqueue(
    *,
    kind: str,
    recipient: str,
    subject: str | None,
    body: str,
    html: str | None,
    category: str | None,
    related_resource_type: str | None,
    related_resource_id: str | None,
    db: asyncpg.Connection | None,
) -> str:
    sql = """
        INSERT INTO notifications.outbox
            (kind, recipient, subject, body, html, category,
             related_resource_type, related_resource_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        RETURNING id
        """
    args = (kind, recipient, subject, body, html, category, related_resource_type, related_resource_id)
    if db is not None:
        new_id = await db.fetchval(sql, *args)
    else:
        pool = await get_pool()
        async with pool.acquire() as conn:
            new_id = await conn.fetchval(sql, *args)
    return str(new_id)


async def drain_once(batch_size: int = 50) -> dict[str, int]:
    """
    Send up to `batch_size` due-pending messages. Called from a scheduler job.
    Returns counts: {sent, failed, abandoned}.
    """
    from app.services.notification_service import _send as _send_email_raw, _send_sms

    sent = failed = abandoned = 0
    pool = await get_pool()
    async with pool.acquire() as db:
        rows = await db.fetch(
            """
            SELECT id, kind, recipient, subject, body, html, category, attempts
            FROM notifications.outbox
            WHERE status = 'pending'
              AND next_attempt_at <= NOW()
            ORDER BY next_attempt_at
            LIMIT $1
            FOR UPDATE SKIP LOCKED
            """,
            batch_size,
        )

        for r in rows:
            ok = False
            error_msg: str = ""
            try:
                if r["kind"] == "email":
                    ok = await _send_email_raw(
                        to=r["recipient"],
                        subject=r["subject"] or "",
                        html=r["html"] or r["body"],
                        tags=[{"name": "category", "value": r["category"] or "outbox"}],
                    )
                else:  # sms
                    ok = await _send_sms(to=r["recipient"], body=r["body"])
            except Exception as exc:
                ok = False
                error_msg = str(exc)
                logger.exception("outbox delivery raised for %s id=%s", r["kind"], r["id"])

            if ok:
                await db.execute(
                    "UPDATE notifications.outbox SET status='sent', sent_at=NOW(), updated_at=NOW() WHERE id=$1",
                    r["id"],
                )
                sent += 1
                continue

            new_attempts = r["attempts"] + 1
            if new_attempts >= MAX_ATTEMPTS:
                await db.execute(
                    """
                    UPDATE notifications.outbox
                    SET status='abandoned', attempts=$2, last_error=$3, updated_at=NOW()
                    WHERE id=$1
                    """,
                    r["id"], new_attempts, error_msg or "max_attempts_reached",
                )
                abandoned += 1
            else:
                # Exponential backoff
                delay = _BACKOFF_SECONDS[min(new_attempts - 1, len(_BACKOFF_SECONDS) - 1)]
                await db.execute(
                    """
                    UPDATE notifications.outbox
                    SET attempts=$2,
                        last_error=$3,
                        next_attempt_at=NOW() + ($4::text || ' seconds')::interval,
                        updated_at=NOW()
                    WHERE id=$1
                    """,
                    r["id"], new_attempts, error_msg or "send_returned_false", str(delay),
                )
                failed += 1

    return {"sent": sent, "failed": failed, "abandoned": abandoned}


async def cleanup_old() -> int:
    """Hard-delete sent/abandoned rows older than RETENTION_DAYS."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    pool = await get_pool()
    async with pool.acquire() as db:
        result = await db.execute(
            """
            DELETE FROM notifications.outbox
            WHERE status IN ('sent', 'abandoned')
              AND updated_at < $1
            """,
            cutoff,
        )
    # asyncpg returns "DELETE N"
    try:
        return int(result.split()[-1])
    except (ValueError, IndexError):
        return 0

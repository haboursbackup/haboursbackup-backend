"""
Notification outbox drainer (H4).

Runs every 30 seconds. Picks up pending rows from notifications.outbox and
attempts delivery via the email/SMS senders, with exponential backoff and a
max-attempts cap.

Also runs a daily cleanup that hard-deletes sent/abandoned rows older than
the retention window.
"""
from __future__ import annotations

import logging

from app.scheduler.job_lock import single_runner
from app.services import outbox

logger = logging.getLogger(__name__)


@single_runner("outbox_drain")
async def run_outbox_drain() -> None:
    try:
        counts = await outbox.drain_once(batch_size=50)
        if counts["sent"] or counts["failed"] or counts["abandoned"]:
            logger.info(
                "[outbox_drain] sent=%d failed=%d abandoned=%d",
                counts["sent"], counts["failed"], counts["abandoned"],
            )
    except Exception as exc:
        logger.exception("[outbox_drain] crashed: %s", exc)


@single_runner("outbox_cleanup")
async def run_outbox_cleanup() -> None:
    try:
        deleted = await outbox.cleanup_old()
        if deleted:
            logger.info("[outbox_cleanup] removed %d old rows", deleted)
    except Exception as exc:
        logger.exception("[outbox_cleanup] crashed: %s", exc)

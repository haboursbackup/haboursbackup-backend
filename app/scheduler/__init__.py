"""
Phase 8A — APScheduler setup.

AsyncIOScheduler runs inside the FastAPI process — no separate worker needed.
Jobs acquire a connection from the existing asyncpg pool.

Scheduler is started/stopped via FastAPI lifespan hooks in main.py.
"""
from __future__ import annotations

import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone="UTC")


def start_scheduler() -> None:
    """Register all jobs and start the scheduler. Called at app startup."""
    from app.scheduler.jobs.kyc_jobs import run_kyc_expiry_warnings
    from app.scheduler.jobs.installment_jobs import (
        run_installment_reminders,
        run_installment_overdue_alerts,
    )
    from app.scheduler.jobs.deal_jobs import run_deal_offer_timeout
    from app.scheduler.jobs.auction_jobs import (
        run_open_scheduled_auctions,
        run_close_live_auctions,
        run_auction_ending_soon_alerts,
    )

    # ── KYC ──────────────────────────────────────────────────────────────────
    # Daily 08:00 UTC — warn buyers whose KYC expires in 30 or 7 days
    scheduler.add_job(
        run_kyc_expiry_warnings,
        CronTrigger(hour=8, minute=0),
        id="kyc_expiry_warnings",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # M14: KYC document retention
    from app.scheduler.jobs.kyc_retention_jobs import (
        run_kyc_retention_backfill, run_kyc_retention_purge,
    )
    # Daily 03:00 UTC — backfill scheduled_deletion on legacy rows
    scheduler.add_job(
        run_kyc_retention_backfill,
        CronTrigger(hour=3, minute=0),
        id="kyc_retention_backfill",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    # Daily 03:30 UTC — purge documents past their retention date
    scheduler.add_job(
        run_kyc_retention_purge,
        CronTrigger(hour=3, minute=30),
        id="kyc_retention_purge",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Installments ──────────────────────────────────────────────────────────
    # Daily 07:00 UTC — remind buyers of installments due in 5 days
    scheduler.add_job(
        run_installment_reminders,
        CronTrigger(hour=7, minute=0),
        id="installment_reminders",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    # Daily 09:00 UTC — flag overdue installments (past grace period)
    scheduler.add_job(
        run_installment_overdue_alerts,
        CronTrigger(hour=9, minute=0),
        id="installment_overdue_alerts",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Deals ─────────────────────────────────────────────────────────────────
    # Daily 06:00 UTC — auto-cancel deals stuck in offer_sent past deadline
    scheduler.add_job(
        run_deal_offer_timeout,
        CronTrigger(hour=6, minute=0),
        id="deal_offer_timeout",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Payments ──────────────────────────────────────────────────────────────
    from app.scheduler.jobs.payment_jobs import (
        run_payment_overdue_alerts,
        run_payment_schedule_completion_check,
    )
    # Daily 10:00 UTC — mark overdue schedule items and notify buyers
    scheduler.add_job(
        run_payment_overdue_alerts,
        CronTrigger(hour=10, minute=0),
        id="payment_overdue_alerts",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    # Every 60s — safety-net completion checker
    scheduler.add_job(
        run_payment_schedule_completion_check,
        IntervalTrigger(seconds=60),
        id="payment_schedule_completion",
        replace_existing=True,
        misfire_grace_time=60,
    )

    # ── Notification Outbox (H4) ──────────────────────────────────────────────
    from app.scheduler.jobs.outbox_jobs import run_outbox_drain, run_outbox_cleanup
    # Every 30s — deliver pending notifications with retry + backoff
    scheduler.add_job(
        run_outbox_drain,
        IntervalTrigger(seconds=30),
        id="outbox_drain",
        replace_existing=True,
        misfire_grace_time=30,
    )
    # Daily 02:00 UTC — remove old sent/abandoned rows
    scheduler.add_job(
        run_outbox_cleanup,
        CronTrigger(hour=2, minute=0),
        id="outbox_cleanup",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Admin Digest ──────────────────────────────────────────────────────────
    from app.scheduler.jobs.digest_jobs import run_daily_admin_digest
    # Daily 00:00 UTC (1am Nigeria) — email all 24h platform activity to admin
    scheduler.add_job(
        run_daily_admin_digest,
        CronTrigger(hour=0, minute=0),
        id="daily_admin_digest",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Auctions ──────────────────────────────────────────────────────────────
    # Every 60s — open scheduled auctions whose start_time has passed
    scheduler.add_job(
        run_open_scheduled_auctions,
        IntervalTrigger(seconds=60),
        id="open_scheduled_auctions",
        replace_existing=True,
        misfire_grace_time=60,
    )
    # Every 60s — close live/closing_soon auctions whose end_time has passed
    scheduler.add_job(
        run_close_live_auctions,
        IntervalTrigger(seconds=60),
        id="close_live_auctions",
        replace_existing=True,
        misfire_grace_time=60,
    )
    # Every 30 min — send "ending in 1 hour" alerts to active bidders
    scheduler.add_job(
        run_auction_ending_soon_alerts,
        IntervalTrigger(minutes=30),
        id="auction_ending_soon_alerts",
        replace_existing=True,
        misfire_grace_time=600,
    )

    scheduler.start()
    logger.info("Scheduler started — %d jobs registered.", len(scheduler.get_jobs()))


def stop_scheduler() -> None:
    """Gracefully shut down the scheduler. Called at app shutdown."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped.")

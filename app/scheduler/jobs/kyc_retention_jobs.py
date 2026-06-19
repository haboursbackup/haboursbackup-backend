"""
KYC document retention scheduler (M14).

Nigerian AML retention is typically 5 years post-relationship-end. The
kyc.documents schema includes `scheduled_deletion` for this. This job:

1. Backfills `scheduled_deletion = NOW() + 5y` on any doc that doesn't have it.
2. Hard-deletes the storage blob + soft-deletes the row for any doc whose
   scheduled_deletion has passed AND whose buyer is no longer transacting.
3. Audit-logs every deletion to satisfy NDPR § 13 (right to erasure proof).

Runs daily at 03:00 UTC.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from app.core.audit import AuditAction, write_audit_log
from app.db.client import get_pool
from app.scheduler.job_lock import single_runner
from app.services.auth_service import get_supabase_admin_client

logger = logging.getLogger(__name__)

# NDPR/AML retention window for KYC documents (Nigeria: 5y after relationship end).
RETENTION_YEARS = 5

KYC_BUCKET = "kyc-documents"


@single_runner("kyc_retention_backfill")
async def run_kyc_retention_backfill() -> None:
    """
    Daily — backfill scheduled_deletion on any kyc.documents row that doesn't
    have one. Sets the date to uploaded_at + RETENTION_YEARS for compatibility
    with existing rows.
    """
    pool = await get_pool()
    async with pool.acquire() as db:
        result = await db.execute(
            f"""
            UPDATE kyc.documents
            SET scheduled_deletion = uploaded_at + INTERVAL '{RETENTION_YEARS} years'
            WHERE scheduled_deletion IS NULL
              AND deleted_at IS NULL
            """,
        )
        try:
            count = int(result.split()[-1])
            if count:
                logger.info("[kyc_retention_backfill] backfilled %d rows", count)
        except (ValueError, IndexError):
            pass


@single_runner("kyc_retention_purge")
async def run_kyc_retention_purge(batch_size: int = 100) -> None:
    """
    Daily — purge documents past their scheduled_deletion.

    Conservative: only purge if the buyer is INACTIVE (is_active=FALSE) OR
    has no deal activity in the last RETENTION_YEARS. This avoids destroying
    KYC for active transacting buyers even if their docs are technically due.
    """
    now = datetime.now(timezone.utc)
    pool = await get_pool()
    async with pool.acquire() as db:
        rows = await db.fetch(
            f"""
            SELECT d.id, d.buyer_id, d.storage_path, d.submission_id, d.file_hash
            FROM kyc.documents d
            JOIN public.profiles p ON p.id = d.buyer_id
            WHERE d.deleted_at IS NULL
              AND d.scheduled_deletion IS NOT NULL
              AND d.scheduled_deletion <= $1
              AND (
                  p.is_active = FALSE
                  OR NOT EXISTS (
                      SELECT 1 FROM finance.deals fd
                      WHERE fd.buyer_id = d.buyer_id
                        AND fd.updated_at > NOW() - INTERVAL '{RETENTION_YEARS} years'
                  )
              )
            LIMIT $2
            """,
            now, batch_size,
        )

        if not rows:
            return

        supabase = await get_supabase_admin_client()
        purged = 0

        for r in rows:
            try:
                # Delete storage blob first; if storage call fails leave the row alone.
                try:
                    await supabase.storage.from_(KYC_BUCKET).remove([r["storage_path"]])
                except Exception as exc:
                    logger.warning(
                        "[kyc_retention_purge] storage delete failed for %s: %s — skipping row",
                        r["storage_path"], exc,
                    )
                    continue

                await db.execute(
                    """
                    UPDATE kyc.documents
                    SET deleted_at = NOW(),
                        storage_path = '__purged__'
                    WHERE id = $1
                    """,
                    r["id"],
                )

                await write_audit_log(
                    db,
                    actor_id=None,
                    actor_roles=["system"],
                    action=AuditAction.KYC_DOCUMENTS_DELETED,
                    resource_type="kyc_document",
                    resource_id=str(r["id"]),
                    new_state={
                        "buyer_id": str(r["buyer_id"]),
                        "submission_id": str(r["submission_id"]),
                        "file_hash": r["file_hash"],
                        "reason": "retention_expired",
                        "retention_years": RETENTION_YEARS,
                    },
                )
                purged += 1
            except Exception as exc:
                logger.exception("[kyc_retention_purge] row %s failed: %s", r["id"], exc)

        if purged:
            logger.info("[kyc_retention_purge] purged %d documents", purged)

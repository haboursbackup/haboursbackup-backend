"""
Phase 9 — Payment Lifecycle Service.

Business logic for:
  - Payment schedule creation: auto-generated (equal installments) and manual
  - Schedule deletion (admin reset)
  - Payment record submission by buyer (with file evidence)
  - Admin verify / reject payment records
  - Admin waive schedule items
  - Auto-completion: marks deal 'completed' when all items are verified/waived
  - Deal payment summary helper
"""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import UUID

import asyncpg
from fastapi import HTTPException, UploadFile, status

from app.config import settings
from app.core.audit import AuditAction, write_audit_log
from app.db.client import get_pool
from app.schemas.payments import (
    CreateScheduleAuto,
    CreateScheduleManual,
    DealPaymentSummary,
    EvidenceOut,
    PaymentRecordOut,
    PaymentScheduleOut,
    RejectPaymentBody,
    ScheduleItemOut,
    SubmitPaymentRecord,
    VerifyPaymentBody,
    WaiveItemBody,
)
from app.services import notification_service
from app.services.auth_service import get_supabase_admin_client

logger = logging.getLogger(__name__)

EVIDENCE_BUCKET = "payment-evidence"


def _record_to_dict(row: asyncpg.Record) -> dict:
    """
    Convert asyncpg Record to a plain dict with Python-native types.
    Specifically converts pgproto.UUID → uuid.UUID so Pydantic v2 can validate them.
    """
    import datetime as _dt
    result = {}
    for k, v in dict(row).items():
        # asyncpg returns its own UUID type (pgproto.UUID) — convert to stdlib UUID
        if v is not None and type(v).__module__ == "asyncpg.pgproto.pgproto":
            result[k] = UUID(str(v))
        else:
            result[k] = v
    return result
ALLOWED_EVIDENCE_MIME = frozenset({
    "image/jpeg", "image/png", "image/webp",
    "application/pdf",
})
MIME_TO_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "application/pdf": "pdf",
}
MAX_EVIDENCE_SIZE_BYTES = 10 * 1024 * 1024   # 10 MB per file
MAX_EVIDENCE_FILES = 5                         # per payment_record


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def _row_to_item(row: asyncpg.Record) -> ScheduleItemOut:
    return ScheduleItemOut(**_record_to_dict(row))


def _row_to_record(row: asyncpg.Record, evidence: list[EvidenceOut] | None = None) -> PaymentRecordOut:
    d = _record_to_dict(row)
    d["evidence"] = evidence or []
    return PaymentRecordOut(**d)


async def _assert_deal_exists(db: asyncpg.Connection, deal_id: UUID) -> asyncpg.Record:
    deal = await db.fetchrow(
        """
        SELECT id, status, total_price, currency, buyer_id, deal_type, total_amount_payable
        FROM finance.deals WHERE id = $1
        """,
        deal_id,
    )
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found.")
    return deal


async def _assert_schedule_exists(db: asyncpg.Connection, deal_id: UUID) -> asyncpg.Record:
    sched = await db.fetchrow(
        "SELECT * FROM finance.payment_schedules WHERE deal_id = $1",
        deal_id,
    )
    if not sched:
        raise HTTPException(status_code=404, detail="No payment schedule found for this deal.")
    return sched


async def _fetch_schedule_with_items(db: asyncpg.Connection, deal_id: UUID) -> PaymentScheduleOut:
    sched = await _assert_schedule_exists(db, deal_id)
    items = await db.fetch(
        """
        SELECT * FROM finance.payment_schedule_items
        WHERE schedule_id = $1
        ORDER BY installment_number ASC
        """,
        sched["id"],
    )
    return PaymentScheduleOut(
        **_record_to_dict(sched),
        items=[_row_to_item(r) for r in items],
    )


async def _check_and_auto_complete(db: asyncpg.Connection, deal_id: UUID) -> bool:
    """
    Check if all schedule items are verified or waived.
    If so, mark the schedule complete and the deal 'completed'.
    Returns True if auto-completed.
    """
    counts = await db.fetchrow(
        """
        SELECT
            COUNT(*) FILTER (WHERE status NOT IN ('verified', 'waived')) AS remaining,
            COUNT(*) AS total
        FROM finance.payment_schedule_items
        WHERE deal_id = $1
        """,
        deal_id,
    )
    if counts["total"] == 0 or counts["remaining"] > 0:
        return False

    now = datetime.now(timezone.utc)

    # Mark schedule complete
    await db.execute(
        """
        UPDATE finance.payment_schedules
        SET is_complete = TRUE, completed_at = $1, updated_at = $1
        WHERE deal_id = $2
        """,
        now, deal_id,
    )

    # Mark deal completed — any non-terminal status is eligible
    await db.execute(
        """
        UPDATE finance.deals
        SET status = 'completed', updated_at = $1
        WHERE id = $2
          AND status NOT IN ('completed', 'cancelled', 'disputed', 'defaulted')
        """,
        now, deal_id,
    )

    return True


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN — SCHEDULE MANAGEMENT
# ══════════════════════════════════════════════════════════════════════════════

async def admin_create_schedule(
    db: asyncpg.Connection,
    deal_id: UUID,
    body: CreateScheduleAuto | CreateScheduleManual,
    admin: dict,
) -> PaymentScheduleOut:
    deal = await _assert_deal_exists(db, deal_id)

    # Prevent duplicate schedule
    existing = await db.fetchval(
        "SELECT id FROM finance.payment_schedules WHERE deal_id = $1", deal_id
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail="A payment schedule already exists for this deal. "
                   "Delete it first before creating a new one.",
        )

    is_financing = deal["deal_type"] == "financing"
    if is_financing:
        if deal["total_amount_payable"] is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "This deal is set to financing but the total financed amount has not been "
                    "configured yet. Please complete the financing terms on the deal — set the "
                    "financed amount and finance charge — before creating a payment schedule."
                ),
            )
        schedule_target = Decimal(str(deal["total_amount_payable"]))
    else:
        schedule_target = Decimal(str(deal["total_price"]))

    currency = body.currency

    try:
        async with db.transaction():
            # Insert schedule header
            schedule_id: UUID = await db.fetchval(
                """
                INSERT INTO finance.payment_schedules
                    (deal_id, mode, total_items, currency, created_by)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                deal_id,
                body.mode,
                body.installments if body.mode == "auto" else len(body.installments),
                currency,
                UUID(str(admin["id"])),
            )

            if body.mode == "auto":
                # Equal installments, 30 days apart from today
                n = body.installments
                base_amount = (schedule_target / n).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                # Distribute rounding remainder into last installment
                remainder = schedule_target - (base_amount * n)
                items_to_insert = []
                today = date.today()
                for i in range(1, n + 1):
                    amount = base_amount + (remainder if i == n else Decimal("0"))
                    due = date(today.year, today.month, today.day)
                    # Add 30 days per installment
                    from datetime import timedelta
                    due = today + timedelta(days=30 * i)
                    items_to_insert.append((
                        schedule_id, deal_id, i,
                        f"Installment {i}", amount, currency, due,
                    ))

            else:  # manual
                items_to_insert = [
                    (
                        schedule_id, deal_id, idx + 1,
                        item.label, item.amount, currency, item.due_date,
                    )
                    for idx, item in enumerate(body.installments)
                ]

                # Validate total matches deal target (±1 USD tolerance)
                submitted_total = sum(item.amount for item in body.installments)
                diff = abs(submitted_total - schedule_target)
                if diff > Decimal("1.00"):
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"The installment amounts you entered add up to {submitted_total} {currency}, "
                            f"but the deal total is {schedule_target} {currency}. "
                            "Please adjust the amounts so they add up to the deal total (within $1.00)."
                        ),
                    )

            await db.executemany(
                """
                INSERT INTO finance.payment_schedule_items
                    (schedule_id, deal_id, installment_number, label, amount, currency, due_date)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                items_to_insert,
            )

            await write_audit_log(
                db,
                actor_id=admin["id"],
                actor_roles=admin.get("roles", []),
                action=AuditAction.PAYMENT_SCHEDULE_CREATED,
                resource_type="payment_schedule",
                resource_id=str(schedule_id),
                new_state={
                    "deal_id": str(deal_id),
                    "mode": body.mode,
                    "total_items": body.installments if body.mode == "auto" else len(body.installments),
                    "total_amount": str(schedule_target),
                    "currency": currency,
                },
            )
    except asyncpg.exceptions.RaiseError:
        raise HTTPException(
            status_code=422,
            detail=(
                "The payment schedule could not be saved because the installment amounts "
                "do not match the deal total. Please review the amounts and try again."
            ),
        )

    return await _fetch_schedule_with_items(db, deal_id)


async def admin_delete_schedule(
    db: asyncpg.Connection,
    deal_id: UUID,
    admin: dict,
) -> dict:
    sched = await _assert_schedule_exists(db, deal_id)

    # Prevent deletion if any item has a verified payment
    verified = await db.fetchval(
        """
        SELECT COUNT(*) FROM finance.payment_schedule_items
        WHERE schedule_id = $1 AND status = 'verified'
        """,
        sched["id"],
    )
    if verified > 0:
        raise HTTPException(
            status_code=409,
            detail="Cannot delete a schedule that has verified payments. "
                   "Contact finance admin.",
        )

    await db.execute(
        "DELETE FROM finance.payment_schedules WHERE id = $1", sched["id"]
    )

    await write_audit_log(
        db,
        actor_id=admin["id"],
        actor_roles=admin.get("roles", []),
        action=AuditAction.PAYMENT_SCHEDULE_DELETED,
        resource_type="payment_schedule",
        resource_id=str(sched["id"]),
        old_state={
            "deal_id": str(deal_id),
            "mode": sched["mode"],
            "total_items": sched["total_items"],
        },
        new_state={"deleted": True},
    )

    return {"message": "Payment schedule deleted."}


async def admin_get_schedule(db: asyncpg.Connection, deal_id: UUID) -> PaymentScheduleOut:
    return await _fetch_schedule_with_items(db, deal_id)


async def admin_list_payment_records(
    db: asyncpg.Connection,
    deal_id: UUID,
    item_id: UUID | None = None,
) -> list[PaymentRecordOut]:
    await _assert_deal_exists(db, deal_id)
    if item_id:
        records = await db.fetch(
            """
            SELECT * FROM finance.schedule_payment_records
            WHERE deal_id = $1 AND schedule_item_id = $2
            ORDER BY submitted_at DESC
            """,
            deal_id, item_id,
        )
    else:
        records = await db.fetch(
            """
            SELECT * FROM finance.schedule_payment_records
            WHERE deal_id = $1
            ORDER BY submitted_at DESC
            """,
            deal_id,
        )
    result = []
    for rec in records:
        evidence = await _fetch_evidence(db, rec["id"])
        result.append(_row_to_record(rec, evidence))
    return result


async def admin_verify_payment(
    db: asyncpg.Connection,
    record_id: UUID,
    body: VerifyPaymentBody,
    admin: dict,
) -> PaymentRecordOut:
    record = await db.fetchrow(
        "SELECT * FROM finance.schedule_payment_records WHERE id = $1", record_id
    )
    if not record:
        raise HTTPException(status_code=404, detail="Payment record not found.")
    if record["status"] != "pending_verification":
        raise HTTPException(
            status_code=409,
            detail=f"Cannot verify a record in '{record['status']}' status.",
        )

    now = datetime.now(timezone.utc)
    async with db.transaction():
        await db.execute(
            """
            UPDATE finance.schedule_payment_records
            SET status = 'verified', reviewed_by = $1, reviewed_at = $2, updated_at = $2
            WHERE id = $3
            """,
            UUID(str(admin["id"])), now, record_id,
        )

        # Mark the schedule item as verified
        await db.execute(
            """
            UPDATE finance.payment_schedule_items
            SET status = 'verified', verified_by = $1, verified_at = $2, updated_at = $2
            WHERE id = $3
            """,
            UUID(str(admin["id"])), now, record["schedule_item_id"],
        )

        # Check auto-complete
        auto_completed = await _check_and_auto_complete(db, record["deal_id"])

        await write_audit_log(
            db,
            actor_id=admin["id"],
            actor_roles=admin.get("roles", []),
            action=AuditAction.PAYMENT_RECORD_VERIFIED,
            resource_type="payment_record",
            resource_id=str(record_id),
            old_state={"status": "pending_verification", "schedule_item_id": str(record["schedule_item_id"])},
            new_state={
                "status": "verified",
                "deal_id": str(record["deal_id"]),
                "amount_paid": str(record["amount_paid"]),
                "currency": record["currency"],
                "auto_completed": auto_completed,
            },
        )
        if auto_completed:
            await write_audit_log(
                db,
                actor_id=admin["id"],
                actor_roles=admin.get("roles", []),
                action=AuditAction.PAYMENT_DEAL_COMPLETED,
                resource_type="deal",
                resource_id=str(record["deal_id"]),
                new_state={"status": "completed", "triggered_by": "all_schedule_items_verified_or_waived"},
            )

    if auto_completed:
        asyncio.create_task(
            notification_service.notify_deal_completed(record["deal_id"])
        )

    updated = await db.fetchrow(
        "SELECT * FROM finance.schedule_payment_records WHERE id = $1", record_id
    )
    evidence = await _fetch_evidence(db, record_id)
    return _row_to_record(updated, evidence)


async def admin_reject_payment(
    db: asyncpg.Connection,
    record_id: UUID,
    body: RejectPaymentBody,
    admin: dict,
) -> PaymentRecordOut:
    record = await db.fetchrow(
        "SELECT * FROM finance.schedule_payment_records WHERE id = $1", record_id
    )
    if not record:
        raise HTTPException(status_code=404, detail="Payment record not found.")
    if record["status"] != "pending_verification":
        raise HTTPException(
            status_code=409,
            detail=f"Cannot reject a record in '{record['status']}' status.",
        )

    now = datetime.now(timezone.utc)
    async with db.transaction():
        await db.execute(
            """
            UPDATE finance.schedule_payment_records
            SET status = 'rejected',
                reviewed_by = $1,
                reviewed_at = $2,
                rejection_reason = $3,
                updated_at = $2
            WHERE id = $4
            """,
            UUID(str(admin["id"])), now, body.rejection_reason, record_id,
        )

        # Revert item to pending so buyer can resubmit
        await db.execute(
            """
            UPDATE finance.payment_schedule_items
            SET status = 'pending', updated_at = $1
            WHERE id = $2
            """,
            now, record["schedule_item_id"],
        )

        await write_audit_log(
            db,
            actor_id=admin["id"],
            actor_roles=admin.get("roles", []),
            action=AuditAction.PAYMENT_RECORD_REJECTED,
            resource_type="payment_record",
            resource_id=str(record_id),
            old_state={
                "status": "pending_verification",
                "schedule_item_id": str(record["schedule_item_id"]),
                "deal_id": str(record["deal_id"]),
            },
            new_state={
                "status": "rejected",
                "reason": body.rejection_reason,
                "item_reverted_to": "pending",
            },
        )

    asyncio.create_task(
        notification_service.notify_payment_rejected(
            record["deal_id"], record["submitted_by"], body.rejection_reason
        )
    )

    updated = await db.fetchrow(
        "SELECT * FROM finance.schedule_payment_records WHERE id = $1", record_id
    )
    evidence = await _fetch_evidence(db, record_id)
    return _row_to_record(updated, evidence)


async def admin_waive_item(
    db: asyncpg.Connection,
    item_id: UUID,
    body: WaiveItemBody,
    admin: dict,
) -> ScheduleItemOut:
    item = await db.fetchrow(
        "SELECT * FROM finance.payment_schedule_items WHERE id = $1", item_id
    )
    if not item:
        raise HTTPException(status_code=404, detail="Schedule item not found.")
    if item["status"] in ("verified", "waived"):
        raise HTTPException(
            status_code=409,
            detail=f"Item is already '{item['status']}' and cannot be waived.",
        )

    now = datetime.now(timezone.utc)
    async with db.transaction():
        await db.execute(
            """
            UPDATE finance.payment_schedule_items
            SET status = 'waived',
                waived_by = $1,
                waived_at = $2,
                waiver_reason = $3,
                updated_at = $2
            WHERE id = $4
            """,
            UUID(str(admin["id"])), now, body.waiver_reason, item_id,
        )

        auto_completed = await _check_and_auto_complete(db, item["deal_id"])

        await write_audit_log(
            db,
            actor_id=admin["id"],
            actor_roles=admin.get("roles", []),
            action=AuditAction.PAYMENT_ITEM_WAIVED,
            resource_type="payment_schedule_item",
            resource_id=str(item_id),
            old_state={
                "status": item["status"],
                "amount": str(item["amount"]),
                "deal_id": str(item["deal_id"]),
                "due_date": str(item["due_date"]),
            },
            new_state={
                "status": "waived",
                "reason": body.waiver_reason,
                "auto_completed": auto_completed,
            },
        )
        if auto_completed:
            await write_audit_log(
                db,
                actor_id=admin["id"],
                actor_roles=admin.get("roles", []),
                action=AuditAction.PAYMENT_DEAL_COMPLETED,
                resource_type="deal",
                resource_id=str(item["deal_id"]),
                new_state={"status": "completed", "triggered_by": "all_schedule_items_verified_or_waived"},
            )

    if auto_completed:
        asyncio.create_task(
            notification_service.notify_deal_completed(item["deal_id"])
        )

    updated = await db.fetchrow(
        "SELECT * FROM finance.payment_schedule_items WHERE id = $1", item_id
    )
    return _row_to_item(updated)


# ══════════════════════════════════════════════════════════════════════════════
# BUYER — VIEW SCHEDULE & SUBMIT PAYMENTS
# ══════════════════════════════════════════════════════════════════════════════

async def buyer_get_schedule(
    db: asyncpg.Connection,
    deal_id: UUID,
    buyer_id: UUID,
) -> PaymentScheduleOut:
    deal = await _assert_deal_exists(db, deal_id)
    if str(deal["buyer_id"]) != str(buyer_id):
        raise HTTPException(status_code=403, detail="Access denied.")
    return await _fetch_schedule_with_items(db, deal_id)


async def buyer_submit_payment(
    db: asyncpg.Connection,
    deal_id: UUID,
    item_id: UUID,
    body: SubmitPaymentRecord,
    buyer: dict,
) -> PaymentRecordOut:
    deal = await _assert_deal_exists(db, deal_id)
    if str(deal["buyer_id"]) != str(buyer["id"]):
        raise HTTPException(status_code=403, detail="Access denied.")

    item = await db.fetchrow(
        "SELECT * FROM finance.payment_schedule_items WHERE id = $1 AND deal_id = $2",
        item_id, deal_id,
    )
    if not item:
        raise HTTPException(status_code=404, detail="Schedule item not found.")
    if item["status"] in ("verified", "waived"):
        raise HTTPException(
            status_code=409,
            detail=f"This installment is already '{item['status']}'.",
        )
    if item["status"] == "payment_submitted":
        raise HTTPException(
            status_code=409,
            detail="A payment record is already pending verification for this installment. "
                   "Wait for admin review or contact support.",
        )

    # C3: currency must match the scheduled installment currency
    if (body.currency or "").upper() != (item["currency"] or "").upper():
        raise HTTPException(
            status_code=422,
            detail=(
                f"Currency mismatch. This installment must be paid in "
                f"{item['currency']}, not {body.currency}."
            ),
        )

    # C3: amount must be at least the scheduled amount (partial payments disallowed)
    scheduled_amount = Decimal(str(item["amount"]))
    submitted_amount = Decimal(str(body.amount_paid))
    if submitted_amount < scheduled_amount:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Amount paid ({body.currency} {submitted_amount}) is less than "
                f"the installment amount ({item['currency']} {scheduled_amount}). "
                "Partial payments are not accepted — pay the full installment "
                "or contact your account manager."
            ),
        )

    # C3: bank_reference, if provided, must not collide with another record on this deal
    if body.bank_reference and body.bank_reference.strip():
        dup = await db.fetchval(
            """
            SELECT 1 FROM finance.schedule_payment_records
            WHERE deal_id = $1 AND bank_reference = $2
            LIMIT 1
            """,
            deal_id, body.bank_reference.strip(),
        )
        if dup:
            raise HTTPException(
                status_code=409,
                detail=(
                    "A payment record with this bank reference already exists for this deal. "
                    "If this is a different payment, use a unique reference."
                ),
            )

    now = datetime.now(timezone.utc)
    async with db.transaction():
        record_id: UUID = await db.fetchval(
            """
            INSERT INTO finance.schedule_payment_records
                (schedule_item_id, deal_id, submitted_by,
                 amount_paid, currency, payment_method, payment_date,
                 bank_name, bank_reference, notes)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            RETURNING id
            """,
            item_id, deal_id, UUID(str(buyer["id"])),
            body.amount_paid, body.currency, body.payment_method, body.payment_date,
            body.bank_name, body.bank_reference, body.notes,
        )

        # Update item status to payment_submitted
        await db.execute(
            """
            UPDATE finance.payment_schedule_items
            SET status = 'payment_submitted', updated_at = $1
            WHERE id = $2
            """,
            now, item_id,
        )

        await write_audit_log(
            db,
            actor_id=buyer["id"],
            actor_roles=buyer.get("roles", []),
            action=AuditAction.PAYMENT_EVIDENCE_SUBMITTED,
            resource_type="payment_record",
            resource_id=str(record_id),
            old_state={"item_status": item["status"]},
            new_state={
                "deal_id": str(deal_id),
                "item_id": str(item_id),
                "amount_paid": str(body.amount_paid),
                "currency": body.currency,
                "payment_method": body.payment_method,
                "payment_date": str(body.payment_date) if body.payment_date else None,
                "bank_name": body.bank_name,
                "bank_reference": body.bank_reference,
                "item_new_status": "payment_submitted",
            },
        )

    asyncio.create_task(
        notification_service.notify_admin_payment_submitted(
            deal_id, str(record_id)
        )
    )

    record = await db.fetchrow(
        "SELECT * FROM finance.schedule_payment_records WHERE id = $1", record_id
    )
    return _row_to_record(record)


async def buyer_upload_evidence(
    db: asyncpg.Connection,
    deal_id: UUID,
    record_id: UUID,
    file: UploadFile,
    buyer: dict,
) -> EvidenceOut:
    deal = await _assert_deal_exists(db, deal_id)
    if str(deal["buyer_id"]) != str(buyer["id"]):
        raise HTTPException(status_code=403, detail="Access denied.")

    record = await db.fetchrow(
        "SELECT * FROM finance.schedule_payment_records WHERE id = $1 AND deal_id = $2",
        record_id, deal_id,
    )
    if not record:
        raise HTTPException(status_code=404, detail="Payment record not found.")
    if record["status"] != "pending_verification":
        raise HTTPException(
            status_code=409,
            detail="Evidence can only be uploaded to a record that is pending verification.",
        )

    # Check file count limit
    existing_count = await db.fetchval(
        "SELECT COUNT(*) FROM finance.schedule_payment_files WHERE payment_record_id = $1",
        record_id,
    )
    if existing_count >= MAX_EVIDENCE_FILES:
        raise HTTPException(
            status_code=422,
            detail=f"Maximum {MAX_EVIDENCE_FILES} evidence files per payment record.",
        )

    # Validate MIME type
    content = await file.read()
    if len(content) > MAX_EVIDENCE_SIZE_BYTES:
        raise HTTPException(
            status_code=422,
            detail=f"File exceeds maximum size of {MAX_EVIDENCE_SIZE_BYTES // (1024*1024)} MB.",
        )

    mime = file.content_type or "application/octet-stream"
    if mime not in ALLOWED_EVIDENCE_MIME:
        raise HTTPException(
            status_code=422,
            detail=f"File type '{mime}' not allowed. Accepted: JPEG, PNG, WebP, PDF.",
        )
    from app.core.file_validation import validate_magic_bytes
    if not validate_magic_bytes(content, mime):
        raise HTTPException(
            status_code=422,
            detail="File content does not match the declared file type.",
        )

    ext = MIME_TO_EXT[mime]
    file_uuid = uuid.uuid4()
    storage_path = f"evidence/{deal_id}/{record_id}/{file_uuid}.{ext}"

    # Upload to Supabase Storage
    try:
        supabase = await get_supabase_admin_client()
        await supabase.storage.from_(EVIDENCE_BUCKET).upload(
            path=storage_path,
            file=content,
            file_options={"content_type": mime, "upsert": "false"},
        )
    except Exception as exc:
        logger.error("Evidence upload failed: %s", exc)
        raise HTTPException(status_code=500, detail="File upload failed. Please try again.")

    original_name = file.filename or f"{file_uuid}.{ext}"

    evidence_id: UUID = await db.fetchval(
        """
        INSERT INTO finance.schedule_payment_files
            (payment_record_id, deal_id, uploaded_by, file_name, file_path, file_size_bytes, mime_type)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        RETURNING id
        """,
        record_id, deal_id, UUID(str(buyer["id"])),
        original_name, storage_path, len(content), mime,
    )

    await write_audit_log(
        db,
        actor_id=buyer["id"],
        actor_roles=buyer.get("roles", []),
        action=AuditAction.PAYMENT_EVIDENCE_UPLOADED,
        resource_type="payment_evidence",
        resource_id=str(evidence_id),
        new_state={
            "deal_id": str(deal_id),
            "record_id": str(record_id),
            "file_name": original_name,
            "mime_type": mime,
            "file_size_bytes": len(content),
            "storage_path": storage_path,
        },
    )

    row = await db.fetchrow(
        "SELECT * FROM finance.schedule_payment_files WHERE id = $1", evidence_id
    )
    return EvidenceOut(**dict(row))


async def buyer_list_records(
    db: asyncpg.Connection,
    deal_id: UUID,
    buyer_id: UUID,
) -> list[PaymentRecordOut]:
    deal = await _assert_deal_exists(db, deal_id)
    if str(deal["buyer_id"]) != str(buyer_id):
        raise HTTPException(status_code=403, detail="Access denied.")

    records = await db.fetch(
        """
        SELECT * FROM finance.schedule_payment_records
        WHERE deal_id = $1 AND submitted_by = $2
        ORDER BY submitted_at DESC
        """,
        deal_id, buyer_id,
    )
    result = []
    for rec in records:
        evidence = await _fetch_evidence(db, rec["id"])
        result.append(_row_to_record(rec, evidence))
    return result


# ══════════════════════════════════════════════════════════════════════════════
# DEAL PAYMENT SUMMARY
# ══════════════════════════════════════════════════════════════════════════════

async def get_deal_payment_summary(
    db: asyncpg.Connection,
    deal_id: UUID,
) -> DealPaymentSummary:
    sched = await db.fetchrow(
        "SELECT * FROM finance.payment_schedules WHERE deal_id = $1", deal_id
    )
    if not sched:
        return DealPaymentSummary(
            schedule_id=None,
            total_items=0,
            verified_count=0,
            pending_count=0,
            overdue_count=0,
            waived_count=0,
            is_complete=False,
            total_amount=Decimal("0"),
            verified_amount=Decimal("0"),
            outstanding_amount=Decimal("0"),
        )

    stats = await db.fetchrow(
        """
        SELECT
            COUNT(*) AS total_items,
            COUNT(*) FILTER (WHERE status = 'verified') AS verified_count,
            COUNT(*) FILTER (WHERE status IN ('pending', 'payment_submitted')) AS pending_count,
            COUNT(*) FILTER (WHERE status = 'overdue') AS overdue_count,
            COUNT(*) FILTER (WHERE status = 'waived') AS waived_count,
            COALESCE(SUM(amount), 0) AS total_amount,
            COALESCE(SUM(amount) FILTER (WHERE status = 'verified'), 0) AS verified_amount
        FROM finance.payment_schedule_items
        WHERE schedule_id = $1
        """,
        sched["id"],
    )

    total = Decimal(str(stats["total_amount"]))
    verified = Decimal(str(stats["verified_amount"]))

    return DealPaymentSummary(
        schedule_id=sched["id"],
        total_items=stats["total_items"],
        verified_count=stats["verified_count"],
        pending_count=stats["pending_count"],
        overdue_count=stats["overdue_count"],
        waived_count=stats["waived_count"],
        is_complete=sched["is_complete"],
        total_amount=total,
        verified_amount=verified,
        outstanding_amount=total - verified,
    )


# ══════════════════════════════════════════════════════════════════════════════
# PRIVATE HELPERS
# ══════════════════════════════════════════════════════════════════════════════

async def _fetch_evidence(
    db: asyncpg.Connection,
    record_id: UUID,
) -> list[EvidenceOut]:
    rows = await db.fetch(
        "SELECT * FROM finance.schedule_payment_files WHERE payment_record_id = $1 ORDER BY uploaded_at ASC",
        record_id,
    )
    return [EvidenceOut(**_record_to_dict(r)) for r in rows]

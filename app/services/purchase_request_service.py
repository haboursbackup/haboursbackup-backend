"""
Phase 7 — Purchase Request Service Layer.

Business logic for:
  - Buyer: submit, list, view, cancel purchase requests
  - Admin: list, view, assign agent, approve, reject, convert to deal
  - Buyer Agent: list assigned, view, submit structured report
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID

import hashlib
import uuid

import asyncpg
from fastapi import HTTPException, UploadFile, status

from app.config import settings
from app.core.audit import AuditAction, write_audit_log
from app.schemas.purchase_requests import (
    AdminPurchaseRequestDetail,
    AdminPurchaseRequestList,
    AgentAssignedList,
    AgentAssignedRequest,
    AgentAssignmentInfo,
    AgentReportInfo,
    PurchaseRequestCreate,
    PurchaseRequestListResponse,
    PurchaseRequestResponse,
    ConvertToDealResponse,
)
from app.services import notification_service
from app.services.auth_service import get_supabase_admin_client
from app.services.deal_service import generate_deal_ref
from app.services.notifications_service import write_notification

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════════════
# PRIVATE HELPERS
# ══════════════════════════════════════════════════════════════════════════════

async def _get_primary_image_url(db: asyncpg.Connection, product_id: UUID) -> str | None:
    img = await db.fetchrow(
        "SELECT storage_path FROM marketplace.product_images WHERE product_id = $1 AND is_primary = TRUE LIMIT 1",
        product_id,
    )
    if not img:
        return None
    try:
        supabase = await get_supabase_admin_client()
        result = await supabase.storage.from_(settings.SUPABASE_STORAGE_BUCKET).create_signed_url(
            img["storage_path"], settings.SIGNED_URL_EXPIRY_SECONDS
        )
        return result.get("signedURL") or result.get("signed_url") or None
    except Exception:
        return None


def _pr_to_response(
    row: asyncpg.Record,
    product_title: str | None = None,
    product_primary_image_url: str | None = None,
) -> PurchaseRequestResponse:
    return PurchaseRequestResponse(
        id=row["id"],
        product_id=row["product_id"],
        product_title=product_title or row.get("product_title"),
        product_primary_image_url=product_primary_image_url,
        buyer_id=row["buyer_id"],
        purchase_type=row["purchase_type"],
        quantity=row["quantity"],
        offered_price=row["offered_price"],
        offered_currency=row["offered_currency"],
        message=row["message"],
        status=row["status"],
        admin_notes=row.get("admin_notes"),
        converted_deal_id=row.get("converted_deal_id"),
        cancelled_reason=row.get("cancelled_reason"),
        reviewed_at=row.get("reviewed_at"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


async def _fetch_pr_admin_detail(
    db: asyncpg.Connection,
    request_id: UUID,
) -> AdminPurchaseRequestDetail | None:
    """Load full admin view of a purchase request including assignment and report."""
    row = await db.fetchrow(
        """
        SELECT
            pr.*,
            mp.title                AS product_title,
            buyer.full_name         AS buyer_name,
            bu.email                AS buyer_email
        FROM marketplace.purchase_requests pr
        LEFT JOIN marketplace.products mp   ON mp.id = pr.product_id
        LEFT JOIN public.profiles buyer     ON buyer.id = pr.buyer_id
        LEFT JOIN auth.users bu             ON bu.id = pr.buyer_id
        WHERE pr.id = $1
        """,
        request_id,
    )
    if not row:
        return None

    # Load latest assignment
    asgn_row = await db.fetchrow(
        """
        SELECT ba.*, p.full_name AS agent_name
        FROM marketplace.buyer_agent_assignments ba
        LEFT JOIN public.profiles p ON p.id = ba.agent_id
        WHERE ba.request_id = $1
        ORDER BY ba.created_at DESC
        LIMIT 1
        """,
        request_id,
    )

    # Load agent report (if any)
    report_row = await db.fetchrow(
        """
        SELECT bar.*, p.full_name AS agent_name
        FROM marketplace.buyer_agent_reports bar
        LEFT JOIN public.profiles p ON p.id = bar.agent_id
        WHERE bar.request_id = $1
        ORDER BY bar.created_at DESC
        LIMIT 1
        """,
        request_id,
    )

    assignment = None
    if asgn_row:
        assignment = AgentAssignmentInfo(
            id=asgn_row["id"],
            agent_id=asgn_row["agent_id"],
            agent_name=asgn_row["agent_name"],
            status=asgn_row["status"],
            notes=asgn_row["notes"],
            created_at=asgn_row["created_at"],
        )

    report = None
    if report_row:
        report = AgentReportInfo(
            id=report_row["id"],
            agent_id=report_row["agent_id"],
            agent_name=report_row.get("agent_name"),
            financial_capacity_usd=report_row["financial_capacity_usd"],
            risk_rating=report_row["risk_rating"],
            recommendation=report_row["recommendation"],
            verification_notes=report_row["verification_notes"],
            created_at=report_row["created_at"],
        )

    return AdminPurchaseRequestDetail(
        id=row["id"],
        product_id=row["product_id"],
        product_title=row.get("product_title"),
        buyer_id=row["buyer_id"],
        buyer_name=row.get("buyer_name"),
        buyer_email=row.get("buyer_email"),
        purchase_type=row["purchase_type"],
        quantity=row["quantity"],
        offered_price=row.get("offered_price"),
        offered_currency=row["offered_currency"],
        message=row.get("message"),
        status=row["status"],
        admin_notes=row.get("admin_notes"),
        admin_bypass_reason=row.get("admin_bypass_reason"),
        cancelled_reason=row.get("cancelled_reason"),
        converted_deal_id=row.get("converted_deal_id"),
        reviewed_by=row.get("reviewed_by"),
        reviewed_at=row.get("reviewed_at"),
        agent_assignment=assignment,
        agent_report=report,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ══════════════════════════════════════════════════════════════════════════════
# BUYER OPERATIONS
# ══════════════════════════════════════════════════════════════════════════════

async def create_purchase_request(
    db: asyncpg.Connection,
    buyer: dict,
    body: PurchaseRequestCreate,
) -> PurchaseRequestResponse:
    """Submit a new purchase request. KYC gate is enforced by router dependency."""
    buyer_id = buyer["id"]

    # Account approval gate
    account_status = buyer.get("account_status", "approved")
    if account_status in ("rejected", "banned"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been suspended. Please contact support.",
        )
    if account_status == "pending_review":
        existing_count = await db.fetchval(
            "SELECT COUNT(*) FROM marketplace.purchase_requests WHERE buyer_id = $1",
            buyer_id,
        )
        if existing_count > 0:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Your account is pending review. "
                    "You will be notified by email once your account is approved."
                ),
            )

    # Verify product exists and is live
    product = await db.fetchrow(
        "SELECT id, title, status, seller_id, available_units FROM marketplace.products WHERE id = $1",
        body.product_id,
    )
    if not product:
        raise HTTPException(status_code=404, detail="Product not found.")
    if product["status"] not in ("active", "under_offer"):
        raise HTTPException(
            status_code=400,
            detail="This product is not available for purchase requests.",
        )
    available = product["available_units"]
    if available is not None and body.quantity > available:
        raise HTTPException(
            status_code=422,
            detail=f"Only {available} unit(s) available. You requested {body.quantity}.",
        )

    # Prevent duplicate active requests
    existing = await db.fetchrow(
        """
        SELECT id FROM marketplace.purchase_requests
        WHERE buyer_id = $1 AND product_id = $2
          AND status NOT IN ('rejected', 'converted', 'cancelled')
        """,
        buyer_id,
        body.product_id,
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail="You already have an active purchase request for this product.",
        )

    row = await db.fetchrow(
        """
        INSERT INTO marketplace.purchase_requests
            (product_id, buyer_id, purchase_type, quantity,
             offered_price, offered_currency, message, status)
        VALUES ($1, $2, $3, $4, $5, $6, $7, 'submitted')
        RETURNING *
        """,
        body.product_id,
        buyer_id,
        body.purchase_type,
        body.quantity,
        body.offered_price,
        body.offered_currency,
        body.message,
    )

    await write_audit_log(
        db,
        actor_id=buyer_id,
        actor_roles=buyer.get("roles", []),
        action=AuditAction.PURCHASE_REQUEST_CREATED,
        resource_type="purchase_request",
        resource_id=str(row["id"]),
        new_state={"product_id": str(body.product_id), "purchase_type": body.purchase_type, "status": "submitted"},
    )

    # Notify admin: new purchase request received
    asyncio.create_task(notification_service.notify_admin_new_purchase_request(
        buyer_name=buyer.get("full_name") or buyer.get("email", ""),
        product_title=product["title"],
        request_id=str(row["id"]),
        purchase_type=body.purchase_type,
    ))

    # If buyer is pending_review, also alert admin that account needs approval
    if account_status == "pending_review":
        asyncio.create_task(notification_service.notify_admin_new_account_pending(
            user_name=buyer.get("full_name") or "",
            user_email=buyer.get("email") or "",
            role="buyer",
            trigger=f"submitted a purchase request for '{product['title']}'",
            user_id=str(buyer_id),
        ))

    return _pr_to_response(row, product_title=product["title"])


async def list_buyer_requests(
    db: asyncpg.Connection,
    buyer_id: UUID,
    status_filter: str | None = None,
) -> PurchaseRequestListResponse:
    where = "WHERE pr.buyer_id = $1"
    params: list = [buyer_id]
    if status_filter:
        params.append(status_filter)
        where += f" AND pr.status = ${len(params)}"

    rows = await db.fetch(
        f"""
        SELECT pr.*, mp.title AS product_title
        FROM marketplace.purchase_requests pr
        LEFT JOIN marketplace.products mp ON mp.id = pr.product_id
        {where}
        ORDER BY pr.created_at DESC
        """,
        *params,
    )
    items = []
    for r in rows:
        img_url = await _get_primary_image_url(db, r["product_id"])
        items.append(_pr_to_response(r, product_primary_image_url=img_url))
    return PurchaseRequestListResponse(items=items, total=len(items))


async def get_buyer_request(
    db: asyncpg.Connection,
    buyer_id: UUID,
    request_id: UUID,
) -> PurchaseRequestResponse:
    row = await db.fetchrow(
        """
        SELECT pr.*, mp.title AS product_title
        FROM marketplace.purchase_requests pr
        LEFT JOIN marketplace.products mp ON mp.id = pr.product_id
        WHERE pr.id = $1 AND pr.buyer_id = $2
        """,
        request_id,
        buyer_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Purchase request not found.")
    img_url = await _get_primary_image_url(db, row["product_id"])
    return _pr_to_response(row, product_primary_image_url=img_url)


async def cancel_purchase_request(
    db: asyncpg.Connection,
    buyer: dict,
    request_id: UUID,
    reason: str | None = None,
) -> PurchaseRequestResponse:
    row = await db.fetchrow(
        "SELECT * FROM marketplace.purchase_requests WHERE id = $1 AND buyer_id = $2",
        request_id,
        buyer["id"],
    )
    if not row:
        raise HTTPException(status_code=404, detail="Purchase request not found.")
    if row["status"] != "submitted":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot cancel a request in '{row['status']}' status. Only 'submitted' requests can be cancelled.",
        )

    updated = await db.fetchrow(
        """
        UPDATE marketplace.purchase_requests
        SET status = 'cancelled', cancelled_reason = $2, updated_at = NOW()
        WHERE id = $1
        RETURNING *
        """,
        request_id,
        reason,
    )

    await write_audit_log(
        db,
        actor_id=buyer["id"],
        actor_roles=buyer.get("roles", []),
        action=AuditAction.PURCHASE_CANCELLED,
        resource_type="purchase_request",
        resource_id=str(request_id),
        old_state={"status": "submitted"},
        new_state={"status": "cancelled", "reason": reason},
    )

    return _pr_to_response(updated)


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN OPERATIONS
# ══════════════════════════════════════════════════════════════════════════════

async def admin_list_requests(
    db: asyncpg.Connection,
    status_filter: str | None = None,
    buyer_id_filter: UUID | None = None,
    product_id_filter: UUID | None = None,
) -> AdminPurchaseRequestList:
    conditions = []
    params: list = []

    if status_filter:
        params.append(status_filter)
        conditions.append(f"pr.status = ${len(params)}")
    if buyer_id_filter:
        params.append(buyer_id_filter)
        conditions.append(f"pr.buyer_id = ${len(params)}")
    if product_id_filter:
        params.append(product_id_filter)
        conditions.append(f"pr.product_id = ${len(params)}")

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    rows = await db.fetch(
        f"""
        SELECT
            pr.*,
            mp.title        AS product_title,
            buyer.full_name AS buyer_name,
            bu.email        AS buyer_email
        FROM marketplace.purchase_requests pr
        LEFT JOIN marketplace.products mp   ON mp.id = pr.product_id
        LEFT JOIN public.profiles buyer     ON buyer.id = pr.buyer_id
        LEFT JOIN auth.users bu             ON bu.id = pr.buyer_id
        {where}
        ORDER BY pr.created_at DESC
        """,
        *params,
    )

    # Batch: load latest assignment per request to avoid N+1
    request_ids = [row["id"] for row in rows]
    asgn_rows = await db.fetch(
        """
        SELECT DISTINCT ON (ba.request_id)
            ba.*, p.full_name AS agent_name
        FROM marketplace.buyer_agent_assignments ba
        LEFT JOIN public.profiles p ON p.id = ba.agent_id
        WHERE ba.request_id = ANY($1)
        ORDER BY ba.request_id, ba.created_at DESC
        """,
        request_ids,
    ) if request_ids else []
    asgn_map = {r["request_id"]: r for r in asgn_rows}

    items = []
    for row in rows:
        asgn_row = asgn_map.get(row["id"])
        assignment = None
        if asgn_row:
            assignment = AgentAssignmentInfo(
                id=asgn_row["id"],
                agent_id=asgn_row["agent_id"],
                agent_name=asgn_row["agent_name"],
                status=asgn_row["status"],
                notes=asgn_row["notes"],
                created_at=asgn_row["created_at"],
            )
        img_url = await _get_primary_image_url(db, row["product_id"])
        items.append(AdminPurchaseRequestDetail(
            id=row["id"],
            product_id=row["product_id"],
            product_title=row.get("product_title"),
            product_primary_image_url=img_url,
            buyer_id=row["buyer_id"],
            buyer_name=row.get("buyer_name"),
            buyer_email=row.get("buyer_email"),
            purchase_type=row["purchase_type"],
            quantity=row["quantity"],
            offered_price=row.get("offered_price"),
            offered_currency=row["offered_currency"],
            message=row.get("message"),
            status=row["status"],
            admin_notes=row.get("admin_notes"),
            admin_bypass_reason=row.get("admin_bypass_reason"),
            cancelled_reason=row.get("cancelled_reason"),
            converted_deal_id=row.get("converted_deal_id"),
            reviewed_by=row.get("reviewed_by"),
            reviewed_at=row.get("reviewed_at"),
            agent_assignment=assignment,
            agent_report=None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        ))

    return AdminPurchaseRequestList(items=items, total=len(items))


async def admin_get_request(
    db: asyncpg.Connection,
    request_id: UUID,
) -> AdminPurchaseRequestDetail:
    detail = await _fetch_pr_admin_detail(db, request_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Purchase request not found.")
    return detail


async def assign_agent(
    db: asyncpg.Connection,
    admin: dict,
    request_id: UUID,
    agent_id: UUID,
    notes: str | None,
) -> AdminPurchaseRequestDetail:
    # Verify request exists and is in assignable state
    pr = await db.fetchrow(
        "SELECT * FROM marketplace.purchase_requests WHERE id = $1", request_id
    )
    if not pr:
        raise HTTPException(status_code=404, detail="Purchase request not found.")
    if pr["status"] not in ("submitted", "agent_assigned"):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot assign agent to a request in '{pr['status']}' status.",
        )

    # Verify agent exists and has buyer_agent role
    agent = await db.fetchrow(
        "SELECT id, full_name, roles FROM public.profiles WHERE id = $1", agent_id
    )
    if not agent or "buyer_agent" not in (agent["roles"] or []):
        raise HTTPException(status_code=400, detail="User is not a buyer agent.")

    # Close previous assignment if any
    await db.execute(
        """
        UPDATE marketplace.buyer_agent_assignments
        SET status = 'assigned', updated_at = NOW()
        WHERE request_id = $1 AND status != 'report_submitted'
        """,
        request_id,
    )

    # Create new assignment
    await db.execute(
        """
        INSERT INTO marketplace.buyer_agent_assignments
            (request_id, agent_id, assigned_by, status, notes)
        VALUES ($1, $2, $3, 'assigned', $4)
        ON CONFLICT DO NOTHING
        """,
        request_id,
        agent_id,
        admin["id"],
        notes,
    )

    # Advance request status
    await db.execute(
        """
        UPDATE marketplace.purchase_requests
        SET status = 'agent_assigned', updated_at = NOW()
        WHERE id = $1
        """,
        request_id,
    )

    await write_audit_log(
        db,
        actor_id=admin["id"],
        actor_roles=admin.get("roles", []),
        action=AuditAction.PURCHASE_AGENT_ASSIGNED,
        resource_type="purchase_request",
        resource_id=str(request_id),
        new_state={"agent_id": str(agent_id), "status": "agent_assigned"},
    )

    # Notify the agent (email + in-app)
    agent_email_row = await db.fetchrow(
        "SELECT email FROM auth.users WHERE id = $1", agent_id
    )
    if agent_email_row:
        asyncio.create_task(notification_service.notify_agent_assigned_request(
            agent_email=agent_email_row["email"],
            agent_name=agent["full_name"] or "",
            request_id=str(request_id),
        ))
    await write_notification(
        db, user_id=agent_id,
        title="New Purchase Request Assigned",
        body=f"A purchase request has been assigned to you for due diligence review.",
        category="purchase_request", resource_type="purchase_request", resource_id=str(request_id),
    )

    return await _fetch_pr_admin_detail(db, request_id)


async def approve_request(
    db: asyncpg.Connection,
    admin: dict,
    request_id: UUID,
    admin_notes: str | None,
    admin_bypass_reason: str | None,
) -> AdminPurchaseRequestDetail:
    pr = await db.fetchrow(
        "SELECT * FROM marketplace.purchase_requests WHERE id = $1", request_id
    )
    if not pr:
        raise HTTPException(status_code=404, detail="Purchase request not found.")
    if pr["status"] not in ("submitted", "agent_assigned", "under_review"):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot approve a request in '{pr['status']}' status.",
        )

    await db.execute(
        """
        UPDATE marketplace.purchase_requests
        SET status = 'approved',
            admin_notes = $2,
            admin_bypass_reason = $3,
            reviewed_by = $4,
            reviewed_at = NOW(),
            updated_at = NOW()
        WHERE id = $1
        """,
        request_id,
        admin_notes,
        admin_bypass_reason,
        admin["id"],
    )

    await write_audit_log(
        db,
        actor_id=admin["id"],
        actor_roles=admin.get("roles", []),
        action=AuditAction.PURCHASE_STATUS_UPDATED,
        resource_type="purchase_request",
        resource_id=str(request_id),
        old_state={"status": pr["status"]},
        new_state={"status": "approved", "admin_notes": admin_notes},
    )

    # Notify buyer: request approved
    buyer_row = await db.fetchrow(
        """
        SELECT u.email, p.full_name, p.phone
        FROM auth.users u
        JOIN public.profiles p ON p.id = u.id
        WHERE u.id = $1
        """,
        pr["buyer_id"],
    )
    if buyer_row:
        asyncio.create_task(notification_service.notify_buyer_request_approved(
            buyer_email=buyer_row["email"],
            buyer_name=buyer_row["full_name"] or "",
            buyer_phone=buyer_row.get("phone") or "",
            request_id=str(request_id),
        ))
        await write_notification(
            db, user_id=pr["buyer_id"],
            title="Purchase Request Approved",
            body="Your purchase request has been approved. A deal offer is being prepared for you.",
            category="purchase_request", resource_type="purchase_request", resource_id=str(request_id),
        )

    return await _fetch_pr_admin_detail(db, request_id)


async def reject_request(
    db: asyncpg.Connection,
    admin: dict,
    request_id: UUID,
    admin_notes: str,
) -> AdminPurchaseRequestDetail:
    pr = await db.fetchrow(
        "SELECT * FROM marketplace.purchase_requests WHERE id = $1", request_id
    )
    if not pr:
        raise HTTPException(status_code=404, detail="Purchase request not found.")
    if pr["status"] in ("converted", "cancelled", "rejected"):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot reject a request in '{pr['status']}' status.",
        )

    await db.execute(
        """
        UPDATE marketplace.purchase_requests
        SET status = 'rejected',
            admin_notes = $2,
            reviewed_by = $3,
            reviewed_at = NOW(),
            updated_at = NOW()
        WHERE id = $1
        """,
        request_id,
        admin_notes,
        admin["id"],
    )

    await write_audit_log(
        db,
        actor_id=admin["id"],
        actor_roles=admin.get("roles", []),
        action=AuditAction.PURCHASE_STATUS_UPDATED,
        resource_type="purchase_request",
        resource_id=str(request_id),
        old_state={"status": pr["status"]},
        new_state={"status": "rejected", "admin_notes": admin_notes},
    )

    # Notify buyer: request rejected
    buyer_row = await db.fetchrow(
        """
        SELECT u.email, p.full_name, p.phone
        FROM auth.users u
        JOIN public.profiles p ON p.id = u.id
        WHERE u.id = $1
        """,
        pr["buyer_id"],
    )
    if buyer_row:
        asyncio.create_task(notification_service.notify_buyer_request_rejected(
            buyer_email=buyer_row["email"],
            buyer_name=buyer_row["full_name"] or "",
            buyer_phone=buyer_row.get("phone") or "",
            request_id=str(request_id),
            reason=admin_notes,
        ))
        await write_notification(
            db, user_id=pr["buyer_id"],
            title="Purchase Request Unsuccessful",
            body=f"Your purchase request was not approved. {admin_notes or 'Please contact support for details.'}",
            category="purchase_request", resource_type="purchase_request", resource_id=str(request_id),
        )

    return await _fetch_pr_admin_detail(db, request_id)


async def convert_to_deal(
    db: asyncpg.Connection,
    admin: dict,
    request_id: UUID,
    deal_type: str,
    agreed_price: Decimal,
    currency: str,
    admin_notes: str | None,
) -> ConvertToDealResponse:
    pr = await db.fetchrow(
        "SELECT * FROM marketplace.purchase_requests WHERE id = $1", request_id
    )
    if not pr:
        raise HTTPException(status_code=404, detail="Purchase request not found.")
    if pr["status"] != "approved":
        raise HTTPException(
            status_code=400,
            detail=f"Only 'approved' requests can be converted. Current status: '{pr['status']}'.",
        )

    # Get seller_id and stock info from the product
    product = await db.fetchrow(
        "SELECT seller_id, available_units FROM marketplace.products WHERE id = $1", pr["product_id"]
    )
    if not product:
        raise HTTPException(status_code=400, detail="Product not found — cannot create deal.")

    deal_ref = await generate_deal_ref(db)
    pr_quantity = pr["quantity"] or 1

    deal_row = await db.fetchrow(
        """
        INSERT INTO finance.deals
            (deal_ref, product_id, buyer_id, seller_id, purchase_request_id,
             deal_type, total_price, currency, quantity, status, admin_notes, created_by)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'draft', $10, $11)
        RETURNING id, deal_ref, status
        """,
        deal_ref,
        pr["product_id"],
        pr["buyer_id"],
        product["seller_id"],
        request_id,
        deal_type,
        agreed_price,
        currency,
        pr_quantity,
        admin_notes,
        admin["id"],
    )

    # Deduct units and mark product sold if stock exhausted
    if product["available_units"] is not None:
        await db.execute(
            """
            UPDATE marketplace.products SET
              available_units = GREATEST(available_units - $2, 0),
              status = CASE
                WHEN available_units - $2 <= 0 THEN 'sold'
                ELSE status
              END,
              updated_at = NOW()
            WHERE id = $1
            """,
            pr["product_id"],
            pr_quantity,
        )

    # Update the purchase request to 'converted'
    await db.execute(
        """
        UPDATE marketplace.purchase_requests
        SET status = 'converted',
            converted_deal_id = $2,
            reviewed_by = $3,
            reviewed_at = NOW(),
            updated_at = NOW()
        WHERE id = $1
        """,
        request_id,
        deal_row["id"],
        admin["id"],
    )

    await write_audit_log(
        db,
        actor_id=admin["id"],
        actor_roles=admin.get("roles", []),
        action=AuditAction.PURCHASE_STATUS_UPDATED,
        resource_type="purchase_request",
        resource_id=str(request_id),
        old_state={"status": "approved"},
        new_state={
            "status": "converted",
            "deal_id": str(deal_row["id"]),
            "deal_ref": deal_ref,
        },
    )

    # Notify buyer: request converted to deal
    buyer_row = await db.fetchrow(
        """
        SELECT u.email, p.full_name, p.phone
        FROM auth.users u
        JOIN public.profiles p ON p.id = u.id
        WHERE u.id = $1
        """,
        pr["buyer_id"],
    )
    if buyer_row:
        asyncio.create_task(notification_service.notify_buyer_request_converted(
            buyer_email=buyer_row["email"],
            buyer_name=buyer_row["full_name"] or "",
            buyer_phone=buyer_row.get("phone") or "",
            deal_ref=deal_ref,
        ))
        await write_notification(
            db, user_id=pr["buyer_id"],
            title="Deal Being Prepared",
            body=f"Your purchase request has been converted to deal {deal_ref}. Watch for your formal deal offer.",
            category="deal", resource_type="deal", resource_id=str(deal_row["id"]),
        )

    return ConvertToDealResponse(
        deal_id=deal_row["id"],
        deal_ref=deal_row["deal_ref"],
        deal_status=deal_row["status"],
        request_id=request_id,
        message=f"Purchase request converted to DRAFT deal {deal_ref}. Configure terms in the Deals module.",
    )


# ══════════════════════════════════════════════════════════════════════════════
# BUYER AGENT OPERATIONS
# ══════════════════════════════════════════════════════════════════════════════

async def agent_list_assigned(
    db: asyncpg.Connection,
    agent_id: UUID,
) -> AgentAssignedList:
    rows = await db.fetch(
        """
        SELECT
            pr.*,
            mp.title        AS product_title,
            buyer.full_name AS buyer_name,
            ba.status       AS assignment_status,
            ba.notes        AS assignment_notes,
            EXISTS (
                SELECT 1 FROM marketplace.buyer_agent_reports bar
                WHERE bar.request_id = pr.id AND bar.agent_id = $1
            ) AS report_submitted
        FROM marketplace.purchase_requests pr
        JOIN marketplace.buyer_agent_assignments ba ON ba.request_id = pr.id AND ba.agent_id = $1
        LEFT JOIN marketplace.products mp   ON mp.id = pr.product_id
        LEFT JOIN public.profiles buyer     ON buyer.id = pr.buyer_id
        ORDER BY ba.created_at DESC
        """,
        agent_id,
    )
    items = []
    for r in rows:
        img_url = await _get_primary_image_url(db, r["product_id"])
        items.append(AgentAssignedRequest(
            id=r["id"],
            product_id=r["product_id"],
            product_title=r.get("product_title"),
            product_image_url=img_url,
            buyer_id=r["buyer_id"],
            buyer_name=r.get("buyer_name"),
            purchase_type=r["purchase_type"],
            quantity=r["quantity"],
            offered_price=r.get("offered_price"),
            offered_currency=r["offered_currency"],
            message=r.get("message"),
            status=r["status"],
            assignment_status=r.get("assignment_status"),
            assignment_notes=r.get("assignment_notes"),
            report_submitted=r["report_submitted"],
            created_at=r["created_at"],
        ))
    return AgentAssignedList(items=items, total=len(items))


async def agent_get_request(
    db: asyncpg.Connection,
    agent_id: UUID,
    request_id: UUID,
) -> AgentAssignedRequest:
    row = await db.fetchrow(
        """
        SELECT
            pr.*,
            mp.title        AS product_title,
            buyer.full_name AS buyer_name,
            ba.status       AS assignment_status,
            ba.notes        AS assignment_notes,
            EXISTS (
                SELECT 1 FROM marketplace.buyer_agent_reports bar
                WHERE bar.request_id = pr.id AND bar.agent_id = $1
            ) AS report_submitted
        FROM marketplace.purchase_requests pr
        JOIN marketplace.buyer_agent_assignments ba ON ba.request_id = pr.id AND ba.agent_id = $1
        LEFT JOIN marketplace.products mp   ON mp.id = pr.product_id
        LEFT JOIN public.profiles buyer     ON buyer.id = pr.buyer_id
        WHERE pr.id = $2
        """,
        agent_id,
        request_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Purchase request not found or not assigned to you.")
    return AgentAssignedRequest(
        id=row["id"],
        product_id=row["product_id"],
        product_title=row.get("product_title"),
        buyer_id=row["buyer_id"],
        buyer_name=row.get("buyer_name"),
        purchase_type=row["purchase_type"],
        quantity=row["quantity"],
        offered_price=row.get("offered_price"),
        offered_currency=row["offered_currency"],
        message=row.get("message"),
        status=row["status"],
        assignment_status=row.get("assignment_status"),
        assignment_notes=row.get("assignment_notes"),
        report_submitted=row["report_submitted"],
        created_at=row["created_at"],
    )


async def agent_submit_report(
    db: asyncpg.Connection,
    agent: dict,
    request_id: UUID,
    financial_capacity_usd: Decimal,
    risk_rating: str,
    recommendation: str,
    verification_notes: str,
) -> AgentReportInfo:
    agent_id = agent["id"]

    # Verify the agent is assigned to this request
    asgn = await db.fetchrow(
        """
        SELECT id, status FROM marketplace.buyer_agent_assignments
        WHERE request_id = $1 AND agent_id = $2
        """,
        request_id,
        agent_id,
    )
    if not asgn:
        raise HTTPException(status_code=404, detail="No assignment found for this request.")
    if asgn["status"] == "report_submitted":
        raise HTTPException(status_code=409, detail="You have already submitted a report for this request.")

    # Verify request is in a reviewable state
    pr = await db.fetchrow(
        "SELECT status FROM marketplace.purchase_requests WHERE id = $1", request_id
    )
    if not pr or pr["status"] not in ("agent_assigned", "under_review"):
        raise HTTPException(
            status_code=400,
            detail="This request is not in a reviewable state.",
        )

    # Insert the report
    report_row = await db.fetchrow(
        """
        INSERT INTO marketplace.buyer_agent_reports
            (request_id, agent_id, financial_capacity_usd, risk_rating, recommendation, verification_notes)
        VALUES ($1, $2, $3, $4, $5, $6)
        RETURNING *
        """,
        request_id,
        agent_id,
        financial_capacity_usd,
        risk_rating,
        recommendation,
        verification_notes,
    )

    # Advance assignment to report_submitted; advance request to under_review
    await db.execute(
        """
        UPDATE marketplace.buyer_agent_assignments
        SET status = 'report_submitted', updated_at = NOW()
        WHERE request_id = $1 AND agent_id = $2
        """,
        request_id,
        agent_id,
    )
    await db.execute(
        """
        UPDATE marketplace.purchase_requests
        SET status = 'under_review', updated_at = NOW()
        WHERE id = $1 AND status = 'agent_assigned'
        """,
        request_id,
    )

    await write_audit_log(
        db,
        actor_id=agent_id,
        actor_roles=agent.get("roles", []),
        action=AuditAction.PURCHASE_STATUS_UPDATED,
        resource_type="purchase_request",
        resource_id=str(request_id),
        new_state={
            "assignment_status": "report_submitted",
            "request_status": "under_review",
            "recommendation": recommendation,
        },
    )

    return AgentReportInfo(
        id=report_row["id"],
        agent_id=report_row["agent_id"],
        agent_name=agent.get("full_name"),
        financial_capacity_usd=report_row["financial_capacity_usd"],
        risk_rating=report_row["risk_rating"],
        recommendation=report_row["recommendation"],
        verification_notes=report_row["verification_notes"],
        created_at=report_row["created_at"],
    )


# ══════════════════════════════════════════════════════════════════════════════
# PR DOCUMENT REQUESTS
# ══════════════════════════════════════════════════════════════════════════════

PR_DOCS_BUCKET = "pr-documents"
_PR_DOC_MIME_TYPES = frozenset({
    "image/jpeg", "image/png", "image/webp", "application/pdf",
})
_PR_DOC_MIME_TO_EXT = {
    "image/jpeg": "jpg", "image/png": "png",
    "image/webp": "webp", "application/pdf": "pdf",
}
_PR_DOC_EXT_TO_MIME = {v: k for k, v in _PR_DOC_MIME_TO_EXT.items()}
_PR_DOC_MAX_MB = 10


async def _pr_doc_signed_url(storage_path: str) -> str | None:
    if not storage_path:
        return None
    try:
        supabase = await get_supabase_admin_client()
        result = await supabase.storage.from_(PR_DOCS_BUCKET).create_signed_url(
            storage_path, 3600
        )
        return result.get("signedURL") or result.get("signed_url") or None
    except Exception:
        return None


async def _enrich_pr_doc(db: asyncpg.Connection, row: asyncpg.Record) -> dict:
    d = dict(row)
    d["signed_url"] = await _pr_doc_signed_url(d.get("storage_path") or "")
    # review_notes / reviewed_at may not exist on older DB rows
    d.setdefault("review_notes", None)
    d.setdefault("reviewed_at", None)
    return d


async def _assert_agent_assigned(
    db: asyncpg.Connection,
    agent_id: UUID,
    request_id: UUID,
) -> None:
    row = await db.fetchrow(
        "SELECT id FROM marketplace.buyer_agent_assignments WHERE request_id = $1 AND agent_id = $2",
        request_id, agent_id,
    )
    if not row:
        raise HTTPException(status_code=403, detail="You are not assigned to this purchase request.")


async def agent_create_doc_requests(
    db: asyncpg.Connection,
    agent_id: UUID,
    request_id: UUID,
    items: list[dict],
) -> list[dict]:
    await _assert_agent_assigned(db, agent_id, request_id)

    rows = []
    for item in items:
        row = await db.fetchrow(
            """
            INSERT INTO marketplace.pr_document_requests
                (request_id, agent_id, document_name, reason, priority)
            VALUES ($1, $2, $3, $4, $5)
            RETURNING *
            """,
            request_id, agent_id,
            item["document_name"], item.get("reason"), item.get("priority", "required"),
        )
        rows.append(row)

    # Advance PR status to docs_requested (only if it's still agent_assigned)
    await db.execute(
        """
        UPDATE marketplace.purchase_requests
        SET status = 'docs_requested', updated_at = NOW()
        WHERE id = $1 AND status = 'agent_assigned'
        """,
        request_id,
    )

    # Notify buyer
    pr = await db.fetchrow("SELECT buyer_id FROM marketplace.purchase_requests WHERE id = $1", request_id)
    if pr:
        await write_notification(
            db, user_id=pr["buyer_id"],
            title="Documents Requested",
            body=f"Your buyer agent has requested {len(rows)} document(s) for your purchase request.",
            category="purchase_request", resource_type="purchase_request", resource_id=str(request_id),
        )

    enriched = []
    for row in rows:
        agent_name_row = await db.fetchrow("SELECT full_name FROM public.profiles WHERE id = $1", agent_id)
        d = await _enrich_pr_doc(db, row)
        d["agent_name"] = agent_name_row["full_name"] if agent_name_row else None
        enriched.append(d)
    return enriched


async def agent_list_doc_requests(
    db: asyncpg.Connection,
    agent_id: UUID,
    request_id: UUID,
) -> list[dict]:
    await _assert_agent_assigned(db, agent_id, request_id)
    rows = await db.fetch(
        """
        SELECT dr.*, p.full_name AS agent_name
        FROM marketplace.pr_document_requests dr
        LEFT JOIN public.profiles p ON p.id = dr.agent_id
        WHERE dr.request_id = $1
        ORDER BY dr.created_at
        """,
        request_id,
    )
    return [await _enrich_pr_doc(db, r) for r in rows]


async def agent_waive_doc_request(
    db: asyncpg.Connection,
    agent_id: UUID,
    doc_req_id: UUID,
    reason: str,
) -> dict:
    row = await db.fetchrow(
        "SELECT * FROM marketplace.pr_document_requests WHERE id = $1", doc_req_id
    )
    if not row:
        raise HTTPException(status_code=404, detail="Document request not found.")
    if str(row["agent_id"]) != str(agent_id):
        raise HTTPException(status_code=403, detail="Not your document request.")
    if row["status"] not in ("pending", "uploaded"):
        raise HTTPException(status_code=409, detail=f"Cannot waive a '{row['status']}' document request.")

    updated = await db.fetchrow(
        """
        UPDATE marketplace.pr_document_requests
        SET status = 'waived', waive_reason = $2, waived_at = NOW(), updated_at = NOW()
        WHERE id = $1
        RETURNING *
        """,
        doc_req_id, reason,
    )
    agent_name_row = await db.fetchrow("SELECT full_name FROM public.profiles WHERE id = $1", agent_id)
    d = await _enrich_pr_doc(db, updated)
    d["agent_name"] = agent_name_row["full_name"] if agent_name_row else None
    return d


async def agent_review_doc_request(
    db: asyncpg.Connection,
    agent_id: UUID,
    doc_req_id: UUID,
    action: str,
    notes: str | None,
) -> dict:
    row = await db.fetchrow(
        "SELECT * FROM marketplace.pr_document_requests WHERE id = $1", doc_req_id
    )
    if not row:
        raise HTTPException(status_code=404, detail="Document request not found.")
    if str(row["agent_id"]) != str(agent_id):
        raise HTTPException(status_code=403, detail="Not your document request.")
    if row["status"] != "uploaded":
        raise HTTPException(status_code=409, detail="Can only review an 'uploaded' document request.")
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=422, detail="action must be 'approve' or 'reject'.")

    new_status = "approved" if action == "approve" else "rejected"
    updated = await db.fetchrow(
        """
        UPDATE marketplace.pr_document_requests
        SET status = $2, review_notes = $3, reviewed_at = NOW(), updated_at = NOW()
        WHERE id = $1
        RETURNING *
        """,
        doc_req_id, new_status, notes,
    )
    agent_name_row = await db.fetchrow("SELECT full_name FROM public.profiles WHERE id = $1", agent_id)
    d = await _enrich_pr_doc(db, updated)
    d["agent_name"] = agent_name_row["full_name"] if agent_name_row else None
    return d


async def get_pr_doc_download_url(
    db: asyncpg.Connection,
    doc_req_id: UUID,
    actor_id: UUID,
    actor_roles: list[str],
) -> str:
    row = await db.fetchrow(
        "SELECT * FROM marketplace.pr_document_requests WHERE id = $1", doc_req_id
    )
    if not row or not row.get("storage_path"):
        raise HTTPException(status_code=404, detail="Document not found or not yet uploaded.")

    is_admin = "admin" in actor_roles
    is_assigned_agent = str(row["agent_id"]) == str(actor_id)
    if not is_admin and not is_assigned_agent:
        # Also allow the buyer who owns the PR
        pr = await db.fetchrow(
            "SELECT buyer_id FROM marketplace.purchase_requests WHERE id = $1", row["request_id"]
        )
        if not pr or str(pr["buyer_id"]) != str(actor_id):
            raise HTTPException(status_code=403, detail="Access denied.")

    signed = await _pr_doc_signed_url(row["storage_path"])
    if not signed:
        raise HTTPException(status_code=502, detail="Could not generate download URL.")
    return signed


async def get_pr_doc_bytes(
    db: asyncpg.Connection,
    doc_req_id: UUID,
    actor_id: UUID,
    actor_roles: list[str],
) -> tuple[bytes, str, str]:
    """Download PR document bytes from storage. Returns (bytes, mime_type, filename)."""
    row = await db.fetchrow(
        "SELECT * FROM marketplace.pr_document_requests WHERE id = $1", doc_req_id
    )
    if not row or not row.get("storage_path"):
        raise HTTPException(status_code=404, detail="Document not found or not yet uploaded.")

    is_admin = "admin" in actor_roles
    is_assigned_agent = str(row["agent_id"]) == str(actor_id)
    if not is_admin and not is_assigned_agent:
        pr = await db.fetchrow(
            "SELECT buyer_id FROM marketplace.purchase_requests WHERE id = $1", row["request_id"]
        )
        if not pr or str(pr["buyer_id"]) != str(actor_id):
            raise HTTPException(status_code=403, detail="Access denied.")

    storage_path: str = row["storage_path"]
    ext = storage_path.rsplit(".", 1)[-1].lower() if "." in storage_path else ""
    mime_type = _PR_DOC_EXT_TO_MIME.get(ext, "application/octet-stream")
    file_name = row.get("file_name") or f"document.{ext}"

    try:
        supabase = await get_supabase_admin_client()
        file_bytes = await supabase.storage.from_(PR_DOCS_BUCKET).download(storage_path)
    except Exception as exc:
        logger.error("PR doc download from storage failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not retrieve document.")

    return file_bytes, mime_type, file_name


async def admin_list_doc_requests(
    db: asyncpg.Connection,
    request_id: UUID,
) -> list[dict]:
    rows = await db.fetch(
        """
        SELECT dr.*, p.full_name AS agent_name
        FROM marketplace.pr_document_requests dr
        LEFT JOIN public.profiles p ON p.id = dr.agent_id
        WHERE dr.request_id = $1
        ORDER BY dr.created_at
        """,
        request_id,
    )
    return [await _enrich_pr_doc(db, r) for r in rows]


async def buyer_list_doc_requests(
    db: asyncpg.Connection,
    buyer_id: UUID,
    request_id: UUID,
) -> list[dict]:
    pr = await db.fetchrow(
        "SELECT buyer_id FROM marketplace.purchase_requests WHERE id = $1", request_id
    )
    if not pr or str(pr["buyer_id"]) != str(buyer_id):
        raise HTTPException(status_code=404, detail="Purchase request not found.")

    rows = await db.fetch(
        """
        SELECT dr.*, p.full_name AS agent_name
        FROM marketplace.pr_document_requests dr
        LEFT JOIN public.profiles p ON p.id = dr.agent_id
        WHERE dr.request_id = $1
        ORDER BY dr.created_at
        """,
        request_id,
    )
    return [await _enrich_pr_doc(db, r) for r in rows]


async def buyer_fulfill_doc_request(
    db: asyncpg.Connection,
    buyer_id: UUID,
    request_id: UUID,
    doc_req_id: UUID,
    file: UploadFile,
) -> dict:
    pr = await db.fetchrow(
        "SELECT buyer_id FROM marketplace.purchase_requests WHERE id = $1", request_id
    )
    if not pr or str(pr["buyer_id"]) != str(buyer_id):
        raise HTTPException(status_code=404, detail="Purchase request not found.")

    doc_req = await db.fetchrow(
        "SELECT * FROM marketplace.pr_document_requests WHERE id = $1 AND request_id = $2",
        doc_req_id, request_id,
    )
    if not doc_req:
        raise HTTPException(status_code=404, detail="Document request not found.")
    if doc_req["status"] not in ("pending", "rejected"):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot fulfill a '{doc_req['status']}' document request.",
        )

    mime_type = file.content_type or ""
    if mime_type not in _PR_DOC_MIME_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported file type. Allowed: JPEG, PNG, WebP, PDF.",
        )

    file_bytes = await file.read()
    if len(file_bytes) > _PR_DOC_MAX_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"File exceeds {_PR_DOC_MAX_MB} MB limit.")

    ext = _PR_DOC_MIME_TO_EXT[mime_type]
    storage_path = f"{request_id}/{doc_req_id}/{uuid.uuid4()}.{ext}"

    try:
        supabase = await get_supabase_admin_client()
        await supabase.storage.from_(PR_DOCS_BUCKET).upload(
            storage_path, file_bytes, {"content_type": mime_type}
        )
    except Exception as exc:
        logger.error("PR doc upload failed: %s", exc)
        raise HTTPException(status_code=502, detail="File upload failed. Please try again.")

    updated = await db.fetchrow(
        """
        UPDATE marketplace.pr_document_requests
        SET status = 'uploaded',
            storage_path = $2,
            file_name = $3,
            fulfilled_at = NOW(),
            updated_at = NOW()
        WHERE id = $1
        RETURNING *
        """,
        doc_req_id, storage_path, file.filename,
    )

    agent_name_row = await db.fetchrow(
        "SELECT full_name FROM public.profiles WHERE id = $1", doc_req["agent_id"]
    )
    d = await _enrich_pr_doc(db, updated)
    d["agent_name"] = agent_name_row["full_name"] if agent_name_row else None

    # Notify agent
    await write_notification(
        db, user_id=doc_req["agent_id"],
        title="Document Uploaded",
        body=f"The buyer has uploaded a document: {doc_req['document_name']}.",
        category="purchase_request", resource_type="purchase_request", resource_id=str(request_id),
    )

    return d

"""
Admin Sellers Router.

GET  /admin/sellers                 — paginated list of all sellers
GET  /admin/sellers/{id}            — full seller profile
POST /admin/sellers/{id}/approve    — approve account + auto-submit first listing
POST /admin/sellers/{id}/reject     — reject account
POST /admin/sellers/{id}/ban        — ban account
"""
from __future__ import annotations

import asyncio
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel

from app.config import settings
from app.core.audit import AuditAction, write_audit_log
from app.deps import AdminUser, DbConn, require_roles
from app.services.auth_service import get_supabase_admin_client

router = APIRouter(tags=["Admin — Sellers"])


@router.get("", summary="List all sellers")
async def list_sellers(
    db: DbConn,
    current_user: AdminUser,
    search: str | None = Query(default=None),
    kyc_status: str | None = Query(default=None),
    account_status: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict:
    conditions = ["'seller' = ANY(p.roles)"]
    params: list = []
    idx = 1

    if search:
        conditions.append(f"(p.full_name ILIKE ${idx} OR u.email ILIKE ${idx} OR p.company_name ILIKE ${idx})")
        params.append(f"%{search}%")
        idx += 1
    if kyc_status:
        conditions.append(f"p.kyc_status = ${idx}")
        params.append(kyc_status)
        idx += 1
    # Default to approved — pending/rejected/banned users live in the pending queue
    effective_status = account_status if account_status else "approved"
    conditions.append(f"p.account_status = ${idx}")
    params.append(effective_status)
    idx += 1
    if is_active is not None:
        conditions.append(f"p.is_active = ${idx}")
        params.append(is_active)
        idx += 1

    where = " AND ".join(conditions)
    offset = (page - 1) * page_size

    total = await db.fetchval(
        f"SELECT COUNT(*) FROM public.profiles p JOIN auth.users u ON u.id = p.id WHERE {where}",
        *params,
    )

    rows = await db.fetch(
        f"""
        SELECT
            p.id, p.full_name, p.company_name, p.phone, p.country,
            p.roles, p.kyc_status, p.account_status, p.is_active, p.created_at,
            u.email,
            (SELECT COUNT(*) FROM marketplace.products WHERE seller_id = p.id AND deleted_at IS NULL) AS total_listings,
            (SELECT COUNT(*) FROM marketplace.products WHERE seller_id = p.id AND status = 'active' AND deleted_at IS NULL) AS active_listings,
            (SELECT COUNT(*) FROM finance.deals WHERE seller_id = p.id) AS total_deals
        FROM public.profiles p
        JOIN auth.users u ON u.id = p.id
        WHERE {where}
        ORDER BY p.created_at DESC
        LIMIT ${idx} OFFSET ${idx+1}
        """,
        *params, page_size, offset,
    )

    return {"items": [dict(r) for r in rows], "total": total, "page": page, "page_size": page_size, "pages": max(1, -(-total // page_size))}


@router.get("/{seller_id}", summary="Full seller profile")
async def get_seller(seller_id: UUID, db: DbConn, current_user: AdminUser) -> dict:
    # ── Profile ──────────────────────────────────────────────────────────────
    profile = await db.fetchrow(
        """
        SELECT p.id, p.full_name, p.company_name, p.company_reg_no,
               p.phone, p.country, p.roles, p.kyc_status, p.kyc_expires_at,
               p.is_active, p.account_status, p.account_status_changed_at,
               p.account_status_changed_by, p.created_at, p.updated_at,
               u.email
        FROM public.profiles p
        JOIN auth.users u ON u.id = p.id
        WHERE p.id = $1 AND 'seller' = ANY(p.roles)
        """,
        seller_id,
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Seller not found.")

    # Sellers are verified via product verification, not KYC submissions.
    # Their kyc_status lives directly on their profile row.
    kyc_rows: list = []

    # ── Listings ─────────────────────────────────────────────────────────────
    listing_rows = await db.fetch(
        """
        SELECT
            p.id, p.title, p.status, p.asking_price, p.currency,
            p.condition, p.availability_type, p.location_country,
            p.location_port, p.verification_cycle,
            p.created_at, p.updated_at,
            p.description,
            c.name AS category_name,
            -- current assigned agent
            va.id AS verification_assignment_id,
            COALESCE(ap.full_name, agu.email) AS verification_agent,
            agu.email AS agent_email,
            -- image count + primary image path
            (SELECT COUNT(*) FROM marketplace.product_images pi WHERE pi.product_id = p.id) AS image_count,
            (SELECT pi2.storage_path FROM marketplace.product_images pi2 WHERE pi2.product_id = p.id AND pi2.is_primary = TRUE ORDER BY pi2.display_order ASC LIMIT 1) AS primary_image_path,
            -- deal linked to this product
            (SELECT COUNT(*) FROM finance.deals d WHERE d.product_id = p.id) AS deal_count
        FROM marketplace.products p
        LEFT JOIN marketplace.categories c ON c.id = p.category_id
        LEFT JOIN marketplace.verification_assignments va
               ON va.product_id = p.id AND va.cycle_number = p.verification_cycle + 1
        LEFT JOIN public.profiles ap ON ap.id = va.agent_id
        LEFT JOIN auth.users agu ON agu.id = va.agent_id
        WHERE p.seller_id = $1 AND p.deleted_at IS NULL
        ORDER BY p.created_at DESC
        """,
        seller_id,
    )

    # ── Deals as seller ──────────────────────────────────────────────────────
    deal_rows = await db.fetch(
        """
        SELECT
            d.id, d.status, d.deal_type, d.total_price, d.currency,
            d.created_at, d.updated_at,
            p.title AS product_title,
            COALESCE(bp.full_name, bp.company_name) AS buyer_name,
            bu.email AS buyer_email
        FROM finance.deals d
        LEFT JOIN marketplace.products p ON p.id = d.product_id
        LEFT JOIN public.profiles bp ON bp.id = d.buyer_id
        LEFT JOIN auth.users bu ON bu.id = d.buyer_id
        WHERE d.seller_id = $1
        ORDER BY d.created_at DESC
        """,
        seller_id,
    )

    # ── All verification agents who touched their products ───────────────────
    agent_rows = await db.fetch(
        """
        SELECT DISTINCT
            COALESCE(ap.full_name, agu.email) AS agent_name,
            agu.email AS agent_email,
            ap.roles AS agent_roles,
            COUNT(va.id) AS assignments_count,
            MAX(va.updated_at) AS last_activity
        FROM marketplace.verification_assignments va
        JOIN marketplace.products p ON p.id = va.product_id AND p.seller_id = $1
        LEFT JOIN public.profiles ap ON ap.id = va.agent_id
        LEFT JOIN auth.users agu ON agu.id = va.agent_id
        GROUP BY ap.full_name, agu.email, ap.roles
        ORDER BY last_activity DESC
        """,
        seller_id,
    )

    # ── Recent audit activity ────────────────────────────────────────────────
    activity_rows = await db.fetch(
        """
        SELECT action, resource_type, resource_id, created_at
        FROM audit.logs
        WHERE actor_id = $1
        ORDER BY created_at DESC
        LIMIT 20
        """,
        str(seller_id),
    )

    # Generate signed URLs for primary images in batch
    supabase = await get_supabase_admin_client()
    listing_dicts = []
    for r in listing_rows:
        d = dict(r)
        path = d.pop("primary_image_path", None)
        d["primary_image_url"] = None
        if path:
            try:
                res = await supabase.storage.from_(settings.SUPABASE_STORAGE_BUCKET).create_signed_url(path, 3600)
                d["primary_image_url"] = res.get("signedURL") or res.get("signed_url") or res.get("signedUrl")
            except Exception:
                pass
        listing_dicts.append(d)

    return {
        "profile": dict(profile),
        "kyc": [dict(r) for r in kyc_rows],
        "listings": listing_dicts,
        "deals": [dict(r) for r in deal_rows],
        "agents": [dict(r) for r in agent_rows],
        "activity": [
            {**dict(r), "created_at": r["created_at"].isoformat() if r["created_at"] else None}
            for r in activity_rows
        ],
    }


class AccountDecisionRequest(BaseModel):
    reason: Optional[str] = None


_ApprovalStaff = Depends(require_roles("admin", "buyer_agent", "verification_agent"))


@router.post("/{seller_id}/approve", summary="Approve seller account")
async def approve_seller(
    seller_id: UUID,
    db: DbConn,
    current_user: dict = _ApprovalStaff,
    body: AccountDecisionRequest = Body(default=AccountDecisionRequest()),
) -> dict:
    from app.services import notification_service

    profile = await db.fetchrow(
        "SELECT id, full_name, account_status FROM public.profiles WHERE id = $1 AND 'seller' = ANY(roles)",
        seller_id,
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Seller not found.")
    if profile["account_status"] == "approved":
        raise HTTPException(status_code=409, detail="Account is already approved.")

    seller_email_row = await db.fetchrow(
        "SELECT email FROM auth.users WHERE id = $1", seller_id
    )
    seller_email = seller_email_row["email"] if seller_email_row else None

    await db.execute(
        """
        UPDATE public.profiles
        SET account_status = 'approved',
            account_status_changed_at = NOW(),
            account_status_changed_by = $2
        WHERE id = $1
        """,
        seller_id,
        UUID(str(current_user["id"])),
    )

    await write_audit_log(
        db,
        actor_id=current_user["id"],
        actor_roles=current_user.get("roles", []),
        action=AuditAction.AUTH_ACCOUNT_APPROVED,
        resource_type="profile",
        resource_id=str(seller_id),
        old_state={"account_status": profile["account_status"]},
        new_state={"account_status": "approved"},
        metadata={"reason": body.reason},
    )

    # Auto-submit the seller's first draft listing into the verification pipeline
    first_draft = await db.fetchrow(
        """
        SELECT id, title FROM marketplace.products
        WHERE seller_id = $1 AND status = 'draft' AND deleted_at IS NULL
        ORDER BY created_at ASC
        LIMIT 1
        """,
        seller_id,
    )
    auto_submitted_listing_id = None
    if first_draft:
        await db.execute(
            "UPDATE marketplace.products SET status = 'pending_verification' WHERE id = $1",
            first_draft["id"],
        )
        auto_submitted_listing_id = str(first_draft["id"])

    # Send approval email
    if seller_email:
        asyncio.create_task(notification_service.send_account_approved_email(
            to_email=seller_email,
            user_name=profile["full_name"] or "",
            role="seller",
        ))

    result: dict = {"status": "approved", "seller_id": str(seller_id)}
    if auto_submitted_listing_id:
        result["auto_submitted_listing_id"] = auto_submitted_listing_id
    return result


@router.post("/{seller_id}/reject", summary="Reject seller account")
async def reject_seller(
    seller_id: UUID,
    db: DbConn,
    current_user: dict = _ApprovalStaff,
    body: AccountDecisionRequest = Body(...),
) -> dict:
    from app.services import notification_service

    if not body.reason:
        raise HTTPException(status_code=422, detail="A reason is required to reject an account.")

    profile = await db.fetchrow(
        "SELECT id, full_name, account_status FROM public.profiles WHERE id = $1 AND 'seller' = ANY(roles)",
        seller_id,
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Seller not found.")

    seller_email_row = await db.fetchrow(
        "SELECT email FROM auth.users WHERE id = $1", seller_id
    )
    seller_email = seller_email_row["email"] if seller_email_row else None

    await db.execute(
        """
        UPDATE public.profiles
        SET account_status = 'rejected',
            account_status_changed_at = NOW(),
            account_status_changed_by = $2
        WHERE id = $1
        """,
        seller_id,
        UUID(str(current_user["id"])),
    )

    if seller_email:
        await db.execute(
            """
            INSERT INTO public.blocked_emails (email, reason, blocked_by)
            VALUES ($1, 'rejected', $2)
            ON CONFLICT (email) DO UPDATE SET reason = 'rejected', blocked_at = NOW(), blocked_by = $2
            """,
            seller_email.lower().strip(),
            UUID(str(current_user["id"])),
        )

    await write_audit_log(
        db,
        actor_id=current_user["id"],
        actor_roles=current_user.get("roles", []),
        action=AuditAction.AUTH_ACCOUNT_REJECTED,
        resource_type="profile",
        resource_id=str(seller_id),
        old_state={"account_status": profile["account_status"]},
        new_state={"account_status": "rejected", "reason": body.reason},
        metadata={"reason": body.reason},
    )

    if seller_email:
        asyncio.create_task(notification_service.send_account_rejected_email(
            to_email=seller_email,
            user_name=profile["full_name"] or "",
            reason=body.reason,
        ))

    return {"status": "rejected", "seller_id": str(seller_id)}


@router.post("/{seller_id}/ban", summary="Ban seller account")
async def ban_seller(
    seller_id: UUID,
    db: DbConn,
    current_user: dict = _ApprovalStaff,
    body: AccountDecisionRequest = Body(default=AccountDecisionRequest()),
) -> dict:
    profile = await db.fetchrow(
        "SELECT id, full_name, account_status FROM public.profiles WHERE id = $1 AND 'seller' = ANY(roles)",
        seller_id,
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Seller not found.")

    seller_email_row = await db.fetchrow(
        "SELECT email FROM auth.users WHERE id = $1", seller_id
    )
    seller_email = seller_email_row["email"] if seller_email_row else None

    await db.execute(
        """
        UPDATE public.profiles
        SET account_status = 'banned',
            account_status_changed_at = NOW(),
            account_status_changed_by = $2,
            is_active = FALSE
        WHERE id = $1
        """,
        seller_id,
        UUID(str(current_user["id"])),
    )

    if seller_email:
        await db.execute(
            """
            INSERT INTO public.blocked_emails (email, reason, blocked_by)
            VALUES ($1, 'banned', $2)
            ON CONFLICT (email) DO UPDATE SET reason = 'banned', blocked_at = NOW(), blocked_by = $2
            """,
            seller_email.lower().strip(),
            UUID(str(current_user["id"])),
        )

    await write_audit_log(
        db,
        actor_id=current_user["id"],
        actor_roles=current_user.get("roles", []),
        action=AuditAction.AUTH_ACCOUNT_BANNED,
        resource_type="profile",
        resource_id=str(seller_id),
        old_state={"account_status": profile["account_status"]},
        new_state={"account_status": "banned", "is_active": False},
        metadata={"reason": body.reason},
    )

    return {"status": "banned", "seller_id": str(seller_id)}

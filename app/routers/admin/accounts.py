"""
Admin Accounts Router — pending approval queue.

GET /admin/accounts/pending  — list all buyers and sellers awaiting approval,
                               flagging accounts that have been pending for 7+ days.
"""
from __future__ import annotations

from fastapi import APIRouter, Query
from app.deps import DbConn, require_roles
from fastapi import Depends

router = APIRouter(tags=["Admin — Accounts"])

_ApprovalStaff = Depends(require_roles("admin", "buyer_agent", "verification_agent"))

PENDING_WARNING_DAYS = 7


@router.get("/pending", summary="List accounts pending approval")
async def list_pending_accounts(
    db: DbConn,
    current_user: dict = _ApprovalStaff,
    role: str | None = Query(default=None, description="Filter by role: 'buyer' or 'seller'"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict:
    """
    Returns all buyer and seller accounts with account_status = 'pending_review'.

    Each record includes:
    - `pending_days`: how many days the account has been waiting
    - `overdue`: True if pending_days >= 7 (requires admin attention)
    - For buyers: count of pending purchase requests
    - For sellers: count of draft/pending_verification listings
    """
    conditions = ["p.account_status = 'pending_review'"]
    params: list = []
    idx = 1

    if role == "buyer":
        conditions.append("'buyer' = ANY(p.roles)")
    elif role == "seller":
        conditions.append("'seller' = ANY(p.roles)")
    else:
        # Only public roles (exclude staff who should never be pending)
        conditions.append(
            "(('buyer' = ANY(p.roles)) OR ('seller' = ANY(p.roles)))"
        )
        conditions.append(
            "NOT (p.roles && ARRAY['admin','buyer_agent','verification_agent','finance_admin']::text[])"
        )

    where = " AND ".join(conditions)
    offset = (page - 1) * page_size

    total = await db.fetchval(
        f"SELECT COUNT(*) FROM public.profiles p JOIN auth.users u ON u.id = p.id WHERE {where}",
        *params,
    )

    rows = await db.fetch(
        f"""
        SELECT
            p.id,
            p.full_name,
            p.company_name,
            p.phone,
            p.country,
            p.roles,
            p.account_status,
            p.created_at,
            u.email,
            EXTRACT(DAY FROM NOW() - p.created_at)::int AS pending_days,
            -- Buyer: count of submitted purchase requests
            (SELECT COUNT(*) FROM marketplace.purchase_requests pr
             WHERE pr.buyer_id = p.id AND pr.status = 'submitted') AS pending_requests,
            -- Seller: count of draft or pending_verification listings
            (SELECT COUNT(*) FROM marketplace.products mp
             WHERE mp.seller_id = p.id
               AND mp.status IN ('draft', 'pending_verification')
               AND mp.deleted_at IS NULL) AS pending_listings
        FROM public.profiles p
        JOIN auth.users u ON u.id = p.id
        WHERE {where}
        ORDER BY p.created_at ASC
        LIMIT ${idx} OFFSET ${idx+1}
        """,
        *params, page_size, offset,
    )

    items = []
    for r in rows:
        d = dict(r)
        d["overdue"] = (d.get("pending_days") or 0) >= PENDING_WARNING_DAYS
        items.append(d)

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, -(-total // page_size)),
    }

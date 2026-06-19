"""
Admin Activity Browser — Phase 10+

GET /admin/activity/logs      — paginated audit log with filters
GET /admin/activity/users     — user search for the picker
"""
from __future__ import annotations

import json
from datetime import date
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

from app.core.audit_export import audit_csv_response
from app.deps import AdminUser, DbConn

router = APIRouter(tags=["Admin — Activity"])

# Action category → SQL LIKE prefixes
_CATEGORY_PREFIXES: dict[str, list[str]] = {
    "auth":          ["auth."],
    "deal":          ["deal."],
    "payment":       ["payment.", "transaction."],
    "document":      ["document.", "invoice."],
    "kyc":           ["kyc."],
    "purchase":      ["purchase."],
    "auction":       ["auction."],
    "finance":       ["finance."],
    "marketplace":   ["product.", "exchange_rate."],
}


@router.get("/activity/logs", summary="Paginated audit log with filters")
async def list_activity_logs(
    db: DbConn,
    current_user: AdminUser,
    user_id: str | None = Query(None, description="Filter by actor user ID"),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    single_date: date | None = Query(None, alias="date", description="Shortcut: single day"),
    category: str | None = Query(None, description="auth|deal|payment|document|kyc|purchase|auction|finance|marketplace"),
    resource_type: str | None = Query(None),
    search: str | None = Query(None, description="Substring match on action name"),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    conditions: list[str] = []
    params: list[Any] = []

    def p(val: Any) -> str:
        params.append(val)
        return f"${len(params)}"

    if user_id:
        conditions.append(f"al.actor_id = {p(user_id)}")

    if single_date:
        conditions.append(f"al.created_at::date = {p(single_date)}")
    else:
        if date_from:
            conditions.append(f"al.created_at >= {p(date_from)}")
        if date_to:
            conditions.append(f"al.created_at < {p(date_to)} + INTERVAL '1 day'")

    if category and category in _CATEGORY_PREFIXES:
        prefixes = _CATEGORY_PREFIXES[category]
        like_clauses = " OR ".join(f"al.action LIKE {p(pfx + '%')}" for pfx in prefixes)
        conditions.append(f"({like_clauses})")

    if resource_type:
        conditions.append(f"al.resource_type = {p(resource_type)}")

    if search:
        conditions.append(f"al.action ILIKE {p('%' + search + '%')}")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    total: int = await db.fetchval(
        f"SELECT COUNT(*) FROM audit.logs al {where}",
        *params,
    )

    offset = (page - 1) * per_page
    rows = await db.fetch(
        f"""
        SELECT
            al.id,
            al.created_at,
            al.action,
            al.actor_id,
            COALESCE(p.full_name, au.email, al.actor_id) AS actor_name,
            au.email                                       AS actor_email,
            COALESCE(array_to_string(p.roles, ', '), '')   AS actor_role,
            al.resource_type,
            al.resource_id,
            al.old_state,
            al.new_state,
            al.metadata
        FROM audit.logs al
        LEFT JOIN public.profiles p  ON al.actor_id IS NOT NULL AND p.id  = al.actor_id::uuid
        LEFT JOIN auth.users     au  ON al.actor_id IS NOT NULL AND au.id = al.actor_id::uuid
        {where}
        ORDER BY al.created_at DESC
        LIMIT {per_page} OFFSET {offset}
        """,
        *params,
    )

    items = [
        {
            "id":           str(r["id"]),
            "timestamp":    r["created_at"].isoformat(),
            "action":       r["action"],
            "actor_id":     r["actor_id"],
            "actor_name":   r["actor_name"] or "",
            "actor_email":  r["actor_email"] or "",
            "actor_role":   r["actor_role"] or "",
            "resource_type": r["resource_type"] or "",
            "resource_id":  r["resource_id"] or "",
            "old_state":    json.dumps(r["old_state"]) if r["old_state"] is not None else None,
            "new_state":    json.dumps(r["new_state"]) if r["new_state"] is not None else None,
            "metadata":     json.dumps(r["metadata"])  if r["metadata"]  is not None else None,
        }
        for r in rows
    ]

    return {
        "total":    total,
        "page":     page,
        "per_page": per_page,
        "pages":    max(1, -(-total // per_page)),
        "items":    items,
    }


@router.get("/activity/users", summary="Search users for the activity picker")
async def search_activity_users(
    db: DbConn,
    current_user: AdminUser,
    q: str | None = Query(None, description="Name or email substring"),
    limit: int = Query(30, ge=1, le=100),
) -> list[dict]:
    if q:
        rows = await db.fetch(
            """
            SELECT p.id, p.full_name, u.email, p.roles
            FROM public.profiles p
            JOIN auth.users u ON u.id = p.id
            WHERE p.full_name ILIKE $1 OR u.email ILIKE $1
            ORDER BY p.full_name ASC
            LIMIT $2
            """,
            f"%{q}%", limit,
        )
    else:
        rows = await db.fetch(
            """
            SELECT p.id, p.full_name, u.email, p.roles
            FROM public.profiles p
            JOIN auth.users u ON u.id = p.id
            ORDER BY p.created_at DESC
            LIMIT $1
            """,
            limit,
        )

    return [
        {
            "id":        str(r["id"]),
            "full_name": r["full_name"] or "",
            "email":     r["email"] or "",
            "roles":     r["roles"] or [],
        }
        for r in rows
    ]


@router.get("/activity/export", summary="Export filtered activity as CSV")
async def export_activity(
    db: DbConn,
    current_user: AdminUser,
    user_id: str | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    single_date: date | None = Query(None, alias="date"),
    category: str | None = Query(None),
    resource_type: str | None = Query(None),
) -> StreamingResponse:
    # Build the same WHERE clause as list_activity_logs but via raw SQL for audit_csv_response
    # We reuse the paginated query approach directly here
    import csv
    import io
    from datetime import datetime as _dt
    from fastapi.responses import StreamingResponse as _SR

    conditions: list[str] = []
    params: list = []

    def p(val) -> str:
        params.append(val)
        return f"${len(params)}"

    if user_id:
        conditions.append(f"al.actor_id = {p(user_id)}")
    if single_date:
        conditions.append(f"al.created_at::date = {p(single_date)}")
    else:
        if date_from:
            conditions.append(f"al.created_at >= {p(date_from)}")
        if date_to:
            conditions.append(f"al.created_at < {p(date_to)} + INTERVAL '1 day'")
    if category and category in _CATEGORY_PREFIXES:
        prefixes = _CATEGORY_PREFIXES[category]
        like_clauses = " OR ".join(f"al.action LIKE {p(pfx + '%')}" for pfx in prefixes)
        conditions.append(f"({like_clauses})")
    if resource_type:
        conditions.append(f"al.resource_type = {p(resource_type)}")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    rows = await db.fetch(
        f"""
        SELECT
            al.created_at, al.action,
            COALESCE(p.full_name, au.email, al.actor_id) AS actor_name,
            au.email AS actor_email,
            COALESCE(array_to_string(p.roles, ', '), '') AS actor_role,
            al.resource_type, al.resource_id,
            al.old_state, al.new_state, al.metadata
        FROM audit.logs al
        LEFT JOIN public.profiles p  ON al.actor_id IS NOT NULL AND p.id  = al.actor_id::uuid
        LEFT JOIN auth.users     au  ON al.actor_id IS NOT NULL AND au.id = al.actor_id::uuid
        {where}
        ORDER BY al.created_at ASC
        """,
        *params,
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Timestamp (UTC)", "Action", "Actor Name", "Actor Email", "Actor Role",
        "Resource Type", "Resource ID", "Old State", "New State", "Metadata",
    ])
    for r in rows:
        ts = r["created_at"].strftime("%Y-%m-%d %H:%M:%S") if r["created_at"] else ""
        writer.writerow([ts, r["action"], r["actor_name"] or "", r["actor_email"] or "",
                         r["actor_role"] or "", r["resource_type"] or "", r["resource_id"] or "",
                         r["old_state"] or "", r["new_state"] or "", r["metadata"] or ""])

    buf.seek(0)
    date_str = _dt.utcnow().strftime("%Y%m%d")
    filename = f"activity_{date_str}.csv"
    return _SR(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

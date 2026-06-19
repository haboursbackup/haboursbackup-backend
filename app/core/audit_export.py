"""
Shared utility for exporting audit.logs entries as a CSV StreamingResponse.
Used by all admin activity-export endpoints.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from uuid import UUID

import asyncpg
from fastapi.responses import StreamingResponse


async def audit_csv_response(
    db: asyncpg.Connection,
    *,
    resource_id: str | None = None,
    deal_id: str | None = None,
    actor_id: str | None = None,
    resource_types: list[str] | None = None,
    filename_prefix: str = "activity",
) -> StreamingResponse:
    """
    Build a CSV StreamingResponse from audit.logs.

    Modes:
      - resource_id   → all events where resource_id = $1  (listing, PR, KYC)
      - deal_id       → all events for a deal: resource_id OR deal_id in any JSON column
      - actor_id      → all events where actor_id = $1     (per-user log)
      - resource_types → filter by resource_type IN (...)  (can combine with above)
    """
    conditions = []
    params: list = []

    if deal_id:
        params.append(str(deal_id))
        n = len(params)
        conditions.append(
            f"(al.resource_id = ${n}"
            f" OR al.metadata->>'deal_id' = ${n}"
            f" OR al.new_state->>'deal_id' = ${n}"
            f" OR al.old_state->>'deal_id' = ${n})"
        )

    if resource_id:
        params.append(str(resource_id))
        conditions.append(f"al.resource_id = ${len(params)}")

    if actor_id:
        params.append(str(actor_id))
        conditions.append(f"al.actor_id = ${len(params)}")

    if resource_types:
        params.append(resource_types)
        conditions.append(f"al.resource_type = ANY(${len(params)})")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    rows = await db.fetch(
        f"""
        SELECT
            al.created_at,
            al.action,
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
        ORDER BY al.created_at ASC
        LIMIT 50000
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
        writer.writerow([
            ts,
            r["action"],
            r["actor_name"] or "",
            r["actor_email"] or "",
            r["actor_role"] or "",
            r["resource_type"] or "",
            r["resource_id"] or "",
            r["old_state"] or "",
            r["new_state"] or "",
            r["metadata"] or "",
        ])

    buf.seek(0)
    date_str = datetime.utcnow().strftime("%Y%m%d")
    filename = f"{filename_prefix}_{date_str}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

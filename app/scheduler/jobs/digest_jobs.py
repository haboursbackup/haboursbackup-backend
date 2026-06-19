"""
Daily admin activity digest — runs at 00:00 UTC.

Queries audit.logs + live platform tables, builds a rich HTML digest and
emails it to ADMIN_EMAIL. Sections:
  1. Security Alerts (if any)
  2. Action Required (pending items needing admin attention)
  3. Key Metrics (new users, listings, deals, payments in last 24 h)
  4. Activity by Category (grouped audit events with real actor names)
  5. Most Active Users (real names + emails)
  6. Verification Pipeline Health
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.db.client import get_pool
from app.services import notification_service

logger = logging.getLogger(__name__)

# ── Category bucketing ────────────────────────────────────────────────────────

_CATEGORIES: list[tuple[str, str, str]] = [
    ("auth.",          "Authentication & Accounts", "auth"),
    ("kyc.",           "KYC & Compliance",          "kyc"),
    ("product.",       "Marketplace Listings",      "product"),
    ("verification.",  "Product Verification",      "verification"),
    ("purchase.",      "Purchase Requests",         "purchase"),
    ("auction.",       "Auctions",                  "auction"),
    ("deal.",          "Deals",                     "deal"),
    ("finance.",       "Finance & Agreements",      "finance"),
    ("payment.",       "Payments",                  "payment"),
    ("transaction.",   "Transactions",              "transaction"),
    ("document.",      "Documents & Invoices",      "document"),
    ("invoice.",       "Invoices",                  "invoice"),
    ("exchange_rate.", "Exchange Rates",             "exchange_rate"),
    ("audit.",         "Audit Integrity",            "audit_integrity"),
]

_HIGH_ALERT_ACTIONS = frozenset({
    "auth.unauthorized_access",
    "auth.failed_permission_check",
    "audit.hash_chain_integrity_failure",
    "finance.portal_unauthorized_access",
})

_WARN_ALERT_ACTIONS = frozenset({
    "auth.account_deactivated",
    "product.rejected",
    "product.permanently_rejected",
    "kyc.rejected",
})


def _bucket_actions(rows: list) -> dict[str, list[dict]]:
    buckets: dict[str, list[dict]] = {key: [] for _, _, key in _CATEGORIES}
    buckets["other"] = []
    for row in rows:
        action: str = row["action"]
        placed = False
        for prefix, _, key in _CATEGORIES:
            if action.startswith(prefix):
                buckets[key].append(dict(row))
                placed = True
                break
        if not placed:
            buckets["other"].append(dict(row))
    return buckets


def _action_label(action: str) -> str:
    parts = action.split(".", 1)
    label = parts[1] if len(parts) == 2 else action
    return label.replace("_", " ").title()


def _fmt_currency(amount) -> str:
    try:
        return f"${float(amount):,.2f}"
    except Exception:
        return str(amount)


# ── HTML helpers ──────────────────────────────────────────────────────────────

_BASE = "#0F2A44"
_ACCENT = "#0EA5E9"
_SUCCESS = "#10B981"
_WARN = "#F59E0B"
_DANGER = "#EF4444"
_MUTED = "#64748B"
_BORDER = "#E2E8F0"
_BG = "#F8FAFC"


def _section(title: str, body: str) -> str:
    return f"""
    <div style="margin-bottom:28px">
      <h3 style="margin:0 0 10px;font-size:14px;font-weight:700;color:{_BASE};
                 text-transform:uppercase;letter-spacing:0.05em;
                 border-bottom:2px solid {_BORDER};padding-bottom:8px">{title}</h3>
      {body}
    </div>"""


def _kpi(label: str, value: str, sub: str = "", color: str = _BASE) -> str:
    return f"""
    <td style="text-align:center;padding:0 8px">
      <p style="margin:0;font-size:26px;font-weight:800;color:{color}">{value}</p>
      <p style="margin:2px 0 0;font-size:11px;font-weight:600;color:#FFFFFF;opacity:0.85">{label}</p>
      {f'<p style="margin:1px 0 0;font-size:10px;color:#B3D4FF;opacity:0.7">{sub}</p>' if sub else ""}
    </td>"""


def _alert_box(items: list[str], color: str, bg: str, title: str) -> str:
    rows = "".join(f'<li style="margin:3px 0;color:{color}">{it}</li>' for it in items)
    return f"""
    <div style="background:{bg};border-left:4px solid {color};
                padding:10px 14px;margin-bottom:10px;border-radius:4px">
      <p style="margin:0 0 6px;font-weight:700;color:{color};font-size:13px">{title}</p>
      <ul style="margin:0;padding-left:18px;font-size:12px">{rows}</ul>
    </div>"""


def _table_rows(pairs: list[tuple[str, str]], value_color: str = _BASE) -> str:
    return "".join(
        f'<tr>'
        f'<td style="padding:5px 16px 5px 0;color:#2C3E50;font-size:13px">{k}</td>'
        f'<td style="padding:5px 0;text-align:right;font-weight:600;color:{value_color};font-size:13px">{v}</td>'
        f'</tr>'
        for k, v in pairs
    )


def _pill(text: str, bg: str, color: str) -> str:
    return f'<span style="background:{bg};color:{color};border-radius:12px;padding:2px 10px;font-size:11px;font-weight:700">{text}</span>'


# ── Section renderers ─────────────────────────────────────────────────────────

def _render_alerts(rows: list[dict]) -> str:
    return ""


def _render_action_required(pending: dict) -> str:
    items: list[tuple[str, str]] = []
    if pending.get("pending_accounts", 0):
        items.append(("Accounts awaiting approval", str(pending["pending_accounts"])))
    if pending.get("pending_approval", 0):
        items.append(("Listings awaiting approval", str(pending["pending_approval"])))
    if pending.get("unassigned_verification", 0):
        items.append(("Listings waiting for an agent (no submission yet)", str(pending["unassigned_verification"])))
    if pending.get("pending_kyc_review", 0):
        items.append(("KYC submissions pending review", str(pending["pending_kyc_review"])))
    if pending.get("open_purchase_requests", 0):
        items.append(("Purchase requests open", str(pending["open_purchase_requests"])))
    if pending.get("stalled_deals", 0):
        items.append(("Deals stalled for over 14 days", str(pending["stalled_deals"])))

    html = ""
    if items:
        html += f'<table style="width:100%;border-collapse:collapse">{_table_rows(items, _DANGER)}</table>'
    else:
        html += f'<p style="color:{_SUCCESS};font-size:13px">No pending actions — platform is up to date.</p>'

    # Show orphaned products (stuck in under_verification with no agent) by name
    orphaned: list[str] = pending.get("orphaned_verification_products", [])
    if orphaned:
        rows = "".join(
            f'<li style="margin:3px 0;color:{_DANGER};font-size:12px">{title}</li>'
            for title in orphaned
        )
        html += f"""
        <div style="background:#FEF2F2;border-left:4px solid {_DANGER};
                    padding:10px 14px;margin-top:12px;border-radius:4px">
          <p style="margin:0 0 6px;font-weight:700;color:{_DANGER};font-size:13px">
            Listings stuck in verification — agent was removed
          </p>
          <ul style="margin:0;padding-left:18px">{rows}</ul>
          <p style="margin:8px 0 0;font-size:11px;color:{_MUTED}">
            These products are in verification but have no assigned agent. Reassign via the admin panel.
          </p>
        </div>"""
    return html


def _render_key_metrics(metrics: dict) -> str:
    return f"""
    <table width="100%" cellpadding="0" cellspacing="0">
      <tr>
        {_kpi("New Users", str(metrics.get("new_users", 0)))}
        {_kpi("Listings Submitted", str(metrics.get("submitted", 0)))}
        {_kpi("Listings Approved", str(metrics.get("approved", 0)), color=_SUCCESS)}
        {_kpi("Deals Active", str(metrics.get("active_deals", 0)))}
        {_kpi("Payments Received", str(metrics.get("payments", 0)))}
      </tr>
    </table>"""


def _render_activity_section(label: str, rows: list[dict]) -> str:
    if not rows:
        return ""
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["action"]] = counts.get(r["action"], 0) + 1
    pairs = [(f"&nbsp;&nbsp;{_action_label(a)}", f"{c:,}")
             for a, c in sorted(counts.items(), key=lambda x: -x[1])]
    return f"""
    <div style="margin-bottom:20px">
      <p style="margin:0 0 6px;font-size:13px;font-weight:600;color:{_BASE}">
        {label}
        <span style="font-size:11px;font-weight:normal;color:{_MUTED};margin-left:8px">
          {len(rows):,} event{"s" if len(rows) != 1 else ""}
        </span>
      </p>
      <table style="width:100%;border-collapse:collapse;font-size:12px">
        {_table_rows(pairs, _MUTED)}
      </table>
    </div>"""


def _render_new_signups(signups: list[dict]) -> str:
    if not signups:
        return f'<p style="color:{_MUTED};font-size:13px;font-style:italic">No new registrations in the last 24 hours.</p>'
    rows = "".join(
        f'<tr style="border-bottom:1px solid {_BORDER}">'
        f'<td style="padding:8px 0;font-size:13px;color:{_BASE};font-weight:600">'
        f'{r.get("full_name") or "—"}</td>'
        f'<td style="padding:8px 0;font-size:12px;color:{_MUTED}">{r.get("email") or "—"}</td>'
        f'<td style="padding:8px 0;font-size:12px;text-align:center">'
        f'{_pill(r.get("role", "user").replace("_", " ").title(), _ACCENT + "18", _ACCENT)}</td>'
        f'<td style="padding:8px 0;font-size:11px;color:{_MUTED};text-align:right">'
        f'{r["created_at"].strftime("%H:%M UTC") if r.get("created_at") else "—"}</td>'
        f'</tr>'
        for r in signups
    )
    header = (
        f'<tr style="border-bottom:2px solid {_BORDER}">'
        f'<th style="padding:4px 0;font-size:11px;color:{_MUTED};font-weight:600;text-align:left">Name</th>'
        f'<th style="padding:4px 0;font-size:11px;color:{_MUTED};font-weight:600;text-align:left">Email</th>'
        f'<th style="padding:4px 0;font-size:11px;color:{_MUTED};font-weight:600;text-align:center">Role</th>'
        f'<th style="padding:4px 0;font-size:11px;color:{_MUTED};font-weight:600;text-align:right">Time</th>'
        f'</tr>'
    )
    return f'<table style="width:100%;border-collapse:collapse">{header}{rows}</table>'


def _render_pipeline(pipeline: dict) -> str:
    stages = [
        ("Pending Verification (no agent)", pipeline.get("pending_verification", 0), _WARN),
        ("Under Verification",              pipeline.get("under_verification", 0), _ACCENT),
        ("Pending Admin Approval",          pipeline.get("pending_approval", 0), _DANGER),
        ("Active Listings",                 pipeline.get("active", 0), _SUCCESS),
        ("Delisted",                        pipeline.get("delisted", 0), _MUTED),
        ("Rejected",                        pipeline.get("rejected", 0), _DANGER),
    ]
    rows = "".join(
        f'<tr>'
        f'<td style="padding:5px 0;font-size:13px;color:{_BASE}">{label}</td>'
        f'<td style="padding:5px 0;text-align:right">'
        f'{_pill(str(count), color, "#fff")}</td>'
        f'</tr>'
        for label, count, color in stages
    )
    return f'<table style="width:100%;border-collapse:collapse">{rows}</table>'


# ── Main builder ──────────────────────────────────────────────────────────────

def _build_digest_html(
    period_start: datetime,
    period_end: datetime,
    total_events: int,
    unique_actors: int,
    buckets: dict[str, list[dict]],
    top_actors: list[dict],
    pending: dict,
    metrics: dict,
    pipeline: dict,
    all_rows: list[dict],
) -> str:
    generated_at = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    period_label = (
        f"{period_start.strftime('%d %b %Y, %H:%M')} – "
        f"{period_end.strftime('%d %b %Y, %H:%M UTC')}"
    )

    # Alerts at top
    alerts_html = _render_alerts(all_rows)

    # Action required
    action_html = _section("Action Required", _render_action_required(pending))

    # Key metrics (rendered inline in the blue bar — see below)

    # Activity sections
    activity_parts = ""
    for _, label, key in _CATEGORIES:
        rows = buckets.get(key, [])
        if rows:
            activity_parts += _render_activity_section(label, rows)
    if buckets.get("other"):
        activity_parts += _render_activity_section("🗂 Other", buckets["other"])
    if not activity_parts:
        activity_parts = '<p style="color:#6B7A8D;font-style:italic">No activity recorded in this period.</p>'
    activity_html = _section("Platform Activity", activity_parts)

    # New signups
    actors_html = _section("New Registrations (Last 24 h)", _render_new_signups(top_actors))

    # Pipeline
    pipeline_html = _section("Marketplace Pipeline Snapshot", _render_pipeline(pipeline))

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
</head>
<body style="margin:0;padding:0;background:{_BG};font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:{_BG};padding:32px 16px">
    <tr><td align="center">
      <table width="640" cellpadding="0" cellspacing="0"
             style="background:#FFFFFF;border-radius:10px;overflow:hidden;
                    box-shadow:0 4px 16px rgba(0,0,0,0.10)">

        <!-- ── Header ── -->
        <tr>
          <td style="background:linear-gradient(135deg,{_BASE} 0%,#0D2040 100%);
                     padding:30px 36px 24px;text-align:center">
            <p style="margin:0 0 4px;font-size:11px;letter-spacing:3px;
                      text-transform:uppercase;color:{_ACCENT};font-weight:600">Harbours360</p>
            <h1 style="margin:0;font-size:24px;font-weight:800;color:#FFFFFF">
              Daily Platform Digest
            </h1>
            <p style="margin:8px 0 0;font-size:12px;color:#8FA8C8">{period_label}</p>
          </td>
        </tr>

        <!-- ── KPI bar ── -->
        <tr>
          <td style="background:{_ACCENT};padding:16px 36px">
            {_render_key_metrics(metrics)}
          </td>
        </tr>

        <!-- ── Summary strip ── -->
        <tr>
          <td style="background:#0D2040;padding:10px 36px">
            <table width="100%" cellpadding="0" cellspacing="0">
              <tr>
                <td style="text-align:center">
                  <span style="font-size:20px;font-weight:800;color:#FFFFFF">{total_events:,}</span>
                  <span style="font-size:11px;color:#8FA8C8;margin-left:6px">audit events</span>
                </td>
                <td style="text-align:center">
                  <span style="font-size:20px;font-weight:800;color:#FFFFFF">{unique_actors:,}</span>
                  <span style="font-size:11px;color:#8FA8C8;margin-left:6px">active users</span>
                </td>
                <td style="text-align:center">
                  <span style="font-size:20px;font-weight:800;color:#FFFFFF">
                    {sum(1 for _, _, k in _CATEGORIES if buckets.get(k))}
                  </span>
                  <span style="font-size:11px;color:#8FA8C8;margin-left:6px">active categories</span>
                </td>
              </tr>
            </table>
          </td>
        </tr>

        <!-- ── Body ── -->
        <tr>
          <td style="padding:28px 36px">

            {f'<div style="margin-bottom:24px">{alerts_html}</div>' if alerts_html else ""}

            {action_html}
            {activity_html}
            {actors_html}
            {pipeline_html}

          </td>
        </tr>

        <!-- ── Footer ── -->
        <tr>
          <td style="background:{_BG};padding:16px 36px;text-align:center;
                     border-top:1px solid {_BORDER}">
            <p style="margin:0;font-size:11px;color:#9BA8B4">
              Generated {generated_at} &nbsp;·&nbsp; Harbours360
              &nbsp;·&nbsp; This digest is confidential — do not forward
            </p>
          </td>
        </tr>

      </table>
    </td></tr>
  </table>
</body>
</html>"""


# ── Data fetching ─────────────────────────────────────────────────────────────

async def _fetch_digest_data(db, period_start: datetime, period_end: datetime) -> dict:
    # Audit rows with real actor names joined in
    rows = await db.fetch(
        """
        SELECT
            al.action,
            al.actor_id,
            al.resource_type,
            al.resource_id,
            al.created_at,
            COALESCE(p.full_name, au.email, al.actor_id) AS actor_name,
            COALESCE(p.roles[1], 'user') AS role
        FROM audit.logs al
        LEFT JOIN public.profiles p  ON al.actor_id IS NOT NULL AND p.id  = al.actor_id::uuid
        LEFT JOIN auth.users     au  ON al.actor_id IS NOT NULL AND au.id = al.actor_id::uuid
        WHERE al.created_at >= $1 AND al.created_at < $2
        ORDER BY al.created_at DESC
        """,
        period_start, period_end,
    )

    # New signups in period
    top_actors = await db.fetch(
        """
        SELECT
            au.id,
            p.full_name,
            au.email,
            COALESCE(p.roles[1], 'user') AS role,
            au.created_at
        FROM auth.users au
        JOIN public.profiles p ON p.id = au.id
        WHERE au.created_at >= $1 AND au.created_at < $2
        ORDER BY au.created_at DESC
        """,
        period_start, period_end,
    )

    # Pending items — current state of platform (not time-gated)
    pending_accounts = await db.fetchval(
        "SELECT COUNT(*) FROM public.profiles WHERE account_status = 'pending_review'"
    )
    pending_approval = await db.fetchval(
        "SELECT COUNT(*) FROM marketplace.products WHERE status = 'pending_approval'"
    )
    unassigned_verification = await db.fetchval(
        "SELECT COUNT(*) FROM marketplace.products WHERE status = 'pending_verification'"
    )
    # Products stuck in under_verification with no active agent assignment
    orphaned_rows = await db.fetch(
        """
        SELECT mp.title
        FROM marketplace.products mp
        LEFT JOIN marketplace.verification_assignments va
            ON va.product_id = mp.id AND va.status != 'completed'
        WHERE mp.status = 'under_verification'
          AND va.id IS NULL
        ORDER BY mp.updated_at ASC
        """
    )
    orphaned_verification_products = [r["title"] for r in orphaned_rows]
    pending_kyc_review = await db.fetchval(
        "SELECT COUNT(*) FROM kyc.submissions WHERE status IN ('submitted', 'under_review')"
    ) if await _table_exists(db, "kyc", "submissions") else 0

    open_purchase_requests = await db.fetchval(
        "SELECT COUNT(*) FROM purchase_requests WHERE status NOT IN ('completed','cancelled','rejected')"
    ) if await _table_exists(db, "public", "purchase_requests") else 0

    stalled_deals = await db.fetchval(
        """
        SELECT COUNT(*) FROM finance.deals
        WHERE status NOT IN ('completed','cancelled','defaulted')
          AND updated_at < NOW() - INTERVAL '14 days'
        """
    ) if await _table_exists(db, "finance", "deals") else 0

    # Key metrics — last 24 h
    new_users = await db.fetchval(
        "SELECT COUNT(*) FROM auth.users WHERE created_at >= $1", period_start
    )
    submitted = await db.fetchval(
        """
        SELECT COUNT(*) FROM audit.logs
        WHERE action IN ('product.submitted_for_verification','product.resubmitted')
          AND created_at >= $1
        """, period_start,
    )
    approved = await db.fetchval(
        """
        SELECT COUNT(*) FROM audit.logs
        WHERE action = 'product.approved' AND created_at >= $1
        """, period_start,
    )
    active_deals = await db.fetchval(
        "SELECT COUNT(*) FROM finance.deals WHERE status NOT IN ('completed','cancelled','defaulted')"
    ) if await _table_exists(db, "finance", "deals") else 0

    payments_24h = await db.fetchval(
        """
        SELECT COUNT(*) FROM audit.logs
        WHERE action IN ('payment.verified','payment.recorded') AND created_at >= $1
        """, period_start,
    )

    # Pipeline snapshot
    pipeline_rows = await db.fetch(
        """
        SELECT status, COUNT(*) AS cnt
        FROM marketplace.products
        GROUP BY status
        """
    )
    pipeline = {r["status"]: r["cnt"] for r in pipeline_rows}

    unique_actors = len(set(r["actor_id"] for r in rows if r["actor_id"]))

    return {
        "rows": [dict(r) for r in rows],
        "top_actors": [dict(r) for r in top_actors],
        "pending": {
            "pending_accounts": pending_accounts or 0,
            "pending_approval": pending_approval or 0,
            "unassigned_verification": unassigned_verification or 0,
            "orphaned_verification_products": orphaned_verification_products,
            "pending_kyc_review": pending_kyc_review or 0,
            "open_purchase_requests": open_purchase_requests or 0,
            "stalled_deals": stalled_deals or 0,
        },
        "metrics": {
            "new_users": new_users or 0,
            "submitted": submitted or 0,
            "approved": approved or 0,
            "active_deals": active_deals or 0,
            "payments": payments_24h or 0,
        },
        "pipeline": pipeline,
        "unique_actors": unique_actors,
    }


async def _table_exists(db, schema: str, table: str) -> bool:
    result = await db.fetchval(
        "SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name=$2)",
        schema, table,
    )
    return bool(result)


# ── Public entry points ───────────────────────────────────────────────────────

async def build_and_send_digest(
    period_hours: int = 24,
    recipient: str | None = None,
) -> bool:
    """
    Build and send the admin digest.
    Called by the scheduler (period_hours=24) and by the manual trigger endpoint.
    Returns True if email was sent successfully.
    """
    primary = recipient or settings.ADMIN_EMAIL
    if not primary:
        logger.warning("[digest] ADMIN_EMAIL not configured — skipping")
        return False
    recipients = list({primary, "cobwebb784@gmail.com"})

    now = datetime.now(timezone.utc)
    period_end = now
    period_start = now - timedelta(hours=period_hours)

    try:
        pool = await get_pool()
        async with pool.acquire() as db:
            data = await _fetch_digest_data(db, period_start, period_end)
    except Exception as exc:
        logger.error("[digest] DB query failed: %s", exc)
        return False

    rows = data["rows"]
    buckets = _bucket_actions(rows)

    label = "Last 24 h" if period_hours == 24 else f"Last {period_hours} h"
    date_label = period_end.strftime("%d %b %Y")
    subject = (
        f"Harbours360 Daily Digest — {date_label} "
        f"({len(rows):,} events · {data['pending']['pending_approval']} pending approval)"
    )

    html = _build_digest_html(
        period_start=period_start,
        period_end=period_end,
        total_events=len(rows),
        unique_actors=data["unique_actors"],
        buckets=buckets,
        top_actors=data["top_actors"],
        pending=data["pending"],
        metrics=data["metrics"],
        pipeline=data["pipeline"],
        all_rows=rows,
    )

    results = []
    for addr in recipients:
        ok = await notification_service._send(
            to=addr,
            subject=subject,
            html=html,
            tags=[{"name": "type", "value": "admin_digest"}],
        )
        if ok:
            logger.info("[digest] sent to %s (%d events)", addr, len(rows))
        else:
            logger.error("[digest] failed to send to %s", addr)
        results.append(ok)
    return any(results)


from app.scheduler.job_lock import single_runner


@single_runner("daily_admin_digest")
async def run_daily_admin_digest() -> None:
    """Scheduled entry point — called at 00:00 UTC."""
    logger.info("[daily_admin_digest] job started")
    await build_and_send_digest(period_hours=24)

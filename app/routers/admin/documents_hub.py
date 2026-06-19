"""
Admin Documents Hub — unified view across every document table.

Brings together:
  finance.deal_documents      → deal_document
  finance.deal_invoices       → deal_invoice
  kyc.documents               → kyc_document
  finance.schedule_payment_files → payment_evidence

GET /admin/documents                        — paginated list with filters
GET /admin/documents/{doc_type}/{doc_id}/download  — fresh signed URL on demand
GET /admin/documents/deal/{deal_id}         — all docs related to one deal
    (includes deal docs + invoices + payment evidence + buyer's KYC docs)
"""
from __future__ import annotations

import io
import logging
from datetime import date
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.deps import AdminUser, DbConn
from app.services.auth_service import get_supabase_admin_client

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Admin — Documents Hub"])

# ── Bucket map ────────────────────────────────────────────────────────────────
_BUCKET: dict[str, str] = {
    "deal_document":    "deal-documents",
    "deal_invoice":     "deal-invoices",
    "kyc_document":     "kyc-documents",
    "payment_evidence": "payment-evidence",
}

_SIGNED_URL_TTL = 3600  # 1 hour

_DOC_TYPES = {"deal_document", "deal_invoice", "kyc_document", "payment_evidence"}

# ── CTE that unifies all document tables ─────────────────────────────────────

_UNION_CTE = """
WITH all_docs AS (

  SELECT
    'deal_document'::text               AS doc_type,
    dd.id::text                         AS id,
    dd.file_name,
    dd.document_type                    AS doc_category,
    dd.description,
    dd.file_size_bytes,
    dd.mime_type,
    NULL::text                          AS status,
    dd.uploaded_at                      AS created_at,
    'deal'::text                        AS entity_type,
    dd.deal_id::text                    AS entity_id,
    d.deal_ref                          AS entity_ref,
    dd.file_path                        AS storage_path,
    p.full_name                         AS uploader_name,
    u.email                             AS uploader_email
  FROM finance.deal_documents dd
  JOIN finance.deals d          ON d.id = dd.deal_id
  LEFT JOIN public.profiles p   ON p.id = dd.uploaded_by
  LEFT JOIN auth.users u        ON u.id = dd.uploaded_by
  WHERE dd.is_deleted = FALSE

  UNION ALL

  SELECT
    'deal_invoice'::text,
    di.id::text,
    COALESCE(di.invoice_ref, 'invoice') || '.pdf',
    di.invoice_type,
    NULL,
    NULL,
    'application/pdf',
    di.status,
    di.created_at,
    'deal'::text,
    di.deal_id::text,
    d.deal_ref,
    di.pdf_path,
    p.full_name,
    u.email
  FROM finance.deal_invoices di
  JOIN finance.deals d          ON d.id = di.deal_id
  LEFT JOIN public.profiles p   ON p.id = di.generated_by
  LEFT JOIN auth.users u        ON u.id = di.generated_by

  UNION ALL

  SELECT
    'kyc_document'::text,
    kd.id::text,
    COALESCE(kd.original_name, 'kyc_document'),
    COALESCE(dt.name, 'kyc'),
    NULL,
    kd.file_size_bytes,
    kd.mime_type,
    NULL,
    kd.uploaded_at,
    'kyc_submission'::text,
    kd.submission_id::text,
    NULL,
    kd.storage_path,
    p.full_name,
    u.email
  FROM kyc.documents kd
  LEFT JOIN kyc.document_types dt ON dt.id = kd.document_type_id
  LEFT JOIN public.profiles p     ON p.id  = kd.buyer_id
  LEFT JOIN auth.users u          ON u.id  = kd.buyer_id
  WHERE kd.deleted_at IS NULL

  UNION ALL

  SELECT
    'payment_evidence'::text,
    spf.id::text,
    spf.file_name,
    'payment_evidence',
    NULL,
    spf.file_size_bytes,
    spf.mime_type,
    NULL,
    spf.uploaded_at,
    'deal'::text,
    spf.deal_id::text,
    d.deal_ref,
    spf.file_path,
    p.full_name,
    u.email
  FROM finance.schedule_payment_files spf
  JOIN finance.deals d          ON d.id = spf.deal_id
  LEFT JOIN public.profiles p   ON p.id = spf.uploaded_by
  LEFT JOIN auth.users u        ON u.id = spf.uploaded_by

)
"""


def _row_to_dict(r: Any) -> dict:
    return {
        "doc_type":      r["doc_type"],
        "id":            r["id"],
        "file_name":     r["file_name"] or "",
        "doc_category":  r["doc_category"] or "",
        "description":   r["description"],
        "file_size_bytes": r["file_size_bytes"],
        "mime_type":     r["mime_type"] or "",
        "status":        r["status"],
        "created_at":    r["created_at"].isoformat() if r["created_at"] else None,
        "entity_type":   r["entity_type"] or "",
        "entity_id":     r["entity_id"] or "",
        "entity_ref":    r["entity_ref"],
        "uploader_name": r["uploader_name"] or "",
        "uploader_email": r["uploader_email"] or "",
    }


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("/documents", summary="Unified admin document hub")
async def list_all_documents(
    db: DbConn,
    current_user: AdminUser,
    doc_type: str | None = Query(None, description="deal_document|deal_invoice|kyc_document|payment_evidence"),
    entity_id: str | None = Query(None, description="Filter by deal_id or submission_id"),
    search: str | None = Query(None, description="Filename substring"),
    single_date: date | None = Query(None, alias="date"),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    uploader_id: str | None = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    conditions: list[str] = []
    params: list[Any] = []

    def p(val: Any) -> str:
        params.append(val)
        return f"${len(params)}"

    if doc_type and doc_type in _DOC_TYPES:
        conditions.append(f"doc_type = {p(doc_type)}")
    if entity_id:
        conditions.append(f"entity_id = {p(entity_id)}")
    if search:
        conditions.append(f"file_name ILIKE {p('%' + search + '%')}")
    if single_date:
        conditions.append(f"created_at::date = {p(single_date)}")
    else:
        if date_from:
            conditions.append(f"created_at >= {p(date_from)}")
        if date_to:
            conditions.append(f"created_at < {p(date_to)} + INTERVAL '1 day'")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    total: int = await db.fetchval(
        f"{_UNION_CTE} SELECT COUNT(*) FROM all_docs {where}",
        *params,
    )

    offset = (page - 1) * per_page
    rows = await db.fetch(
        f"""
        {_UNION_CTE}
        SELECT * FROM all_docs
        {where}
        ORDER BY created_at DESC
        LIMIT {per_page} OFFSET {offset}
        """,
        *params,
    )

    return {
        "total":    total,
        "page":     page,
        "per_page": per_page,
        "pages":    max(1, -(-total // per_page)),
        "items":    [_row_to_dict(r) for r in rows],
    }


@router.get(
    "/documents/deal/{deal_id}",
    summary="All documents related to a deal (docs + invoices + evidence + buyer KYC)",
)
async def get_deal_all_documents(
    deal_id: UUID,
    db: DbConn,
    current_user: AdminUser,
) -> dict[str, Any]:
    """
    Returns every document touching a deal:
    - Deal uploaded documents
    - Deal invoices
    - Payment evidence files
    - Buyer's KYC documents (from their active/approved submission)
    - If the deal was created from a purchase request, that PR's context is noted
    """
    # Verify deal exists and get buyer_id + PR linkage
    deal = await db.fetchrow(
        """
        SELECT d.id, d.deal_ref, d.buyer_id, d.purchase_request_id,
               p.full_name AS buyer_name, u.email AS buyer_email
        FROM finance.deals d
        LEFT JOIN public.profiles p ON p.id = d.buyer_id
        LEFT JOIN auth.users u      ON u.id = d.buyer_id
        WHERE d.id = $1
        """,
        deal_id,
    )
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found.")

    # 1. Deal documents
    deal_docs = await db.fetch(
        """
        SELECT dd.*, p.full_name AS uploader_name, u.email AS uploader_email
        FROM finance.deal_documents dd
        LEFT JOIN public.profiles p ON p.id = dd.uploaded_by
        LEFT JOIN auth.users u      ON u.id = dd.uploaded_by
        WHERE dd.deal_id = $1 AND dd.is_deleted = FALSE
        ORDER BY dd.uploaded_at DESC
        """,
        deal_id,
    )

    # 2. Invoices
    invoices = await db.fetch(
        """
        SELECT di.*, p.full_name AS generated_by_name, u.email AS generated_by_email
        FROM finance.deal_invoices di
        LEFT JOIN public.profiles p ON p.id = di.generated_by
        LEFT JOIN auth.users u      ON u.id = di.generated_by
        WHERE di.deal_id = $1
        ORDER BY di.created_at DESC
        """,
        deal_id,
    )

    # 3. Payment evidence
    evidence = await db.fetch(
        """
        SELECT spf.*, p.full_name AS uploader_name, u.email AS uploader_email,
               spi.label AS schedule_item_label, spi.installment_number
        FROM finance.schedule_payment_files spf
        JOIN finance.schedule_payment_records spr ON spr.id = spf.payment_record_id
        JOIN finance.payment_schedule_items spi   ON spi.id = spr.schedule_item_id
        LEFT JOIN public.profiles p ON p.id = spf.uploaded_by
        LEFT JOIN auth.users u      ON u.id = spf.uploaded_by
        WHERE spf.deal_id = $1
        ORDER BY spf.uploaded_at DESC
        """,
        deal_id,
    )

    # 4. Buyer's KYC documents (most recent submission)
    kyc_docs = await db.fetch(
        """
        SELECT kd.id, kd.original_name AS file_name, kd.file_size_bytes,
               kd.mime_type, kd.uploaded_at, kd.storage_path,
               kd.submission_id,
               dt.name AS document_type_name,
               ks.status AS submission_status, ks.cycle_number
        FROM kyc.documents kd
        JOIN kyc.submissions ks     ON ks.id = kd.submission_id
        LEFT JOIN kyc.document_types dt ON dt.id = kd.document_type_id
        WHERE kd.buyer_id = $1
          AND kd.deleted_at IS NULL
        ORDER BY kd.uploaded_at DESC
        """,
        deal["buyer_id"],
    )

    # 5. PR context (if applicable)
    pr_context = None
    if deal["purchase_request_id"]:
        pr = await db.fetchrow(
            """
            SELECT pr.id, pr.status, pr.request_type, pr.description,
                   pr.budget_min, pr.budget_max, pr.currency, pr.created_at
            FROM marketplace.purchase_requests pr
            WHERE pr.id = $1
            """,
            deal["purchase_request_id"],
        )
        if pr:
            pr_context = dict(pr)

    return {
        "deal": {
            "id":                  str(deal["id"]),
            "deal_ref":            deal["deal_ref"],
            "buyer_name":          deal["buyer_name"] or "",
            "buyer_email":         deal["buyer_email"] or "",
            "purchase_request_id": str(deal["purchase_request_id"]) if deal["purchase_request_id"] else None,
        },
        "purchase_request": pr_context,
        "deal_documents": [
            {
                "id":            str(r["id"]),
                "file_name":     r["file_name"],
                "document_type": r["document_type"],
                "description":   r["description"],
                "file_size_bytes": r["file_size_bytes"],
                "mime_type":     r["mime_type"],
                "uploaded_at":   r["uploaded_at"].isoformat() if r["uploaded_at"] else None,
                "uploader_name": r["uploader_name"] or "",
                "uploader_email": r["uploader_email"] or "",
                "is_visible_to_buyer":  r["is_visible_to_buyer"],
                "is_visible_to_seller": r["is_visible_to_seller"],
            }
            for r in deal_docs
        ],
        "invoices": [
            {
                "id":            str(r["id"]),
                "invoice_ref":   r["invoice_ref"],
                "invoice_type":  r["invoice_type"],
                "status":        r["status"],
                "amount":        str(r["amount"]) if r["amount"] else None,
                "currency":      r["currency"],
                "created_at":    r["created_at"].isoformat() if r["created_at"] else None,
                "has_pdf":       bool(r["pdf_path"]),
                "generated_by_name":  r["generated_by_name"] or "",
                "generated_by_email": r["generated_by_email"] or "",
            }
            for r in invoices
        ],
        "payment_evidence": [
            {
                "id":            str(r["id"]),
                "file_name":     r["file_name"],
                "file_size_bytes": r["file_size_bytes"],
                "mime_type":     r["mime_type"],
                "uploaded_at":   r["uploaded_at"].isoformat() if r["uploaded_at"] else None,
                "uploader_name": r["uploader_name"] or "",
                "uploader_email": r["uploader_email"] or "",
                "schedule_item_label": r["schedule_item_label"],
                "installment_number":  r["installment_number"],
            }
            for r in evidence
        ],
        "buyer_kyc_documents": [
            {
                "id":                 str(r["id"]),
                "file_name":          r["file_name"] or "",
                "document_type_name": r["document_type_name"] or "",
                "file_size_bytes":    r["file_size_bytes"],
                "mime_type":          r["mime_type"],
                "uploaded_at":        r["uploaded_at"].isoformat() if r["uploaded_at"] else None,
                "submission_id":      str(r["submission_id"]),
                "submission_status":  r["submission_status"],
                "kyc_cycle":          r["cycle_number"],
            }
            for r in kyc_docs
        ],
    }


def _mime_from_name(file_name: str, db_mime: str | None = None) -> str:
    if db_mime and db_mime != "application/octet-stream":
        return db_mime
    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
    return {
        "pdf":  "application/pdf",
        "jpg":  "image/jpeg", "jpeg": "image/jpeg",
        "png":  "image/png",  "webp": "image/webp",
        "doc":  "application/msword",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xls":  "application/vnd.ms-excel",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }.get(ext, "application/octet-stream")


@router.get(
    "/documents/{doc_type}/{doc_id}/download",
    summary="Stream document bytes directly (forces browser download)",
)
async def get_document_download_url(
    doc_type: str,
    doc_id: UUID,
    db: DbConn,
    current_user: AdminUser,
) -> StreamingResponse:
    if doc_type not in _DOC_TYPES:
        raise HTTPException(status_code=400, detail=f"Unknown doc_type '{doc_type}'.")

    bucket = _BUCKET[doc_type]

    # Resolve storage path, file name, and mime type from the appropriate table
    if doc_type == "deal_document":
        row = await db.fetchrow(
            "SELECT file_path, file_name, mime_type FROM finance.deal_documents WHERE id = $1 AND is_deleted = FALSE",
            doc_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Document not found.")
        storage_path = row["file_path"]
        file_name    = row["file_name"]
        mime_type    = _mime_from_name(file_name, row.get("mime_type"))

    elif doc_type == "deal_invoice":
        row = await db.fetchrow(
            "SELECT pdf_path, invoice_ref FROM finance.deal_invoices WHERE id = $1",
            doc_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        if not row["pdf_path"]:
            raise HTTPException(status_code=404, detail="Invoice PDF not yet generated.")
        storage_path = row["pdf_path"]
        file_name    = f"{row['invoice_ref']}.pdf"
        mime_type    = "application/pdf"

    elif doc_type == "kyc_document":
        row = await db.fetchrow(
            "SELECT storage_path, original_name, mime_type FROM kyc.documents WHERE id = $1 AND deleted_at IS NULL",
            doc_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="KYC document not found.")
        storage_path = row["storage_path"]
        file_name    = row["original_name"] or "kyc_document"
        mime_type    = _mime_from_name(file_name, row.get("mime_type"))

    else:  # payment_evidence
        row = await db.fetchrow(
            "SELECT file_path, file_name, mime_type FROM finance.schedule_payment_files WHERE id = $1",
            doc_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Evidence file not found.")
        storage_path = row["file_path"]
        file_name    = row["file_name"]
        mime_type    = _mime_from_name(file_name, row.get("mime_type"))

    file_bytes: bytes | None = None
    last_error: str = ""

    try:
        supabase = await get_supabase_admin_client()
        try:
            file_bytes = await supabase.storage.from_(bucket).download(storage_path)
        except Exception as primary_exc:
            last_error = str(primary_exc)
            logger.warning(
                "Direct download failed bucket=%s path=%s: %s",
                bucket, storage_path, primary_exc,
            )
            try:
                result = await supabase.storage.from_(bucket).create_signed_url(storage_path, 120)
                signed_url = (
                    result.get("signedURL")
                    or result.get("signed_url")
                    or result.get("signedUrl", "")
                )
                if signed_url:
                    import httpx
                    async with httpx.AsyncClient(follow_redirects=True) as client:
                        resp = await client.get(signed_url, timeout=30.0)
                        resp.raise_for_status()
                        file_bytes = resp.content
            except Exception as fallback_exc:
                last_error = f"direct={primary_exc}; signed_url={fallback_exc}"
                logger.error(
                    "Fallback download also failed bucket=%s path=%s: %s",
                    bucket, storage_path, fallback_exc,
                )
    except Exception as exc:
        last_error = str(exc)
        logger.error("Doc download failed bucket=%s path=%s: %s", bucket, storage_path, exc)

    if not file_bytes:
        raise HTTPException(status_code=502, detail=f"Could not retrieve document: {last_error}")

    safe_name = file_name.replace('"', '')
    return StreamingResponse(
        io.BytesIO(file_bytes),
        media_type=mime_type,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "Content-Length": str(len(file_bytes)),
        },
    )

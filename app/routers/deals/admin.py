"""
Phase 5 — Admin deal management endpoints.

GET    /deals                              — list all deals (filters: status, buyer_id, deal_type, page, page_size)
POST   /deals                              — create deal
GET    /deals/{deal_id}                    — deal detail
PATCH  /deals/{deal_id}                    — update terms (draft only)
POST   /deals/{deal_id}/second-approve     — second admin approval
POST   /deals/{deal_id}/send-offer         — send offer to buyer
POST   /deals/{deal_id}/cancel             — cancel deal
POST   /deals/{deal_id}/record-payment     — record offline payment (multipart)
POST   /deals/{deal_id}/send-reminder      — manually trigger notification to buyer
GET    /deals/{deal_id}/schedule           — installment schedule
"""
from __future__ import annotations

import json
from uuid import UUID

from fastapi import APIRouter, Body, File, Form, Query, UploadFile, status
from fastapi.responses import StreamingResponse

from app.core.audit_export import audit_csv_response
from app.deps import AdminUser, AnyAdmin, DbConn
from app.schemas.deals import (
    CancelDealRequest,
    DealPaymentResponse,
    DealResponse,
    DealUpdate,
    InstallmentScheduleResponse,
    RecordPaymentRequest,
    SecondApproveRequest,
    SendOfferRequest,
    SendReminderRequest,
)
from app.services import deal_service

router = APIRouter(tags=["Deals — Admin"])


@router.get(
    "/{deal_id}",
    response_model=DealResponse,
    summary="Get deal detail",
)
async def get_deal(
    deal_id: UUID,
    db: DbConn,
    current_user: AnyAdmin,
):
    return await deal_service.get_deal(db, deal_id, current_user)


@router.patch(
    "/{deal_id}",
    response_model=DealResponse,
    summary="Update deal terms (draft only)",
)
async def update_deal_terms(
    deal_id: UUID,
    db: DbConn,
    current_user: AdminUser,
    payload: DealUpdate,
):
    return await deal_service.update_deal_terms(db, deal_id, payload, current_user)


@router.post(
    "/{deal_id}/second-approve",
    response_model=DealResponse,
    summary="Second admin approval for high-value deals",
)
async def second_approve_deal(
    deal_id: UUID,
    db: DbConn,
    current_user: AdminUser,
    payload: SecondApproveRequest,
):
    return await deal_service.second_approve_deal(db, deal_id, payload.notes, current_user)


@router.post(
    "/{deal_id}/send-offer",
    response_model=DealResponse,
    summary="Send deal offer to buyer",
)
async def send_deal_offer(
    deal_id: UUID,
    db: DbConn,
    current_user: AdminUser,
    payload: SendOfferRequest = SendOfferRequest(),
):
    return await deal_service.send_deal_offer(db, deal_id, current_user)


@router.post(
    "/{deal_id}/cancel",
    response_model=DealResponse,
    summary="Cancel a deal",
)
async def cancel_deal(
    deal_id: UUID,
    db: DbConn,
    current_user: AdminUser,
    payload: CancelDealRequest,
):
    return await deal_service.cancel_deal(db, deal_id, payload.reason, current_user)


@router.post(
    "/{deal_id}/record-payment",
    response_model=DealPaymentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record an offline payment (multipart: JSON + optional proof file)",
)
async def record_payment(
    deal_id: UUID,
    db: DbConn,
    current_user: AnyAdmin,
    payload_json: str = Form(..., alias="payload", description="JSON body: RecordPaymentRequest"),
    proof_file: UploadFile | None = File(default=None),
):
    """
    Multipart endpoint accepting a JSON `payload` field (Pydantic-validated)
    and an optional `proof_file`. The Form/multipart shape is required by
    browsers that can only POST file uploads as multipart, but the embedded
    JSON is parsed and validated via Pydantic so injection of unknown fields
    is rejected (model_config extra='forbid').
    """
    try:
        data = json.loads(payload_json)
    except json.JSONDecodeError as exc:
        from fastapi import HTTPException
        raise HTTPException(
            status_code=400,
            detail=f"`payload` must be valid JSON: {exc.msg}",
        )
    payload = RecordPaymentRequest(**data)
    return await deal_service.record_payment(db, deal_id, payload, proof_file, current_user)


@router.post(
    "/{deal_id}/record-payment-json",
    response_model=DealPaymentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record an offline payment with JSON body (no file upload)",
)
async def record_payment_json(
    deal_id: UUID,
    db: DbConn,
    current_user: AnyAdmin,
    payload: RecordPaymentRequest,
):
    """
    H6: pure-JSON variant for callers that don't upload proof files at the
    same time. Identical authorization + validation as the multipart route,
    but the body is documented in OpenAPI and Swagger-validated.
    """
    return await deal_service.record_payment(db, deal_id, payload, None, current_user)


@router.post(
    "/{deal_id}/send-reminder",
    summary="Manually send a payment reminder to the buyer",
)
async def send_manual_reminder(
    deal_id: UUID,
    db: DbConn,
    current_user: AnyAdmin,
    payload: SendReminderRequest,
):
    return await deal_service.send_manual_reminder(
        db, deal_id, payload.message_type, payload.custom_message, current_user
    )


@router.get(
    "/{deal_id}/schedule",
    response_model=InstallmentScheduleResponse,
    summary="Get installment schedule for a financing deal",
)
async def get_installment_schedule(
    deal_id: UUID,
    db: DbConn,
    current_user: AnyAdmin,
):
    return await deal_service.get_installment_schedule(db, deal_id, current_user)


@router.get(
    "/{deal_id}/activity/export",
    summary="Export deal audit trail as CSV",
)
async def export_deal_activity(
    deal_id: UUID,
    db: DbConn,
    current_user: AnyAdmin,
) -> StreamingResponse:
    return await audit_csv_response(
        db,
        deal_id=str(deal_id),
        filename_prefix=f"deal_{deal_id}",
    )

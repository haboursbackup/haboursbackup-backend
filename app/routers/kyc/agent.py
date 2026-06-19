"""
KYC -- Buyer Agent endpoints.

GET    /kyc/agent/queue                                  -- list my assigned submissions
GET    /kyc/agent/submissions/{id}                       -- full submission detail
PATCH  /kyc/agent/submissions/{id}/assignment            -- update assignment status (in_review)
POST   /kyc/agent/submissions/{id}/review                -- submit assessment
POST   /kyc/agent/submissions/{id}/calls                 -- initiate a voice verification call
GET    /kyc/agent/submissions/{id}/calls                 -- list calls for a submission
PATCH  /kyc/agent/calls/{call_id}/notes                  -- save notes after a call
"""
from __future__ import annotations

import io
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.deps import DbConn, KycAgentOrAdmin
from app.schemas.kyc import (
    KycAgentReviewRequest,
    KycAssignmentResponse,
    KycReviewResponse,
    KycSubmissionResponse,
    PaginatedKycSubmissionsResponse,
    UpdateKycAssignmentRequest,
)
from app.services.kyc_service import (
    get_submission_detail,
    get_submission_verifications,
    list_agent_assignments,
    stream_kyc_document,
    submit_agent_review,
    update_agent_assignment,
)

router = APIRouter(tags=["KYC -- Agent"])


@router.get(
    "/agent/queue",
    response_model=PaginatedKycSubmissionsResponse,
    summary="My assigned KYC queue",
    description="Lists all KYC submissions assigned to the current agent, newest first.",
)
async def my_queue(
    db: DbConn,
    current_user: KycAgentOrAdmin,
    page:       int = Query(default=1, ge=1),
    page_size:  int = Query(default=20, ge=1, le=100),
):
    from uuid import UUID as _UUID
    return await list_agent_assignments(
        db,
        agent_id=_UUID(str(current_user["id"])),
        page=page,
        page_size=page_size,
    )


@router.get(
    "/agent/submissions/{submission_id}",
    response_model=KycSubmissionResponse,
    summary="View submission detail",
    description="Full view of a KYC submission including documents, reviews, and assignment.",
)
async def submission_detail(
    submission_id: UUID,
    db: DbConn,
    current_user: KycAgentOrAdmin,
):
    return await get_submission_detail(db, submission_id, current_user)


@router.patch(
    "/agent/submissions/{submission_id}/assignment",
    response_model=KycAssignmentResponse,
    summary="Update assignment status",
    description="Agent marks their assignment as 'in_review' once they begin reviewing.",
)
async def update_assignment(
    submission_id: UUID,
    payload: UpdateKycAssignmentRequest,
    db: DbConn,
    current_user: KycAgentOrAdmin,
):
    return await update_agent_assignment(db, submission_id, payload, current_user)


@router.post(
    "/agent/submissions/{submission_id}/review",
    response_model=KycReviewResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Submit KYC assessment",
    description=(
        "Agent submits their structured assessment including risk score, PEP flag, "
        "sanctions flag, and recommendation. "
        "Agents cannot recommend 'approve' -- only admin can grant final approval. "
        "If is_pep or sanctions_match is True, risk_score is forced to 'high' "
        "and recommendation is restricted to reject/requires_resubmission."
    ),
)
async def submit_review(
    submission_id: UUID,
    payload: KycAgentReviewRequest,
    db: DbConn,
    current_user: KycAgentOrAdmin,
):
    return await submit_agent_review(db, submission_id, payload, current_user)


@router.get(
    "/agent/submissions/{submission_id}/verifications",
    summary="Get per-document verification records for a submission",
)
async def get_verifications(
    submission_id: UUID,
    db: DbConn,
    current_user: KycAgentOrAdmin,
) -> list:
    return await get_submission_verifications(db, submission_id, current_user)


@router.get(
    "/agent/documents/{document_id}/stream",
    summary="Stream a KYC document inline (for in-browser display)",
)
async def stream_document(
    document_id: UUID,
    db: DbConn,
    current_user: KycAgentOrAdmin,
):
    file_bytes, mime_type = await stream_kyc_document(db, document_id, current_user)
    return StreamingResponse(
        io.BytesIO(file_bytes),
        media_type=mime_type,
        headers={"Content-Disposition": "inline"},
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Voice Verification Calls
# ═══════════════════════════════════════════════════════════════════════════════

class InitiateCallRequest(BaseModel):
    """
    C2: Empty body. The buyer's phone is loaded server-side from
    profiles.phone of the submission owner. Agents may not specify the
    phone number — that would allow collusion via an arbitrary co-conspirator
    number being dialled as if it were the buyer.
    """
    model_config = {"extra": "forbid"}


class CallNotesRequest(BaseModel):
    call_outcome: Literal[
        "identity_confirmed",
        "identity_not_confirmed",
        "additional_info_gathered",
        "callback_requested",
        "suspicious",
    ]
    call_notes: str | None = Field(None, max_length=2000)


@router.post(
    "/agent/submissions/{submission_id}/calls",
    status_code=status.HTTP_201_CREATED,
    summary="Initiate a voice verification call to the buyer",
    description=(
        "Twilio calls the agent first. When the agent picks up, Twilio bridges "
        "to the buyer — the buyer sees the platform number, not the agent's personal phone. "
        "The call is automatically recorded (consent notice plays first)."
    ),
    tags=["KYC -- Agent"],
)
async def initiate_call(
    submission_id: UUID,
    body: InitiateCallRequest,
    db: DbConn,
    current_user: KycAgentOrAdmin,
):
    from app.services.at_voice_service import initiate_verification_call

    agent_phone = current_user.get("phone")
    if not agent_phone:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your profile has no phone number. Add one in your account settings before making calls.",
        )

    # C2: server-side resolution of the buyer's phone from their profile.
    # The agent does not — and cannot — supply the number. The phone must also
    # have been verified via the SMS OTP flow before a verification call may
    # be placed, otherwise the call could be aimed at an unverified number.
    row = await db.fetchrow(
        """
        SELECT s.buyer_id, p.phone, p.phone_verified
        FROM kyc.submissions s
        LEFT JOIN public.profiles p ON p.id = s.buyer_id
        WHERE s.id = $1
        """,
        submission_id,
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Submission not found.")
    if not row["phone"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Buyer profile has no phone number on file. Ask the buyer to add it before attempting a verification call.",
        )
    if not row["phone_verified"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Buyer's phone number has not been verified via SMS OTP. Ask the buyer to complete phone verification first.",
        )

    from app.services.at_voice_service import _normalize_phone
    if _normalize_phone(agent_phone) == _normalize_phone(row["phone"]):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Agent and buyer have the same phone number. The agent must use a different phone number in their profile.",
        )

    return await initiate_verification_call(
        db=db,
        submission_id=submission_id,
        agent_id=UUID(str(current_user["id"])),
        buyer_id=row["buyer_id"],
        agent_phone=agent_phone,
        buyer_phone=row["phone"],
    )


@router.get(
    "/agent/submissions/{submission_id}/calls",
    summary="List all verification calls for a submission",
    tags=["KYC -- Agent"],
)
async def list_calls(
    submission_id: UUID,
    db: DbConn,
    current_user: KycAgentOrAdmin,
) -> list:
    rows = await db.fetch(
        """
        SELECT
            id, submission_id, agent_id, buyer_id,
            twilio_call_sid, from_number, to_number,
            status, duration_seconds,
            recording_url, recording_duration,
            call_outcome, call_notes,
            started_at, ended_at, created_at
        FROM kyc.verification_calls
        WHERE submission_id = $1
        ORDER BY created_at DESC
        """,
        submission_id,
    )
    return [dict(r) for r in rows]


@router.patch(
    "/agent/calls/{call_id}/notes",
    summary="Save outcome and notes after a verification call",
    description="Call must belong to the requesting agent. Allowed once the call has ended.",
    tags=["KYC -- Agent"],
)
async def save_notes(
    call_id: UUID,
    body: CallNotesRequest,
    db: DbConn,
    current_user: KycAgentOrAdmin,
):
    from app.services.at_voice_service import save_call_notes

    await save_call_notes(
        db=db,
        call_id=call_id,
        agent_id=UUID(str(current_user["id"])),
        call_outcome=body.call_outcome,
        call_notes=body.call_notes,
    )
    return {"detail": "Call notes saved."}


@router.post(
    "/agent/calls/{call_id}/end",
    summary="End an active verification call",
    description="Terminates the AT call via API and marks the DB record as cancelled.",
    tags=["KYC -- Agent"],
)
async def end_call_endpoint(
    call_id: UUID,
    db: DbConn,
    current_user: KycAgentOrAdmin,
):
    from app.services.at_voice_service import end_call

    row = await db.fetchrow(
        "SELECT twilio_call_sid, agent_id, status FROM kyc.verification_calls WHERE id = $1",
        call_id,
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Call not found.")

    is_owner = str(row["agent_id"]) == str(current_user["id"])
    is_admin = current_user.get("role") in ("admin", "finance_admin")
    if not is_owner and not is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your call.")

    session_id   = row["twilio_call_sid"]
    ended_via_at = False

    if session_id:
        ended_via_at = await end_call(session_id)

    await db.execute(
        """
        UPDATE kyc.verification_calls
        SET status = 'cancelled', ended_at = NOW()
        WHERE id = $1
          AND status NOT IN ('completed', 'failed', 'cancelled')
        """,
        call_id,
    )
    return {"detail": "Call ended.", "ended_via_at": ended_via_at}


@router.get(
    "/agent/calls/{call_id}",
    summary="Get a single verification call record",
    tags=["KYC -- Agent"],
)
async def get_call_record(
    call_id: UUID,
    db: DbConn,
    current_user: KycAgentOrAdmin,
) -> dict:
    from app.services.at_voice_service import get_call
    return await get_call(db, call_id)

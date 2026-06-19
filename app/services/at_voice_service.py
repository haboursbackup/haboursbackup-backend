"""
Africa's Talking Voice service.

Outbound verification calls: platform calls agent first, then bridges to buyer.
Buyer sees the AT virtual number — not the agent's personal phone.
All calls are recorded automatically.

Sandbox: uses voice.sandbox.africastalking.com, testable via AT Simulator.
"""
from __future__ import annotations

import logging
import re
from uuid import UUID

import asyncpg
import httpx
from fastapi import HTTPException, status

from app.config import settings

logger = logging.getLogger(__name__)

_AT_VOICE_PROD_URL        = "https://voice.africastalking.com/call"
_AT_VOICE_SANDBOX_URL     = "https://voice.sandbox.africastalking.com/call"
_AT_TRANSFER_PROD_URL     = "https://voice.africastalking.com/callTransfer"
_AT_TRANSFER_SANDBOX_URL  = "https://voice.sandbox.africastalking.com/callTransfer"


def _normalize_phone(phone: str) -> str:
    """Strip whitespace/hyphens — keep leading + and digits only (E.164)."""
    phone = phone.strip()
    if phone.startswith("+"):
        return "+" + re.sub(r"\D", "", phone[1:])
    return re.sub(r"\D", "", phone)

_STATUS_MAP = {
    "Initiated":  "initiated",
    "Ringing":    "ringing",
    "Active":     "in_progress",
    "Completed":  "completed",
    "Dropped":    "failed",
    "NoAnswer":   "no_answer",
    "Busy":       "busy",
    "Failed":     "failed",
    "Rejected":   "cancelled",
    "MissedCall": "no_answer",
}


async def initiate_verification_call(
    *,
    db: asyncpg.Connection,
    submission_id: UUID,
    agent_id: UUID,
    buyer_id: UUID,
    agent_phone: str,
    buyer_phone: str,
) -> dict:
    """
    Initiate an AT Voice outbound call to the agent.
    When the agent picks up, the voice-connect webhook bridges to the buyer.

    Returns {"call_id", "session_id", "status"}.
    """
    if not settings.AT_VOICE_NUMBER:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Voice calling is not configured — set AT_VOICE_NUMBER in .env.",
        )
    if not settings.AT_WEBHOOK_URL:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Voice calling is not configured — set AT_WEBHOOK_URL in .env.",
        )

    buyer_phone = _normalize_phone(buyer_phone)
    agent_phone = _normalize_phone(agent_phone)

    call_record = await db.fetchrow(
        """
        INSERT INTO kyc.verification_calls
            (submission_id, agent_id, buyer_id, from_number, to_number, status)
        VALUES ($1, $2, $3, $4, $5, 'initiated')
        RETURNING id
        """,
        submission_id, agent_id, buyer_id,
        settings.AT_VOICE_NUMBER, buyer_phone,
    )
    call_id = call_record["id"]

    # C1: sign callback URLs so the webhook handler can verify they originated
    # from a call WE initiated. Anyone hitting these URLs without a valid sig
    # gets a 401.
    from app.core.webhook_sig import sign_callback, build_signed_params

    base          = settings.AT_WEBHOOK_URL.rstrip("/")
    connect_payload = build_signed_params([
        ("call_id", str(call_id)),
        ("buyer_phone", buyer_phone),
    ])
    status_payload = build_signed_params([("call_id", str(call_id))])
    callback_url = (
        f"{base}/voice-connect"
        f"?call_id={call_id}&buyer_phone={buyer_phone}"
        f"&sig={sign_callback(connect_payload)}"
    )
    status_url = (
        f"{base}/voice-status"
        f"?call_id={call_id}&sig={sign_callback(status_payload)}"
    )

    url      = _AT_VOICE_SANDBOX_URL if settings.AT_SANDBOX else _AT_VOICE_PROD_URL
    username = "sandbox" if settings.AT_SANDBOX else settings.AT_USERNAME

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                url,
                data={
                    "username":          username,
                    "from":              settings.AT_VOICE_NUMBER,
                    "to":                agent_phone,
                    "callbackUrl":       callback_url,
                    "statusCallbackUrl": status_url,
                },
                headers={
                    "apiKey": settings.AT_API_KEY,
                    "Accept": "application/json",
                },
            )

        body    = resp.json()
        entries = body.get("entries", [])
        if not entries or entries[0].get("status") not in ("Queued", "queued"):
            logger.error("AT Voice call failed for call_id=%s: %s", call_id, body)
            await db.execute(
                "UPDATE kyc.verification_calls SET status = 'failed' WHERE id = $1",
                call_id,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"AT Voice rejected the call: {body.get('errorMessage', body)}",
            )

        session_id = entries[0].get("sessionId", "")
        await db.execute(
            "UPDATE kyc.verification_calls SET twilio_call_sid = $1 WHERE id = $2",
            session_id, call_id,
        )

        logger.info(
            "AT Voice call initiated call_id=%s session=%s agent=%s buyer=%s",
            call_id, session_id, agent_phone, buyer_phone,
        )
        return {"call_id": str(call_id), "session_id": session_id, "status": "initiated"}

    except HTTPException:
        raise
    except Exception as exc:
        await db.execute(
            "UPDATE kyc.verification_calls SET status = 'failed' WHERE id = $1",
            call_id,
        )
        logger.error("AT Voice initiation error call_id=%s: %s", call_id, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to initiate call. Check AT credentials and AT_VOICE_NUMBER.",
        )


async def process_call_status(
    db: asyncpg.Connection,
    call_id: UUID,
    at_status: str,
    duration: int | None = None,
    recording_url: str | None = None,
) -> None:
    """Update DB from Africa's Talking voice status callback."""
    our_status = _STATUS_MAP.get(at_status, "failed")

    parts: list[str] = ["status = $2"]
    params: list     = [call_id, our_status]
    idx = 3

    if duration is not None:
        parts.append(f"duration_seconds = ${idx}")
        params.append(duration)
        idx += 1

    if recording_url:
        parts.append(f"recording_url = ${idx}")
        params.append(recording_url)
        idx += 1

    if our_status == "in_progress":
        parts.append("started_at = NOW()")
    elif our_status in ("completed", "no_answer", "busy", "failed", "cancelled"):
        parts.append("ended_at = NOW()")

    await db.execute(
        f"UPDATE kyc.verification_calls SET {', '.join(parts)} WHERE id = $1",
        *params,
    )
    logger.info("Call %s status: %s -> %s", call_id, at_status, our_status)


async def save_call_notes(
    db: asyncpg.Connection,
    call_id: UUID,
    agent_id: UUID,
    call_outcome: str,
    call_notes: str | None = None,
) -> None:
    """Agent saves outcome notes after a verification call."""
    result = await db.execute(
        """
        UPDATE kyc.verification_calls
        SET call_outcome = $1, call_notes = $2
        WHERE id = $3 AND agent_id = $4
        """,
        call_outcome, call_notes, call_id, agent_id,
    )
    if result == "UPDATE 0":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call record not found or does not belong to you.",
        )


async def end_call(session_id: str) -> bool:
    """
    End an active AT Voice call via the callTransfer API.
    Passing an empty phoneNumber drops the call leg.
    Returns True if AT accepted the request.
    """
    url      = _AT_TRANSFER_SANDBOX_URL if settings.AT_SANDBOX else _AT_TRANSFER_PROD_URL
    username = "sandbox" if settings.AT_SANDBOX else settings.AT_USERNAME

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                url,
                data={
                    "username":    username,
                    "sessionId":   session_id,
                    "callLeg":     "aleg",
                    "phoneNumber": "",      # empty = drop the call
                },
                headers={
                    "apiKey": settings.AT_API_KEY,
                    "Accept": "application/json",
                },
            )
        logger.info("AT callTransfer end session=%s status=%s body=%s",
                    session_id, resp.status_code, resp.text[:200])
        return resp.status_code in (200, 201)
    except Exception as exc:
        logger.error("AT end_call error session=%s: %s", session_id, exc)
        return False


async def get_call(db: asyncpg.Connection, call_id: UUID) -> dict:
    """Fetch a single call record by id."""
    row = await db.fetchrow(
        """
        SELECT id, submission_id, agent_id, buyer_id,
               twilio_call_sid, from_number, to_number,
               status, duration_seconds,
               recording_url, recording_duration,
               call_outcome, call_notes,
               started_at, ended_at, created_at
        FROM kyc.verification_calls WHERE id = $1
        """,
        call_id,
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Call not found.")
    return dict(row)

"""
Africa's Talking Voice webhook endpoints.

AT POSTs to the dashboard-configured callback URL for all voice events.
We identify calls via AT's sessionId form field and look them up in the DB.

AT fires voice-connect for EVERY state change on the agent call leg:
  callSessionState=Answered  → bridge to buyer (return Dial XML)
  callSessionState=Completed → call ended (return empty XML, update DB)
  (all others)               → return empty XML

Security: unknown sessionIds are silently ignored — only calls WE initiated
exist in kyc.verification_calls.
"""
from __future__ import annotations

import logging
from xml.sax.saxutils import escape as xml_escape, quoteattr as xml_quoteattr

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import PlainTextResponse

from app.db.client import get_db

logger = logging.getLogger(__name__)

at_voice_router = APIRouter(
    prefix="/webhooks/at",
    tags=["Webhooks — Africa's Talking"],
)

_EMPTY_XML = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'

# These AT hangup causes indicate the bridge to the buyer failed
_REJECTED_CAUSES = {
    "CALL_REJECTED", "NO_ANSWER", "SUBSCRIBER_ABSENT",
    "USER_BUSY", "UNALLOCATED_NUMBER", "NO_ROUTE_DESTINATION",
    "INCOMPATIBLE_DESTINATION",
}


def _xml(content: str) -> Response:
    return Response(content=content, media_type="application/xml")


@at_voice_router.post("/voice-connect")
async def voice_connect(
    request: Request,
    sessionId: str = Form(default=""),
    callSessionState: str = Form(default=""),
    isActive: str = Form(default=""),
    callerNumber: str = Form(default=""),
    destinationNumber: str = Form(default=""),
    direction: str = Form(default=""),
    durationInSeconds: str = Form(default=""),
    lastBridgeHangupCause: str = Form(default=""),
    status: str = Form(default=""),
):
    """
    AT fires this for every agent-leg state change.
    Only 'Answered' means the agent picked up — everything else is a terminal/transition state.
    """
    logger.info(
        "AT voice-connect session=%s state=%s isActive=%s hangup=%s status=%s",
        sessionId, callSessionState, isActive, lastBridgeHangupCause, status,
    )

    if not sessionId:
        return _xml(_EMPTY_XML)

    # ── Terminal / non-answer states ───────────────────────────────────────────
    # AT sends Completed/Dropped/etc when the call ends — just update DB and ack.
    if callSessionState not in ("", "Answered", "Active"):
        duration = int(durationInSeconds) if durationInSeconds else None
        # Determine final status
        if lastBridgeHangupCause in _REJECTED_CAUSES:
            final_status = "failed"
        elif callSessionState == "Completed":
            final_status = "completed"
        elif callSessionState in ("Dropped", "Failed"):
            final_status = "failed"
        else:
            final_status = None  # don't override for intermediate states

        if final_status:
            async for db in get_db():
                row = await db.fetchrow(
                    "SELECT id FROM kyc.verification_calls WHERE twilio_call_sid = $1",
                    sessionId,
                )
                if row:
                    await db.execute(
                        """
                        UPDATE kyc.verification_calls
                        SET status = $2,
                            duration_seconds = COALESCE($3, duration_seconds),
                            ended_at = NOW()
                        WHERE id = $1
                          AND status NOT IN ('completed', 'failed', 'cancelled')
                        """,
                        row["id"], final_status, duration,
                    )
                    logger.info(
                        "voice-connect terminal: call_id=%s → %s (hangup=%s)",
                        row["id"], final_status, lastBridgeHangupCause,
                    )
        return _xml(_EMPTY_XML)

    # ── Agent answered — bridge to buyer ──────────────────────────────────────
    async for db in get_db():
        row = await db.fetchrow(
            "SELECT id, to_number FROM kyc.verification_calls WHERE twilio_call_sid = $1",
            sessionId,
        )

    if not row:
        logger.warning("AT voice-connect: sessionId=%s not in DB", sessionId)
        return _xml(_EMPTY_XML)

    buyer_phone = (row["to_number"] or "").replace(" ", "").replace("-", "")
    call_id     = row["id"]

    if not buyer_phone:
        logger.error("AT voice-connect: no buyer phone for call_id=%s", call_id)
        return _xml(_EMPTY_XML)

    safe_phone = xml_quoteattr(buyer_phone)
    notice     = xml_escape(
        "This call is being recorded for verification and quality purposes. "
        "You are being connected to a buyer. Please wait."
    )

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Response>\n'
        f'    <Say>{notice}</Say>\n'
        f'    <Dial phoneNumbers={safe_phone} record="true" sequential="true"/>\n'
        '</Response>'
    )

    # Mark call as in_progress now that the agent answered
    async for db in get_db():
        await db.execute(
            """
            UPDATE kyc.verification_calls
            SET status = 'in_progress', started_at = COALESCE(started_at, NOW())
            WHERE id = $1
            """,
            call_id,
        )

    logger.info("AT voice-connect: bridging call_id=%s buyer=%s", call_id, buyer_phone)
    return _xml(xml)


@at_voice_router.post("/voice-status")
async def voice_status(
    request: Request,
    sessionId: str = Form(default=""),
    isActive: str = Form(default=""),
    callSessionState: str = Form(default=""),
    durationInSeconds: str = Form(default=""),
    recordingUrl: str = Form(default=""),
    lastBridgeHangupCause: str = Form(default=""),
    callerNumber: str = Form(default=""),
    destinationNumber: str = Form(default=""),
):
    """
    AT POSTs call state changes here.
    Handles CALL_REJECTED and other bridge failures explicitly.
    """
    logger.info(
        "AT voice-status session=%s state=%s duration=%s hangup=%s",
        sessionId, callSessionState, durationInSeconds, lastBridgeHangupCause,
    )

    if not sessionId:
        return PlainTextResponse("OK")

    duration = int(durationInSeconds) if durationInSeconds else None

    # If AT bridge rejected the buyer, mark as failed rather than completed
    if lastBridgeHangupCause in _REJECTED_CAUSES:
        at_status_override = "failed"
    else:
        at_status_override = None

    from app.services.at_voice_service import process_call_status
    from app.services.at_voice_service import _STATUS_MAP  # type: ignore[attr-defined]

    async for db in get_db():
        row = await db.fetchrow(
            "SELECT id FROM kyc.verification_calls WHERE twilio_call_sid = $1",
            sessionId,
        )
        if not row:
            logger.warning("AT voice-status: sessionId=%s not in DB", sessionId)
        else:
            if at_status_override:
                await db.execute(
                    """
                    UPDATE kyc.verification_calls
                    SET status = $2,
                        duration_seconds = COALESCE($3, duration_seconds),
                        ended_at = NOW()
                    WHERE id = $1
                    """,
                    row["id"], at_status_override, duration,
                )
                logger.info(
                    "voice-status: call_id=%s forced→failed (hangup=%s)",
                    row["id"], lastBridgeHangupCause,
                )
            else:
                await process_call_status(
                    db,
                    call_id=row["id"],
                    at_status=callSessionState,
                    duration=duration,
                    recording_url=recordingUrl or None,
                )

    return PlainTextResponse("OK")


@at_voice_router.post("/voice-recording")
async def voice_recording(
    request: Request,
    sessionId: str = Form(default=""),
    recordingUrl: str = Form(default=""),
    durationInSeconds: str = Form(default=""),
):
    """AT POSTs here when a recording file is ready."""
    logger.info("AT voice-recording session=%s url=%s", sessionId, recordingUrl)

    if not recordingUrl or not sessionId:
        return PlainTextResponse("OK")

    duration = int(durationInSeconds) if durationInSeconds else None

    async for db in get_db():
        row = await db.fetchrow(
            "SELECT id FROM kyc.verification_calls WHERE twilio_call_sid = $1",
            sessionId,
        )
        if row:
            await db.execute(
                """
                UPDATE kyc.verification_calls
                SET recording_url = $2, recording_duration = $3
                WHERE id = $1
                """,
                row["id"], recordingUrl, duration,
            )
            logger.info("AT recording saved call_id=%s", row["id"])
        else:
            logger.warning("AT voice-recording: sessionId=%s not in DB", sessionId)

    return PlainTextResponse("OK")

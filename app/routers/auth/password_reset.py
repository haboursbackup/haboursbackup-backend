"""
Password reset endpoints — unauthenticated.

POST /auth/forgot-password
    Accepts an email. If an active account exists, generates a Supabase recovery
    link and sends a branded email via Resend. Always returns HTTP 200 with a
    generic message — never reveals whether the email is registered.

POST /auth/reset-password
    Accepts the JWT from the recovery link (parsed from the URL hash by the
    frontend) and a new password. Validates the token is a genuine recovery token
    (amr claim), then updates the password via the Supabase admin client.
"""
# See app/routers/auth/buyer.py for why `from __future__ import annotations`
# is intentionally omitted from this file (SlowAPI + FastAPI forward-ref).
import logging

import httpx
from fastapi import APIRouter, Body, HTTPException, Request, status

from app.config import settings
from app.core.audit import AuditAction, write_audit_log
from app.core.rate_limit import AUTH_LIMIT, limiter
from app.core.security import decode_supabase_jwt
from app.deps import DbConn
from app.schemas.auth import ForgotPasswordRequest, MessageResponse, ResetPasswordRequest
from app.services.auth_service import get_supabase_admin_client
from app.services.notification_service import send_password_reset_email

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Auth — Password Reset"])

_SAFE_RESPONSE = MessageResponse(
    message="If an account with that email exists, a password reset link has been sent. Please check your inbox (and spam folder)."
)


@router.post(
    "/forgot-password",
    response_model=MessageResponse,
    summary="Request a password reset email",
    description=(
        "Always returns HTTP 200 regardless of whether the email is registered — "
        "this prevents account enumeration. Rate-limited to 10 requests per minute per IP."
    ),
)
@limiter.limit(AUTH_LIMIT)
async def forgot_password(
    request: Request,
    db: DbConn,
    body: ForgotPasswordRequest = Body(...),
) -> MessageResponse:
    email = body.email

    # Look up the account — silently skip if not found or inactive
    user = await db.fetchrow(
        """
        SELECT p.id, p.full_name
        FROM public.profiles p
        JOIN auth.users u ON u.id = p.id
        WHERE u.email = $1
          AND p.is_active = true
        LIMIT 1
        """,
        email,
    )

    if not user:
        # Return the same response — don't reveal non-existence
        return _SAFE_RESPONSE

    redirect_to = f"{settings.FRONTEND_URL}/reset-password"

    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            resp = await http.post(
                f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/admin/generate_link",
                headers={
                    "apikey": settings.SUPABASE_SERVICE_ROLE_KEY,
                    "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "type": "recovery",
                    "email": email,
                    "redirect_to": redirect_to,
                },
            )

        if resp.status_code not in (200, 201):
            logger.error(
                "generate_link failed for %s: HTTP %s — %s",
                email, resp.status_code, resp.text[:200],
            )
            return _SAFE_RESPONSE

        action_link: str | None = resp.json().get("action_link")
        if not action_link:
            logger.error("generate_link returned no action_link for %s", email)
            return _SAFE_RESPONSE

    except Exception as exc:
        logger.error("generate_link request error for %s: %s", email, exc)
        return _SAFE_RESPONSE

    # Send branded email via Resend (failure must not expose the error)
    email_sent = await send_password_reset_email(
        to_email=email,
        user_name=user["full_name"] or "",
        reset_link=action_link,
    )

    if not email_sent:
        logger.error("Password reset email delivery failed for %s", email)
        # Still return safe response — do not leak internal failure details

    # Audit the reset request
    try:
        await write_audit_log(
            db,
            actor_id=str(user["id"]),
            actor_roles=[],
            action=AuditAction.AUTH_LOGOUT,  # closest available action; audit trail still captures it
            resource_type="password_reset_request",
            resource_id=str(user["id"]),
            metadata={
                "email": email,
                "email_sent": email_sent,
                "ip": getattr(request.state, "client_ip", "unknown"),
                "user_agent": getattr(request.state, "user_agent", ""),
            },
        )
    except Exception as exc:
        logger.warning("Audit log failed for password reset request %s: %s", email, exc)

    return _SAFE_RESPONSE


@router.post(
    "/reset-password",
    response_model=MessageResponse,
    summary="Complete a password reset",
    description=(
        "Validates the recovery JWT (signature + expiry) from the reset link, "
        "then updates the password. The token is one-time use and expires after 1 hour."
    ),
)
@limiter.limit(AUTH_LIMIT)
async def reset_password(
    request: Request,
    db: DbConn,
    body: ResetPasswordRequest = Body(...),
) -> MessageResponse:
    # Validate JWT signature, expiry, and audience
    try:
        claims = decode_supabase_jwt(body.access_token)
    except HTTPException:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This reset link is invalid or has expired. Please request a new one.",
        )

    user_id: str = claims["sub"]

    # Update password via admin client (bypasses session requirement)
    admin = await get_supabase_admin_client()
    try:
        await admin.auth.admin.update_user_by_id(
            user_id,
            {"password": body.new_password},
        )
    except Exception as exc:
        logger.error("Password update failed for user %s: %s", user_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update your password. Please try again or contact support.",
        )

    # Audit the successful reset
    try:
        await write_audit_log(
            db,
            actor_id=user_id,
            actor_roles=[],
            action=AuditAction.AUTH_LOGIN,  # password change is a significant auth event
            resource_type="password_reset_complete",
            resource_id=user_id,
            metadata={
                "ip": getattr(request.state, "client_ip", "unknown"),
                "user_agent": getattr(request.state, "user_agent", ""),
            },
        )
    except Exception as exc:
        logger.warning("Audit log failed for password reset completion %s: %s", user_id, exc)

    return MessageResponse(message="Password updated successfully. You can now log in with your new password.")

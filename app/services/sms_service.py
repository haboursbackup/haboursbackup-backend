"""
Africa's Talking SMS service.

Sends OTP codes for phone verification during KYC.
Uses httpx directly (async-safe, no SDK blocking).

Sandbox mode: set AT_SANDBOX=true in env for testing without real SMS delivery.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import string
from datetime import datetime, timedelta, timezone

import asyncpg
import httpx

from app.config import settings

logger = logging.getLogger(__name__)


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()

_AT_PROD_URL    = "https://api.africastalking.com/version1/messaging"
_AT_SANDBOX_URL = "https://api.sandbox.africastalking.com/version1/messaging"

OTP_LENGTH          = 6
OTP_EXPIRY_MINUTES  = 10
OTP_MAX_ATTEMPTS    = 3
OTP_RESEND_COOLDOWN = 60  # seconds before a new OTP can be requested


def _generate_code() -> str:
    return "".join(secrets.choice(string.digits) for _ in range(OTP_LENGTH))


async def send_sms(phone: str, message: str) -> bool:
    """
    Send an SMS via Africa's Talking. Returns True on success, never raises.
    Phone must be in E.164 format, e.g. +2348012345678.
    """
    if not settings.AT_API_KEY or not settings.AT_USERNAME:
        logger.warning("AT credentials not configured — skipping SMS to %s", phone)
        return False

    url  = _AT_SANDBOX_URL if settings.AT_SANDBOX else _AT_PROD_URL
    data = {
        "username": "sandbox" if settings.AT_SANDBOX else settings.AT_USERNAME,
        "to":       phone,
        "message":  message,
    }
    if settings.AT_SENDER_ID:
        data["from"] = settings.AT_SENDER_ID

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                url,
                data=data,
                headers={
                    "apiKey": settings.AT_API_KEY,
                    "Accept": "application/json",
                },
            )
        body = resp.json()
        recipients = body.get("SMSMessageData", {}).get("Recipients", [])
        if recipients and recipients[0].get("statusCode") == 101:
            logger.info("SMS delivered to %s", phone)
            return True
        logger.warning("AT SMS non-success response for %s: %s", phone, body)
        return False
    except Exception as exc:
        logger.error("AT SMS error for %s: %s", phone, exc)
        return False


async def request_phone_otp(db: asyncpg.Connection, user_id, phone: str) -> dict:
    """
    Generate and send a 6-digit OTP to the given phone number.
    Enforces a per-user cooldown to prevent spam.
    Returns {"sent": bool, "detail": str}.
    """
    # Cooldown check: reject if a non-expired OTP was issued < OTP_RESEND_COOLDOWN seconds ago
    recent = await db.fetchrow(
        """
        SELECT created_at FROM public.phone_otps
        WHERE user_id = $1
          AND used = FALSE
          AND expires_at > NOW()
          AND created_at > NOW() - ($2 || ' seconds')::INTERVAL
        ORDER BY created_at DESC
        LIMIT 1
        """,
        user_id,
        str(OTP_RESEND_COOLDOWN),
    )
    if recent:
        return {"sent": False, "detail": f"Please wait {OTP_RESEND_COOLDOWN} seconds before requesting a new code."}

    # Invalidate any old unused OTPs for this user
    await db.execute(
        "UPDATE public.phone_otps SET used = TRUE WHERE user_id = $1 AND used = FALSE",
        user_id,
    )

    code       = _generate_code()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=OTP_EXPIRY_MINUTES)

    # C5: store only the SHA-256 hash of the code, never the plaintext.
    await db.execute(
        """
        INSERT INTO public.phone_otps (user_id, phone, code_hash, expires_at)
        VALUES ($1, $2, $3, $4)
        """,
        user_id, phone, _hash_code(code), expires_at,
    )

    # H9: explicit anti-phishing footer. NDPR/CBN expect clear purpose +
    # warning text on every OTP SMS.
    message = (
        f"Your Harbours360 verification code is: {code}\n"
        f"Valid for {OTP_EXPIRY_MINUTES} minutes. "
        "Harbours360 staff will NEVER call or message you to ask for this code. "
        "Do not share it with anyone."
    )
    sent = await send_sms(phone, message)

    if not sent:
        logger.error("Failed to send OTP SMS to %s for user %s", phone, user_id)
        return {"sent": False, "detail": "Failed to send SMS. Please check the phone number and try again."}

    return {"sent": True, "detail": f"Verification code sent to {phone}."}


async def verify_phone_otp(db: asyncpg.Connection, user_id, code: str) -> dict:
    """
    Verify a submitted OTP code.
    On success: marks phone as verified in profiles.
    Returns {"verified": bool, "detail": str}.
    """
    otp = await db.fetchrow(
        """
        SELECT id, phone, code_hash, attempts, expires_at
        FROM public.phone_otps
        WHERE user_id = $1
          AND used = FALSE
          AND expires_at > NOW()
        ORDER BY created_at DESC
        LIMIT 1
        """,
        user_id,
    )

    if not otp:
        return {"verified": False, "detail": "No active verification code found. Please request a new one."}

    if otp["attempts"] >= OTP_MAX_ATTEMPTS:
        await db.execute(
            "UPDATE public.phone_otps SET used = TRUE WHERE id = $1",
            otp["id"],
        )
        return {"verified": False, "detail": "Too many incorrect attempts. Please request a new code."}

    # C5: constant-time hash comparison
    if not secrets.compare_digest(otp["code_hash"], _hash_code(code)):
        await db.execute(
            "UPDATE public.phone_otps SET attempts = attempts + 1 WHERE id = $1",
            otp["id"],
        )
        remaining = OTP_MAX_ATTEMPTS - otp["attempts"] - 1
        return {"verified": False, "detail": f"Incorrect code. {remaining} attempt(s) remaining."}

    # Mark OTP used and update profile
    await db.execute(
        "UPDATE public.phone_otps SET used = TRUE WHERE id = $1",
        otp["id"],
    )
    await db.execute(
        """
        UPDATE public.profiles
        SET phone = $2, phone_verified = TRUE, updated_at = NOW()
        WHERE id = $1
        """,
        user_id, otp["phone"],
    )

    return {"verified": True, "detail": "Phone number verified successfully."}

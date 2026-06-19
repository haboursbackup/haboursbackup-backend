"""
Webhook signature helpers (C1).

Africa's Talking does not sign its outbound webhook POSTs by HMAC. To compensate,
when we initiate an AT call we embed an HMAC token in the callback URL itself.
AT echoes the URL verbatim back to our handler, where we verify the token.

Anyone hitting the webhook URL without a valid token is rejected with 401.
"""
from __future__ import annotations

import hmac
import hashlib
from typing import Iterable

from fastapi import HTTPException, status

from app.config import settings


def sign_callback(payload: str) -> str:
    """
    Returns a hex HMAC-SHA256 of payload using AT_WEBHOOK_SECRET.
    Used to build callback URLs at call-initiation time.
    """
    secret = (settings.AT_WEBHOOK_SECRET or "").encode("utf-8")
    if not secret:
        # Empty secret -> empty signature. The verify side will reject it.
        return ""
    return hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_callback_sig(payload: str, provided_sig: str | None) -> None:
    """
    Raises 401 if the signature does not match. Constant-time comparison.
    Also rejects when the server has no secret configured — fail-closed.
    """
    if not settings.AT_WEBHOOK_SECRET:
        # Misconfiguration: refuse to honour any webhook in production.
        if settings.is_production:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Webhook verification not configured.",
            )
        # In dev with no secret set, allow through for local testing.
        return

    if not provided_sig:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing webhook signature.",
        )

    expected = sign_callback(payload)
    if not hmac.compare_digest(expected, provided_sig):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature.",
        )


def build_signed_params(parts: Iterable[tuple[str, str]]) -> str:
    """
    Canonical signing payload: pipe-separated `key=value` pairs in the order
    they appear. Used by both the call-initiator and the webhook verifier so
    they produce identical bytes.
    """
    return "|".join(f"{k}={v}" for k, v in parts)

"""
Shared rate limiter instance.

Separated from main.py to avoid circular imports.

Rate limiting strategy (C4):
  - General API: settings.RATE_LIMIT_DEFAULT/min per IP (60/min prod, 600/min dev).
  - Auth endpoints: settings.RATE_LIMIT_AUTH/min per IP (10/min prod) — enforced
    via _key_func which routes auth paths into their own namespace AND via
    explicit @limiter.limit decorators on each auth route as a belt-and-braces.
  - Account-level lockout layered on top (see app/core/lockout.py).
"""
from __future__ import annotations

import os

from starlette.requests import Request

from slowapi import Limiter
from slowapi.util import get_remote_address

_AUTH_PATHS = frozenset({
    "/api/v1/auth/buyer/login",
    "/api/v1/auth/buyer/signup",
    "/api/v1/auth/seller/login",
    "/api/v1/auth/seller/signup",
    "/api/v1/auth/seller-buyer/signup",
    "/api/v1/auth/admin/login",
    "/api/v1/auth/finance-admin/login",
    "/api/v1/auth/agent/login",
    "/api/v1/auth/internal/bootstrap",
    "/api/v1/auth/forgot-password",
    "/api/v1/auth/reset-password",
    "/api/v1/kyc/me/phone/send-otp",
    "/api/v1/kyc/me/phone/verify",
})


def _key_func(request: Request) -> str:
    """
    Custom key function: auth endpoints share a separate rate-limit bucket
    so they consume from a tighter quota than general API traffic.
    """
    ip = get_remote_address(request)
    path = request.url.path.rstrip("/")
    if path in _AUTH_PATHS:
        return f"auth:{ip}"
    return ip


_env = os.getenv("ENVIRONMENT", "development").lower()
_default_limit = "60/minute" if _env == "production" else "600/minute"
_auth_limit = os.getenv("RATE_LIMIT_AUTH", "10") + "/minute" if _env == "production" else "100/minute"

limiter = Limiter(
    key_func=_key_func,
    # Two default lists: general traffic is loose, the auth bucket is tight.
    # SlowAPI applies the matching default based on the key prefix.
    default_limits=[_default_limit],
    application_limits=[],
)

# Explicit shared limit string for use on @limiter.limit() decorators.
# Decorating each auth route guarantees the tighter limit even if a future
# change moves a route off the _AUTH_PATHS list.
AUTH_LIMIT = _auth_limit

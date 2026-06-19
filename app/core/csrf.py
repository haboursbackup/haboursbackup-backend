"""
CSRF double-submit cookie (H13).

With SameSite=lax cookies, top-level GET navigations from a malicious origin
will carry the auth cookie. For state-changing POST/PUT/PATCH/DELETE requests
we add a second layer: the client must read a `csrf_token` cookie (NOT
HttpOnly — JS must be able to read it) and echo it back as a header
`X-CSRF-Token`. A malicious origin cannot read the cookie from the user's
browser (same-origin policy) so cannot construct the header.

Exemptions:
  - GET / HEAD / OPTIONS — read-only, no CSRF risk
  - Authorization: Bearer requests — token-based clients aren't CSRF-vulnerable
  - Webhook paths (/webhooks/*) — POSTed by external services; protected by
    their own signature verification (C1)
  - Login / signup / password-reset / portal paths — no auth cookie yet, no CSRF risk
"""
from __future__ import annotations

import logging
import secrets

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.config import settings

logger = logging.getLogger(__name__)

CSRF_COOKIE_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Paths that legitimately do not yet have a session cookie or do not benefit
# from CSRF protection (webhooks have their own signature check).
CSRF_EXEMPT_PREFIXES: tuple[str, ...] = (
    "/webhooks/",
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
    "/api/v1/auth/refresh",
    "/api/v1/deals/portal/",  # buyer-portal OTP/accept routes are token-gated, not cookie-gated
)


def _is_exempt(path: str) -> bool:
    return any(path.startswith(p) for p in CSRF_EXEMPT_PREFIXES)


def _new_token() -> str:
    return secrets.token_urlsafe(32)


class CsrfMiddleware(BaseHTTPMiddleware):
    """
    Enforces CSRF double-submit ONLY for cookie-authenticated state-changing
    requests. Requests bearing `Authorization: Bearer` are exempt — they are
    not CSRF-vulnerable.

    The middleware also issues a `csrf_token` cookie on any response that
    doesn't already have one set, so clients can bootstrap.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        method = request.method.upper()
        path = request.url.path

        needs_check = (
            settings.USE_COOKIE_AUTH
            and method not in SAFE_METHODS
            and not _is_exempt(path)
            and "Authorization" not in request.headers
            and request.cookies.get("access_token")  # only if cookie-authed
        )

        if needs_check:
            cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
            header_token = request.headers.get(CSRF_HEADER_NAME, "")
            if not cookie_token or not header_token or not secrets.compare_digest(cookie_token, header_token):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "CSRF token missing or invalid."},
                )

        response = await call_next(request)

        # Bootstrap: hand the client a csrf_token if it doesn't have one yet.
        # Cookie is intentionally NOT HttpOnly so JS can read it and echo as header.
        if not request.cookies.get(CSRF_COOKIE_NAME):
            response.set_cookie(
                key=CSRF_COOKIE_NAME,
                value=_new_token(),
                max_age=60 * 60 * 24,  # 24h; rotates on next response
                httponly=False,
                secure=settings.is_production,
                samesite=settings.COOKIE_SAME_SITE,
                path="/",
            )
        return response

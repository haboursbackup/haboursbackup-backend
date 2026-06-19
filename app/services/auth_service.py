"""
Core authentication service.
Handles all interactions with Supabase Auth + profile management.

Security principles:
- Supabase stores and verifies passwords — we never handle raw credentials
- Profile creation is atomic — orphan auth users are cleaned up on failure
- All logins are audited
- Role checks happen before any data is returned
"""
from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import asyncpg
from fastapi import HTTPException, Request, status
from gotrue.errors import AuthApiError
from supabase import AClient, acreate_client

from app.config import settings
from app.core.audit import AuditAction, write_audit_log
from app.schemas.auth import AuthTokenResponse, UserProfileResponse

logger = logging.getLogger(__name__)


# ── Supabase client singletons ────────────────────────────────────────────────
# acreate_client() spins up HTTPX connection pools — creating one per request
# wastes memory and can push a 512MB Render instance into OOM.
# Singletons are initialised lazily on first use and reused for the process lifetime.

import asyncio as _asyncio

_supabase_anon_lock  = _asyncio.Lock()
_supabase_admin_lock = _asyncio.Lock()
_supabase_anon:  AClient | None = None
_supabase_admin: AClient | None = None


async def get_supabase_client() -> AClient:
    """
    Returns the shared anon Supabase client (lazy singleton).
    Safe ONLY for stateless calls. Do NOT use for sign_in / sign_out /
    set_session — those mutate the client's internal session state and would
    race across concurrent requests. Use _new_supabase_client() instead.
    """
    global _supabase_anon
    if _supabase_anon is None:
        async with _supabase_anon_lock:
            if _supabase_anon is None:
                _supabase_anon = await acreate_client(
                    settings.SUPABASE_URL, settings.SUPABASE_ANON_KEY
                )
    return _supabase_anon


async def _new_supabase_client() -> AClient:
    """
    C8: returns a fresh anon Supabase client for session-mutating operations
    (sign_in_with_password, set_session, sign_out). Spinning up one per call
    is slightly more expensive but is the only safe pattern with the gotrue
    SDK which holds session state on the client instance.
    """
    return await acreate_client(settings.SUPABASE_URL, settings.SUPABASE_ANON_KEY)


async def get_supabase_admin_client() -> AClient:
    """
    Returns the shared admin Supabase client (lazy singleton).
    Use ONLY for administrative operations — never expose to frontend.
    """
    global _supabase_admin
    if _supabase_admin is None:
        async with _supabase_admin_lock:
            if _supabase_admin is None:
                _supabase_admin = await acreate_client(
                    settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY
                )
    return _supabase_admin


# ── Signup ────────────────────────────────────────────────────────────────────

async def create_user_with_profile(
    *,
    db: asyncpg.Connection,
    email: str,
    password: str,
    full_name: str,
    company_name: str | None,
    company_reg_no: str | None,
    phone: str,
    country: str,
    roles: list[str],
    request: Request,
) -> dict:
    """
    Creates a Supabase auth user then immediately inserts the profile.
    If profile creation fails, the auth user is deleted to prevent orphans.

    Returns the created profile record.
    """
    supabase = await get_supabase_client()
    auth_user_id: str | None = None

    try:
        # Reject if this email was previously banned or rejected
        blocked = await db.fetchrow(
            "SELECT reason FROM public.blocked_emails WHERE email = $1",
            email.lower().strip(),
        )
        if blocked:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This email address is not permitted to register. Please contact support.",
            )

        # Step 1: Create auth user in Supabase
        auth_response = await supabase.auth.sign_up({
            "email": email.lower().strip(),
            "password": password,
            "options": {
                "data": {
                    "full_name": full_name,
                    "roles": roles,
                },
                "email_redirect_to": f"{settings.FRONTEND_URL}/login?confirmed=true",
            },
        })

        if not auth_response.user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Account creation failed. Please try again.",
            )

        auth_user_id = str(auth_response.user.id)

        # Step 2: Insert profile (using DB connection which uses service role)
        profile = await db.fetchrow(
            """
            INSERT INTO public.profiles
                (id, full_name, company_name, company_reg_no, phone, country,
                 roles, kyc_status, is_active, account_status)
            VALUES
                ($1, $2, $3, $4, $5, $6, $7,
                 CASE WHEN 'buyer' = ANY($7) THEN 'pending' ELSE 'not_applicable' END,
                 true, 'pending_review')
            RETURNING *
            """,
            UUID(auth_user_id),
            full_name.strip(),
            company_name.strip() if company_name else None,
            company_reg_no.strip() if company_reg_no else None,
            phone,
            country.strip(),
            roles,
        )

        # Step 3: Audit log
        await write_audit_log(
            db,
            actor_id=auth_user_id,
            actor_roles=roles,
            action=AuditAction.AUTH_SIGNUP,
            resource_type="profile",
            resource_id=auth_user_id,
            new_state={"email": email, "roles": roles, "country": country},
            metadata={
                "ip": getattr(request.state, "client_ip", "unknown"),
                "user_agent": getattr(request.state, "user_agent", ""),
            },
        )

        return dict(profile)

    except HTTPException:
        raise

    except asyncpg.UniqueViolationError:
        # Profile already exists — email is already registered
        await _cleanup_orphan_auth_user(auth_user_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email address already exists.",
        )

    except Exception as exc:
        logger.error("Signup failed for %s: %s", email, exc)
        error_msg = str(exc).lower()
        if "rate limit" in error_msg or "over_email_send_rate_limit" in error_msg:
            await _cleanup_orphan_auth_user(auth_user_id)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many signup attempts. Please wait a few minutes and try again.",
            )
        await _cleanup_orphan_auth_user(auth_user_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Account creation failed. Please try again.",
        )


async def create_internal_user(
    *,
    db: asyncpg.Connection,
    email: str,
    full_name: str,
    company_name: str | None,
    company_reg_no: str | None,
    phone: str,
    country: str,
    roles: list[str],
    created_by: UUID,
    invited_by_name: str,
    request: Request,
) -> tuple[dict, str, bool]:
    """
    Creates an internal user (agent, admin, finance_admin) using the admin client.
    Uses Supabase's invite link flow — no temp password is set.
    The staff member receives a one-time link via Resend to set their own password.
    """
    from app.services.notification_service import send_staff_welcome

    admin_client = await get_supabase_admin_client()
    auth_user_id: str | None = None

    ROLE_LABELS = {
        "verification_agent": "Verification Agent",
        "buyer_agent": "KYC Agent",
        "admin": "Administrator",
        "finance_admin": "Finance Administrator",
    }
    role_label = ROLE_LABELS.get(roles[0], roles[0].replace("_", " ").title())
    redirect_to = f"{settings.FRONTEND_URL}/set-password"

    try:
        import secrets as _secrets
        import string as _string
        import httpx as _httpx

        # C6: Generate a high-entropy single-use throwaway password so that
        # Supabase will create the user, but we IMMEDIATELY rotate to an
        # invite/recovery link. The throwaway value never leaves the server.
        _alphabet = _string.ascii_letters + _string.digits + "!@#$%"
        while True:
            throwaway_pw = "".join(_secrets.choice(_alphabet) for _ in range(32))
            if (any(c.isupper() for c in throwaway_pw) and any(c.islower() for c in throwaway_pw)
                    and any(c.isdigit() for c in throwaway_pw) and any(c in "!@#$%" for c in throwaway_pw)):
                break

        # Step 1: Create user (email pre-confirmed so the invite link works)
        auth_response = await admin_client.auth.admin.create_user({
            "email": email.lower().strip(),
            "password": throwaway_pw,
            "email_confirm": True,
            "user_metadata": {
                "full_name": full_name,
                "roles": roles,
                "created_by": str(created_by),
                "requires_password_change": True,
            },
        })

        if not auth_response.user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Internal user creation failed.",
            )

        auth_user_id = str(auth_response.user.id)

        # Step 2: Generate the one-time invite/recovery link. This is the ONLY
        # credential the staff member will ever receive. If generation fails we
        # fail the whole operation — there is no plaintext-password fallback.
        invite_link: str | None = None
        try:
            async with _httpx.AsyncClient(timeout=10.0) as _http:
                _r = await _http.post(
                    f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/admin/generate_link",
                    headers={
                        "apikey": settings.SUPABASE_SERVICE_ROLE_KEY,
                        "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={"type": "recovery", "email": email.lower().strip(), "redirect_to": redirect_to},
                )
            if _r.status_code in (200, 201):
                invite_link = _r.json().get("action_link")
        except Exception as _le:
            logger.error("generate_link request error for %s: %s", email, _le)

        if not invite_link or not invite_link.startswith("http"):
            # C6: refuse to proceed. Roll back the auth user so the admin can
            # retry, rather than leaving an account with only the throwaway
            # password as a credential.
            logger.error("invite link generation failed for %s — rolling back auth user", email)
            await _cleanup_orphan_auth_user(auth_user_id, use_admin=True)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    "Unable to generate the staff invite link. The account was not created. "
                    "Please retry; if the problem persists, check Supabase Auth status."
                ),
            )

        # Throwaway password is no longer needed — clear from memory.
        throwaway_pw = ""  # noqa: F841

        profile = await db.fetchrow(
            """
            INSERT INTO public.profiles
                (id, full_name, company_name, company_reg_no, phone, country,
                 roles, kyc_status, is_active, account_status)
            VALUES ($1, $2, $3, $4, $5, $6, $7::text[], 'not_applicable', true, 'approved')
            RETURNING *
            """,
            UUID(auth_user_id),
            full_name.strip(),
            company_name,
            company_reg_no,
            phone,
            country.strip(),
            roles,
        )

        # Send invite email via Resend — failure does NOT block account creation
        # but is logged. The admin still has the link in the API response.
        email_sent = await send_staff_welcome(
            staff_email=email.lower().strip(),
            staff_name=full_name,
            role_label=role_label,
            invite_link=invite_link,
            invited_by_name=invited_by_name,
        )

        return dict(profile), invite_link, email_sent

    except HTTPException:
        raise

    except AuthApiError as exc:
        logger.error("Supabase auth error creating user %s: %s", email, exc)
        await _cleanup_orphan_auth_user(auth_user_id, use_admin=True)
        # Supabase returns "User already registered" when email exists in auth
        if "already registered" in str(exc).lower() or "already exists" in str(exc).lower():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email address already exists.",
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Auth provider error: {exc}",
        )

    except asyncpg.UniqueViolationError:
        await _cleanup_orphan_auth_user(auth_user_id, use_admin=True)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email address already exists.",
        )

    except Exception as exc:
        logger.error("Internal user creation failed for %s: %r", email, exc, exc_info=True)
        await _cleanup_orphan_auth_user(auth_user_id, use_admin=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="User creation failed. Please try again or contact support.",
        )


# ── Bootstrap First Admin ─────────────────────────────────────────────────────

async def create_first_admin(
    *,
    db: asyncpg.Connection,
    email: str,
    password: str,
    full_name: str,
    phone: str,
    country: str,
    request: Request,
) -> dict:
    """
    Creates the very first admin account.

    Key differences from create_internal_user:
    - Operator supplies their own chosen password (not a temp one).
    - Does NOT set requires_password_change metadata.
    - Guarded at the endpoint layer: only callable when zero admin profiles exist.
    """
    admin_client = await get_supabase_admin_client()
    auth_user_id: str | None = None

    try:
        auth_response = await admin_client.auth.admin.create_user({
            "email": email.lower().strip(),
            "password": password,
            "email_confirm": True,
            "user_metadata": {
                "full_name": full_name,
                "roles": ["admin"],
            },
        })

        if not auth_response.user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Admin account creation failed. Please try again.",
            )

        auth_user_id = str(auth_response.user.id)

        profile = await db.fetchrow(
            """
            INSERT INTO public.profiles
                (id, full_name, phone, country, roles, kyc_status, is_active, account_status)
            VALUES ($1, $2, $3, $4, '{admin}', 'not_applicable', true, 'approved')
            RETURNING *
            """,
            UUID(auth_user_id),
            full_name.strip(),
            phone,
            country.strip(),
        )

        await write_audit_log(
            db,
            actor_id=auth_user_id,
            actor_roles=["admin"],
            action=AuditAction.AUTH_SIGNUP,
            resource_type="profile",
            resource_id=auth_user_id,
            new_state={"email": email, "roles": ["admin"], "bootstrap": True},
            metadata={
                "ip": getattr(request.state, "client_ip", "unknown"),
                "user_agent": getattr(request.state, "user_agent", ""),
                "note": "First admin bootstrapped via /auth/internal/bootstrap",
            },
        )

        return dict(profile)

    except HTTPException:
        raise

    except asyncpg.UniqueViolationError:
        await _cleanup_orphan_auth_user(auth_user_id, use_admin=True)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email address already exists.",
        )

    except Exception as exc:
        logger.error("Bootstrap admin creation failed for %s: %s", email, exc)
        await _cleanup_orphan_auth_user(auth_user_id, use_admin=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Admin account creation failed. Please try again.",
        )


# ── Login ─────────────────────────────────────────────────────────────────────

async def login_user(
    *,
    db: asyncpg.Connection,
    email: str,
    password: str,
    required_role: str | None,
    request: Request,
    required_role_any: list[str] | None = None,
) -> AuthTokenResponse:
    """
    Authenticates a user via Supabase, then validates their role.

    Args:
        required_role: Single role that must be present (e.g. "buyer").
        required_role_any: List of roles — user must have at least one (e.g. agents).
    """
    from app.core.lockout import assert_not_locked, record_failure, clear_failures

    client_ip = getattr(request.state, "client_ip", None) if request else None

    # C4: account-level lockout — protects against credential stuffing across IPs
    await assert_not_locked(db, email)

    supabase = await _new_supabase_client()  # C8: per-call client, never shared

    try:
        auth_response = await supabase.auth.sign_in_with_password({
            "email": email.lower().strip(),
            "password": password,
        })
    except Exception as exc:
        error_msg = str(exc).lower()

        if "email not confirmed" in error_msg:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Please verify your email address before logging in.",
            )

        if "invalid login credentials" in error_msg or "invalid" in error_msg:
            # C4: count this failure toward lockout
            await record_failure(db, email, client_ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password.",
            )

        logger.error("Login error for %s: %s", email, exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Login failed. Please try again.",
        )

    if not auth_response.user or not auth_response.session:
        await record_failure(db, email, client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    user_id = UUID(str(auth_response.user.id))

    # Load profile
    profile = await db.fetchrow(
        """
        SELECT p.*, u.email
        FROM public.profiles p
        JOIN auth.users u ON u.id = p.id
        WHERE p.id = $1
        """,
        user_id,
    )

    if not profile:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account profile not found. Please contact support.",
        )

    if not profile["is_active"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been deactivated. Please contact support.",
        )

    # Role validation
    user_roles: list[str] = profile["roles"]

    if required_role and required_role not in user_roles:
        await record_failure(db, email, client_ip)
        await _audit_failed_login(db, user_id, user_roles, required_role, request)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"This login portal is for {required_role} accounts only.",
        )

    if required_role_any:
        if not any(r in user_roles for r in required_role_any):
            await record_failure(db, email, client_ip)
            await _audit_failed_login(db, user_id, user_roles, str(required_role_any), request)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have the required role to access this portal.",
            )

    # C4: successful login — clear the lockout counter
    await clear_failures(db, email)

    # Audit successful login
    await write_audit_log(
        db,
        actor_id=user_id,
        actor_roles=user_roles,
        action=AuditAction.AUTH_LOGIN,
        resource_type="session",
        resource_id=str(user_id),
        metadata={
            "ip": getattr(request.state, "client_ip", "unknown"),
            "user_agent": getattr(request.state, "user_agent", ""),
            "portal": required_role or "agent",
        },
    )

    session = auth_response.session

    return AuthTokenResponse(
        access_token=session.access_token,
        refresh_token=session.refresh_token,
        expires_in=session.expires_in or 3600,
        user=build_profile_response({**dict(profile), "email": auth_response.user.email}),
    )


# ── Logout ────────────────────────────────────────────────────────────────────

async def logout_user(
    *,
    db: asyncpg.Connection,
    token: str,
    user: dict,
    request: Request,
) -> None:
    """
    Signs the user out of Supabase (invalidates the session token).
    Uses a fresh per-call client (C8) so concurrent logouts can never
    cross-contaminate each other's session state.
    """
    try:
        # Direct REST call to Supabase /auth/v1/logout with the user's bearer token.
        # This avoids the gotrue SDK's stateful set_session/sign_out pair entirely.
        import httpx
        async with httpx.AsyncClient(timeout=10.0) as http:
            await http.post(
                f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/logout",
                headers={
                    "apikey": settings.SUPABASE_ANON_KEY,
                    "Authorization": f"Bearer {token}",
                },
            )
    except Exception as exc:
        logger.warning("Logout supabase call failed (token may already be expired): %s", exc)
        # Still audit the logout attempt and return success to the client
        # The token will expire naturally

    await write_audit_log(
        db,
        actor_id=user["id"],
        actor_roles=user["roles"],
        action=AuditAction.AUTH_LOGOUT,
        resource_type="session",
        resource_id=str(user["id"]),
        metadata={
            "ip": user.get("_client_ip", "unknown"),
            "user_agent": user.get("_user_agent", ""),
        },
    )


# ── Response builder ──────────────────────────────────────────────────────────

def build_profile_response(profile: dict | asyncpg.Record) -> UserProfileResponse:
    """Converts a raw DB profile row to a safe API response."""
    p = dict(profile)
    return UserProfileResponse(
        id=p["id"],
        email=p.get("email", ""),
        full_name=p["full_name"],
        company_name=p.get("company_name"),
        company_reg_no=p.get("company_reg_no"),
        phone=p.get("phone"),
        country=p.get("country"),
        roles=p["roles"],
        kyc_status=p["kyc_status"],
        account_status=p.get("account_status", "approved"),
        is_active=p["is_active"],
        created_at=str(p["created_at"]),
    )


# ── Private helpers ───────────────────────────────────────────────────────────

async def _cleanup_orphan_auth_user(
    auth_user_id: str | None,
    use_admin: bool = False,
) -> None:
    """
    Deletes an orphaned Supabase auth user when profile creation fails.
    Called in the except block of create_user_with_profile.
    """
    if not auth_user_id:
        return
    try:
        client = (
            await get_supabase_admin_client()
            if use_admin
            else await get_supabase_admin_client()  # always need admin to delete
        )
        await client.auth.admin.delete_user(auth_user_id)
    except Exception as exc:
        logger.error(
            "CRITICAL: Failed to cleanup orphan auth user %s: %s",
            auth_user_id, exc
        )


async def _audit_failed_login(
    db: asyncpg.Connection,
    user_id: UUID,
    user_roles: list[str],
    attempted_role: str,
    request: Request,
) -> None:
    """Logs a failed login attempt due to role mismatch."""
    await write_audit_log(
        db,
        actor_id=user_id,
        actor_roles=user_roles,
        action=AuditAction.AUTH_FAILED_PERMISSION,
        resource_type="session",
        resource_id=str(user_id),
        metadata={
            "reason": "role_mismatch",
            "attempted_role": attempted_role,
            "actual_roles": user_roles,
            "ip": getattr(request.state, "client_ip", "unknown"),
        },
    )

"""
Account-level lockout for failed login attempts (C4).

Rate limiting by IP alone is bypassable with a proxy pool. This module adds a
per-email counter: after MAX_FAILS failures in WINDOW_MINUTES, the account is
locked for LOCKOUT_MINUTES regardless of source IP.

A successful login clears the counter for that email.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import asyncpg
from fastapi import HTTPException, status

MAX_FAILS         = 5
WINDOW_MINUTES    = 15
LOCKOUT_MINUTES   = 30


def _hash_email(email: str) -> str:
    return hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()


async def assert_not_locked(db: asyncpg.Connection, email: str) -> None:
    """Raises 429 if the email is currently locked."""
    row = await db.fetchrow(
        "SELECT locked_until FROM public.auth_lockouts WHERE email_hash = $1",
        _hash_email(email),
    )
    if row and row["locked_until"] and row["locked_until"] > datetime.now(timezone.utc):
        retry_minutes = max(1, int((row["locked_until"] - datetime.now(timezone.utc)).total_seconds() / 60))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"This account is temporarily locked due to repeated failed logins. Try again in ~{retry_minutes} min.",
            headers={"Retry-After": str(retry_minutes * 60)},
        )


async def record_failure(db: asyncpg.Connection, email: str, ip: str | None = None) -> None:
    """Increment failure counter; lock the account if threshold exceeded."""
    now = datetime.now(timezone.utc)
    window_cutoff = now - timedelta(minutes=WINDOW_MINUTES)
    locked_until = now + timedelta(minutes=LOCKOUT_MINUTES)
    email_hash = _hash_email(email)

    await db.execute(
        """
        INSERT INTO public.auth_lockouts (email_hash, failed_count, window_start, locked_until, last_ip, updated_at)
        VALUES ($1, 1, $2, NULL, $3, $2)
        ON CONFLICT (email_hash) DO UPDATE
        SET failed_count =
                CASE WHEN public.auth_lockouts.window_start < $4
                     THEN 1
                     ELSE public.auth_lockouts.failed_count + 1
                END,
            window_start =
                CASE WHEN public.auth_lockouts.window_start < $4
                     THEN $2
                     ELSE public.auth_lockouts.window_start
                END,
            locked_until =
                CASE WHEN public.auth_lockouts.window_start >= $4
                      AND public.auth_lockouts.failed_count + 1 >= $5
                     THEN $6
                     ELSE public.auth_lockouts.locked_until
                END,
            last_ip = $3,
            updated_at = $2
        """,
        email_hash, now, ip, window_cutoff, MAX_FAILS, locked_until,
    )


async def clear_failures(db: asyncpg.Connection, email: str) -> None:
    """Successful login — reset the counter for this account."""
    await db.execute(
        "DELETE FROM public.auth_lockouts WHERE email_hash = $1",
        _hash_email(email),
    )

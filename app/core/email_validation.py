"""
Company email enforcement.

All public signup endpoints accept only non-free-provider email addresses.
Developer/test overrides are whitelisted via ALLOWED_TEST_EMAILS in .env.
"""
from __future__ import annotations

from app.config import settings

_FREE_PROVIDERS = frozenset({
    "gmail.com",
    "yahoo.com",
    "yahoo.co.uk",
    "yahoo.co.in",
    "ymail.com",
    "hotmail.com",
    "hotmail.co.uk",
    "hotmail.fr",
    "outlook.com",
    "outlook.co.uk",
    "live.com",
    "live.co.uk",
    "icloud.com",
    "me.com",
    "mac.com",
    "aol.com",
    "protonmail.com",
    "proton.me",
    "mail.com",
    "googlemail.com",
    "gmx.com",
    "gmx.net",
    "zohomail.com",
})


def is_company_email(email: str) -> bool:
    """
    Returns True if the email is allowed to register.

    Allowed when:
    - The email is listed in ALLOWED_TEST_EMAILS (developer override), OR
    - The email domain is not in the free-provider blocklist.
    """
    normalised = email.lower().strip()

    allowed_overrides = {
        e.lower().strip()
        for e in settings.ALLOWED_TEST_EMAILS.split(",")
        if e.strip()
    }
    if normalised in allowed_overrides:
        return True

    if "@" not in normalised:
        return False

    domain = normalised.rsplit("@", 1)[-1]
    return domain not in _FREE_PROVIDERS

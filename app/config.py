from __future__ import annotations

from pydantic import AnyHttpUrl, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── App ───────────────────────────────────────────────────────────────────
    APP_NAME: str = "Harbours360 API"
    APP_VERSION: str = "1.1.0"
    ENVIRONMENT: str = "development"
    DEBUG: bool = False

    # ── Supabase ──────────────────────────────────────────────────────────────
    SUPABASE_URL: str
    SUPABASE_ANON_KEY: str
    SUPABASE_SERVICE_ROLE_KEY: str
    SUPABASE_JWT_SECRET: str

    # ── Database ──────────────────────────────────────────────────────────────
    DATABASE_URL: str

    # ── CORS ──────────────────────────────────────────────────────────────────
    FRONTEND_URL: str = "http://localhost:3000"
    ALLOWED_ORIGINS: str = "http://localhost:3000"

    @property
    def allowed_origins_list(self) -> list[str]:
        return [o.strip() for o in self.ALLOWED_ORIGINS.split(",") if o.strip()]

    # ── Email ─────────────────────────────────────────────────────────────────
    RESEND_API_KEY: str = ""
    EMAIL_FROM: str = "noreply@harbours360.com"
    EMAIL_FROM_NAME: str = "Harbours360"

    # ── Finance rules (fixed — DB also enforces these) ────────────────────────
    DUAL_CONTROL_THRESHOLD_USD: float = 100_000.0
    MIN_FACILITATION_RATE: float = 0.02
    MAX_FACILITATION_RATE: float = 0.15
    DOWNPAYMENT_PERCENT: float = 80.0
    FINANCING_REQUEST_TIMEOUT_DAYS: int = 7
    INSTALLMENT_GRACE_PERIOD_DAYS: int = 5

    # ── Storage ───────────────────────────────────────────────────────────────
    SUPABASE_STORAGE_BUCKET: str = "product-images"
    MAX_PRODUCT_IMAGES: int = 20
    MIN_PRODUCT_IMAGES: int = 10
    MAX_IMAGE_SIZE_MB: int = 2
    SIGNED_URL_EXPIRY_SECONDS: int = 900

    # ── Rate limiting ─────────────────────────────────────────────────────────
    RATE_LIMIT_DEFAULT: int = 60
    RATE_LIMIT_AUTH: int = 10
    RATE_LIMIT_UPLOAD: int = 20

    # ── Security ──────────────────────────────────────────────────────────────
    CLOUDFLARE_TUNNEL_SECRET: str = ""

    # ── Observability ─────────────────────────────────────────────────────────
    # Optional Sentry DSN — when set, audit-write failures and unhandled
    # exceptions are reported to Sentry so the on-call engineer is paged.
    SENTRY_DSN: str = ""

    # Optional CSP violation report endpoint. Browsers POST violation reports
    # here so we know when our own UI is loading a disallowed resource (often
    # the first signal of a script-injection or supply-chain compromise).
    # Set to a CSP-aware collector like report-uri.com, Sentry, or a custom
    # internal endpoint. Empty = no report-uri header emitted.
    CSP_REPORT_URI: str = ""

    # ── Webhooks ──────────────────────────────────────────────────────────────
    # Shared secret used to sign callback URLs returned to Africa's Talking.
    # AT echoes these URLs back to our webhook handlers; the handler verifies
    # the embedded HMAC and rejects requests that did not originate from a
    # call we initiated. Generate with: openssl rand -hex 32
    AT_WEBHOOK_SECRET: str = ""

    # ── SMS + Voice — Africa's Talking ───────────────────────────────────────
    AT_USERNAME:     str = ""       # AT account username ("sandbox" for testing)
    AT_API_KEY:      str = ""       # AT API key from the dashboard
    AT_SENDER_ID:    str = ""       # Optional alphanumeric sender ID (blank = sandbox default)
    AT_SANDBOX:      bool = False   # True → hits sandbox APIs, no real SMS/calls sent
    AT_VOICE_NUMBER: str = ""       # AT virtual phone number for outbound calls (E.164)
    AT_WEBHOOK_URL:  str = ""       # Public base URL for AT voice callbacks, e.g. https://your-ngrok.io/webhooks/at

    # ── Deals ─────────────────────────────────────────────────────────────────
    DEAL_PORTAL_TOKEN_EXPIRY_HOURS: int = 48
    DEAL_OTP_EXPIRY_MINUTES: int = 10
    DEAL_MAX_ACTIVE_PER_BUYER: int = 3
    DEAL_HIGH_VALUE_THRESHOLD_USD: float = 100_000.0

    # ── Auth Cookies ──────────────────────────────────────────────────────────
    # When USE_COOKIE_AUTH=true, login responses set HttpOnly Secure cookies
    # instead of returning tokens in the JSON body.
    # This prevents XSS-based token theft from localStorage.
    # Must be true in production. Set to false only for API-only integrations.
    USE_COOKIE_AUTH: bool = True
    COOKIE_DOMAIN: str = ""        # e.g. "harbours360.com" — empty = current host
    COOKIE_SAME_SITE: str = "lax"  # "strict" | "lax" | "none" (none requires Secure)

    # ── Admin ─────────────────────────────────────────────────────────────────
    ADMIN_EMAIL: str = ""       # Notification recipient for admin alerts (purchase requests, etc.)

    # ── Registration ──────────────────────────────────────────────────────────
    # Comma-separated list of email addresses allowed to bypass the company-email
    # check. Use for developer/test accounts only (e.g. harbours360@gmail.com).
    ALLOWED_TEST_EMAILS: str = ""

    # ── Bootstrap ─────────────────────────────────────────────────────────────
    # One-time secret for POST /api/v1/auth/internal/bootstrap.
    # Set a long random value in .env, call the endpoint once, then DELETE it.
    # The endpoint permanently self-locks once any admin profile exists in the DB.
    ADMIN_BOOTSTRAP_SECRET: str = ""

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"

    @property
    def is_development(self) -> bool:
        return self.ENVIRONMENT == "development"


settings = Settings()

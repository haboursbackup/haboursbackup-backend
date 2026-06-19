-- Migration 022: Add missing columns to finance.deals and marketplace.products
-- Columns referenced by service code that were missing from the initial schema.

-- deal OTP brute-force protection
ALTER TABLE finance.deals
    ADD COLUMN IF NOT EXISTS otp_attempt_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS otp_locked_at     TIMESTAMPTZ;

-- deal payment tracking
ALTER TABLE finance.deals
    ADD COLUMN IF NOT EXISTS payment_id          UUID,
    ADD COLUMN IF NOT EXISTS paid_amount         NUMERIC(18, 2),
    ADD COLUMN IF NOT EXISTS paid_at             TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS verification_status TEXT;

-- admin notes on product decisions (approve / request_corrections)
ALTER TABLE marketplace.products
    ADD COLUMN IF NOT EXISTS admin_notes TEXT;

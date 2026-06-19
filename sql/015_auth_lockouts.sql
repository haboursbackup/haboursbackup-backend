-- ═══════════════════════════════════════════════════════════════════════════
-- Phase 15: Auth-layer hardening (C4, C5)
-- Run AFTER 014_phone_otps.sql.
-- ═══════════════════════════════════════════════════════════════════════════

-- ── 1. Account-lockout counter (C4) ─────────────────────────────────────────
-- One row per email-hash. Resets on successful login.
CREATE TABLE IF NOT EXISTS public.auth_lockouts (
    email_hash      TEXT PRIMARY KEY,           -- SHA-256 hex of lowercased email
    failed_count    INTEGER NOT NULL DEFAULT 0,
    window_start    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    locked_until    TIMESTAMPTZ,
    last_ip         TEXT,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_auth_lockouts_locked_until
    ON public.auth_lockouts (locked_until)
    WHERE locked_until IS NOT NULL;

-- Service role manages this table; deny direct anon access.
ALTER TABLE public.auth_lockouts ENABLE ROW LEVEL SECURITY;


-- ── 2. Phone OTP hardening (C5) ─────────────────────────────────────────────
-- The original 014_phone_otps.sql lacked user_id, attempts, and code_hash.
-- Add the missing columns; migrate plaintext codes; drop the plaintext column.

ALTER TABLE public.phone_otps
    ADD COLUMN IF NOT EXISTS user_id   UUID REFERENCES public.profiles(id) ON DELETE CASCADE,
    ADD COLUMN IF NOT EXISTS attempts  INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS code_hash TEXT;

-- Backfill code_hash from any existing plaintext codes
UPDATE public.phone_otps
   SET code_hash = encode(digest(code, 'sha256'), 'hex')
 WHERE code_hash IS NULL
   AND code IS NOT NULL;

-- Drop any leftover plaintext rows we cannot rescue (no code at all)
DELETE FROM public.phone_otps WHERE code_hash IS NULL;

-- Drop the plaintext column entirely
ALTER TABLE public.phone_otps DROP COLUMN IF EXISTS code;
ALTER TABLE public.phone_otps ALTER COLUMN code_hash SET NOT NULL;

-- Lookup index: most queries look up by user_id + recency
CREATE INDEX IF NOT EXISTS idx_phone_otps_user_active
    ON public.phone_otps (user_id, used, expires_at);

-- Enable RLS on phone_otps. Backend uses service role so policies are a defence
-- in depth — they protect any future anon/authenticated direct DB access.
ALTER TABLE public.phone_otps ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "buyer_own_phone_otps" ON public.phone_otps;
CREATE POLICY "buyer_own_phone_otps" ON public.phone_otps
    FOR SELECT USING (auth.uid() = user_id);

DROP POLICY IF EXISTS "admin_all_phone_otps" ON public.phone_otps;
CREATE POLICY "admin_all_phone_otps" ON public.phone_otps
    FOR ALL USING (
        EXISTS (
            SELECT 1 FROM public.profiles p
            WHERE p.id = auth.uid()
              AND 'admin' = ANY(p.roles)
        )
    );


-- ── 3. Payment-record replay protection (C3) ────────────────────────────────
-- Prevent the same bank_reference being re-used on a deal across installments.
-- Existing duplicates: we keep them; the constraint applies to future inserts.
CREATE UNIQUE INDEX IF NOT EXISTS uq_schedule_payment_records_deal_ref
    ON finance.schedule_payment_records (deal_id, bank_reference)
    WHERE bank_reference IS NOT NULL AND bank_reference <> '';

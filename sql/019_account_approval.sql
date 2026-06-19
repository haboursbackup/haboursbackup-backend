-- ── 019 — Account Approval Gate + Company Email Block ────────────────────────
-- New buyer and seller accounts start as 'pending_review'.
-- Admin/agent/finance_admin accounts are auto-set to 'approved'.
-- Blocked emails (rejected/banned) are stored here to prevent re-registration.

-- 1. Add account approval status columns to profiles
ALTER TABLE public.profiles
  ADD COLUMN IF NOT EXISTS account_status TEXT NOT NULL DEFAULT 'pending_review'
    CHECK (account_status IN ('pending_review', 'approved', 'rejected', 'banned')),
  ADD COLUMN IF NOT EXISTS account_status_changed_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS account_status_changed_by UUID REFERENCES public.profiles(id);

-- 2. Auto-approve all pre-existing users so existing data is unaffected at launch
UPDATE public.profiles SET account_status = 'approved';

-- 3. Staff roles are always pre-approved — enforce on any future INSERT
--    (the application INSERT also sets this explicitly, this is belt-and-suspenders)
CREATE OR REPLACE FUNCTION public.auto_approve_staff_accounts()
RETURNS TRIGGER AS $$
BEGIN
  IF NEW.roles && ARRAY['admin', 'buyer_agent', 'verification_agent', 'finance_admin']::text[] THEN
    NEW.account_status := 'approved';
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_auto_approve_staff ON public.profiles;
CREATE TRIGGER trg_auto_approve_staff
  BEFORE INSERT ON public.profiles
  FOR EACH ROW EXECUTE FUNCTION public.auto_approve_staff_accounts();

-- 4. Blocked emails registry — stores rejected/banned emails to prevent re-registration
CREATE TABLE IF NOT EXISTS public.blocked_emails (
  email       TEXT PRIMARY KEY,
  reason      TEXT NOT NULL CHECK (reason IN ('rejected', 'banned')),
  blocked_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  blocked_by  UUID REFERENCES public.profiles(id)
);

-- Index for fast email lookup at signup
CREATE INDEX IF NOT EXISTS idx_blocked_emails_email ON public.blocked_emails(email);

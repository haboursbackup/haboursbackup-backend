-- ══════════════════════════════════════════════════════════════════════════════
-- 000_TEARDOWN.sql  —  FULL DATABASE RESET
-- ══════════════════════════════════════════════════════════════════════════════
--
-- PURPOSE: Wipe all custom data for a clean launch. Run this ONCE in the
--          Supabase SQL editor BEFORE re-running migrations 001–019 in order.
--
-- ⚠️  THIS IS IRREVERSIBLE. All data and uploaded files will be permanently
--     deleted. Do not run this on a production project with real data.
--
-- ══════════════════════════════════════════════════════════════════════════════
-- FULL RESET PROCEDURE (do all 5 steps in order)
-- ══════════════════════════════════════════════════════════════════════════════
--
-- STEP 1 — Delete all uploaded files (Storage)
--   Supabase Dashboard → Storage
--   For each bucket below, open it and delete ALL files inside:
--
--     Bucket name              Contains
--     ───────────────────────  ─────────────────────────────────────────────
--     product-images           Product listing photos
--     kyc-documents            KYC identity documents
--     pr-documents             Purchase request supporting docs
--     deal-payment-proofs      Buyer payment proof uploads
--     deal-documents           Deal agreements, contracts
--     deal-invoices            Generated invoice PDFs
--     payment-evidence         Admin payment evidence records
--     profile-avatars          User profile photos
--
--   Tip: You can also delete and recreate each bucket (Storage → Bucket →
--   Delete bucket, then recreate it with the same name and access policy).
--   That is faster than selecting all files individually.
--
-- STEP 2 — Delete all auth users
--   Supabase Dashboard → Authentication → Users
--   Select all users → Delete.
--   (If there are many users: use the Supabase Admin API or the CLI instead.)
--
-- STEP 3 — Run THIS script in the Supabase SQL editor
--   Paste the SQL below and click Run.
--
-- STEP 4 — Re-run all migrations in numeric order
--   001_initial_schema.sql
--   002_kyc_schema.sql
--   002_marketplace_phase3.sql
--   003_deals_payments.sql
--   004_purchase_requests.sql
--   005_auctions.sql
--   006_payment_lifecycle.sql
--   007_documents.sql
--   008_phase11.sql
--   009_product_documents.sql
--   010_full_history_access.sql
--   011_product_decision_reasons.sql
--   012_product_snapshots.sql
--   013_kyc_enhanced.sql
--   014_phone_otps.sql
--   015_auth_lockouts.sql
--   016_notification_outbox.sql
--   017_data_integrity.sql
--   018_bid_fingerprint.sql
--   019_account_approval.sql
--
-- STEP 5 — Seed the admin account
--   Add to .env:
--     ADMIN_BOOTSTRAP_SECRET=<any-long-random-string>
--     ALLOWED_TEST_EMAILS=harbours360@gmail.com,sadiqabuidris@gmail.com
--   Restart the server.
--   Call once:
--     POST /api/v1/auth/internal/bootstrap
--     Header: X-Bootstrap-Secret: <your-secret>
--     Body: {
--       "email": "harbours360@gmail.com",
--       "password": "Harbours360@Secure!",
--       "full_name": "Harbours360 Admin",
--       "phone": "+2340000000000",
--       "country": "Nigeria"
--     }
--   Then REMOVE ADMIN_BOOTSTRAP_SECRET from .env and restart.
--
-- ══════════════════════════════════════════════════════════════════════════════
-- BEGIN SQL (Step 3)
-- ══════════════════════════════════════════════════════════════════════════════

-- ── 1. Drop all custom schemas (CASCADE removes all tables, functions,
--        triggers, sequences, and views inside each schema) ──────────────────

DROP SCHEMA IF EXISTS marketplace   CASCADE;
DROP SCHEMA IF EXISTS finance       CASCADE;
DROP SCHEMA IF EXISTS kyc           CASCADE;
DROP SCHEMA IF EXISTS audit         CASCADE;
DROP SCHEMA IF EXISTS notifications CASCADE;

-- ── 2. Drop everything in the public schema that we own ───────────────────────
-- (Extensions, Supabase internal functions, and auth.* are left intact.)

-- Tables (order matters for FK deps)
DROP TABLE IF EXISTS public.blocked_emails      CASCADE;
DROP TABLE IF EXISTS public.exchange_rates      CASCADE;
DROP TABLE IF EXISTS public.profiles            CASCADE;

-- Functions we created
DROP FUNCTION IF EXISTS public.set_updated_at()                 CASCADE;
DROP FUNCTION IF EXISTS public.prevent_mutation()               CASCADE;
DROP FUNCTION IF EXISTS public.custom_access_token_hook(JSONB)  CASCADE;
DROP FUNCTION IF EXISTS public.auto_approve_staff_accounts()    CASCADE;

-- ── 3. Clean up any stale Supabase hook registration ─────────────────────────
-- Supabase stores hook configs in supabase_functions.hooks.
-- If the custom_access_token_hook was registered, remove it here so
-- re-running 001 doesn't get "already registered" errors.
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.tables
    WHERE table_schema = 'supabase_functions' AND table_name = 'hooks'
  ) THEN
    DELETE FROM supabase_functions.hooks WHERE hook_name = 'custom_access_token_hook';
  END IF;
END $$;

-- Done. The database is now empty of all custom objects.
-- Proceed with migrations 001_initial_schema.sql → 019_account_approval.sql.

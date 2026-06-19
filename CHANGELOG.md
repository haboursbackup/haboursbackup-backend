# Changelog

All notable changes to MarineXchange Africa are documented here.  
Format: `[version] YYYY-MM-DD — summary`

---

## [Unreleased] — 2026-05-26  Pre-launch security hardening (C1–C9)

### Security — CRITICAL fixes

- **C1: AT webhook signature verification.**
  - New `app/core/webhook_sig.py` — HMAC-SHA256 helpers.
  - `app/services/at_voice_service.py` now signs every callback URL passed to AT.
  - `app/routers/webhooks/at_voice.py` rejects POSTs without a valid `sig` query
    parameter (401). Recording callback URL is now per-call and signed (passed
    inline via `<Dial recordingCallback="…">`).
  - XML returned to AT is fully entity-escaped — eliminates injection if a
    phone value ever contained markup.
  - New env var: `AT_WEBHOOK_SECRET` (set with `openssl rand -hex 32`).
- **C2: Server-controlled buyer phone for KYC verification calls.**
  - `POST /api/v1/kyc/agent/submissions/{id}/calls` body no longer accepts
    `buyer_phone`. The phone is loaded from `profiles.phone` and the call is
    refused unless `profiles.phone_verified = TRUE`. Closes a collusion vector
    where a malicious agent could direct the verification call to a
    co-conspirator's number.
  - **Breaking change for the frontend** — remove the phone-number input from
    the "Call Buyer" modal; display the verified phone read-only.
- **C3: Buyer payment record validation.**
  - `app/services/payment_service.buyer_submit_payment` now enforces:
    `currency` matches the installment, `amount_paid >= installment.amount`,
    and `bank_reference` is unique per deal.
  - SQL `015_auth_lockouts.sql` adds `uq_schedule_payment_records_deal_ref`
    partial unique index.
- **C4: Auth rate limits + account lockout.**
  - `app/core/rate_limit.py` — auth bucket now uses `RATE_LIMIT_AUTH/min` per
    IP (10/min prod). Every login / signup / OTP / password-reset route now
    carries an explicit `@limiter.limit(AUTH_LIMIT)` decorator.
  - New `app/core/lockout.py` — per-email lockout after 5 failures in
    15 minutes locks the account for 30 minutes regardless of source IP.
  - SQL `015_auth_lockouts.sql` adds `public.auth_lockouts` table.
- **C5: Phone OTPs hashed in the DB.**
  - SQL `015_auth_lockouts.sql` adds `user_id`, `attempts`, `code_hash` columns
    to `public.phone_otps`, backfills hashes, drops the plaintext `code`
    column, enables RLS.
  - `app/services/sms_service.py` stores SHA-256 hashes and verifies with
    `secrets.compare_digest`.
- **C6: No plaintext passwords in staff invites.**
  - `app/services/auth_service.create_internal_user` now requires a successful
    Supabase recovery-link generation. If it fails, the auth user is rolled
    back and the API returns 502. The throwaway password used at creation is
    never returned or emailed.
  - `app/services/notification_service.send_staff_welcome` no longer accepts a
    `temp_password` parameter and refuses to send if no valid link is supplied.
- **C7: Pinned deploy config.**
  - New `render.yaml` at repo root makes the deploy entrypoint
    version-controlled. Canonical tree is the root `app/`. The legacy
    `backend/app/` is to be deleted in a follow-up commit (see deploy
    checklist).
- **C8: Supabase client isolation for session ops.**
  - New `_new_supabase_client()` helper in `auth_service.py`. `login_user`
    now uses a fresh per-call client; `logout_user` calls Supabase
    `/auth/v1/logout` directly with the user's bearer token via httpx,
    avoiding the gotrue SDK's stateful `set_session` + `sign_out` pair.
- **C9: Audit log alerting + re-raise for critical actions.**
  - `app/core/audit.py` — defines `CRITICAL_AUDIT_ACTIONS`. Audit write failure
    for any of these now re-raises so the caller's transaction rolls back.
    Non-critical failures still log + Sentry-capture (no throw).
  - Optional Sentry integration: set `SENTRY_DSN` in env to enable.
  - `sentry-sdk` added to `requirements.txt`.

### Added
- `sql/015_auth_lockouts.sql` — combined migration for C3 (unique index),
  C4 (auth_lockouts table), C5 (phone_otps hashing + RLS).
- `app/core/lockout.py`, `app/core/webhook_sig.py`.
- `render.yaml`.
- `SENTRY_DSN` and `AT_WEBHOOK_SECRET` to `app/config.py`.

### Deploy checklist for this release
1. Apply `sql/015_auth_lockouts.sql` in the Supabase SQL editor (run on staging first).
2. In Render dashboard, set:
   - `AT_WEBHOOK_SECRET=<openssl rand -hex 32>`
   - `SENTRY_DSN=<dsn>` (optional but recommended)
   - Rotate `SUPABASE_SERVICE_ROLE_KEY` and `SUPABASE_JWT_SECRET` and reload.
3. Confirm Render is launching `app.main:app` from the root tree (see `render.yaml`).
4. Deploy frontend changes for C2 (remove `buyer_phone` field) in lock-step.
5. After 24 h with no errors: `git rm -r backend/` in a follow-up PR.

---

## [Unreleased] — 2026-05-18  ✓ AT SMS working | Twilio removed | AT Voice integrated

### Removed
- **Twilio** completely removed from the project:
  - Deleted `app/services/twilio_service.py`
  - Deleted `app/routers/webhooks/twilio.py`
  - Removed `twilio>=9.0.0` from `backend/requirements.txt`
  - Removed all `TWILIO_*` env vars from `app/config.py` and `backend/.env`

### Added
- **`SKILL.md`** — Project-wide reference for every external service and integration (AT SMS, Twilio Voice, Resend Email, Supabase, Vercel/Render). Includes env var lists, flow diagrams, sandbox instructions, and production checklists.
- **`CHANGELOG.md`** — This file. Tracks all feature additions, fixes, and configuration changes going forward.
- **Africa's Talking Voice service** ([app/services/at_voice_service.py](app/services/at_voice_service.py)) — replaces Twilio Voice
- **Africa's Talking Voice webhooks** ([app/routers/webhooks/at_voice.py](app/routers/webhooks/at_voice.py)):
  - `POST /webhooks/at/voice-connect` — returns AT Voice XML (consent notice + bridge to buyer)
  - `POST /webhooks/at/voice-status` — handles call state changes (ringing, active, completed, etc.)
  - `POST /webhooks/at/voice-recording` — saves recording URL when recording is ready
- **Voice call API endpoints** in [app/routers/kyc/agent.py](app/routers/kyc/agent.py):
  - `POST /api/v1/kyc/agent/submissions/{id}/calls` — agent initiates a masked AT Voice call to buyer
  - `GET  /api/v1/kyc/agent/submissions/{id}/calls` — list all calls for a submission (with recordings)
  - `PATCH /api/v1/kyc/agent/calls/{call_id}/notes` — save outcome + notes after the call ends

### Fixed
- **`app/main.py`** — Twilio webhook router (`/webhooks/twilio/voice-connect`, `voice-status`, `voice-recording`) was never registered. Twilio would have received 404 on all callbacks, making voice calls non-functional.
- **`app/config.py`** — Added six missing Twilio settings (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`, `TWILIO_PHONE_NUMBER`, `TWILIO_VERIFY_SERVICE_SID`, `TWILIO_WEBHOOK_URL`) that were referenced by `notification_service.py` but absent from the `Settings` class — would have caused an `AttributeError` crash at runtime whenever any deal/payment SMS was attempted.
- **`backend/.env`** — Added Africa's Talking sandbox credentials block (`AT_USERNAME`, `AT_API_KEY`, `AT_SENDER_ID`, `AT_SANDBOX`) so the existing KYC phone-OTP flow can be tested end-to-end.
- **`backend/.env`** — Added `TWILIO_FROM_NUMBER` alias (same value as `TWILIO_PHONE_NUMBER`) to align with the variable name used in `notification_service.py`.
- **Brand name** — Changed all occurrences of `"Harbours360"` to `"MarineXchange Africa"` in:
  - [app/services/sms_service.py](app/services/sms_service.py) — OTP SMS text
  - [app/services/twilio_service.py](app/services/twilio_service.py) — OTP SMS text
  - [app/routers/webhooks/twilio.py](app/routers/webhooks/twilio.py) — TwiML consent announcement played to callers

### Changed
- **`backend/.env.example`** and **`.env.example`** — Both example files now include fully documented AT and Twilio sections so new developers know exactly which values to fill in.
- **`app/config.py`** — `AT_SENDER_ID` default changed from `"H360"` to `""` (empty) so sandbox mode works out of the box without a registered sender ID causing rejection.

---

## [1.1.0] — 2026-05 (prior work)

### Added
- **Africa's Talking SMS service** ([app/services/sms_service.py](app/services/sms_service.py))
  - Async OTP generation + delivery via AT REST API
  - Sandbox mode toggled by `AT_SANDBOX=true`
  - 6-digit code, 10-min expiry, 3-attempt limit, 60-second resend cooldown
  - Per-user cooldown enforced in DB

- **KYC phone verification endpoints**
  - `POST /kyc/me/phone/send-otp` — sends SMS OTP via Africa's Talking
  - `POST /kyc/me/phone/verify` — verifies code, marks `phone_verified=TRUE`

- **Twilio voice call service** ([app/services/twilio_service.py](app/services/twilio_service.py))
  - `initiate_verification_call()` — agent-to-buyer masked call
  - `process_call_status_webhook()` — handles Twilio status callbacks
  - `save_call_notes()` — agent records call outcome after verification

- **Twilio webhooks** ([app/routers/webhooks/twilio.py](app/routers/webhooks/twilio.py))
  - `POST /webhooks/twilio/voice-connect` — TwiML consent + bridge to buyer
  - `POST /webhooks/twilio/voice-status` — call status updates
  - `POST /webhooks/twilio/voice-recording` — recording URL capture

- **Notification service** ([app/services/notification_service.py](app/services/notification_service.py))
  - Email via Resend API (all KYC, deal, payment, auction events)
  - SMS via Twilio for deal offers, payment instructions, installment reminders

- **In-app notification service** ([app/services/notifications_service.py](app/services/notifications_service.py))
  - DB-backed bell-icon feed in `notifications.messages`
  - `GET /notifications`, `PATCH /{id}/read`, `POST /read-all`

- **Database tables**
  - `public.phone_otps` — OTP code storage with expiry and attempt tracking ([sql/014_phone_otps.sql](sql/014_phone_otps.sql))
  - `kyc.verification_calls` — voice call audit trail with recording URLs ([sql/013_kyc_enhanced.sql](sql/013_kyc_enhanced.sql))
  - `notifications.messages` — in-app notification feed

---

## Upcoming / Planned

### Africa's Talking — Production Go-Live
- [ ] Register a **Sender ID** on AT dashboard (alphanumeric, max 11 chars, e.g. `MarineXch`)
- [ ] Top up AT wallet with airtime credit
- [ ] Switch `AT_SANDBOX=false` and update credentials on Render env vars
- [ ] Smoke test: send OTP to a real phone number via `/kyc/me/phone/send-otp`

### Africa's Talking — Voice Calls (future)
- [ ] Evaluate replacing Twilio voice calls with AT Voice API for cost savings on African numbers
- [ ] AT Voice: outbound calls, TTS prompts, call recording all supported
- [ ] Relevant AT docs: https://developers.africastalking.com/docs/voice

### Africa's Talking — Bulk Notifications (future)
- [ ] Migrate deal/payment SMS from Twilio `_send_sms()` to AT `send_sms()` for consistency
- [ ] Single provider = one dashboard, one wallet, lower per-SMS cost in Africa

---

_Maintained by the MarineXchange Africa engineering team._

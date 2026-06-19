# MarineXchange Africa — engineering notes for AI assistants

Read this before editing the backend. Items here are load-bearing — getting
them wrong has caused incidents in the past or would create one.

## Repository layout

- `app/` — the **canonical** FastAPI tree. `run.py` and `render.yaml` both point
  here. All work goes here.
- `backend/app/` — **legacy duplicate**, scheduled for deletion. Do NOT edit it.
  Do NOT copy fixes into it. Render does not deploy from this tree.
- `sql/` — schema migrations, executed in numeric order in the Supabase SQL editor.
- `tests/` — pytest test suite, runnable via `pytest tests/`.

## Authorization model (load-bearing — H5)

The backend connects to Postgres as the Supabase `service_role` user via
`DATABASE_URL`. **`service_role` bypasses Row-Level Security** at the
database level. This means:

1. The RLS policies declared in `sql/*.sql` are **defence in depth only** —
   they protect against direct anon/authenticated DB access from the Supabase
   client SDK (which the frontend does not use).
2. **Every API endpoint is the sole authorization gate.** There is no DB
   backstop if a route forgets to check ownership.
3. Before merging a new endpoint, audit it for: role check (`require_roles`),
   ownership check (e.g. `if str(deal["buyer_id"]) != str(actor["id"])`),
   and `require_kyc()` on transacting buyer routes.

When adding a new resource:
- Always include a role-gated dependency on the route signature.
- Always check `actor_id == resource.owner_id` inside the service function.
- Add an RLS policy to the migration anyway — for the day this assumption changes.

## Multi-worker / scheduler model

- Render is pinned to `--workers 1` in `render.yaml`. The in-process
  `AsyncIOScheduler` assumes a single worker.
- Every scheduler job is also wrapped with `@single_runner("...")` from
  `app/scheduler/job_lock.py` so that even if workers are accidentally raised
  to 2+, jobs still run exactly once per tick (Postgres advisory lock).
- New scheduler jobs MUST use this decorator. See `app/scheduler/jobs/payment_jobs.py`
  for the canonical pattern.

## Notifications: outbox > fire-and-forget

`asyncio.create_task(notification_service.send_x(...))` is the legacy pattern.
For new code:

- Caller awaits `outbox.enqueue_email(...)` or `outbox.enqueue_sms(...)`.
- The `outbox_drain` scheduler job retries delivery with exponential backoff
  up to 5 attempts before marking the row `abandoned`.
- For user-facing OTPs (deal acceptance, phone verification) keep the direct
  send because the user is waiting — but enqueue the *secondary* admin/audit
  notifications via the outbox.

## Webhook signatures

External webhooks reaching the API are required to carry an HMAC-SHA256 `sig`
query parameter signed with `AT_WEBHOOK_SECRET`. Helpers in
`app/core/webhook_sig.py`. The verifier fails closed in production (503) if
the secret is unset.

## Auth / lockout / rate limits

- Per-route: `@limiter.limit(AUTH_LIMIT)` from `app/core/rate_limit.py` on
  every auth-shaped endpoint.
- Per-account: `app/core/lockout.py` adds an email-keyed counter — 5 failures
  in 15 minutes locks the account for 30 minutes regardless of source IP.
- Supabase auth clients used for session mutation (`sign_in_with_password`,
  `set_session`, `sign_out`) MUST be per-call, never shared singletons.
  Use `_new_supabase_client()` in `auth_service.py`.

## Audit logs

`audit.logs` is INSERT-only (DB trigger). `write_audit_log()` swallows DB
failures for ordinary actions but **re-raises for any action in
`CRITICAL_AUDIT_ACTIONS`** so the caller's transaction rolls back. Adding a
new action that materially affects money or KYC status? Add it to the set.

## Things never to do

- `git add -A`. The working tree contains the legacy `backend/` mirror, vendor
  docs, and ad-hoc test scripts. Always stage by file path.
- Edit `backend/app/`. It will be deleted.
- Add `Co-Authored-By` lines to commits (per user preference).
- Force-push to `master`.
- Skip `--no-verify` on commits/pushes.
- Return raw exception messages to clients in production.
- Mix the deal `payment_account` table id and the deal id — both are UUIDs and
  past bugs have come from this.

## Deployment

- Backend: Render, root `app/main:app`, `--workers 1`. `render.yaml` is authoritative.
- Frontend: Vercel, `frontend/` directory, push to `main`.
- DB / storage: Supabase (eu-west-1).
- Secrets: Render dashboard. Rotation needed if a developer machine's
  `backend/.env` has been compromised — that file is gitignored but exists on
  multiple dev workstations.

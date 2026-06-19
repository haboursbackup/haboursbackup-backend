-- ═══════════════════════════════════════════════════════════════════════════
-- Phase 16: Notification outbox (H4)
-- Run AFTER 015_auth_lockouts.sql.
--
-- Fire-and-forget asyncio.create_task() loses exceptions. The outbox pattern
-- writes a row first, then a scheduled job retries delivery with exponential
-- backoff. Callers can stop awaiting send results; the outbox guarantees
-- at-least-once delivery within the retention window.
-- ═══════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS notifications.outbox (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kind            TEXT NOT NULL CHECK (kind IN ('email', 'sms')),
    recipient       TEXT NOT NULL,
    subject         TEXT,                          -- email only
    body            TEXT NOT NULL,
    html            TEXT,                          -- email only
    category        TEXT,                          -- routing/analytics tag
    related_resource_type TEXT,
    related_resource_id   TEXT,

    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                        'pending', 'sent', 'failed', 'abandoned'
                    )),
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at         TIMESTAMPTZ,

    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_outbox_pending
    ON notifications.outbox (next_attempt_at)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_outbox_recipient_recent
    ON notifications.outbox (recipient, created_at DESC);

ALTER TABLE notifications.outbox ENABLE ROW LEVEL SECURITY;

-- Admins only; backend uses service role and bypasses RLS.
DROP POLICY IF EXISTS "admin_all_outbox" ON notifications.outbox;
CREATE POLICY "admin_all_outbox" ON notifications.outbox
    FOR ALL USING (
        EXISTS (
            SELECT 1 FROM public.profiles p
            WHERE p.id = auth.uid() AND 'admin' = ANY(p.roles)
        )
    );

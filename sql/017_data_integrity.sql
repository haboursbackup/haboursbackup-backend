-- ═══════════════════════════════════════════════════════════════════════════
-- Phase 17: Data-integrity hardening (M1, M2, M6, M10)
-- Run AFTER 016_notification_outbox.sql.
-- ═══════════════════════════════════════════════════════════════════════════

-- ── M1: cap KYC resubmission attempts at the DB level ─────────────────────
-- App code enforces MAX_RESUBMISSION_ATTEMPTS (3) in start_resubmission, but a
-- direct DB write could bypass that. Belt + braces.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.table_constraints
        WHERE constraint_name = 'kyc_submissions_cycle_number_cap'
          AND table_schema = 'kyc'
          AND table_name = 'submissions'
    ) THEN
        ALTER TABLE kyc.submissions
            ADD CONSTRAINT kyc_submissions_cycle_number_cap
            CHECK (cycle_number BETWEEN 1 AND 10);
    END IF;
END $$;


-- ── M2: assert finance.payment_schedule_items.amount sums to ±1.00 of deal ─
-- The app validates this at creation in admin_create_schedule, but installments
-- can be mutated by privileged admins thereafter. A constraint trigger catches
-- post-creation tampering.
CREATE OR REPLACE FUNCTION finance.assert_schedule_sum_matches_deal()
RETURNS TRIGGER AS $$
DECLARE
    deal_total       NUMERIC(18, 2);
    deal_currency    TEXT;
    items_total      NUMERIC(18, 2);
    items_currency   TEXT;
    diff             NUMERIC(18, 2);
BEGIN
    -- Aggregate by deal_id of whichever row is being mutated
    SELECT total_price, currency INTO deal_total, deal_currency
    FROM finance.deals
    WHERE id = COALESCE(NEW.deal_id, OLD.deal_id);

    IF deal_total IS NULL THEN
        RETURN COALESCE(NEW, OLD);
    END IF;

    -- For full_payment deals the schedule should cover total_price; for
    -- financing deals the schedule covers total_amount_payable, which is
    -- already (total_price + finance_charge). Pick the deal type's correct
    -- target by joining finance.deals.deal_type.
    DECLARE deal_type_v TEXT;
    BEGIN
        SELECT deal_type INTO deal_type_v
        FROM finance.deals
        WHERE id = COALESCE(NEW.deal_id, OLD.deal_id);
    END;

    IF deal_type_v = 'financing' THEN
        SELECT total_amount_payable INTO deal_total
        FROM finance.deals
        WHERE id = COALESCE(NEW.deal_id, OLD.deal_id);
    END IF;

    SELECT COALESCE(SUM(amount), 0), MAX(currency)
    INTO items_total, items_currency
    FROM finance.payment_schedule_items
    WHERE deal_id = COALESCE(NEW.deal_id, OLD.deal_id);

    diff := ABS(COALESCE(items_total, 0) - COALESCE(deal_total, 0));

    -- Schedules under construction may temporarily not sum; only enforce
    -- once the schedule is created (i.e. >= 1 item exists post-statement).
    IF items_total > 0 AND diff > 1.00 THEN
        RAISE EXCEPTION
            'payment_schedule_items.amount total (%) does not match deal target (%) within ±1.00 tolerance for deal %',
            items_total, deal_total, COALESCE(NEW.deal_id, OLD.deal_id);
    END IF;

    -- Currency must be consistent across all items
    IF items_currency IS NOT NULL AND deal_currency IS NOT NULL
       AND items_currency <> deal_currency THEN
        RAISE EXCEPTION
            'payment_schedule_items.currency (%) does not match deal currency (%)',
            items_currency, deal_currency;
    END IF;

    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_assert_schedule_sum ON finance.payment_schedule_items;
CREATE CONSTRAINT TRIGGER trg_assert_schedule_sum
    AFTER INSERT OR UPDATE OR DELETE ON finance.payment_schedule_items
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION finance.assert_schedule_sum_matches_deal();


-- ── M6: indexes on purchase_requests ──────────────────────────────────────
-- Heaviest queries: list by buyer, filter by status, find by agent.
-- The 004 migration created none.
CREATE INDEX IF NOT EXISTS idx_purchase_requests_buyer_id
    ON marketplace.purchase_requests (buyer_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_purchase_requests_status
    ON marketplace.purchase_requests (status)
    WHERE status NOT IN ('cancelled', 'completed');

CREATE INDEX IF NOT EXISTS idx_purchase_requests_reviewed_by
    ON marketplace.purchase_requests (reviewed_by)
    WHERE reviewed_by IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_purchase_requests_product_id
    ON marketplace.purchase_requests (product_id);


-- ── M10: confirm/install audit-log immutability trigger ───────────────────
-- We document audit.logs as INSERT-only. Enforce it.
CREATE OR REPLACE FUNCTION audit.refuse_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'audit.logs is INSERT-only; UPDATE/DELETE refused';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_audit_logs_immutable ON audit.logs;
CREATE TRIGGER trg_audit_logs_immutable
    BEFORE UPDATE OR DELETE ON audit.logs
    FOR EACH ROW EXECUTE FUNCTION audit.refuse_mutation();

-- Same for kyc.reviews — agent and admin assessments must not be silently overwritten.
CREATE OR REPLACE FUNCTION kyc.refuse_review_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'kyc.reviews is INSERT-only; UPDATE/DELETE refused. Append a new review row instead.';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_kyc_reviews_immutable ON kyc.reviews;
CREATE TRIGGER trg_kyc_reviews_immutable
    BEFORE UPDATE OR DELETE ON kyc.reviews
    FOR EACH ROW EXECUTE FUNCTION kyc.refuse_review_mutation();

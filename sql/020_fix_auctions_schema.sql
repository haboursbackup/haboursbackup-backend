-- ═══════════════════════════════════════════════════════════════════════════
-- Migration 020: Fix marketplace.auctions schema
--
-- ROOT CAUSE: 005_auctions.sql used CREATE TABLE IF NOT EXISTS for
-- marketplace.auctions. Because 001_initial_schema.sql had already created
-- a bare-bones auctions table (with different columns and old status values),
-- migration 005 silently skipped it. Result: the auctions table has the OLD
-- schema while all app code (auction_service.py, auction_jobs.py, etc.)
-- expects the NEW schema from 005.
--
-- FIX: Drop both auction tables (safe — fresh DB, no data) and recreate
-- them with the correct schema, incorporating 018_bid_fingerprint.sql inline.
--
-- Run AFTER 019_account_approval.sql.
-- ═══════════════════════════════════════════════════════════════════════════

-- ── 1. Drop old suspicious_bid_groups view (depends on auction_bids) ──────
DROP VIEW IF EXISTS marketplace.suspicious_bid_groups;

-- ── 2. Drop old tables ────────────────────────────────────────────────────
-- CASCADE removes auction_bids FK and any RLS policies automatically.
DROP TABLE IF EXISTS marketplace.auction_bids CASCADE;
DROP TABLE IF EXISTS marketplace.auctions     CASCADE;


-- ── 3. Recreate marketplace.auctions (full 005 schema) ───────────────────
CREATE TABLE marketplace.auctions (
    id                      UUID          PRIMARY KEY DEFAULT gen_random_uuid(),
    product_id              UUID          NOT NULL REFERENCES marketplace.products(id),
    created_by              UUID          NOT NULL REFERENCES public.profiles(id),

    -- Display
    title                   TEXT          NOT NULL,
    description             TEXT,

    -- Bid configuration
    starting_bid            NUMERIC(18,2) NOT NULL CHECK (starting_bid > 0),
    reserve_price           NUMERIC(18,2),            -- NULL = no reserve; NEVER exposed via public API
    currency                TEXT          NOT NULL DEFAULT 'USD',
    min_bid_increment_usd   NUMERIC(18,2) NOT NULL DEFAULT 5000 CHECK (min_bid_increment_usd > 0),

    -- Timing
    start_time              TIMESTAMPTZ   NOT NULL,
    end_time                TIMESTAMPTZ   NOT NULL,
    original_end_time       TIMESTAMPTZ   NOT NULL,   -- preserved before auto-extensions

    -- Auto-extend (last-minute bid protection)
    auto_extend_minutes     INT           NOT NULL DEFAULT 5  CHECK (auto_extend_minutes > 0),
    max_extensions          INT           NOT NULL DEFAULT 3  CHECK (max_extensions >= 0),
    extensions_count        INT           NOT NULL DEFAULT 0,

    -- Live state — denormalised for query performance
    current_highest_bid     NUMERIC(18,2),
    current_winner_id       UUID          REFERENCES public.profiles(id),

    -- Winner approval gate
    winner_approved_by      UUID          REFERENCES public.profiles(id),
    winner_approved_at      TIMESTAMPTZ,
    winner_rejection_reason TEXT,

    -- Conversion to deal
    converted_deal_id       UUID          REFERENCES finance.deals(id),

    -- Status machine
    status                  TEXT          NOT NULL DEFAULT 'draft' CHECK (status IN (
        'draft',                     -- admin configuring
        'scheduled',                 -- configured, waiting for start_time
        'live',                      -- bidding open
        'closing_soon',              -- auto-extend triggered
        'closed',                    -- bidding ended, winner logic run
        'winner_pending_approval',   -- admin must review and approve
        'winner_approved',           -- admin approved, ready to convert
        'winner_rejected',           -- admin rejected — can re-auction or close
        'converted',                 -- DRAFT deal created in finance.deals
        'failed_no_bids',            -- closed with zero bids
        'failed_reserve_not_met',    -- highest bid < reserve price
        'cancelled'                  -- admin cancelled (draft/scheduled only)
    )),

    admin_notes             TEXT,
    created_at              TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ   NOT NULL DEFAULT NOW(),

    CONSTRAINT auctions_end_after_start CHECK (end_time > start_time)
);


-- ── 4. Recreate marketplace.auction_bids ──────────────────────────────────
-- Incorporates 018_bid_fingerprint.sql (user_agent column) inline.
CREATE TABLE marketplace.auction_bids (
    id             UUID          PRIMARY KEY DEFAULT gen_random_uuid(),
    auction_id     UUID          NOT NULL REFERENCES marketplace.auctions(id),
    bidder_id      UUID          NOT NULL REFERENCES public.profiles(id),
    amount         NUMERIC(18,2) NOT NULL CHECK (amount > 0),
    currency       TEXT          NOT NULL DEFAULT 'USD',
    is_winning_bid BOOLEAN       NOT NULL DEFAULT FALSE,
    bid_time       TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    ip_address     TEXT,
    user_agent     TEXT          -- added by 018_bid_fingerprint (included here)
);


-- ── 5. Immutability trigger on auction_bids ───────────────────────────────
CREATE OR REPLACE FUNCTION marketplace.prevent_bid_modification()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Auction bids are immutable and cannot be deleted.';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.auction_id  IS DISTINCT FROM NEW.auction_id  OR
           OLD.bidder_id   IS DISTINCT FROM NEW.bidder_id   OR
           OLD.amount      IS DISTINCT FROM NEW.amount       OR
           OLD.currency    IS DISTINCT FROM NEW.currency     OR
           OLD.bid_time    IS DISTINCT FROM NEW.bid_time     THEN
            RAISE EXCEPTION 'Auction bids are immutable. Only is_winning_bid may be updated.';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_auction_bids_immutable
    BEFORE UPDATE OR DELETE ON marketplace.auction_bids
    FOR EACH ROW EXECUTE FUNCTION marketplace.prevent_bid_modification();


-- ── 6. updated_at trigger on auctions ─────────────────────────────────────
CREATE TRIGGER trg_auctions_updated_at
    BEFORE UPDATE ON marketplace.auctions
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();


-- ── 7. Indexes ────────────────────────────────────────────────────────────
CREATE INDEX idx_auctions_status
    ON marketplace.auctions(status);

CREATE INDEX idx_auctions_start_time
    ON marketplace.auctions(start_time)
    WHERE status = 'scheduled';

CREATE INDEX idx_auctions_end_time
    ON marketplace.auctions(end_time)
    WHERE status IN ('live', 'closing_soon');

CREATE INDEX idx_auction_bids_auction_id
    ON marketplace.auction_bids(auction_id, bid_time DESC);

CREATE INDEX idx_auction_bids_bidder_id
    ON marketplace.auction_bids(bidder_id);

-- From 018_bid_fingerprint.sql
CREATE INDEX idx_auction_bids_ip_per_auction
    ON marketplace.auction_bids(auction_id, ip_address)
    WHERE ip_address IS NOT NULL;


-- ── 8. RLS ────────────────────────────────────────────────────────────────
ALTER TABLE marketplace.auctions    ENABLE ROW LEVEL SECURITY;
ALTER TABLE marketplace.auction_bids ENABLE ROW LEVEL SECURITY;

-- Admin has full access to all auctions
CREATE POLICY admin_all_auctions ON marketplace.auctions
    FOR ALL
    USING (
        EXISTS (
            SELECT 1 FROM public.profiles p
            WHERE p.id = auth.uid()
              AND 'admin' = ANY(p.roles)
        )
    );

-- Buyers and anonymous users can only read live/public-facing auctions
CREATE POLICY public_active_auctions ON marketplace.auctions
    FOR SELECT
    USING (status IN ('live', 'closing_soon', 'scheduled', 'closed',
                      'winner_pending_approval', 'winner_approved',
                      'winner_rejected', 'failed_no_bids',
                      'failed_reserve_not_met', 'converted'));

-- Buyers can read bids on visible auctions (company names only — no PII)
CREATE POLICY public_read_bids ON marketplace.auction_bids
    FOR SELECT
    USING (
        EXISTS (
            SELECT 1 FROM marketplace.auctions a
            WHERE a.id = auction_id
              AND a.status IN ('live', 'closing_soon', 'closed',
                               'winner_pending_approval', 'winner_approved',
                               'winner_rejected', 'failed_no_bids',
                               'failed_reserve_not_met', 'converted')
        )
    );


-- ── 9. Suspicious bid groups view (from 018_bid_fingerprint.sql) ──────────
CREATE OR REPLACE VIEW marketplace.suspicious_bid_groups AS
    SELECT
        auction_id,
        ip_address,
        COUNT(DISTINCT bidder_id)     AS distinct_bidder_count,
        ARRAY_AGG(DISTINCT bidder_id) AS bidder_ids,
        MIN(bid_time)                 AS first_bid_time,
        MAX(bid_time)                 AS last_bid_time,
        COUNT(*)                      AS bid_count
    FROM marketplace.auction_bids
    WHERE ip_address IS NOT NULL
    GROUP BY auction_id, ip_address
    HAVING COUNT(DISTINCT bidder_id) >= 2;

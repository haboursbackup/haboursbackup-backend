-- ═══════════════════════════════════════════════════════════════════════════
-- Phase 18: Bid-shielding fingerprints (M11)
-- Run AFTER 017_data_integrity.sql.
--
-- Adds user_agent + a simple index pattern for detecting the classic auction
-- fraud where two accounts on the same IP take turns bidding up the price.
-- ═══════════════════════════════════════════════════════════════════════════

ALTER TABLE marketplace.auction_bids
    ADD COLUMN IF NOT EXISTS user_agent TEXT;

-- Composite index over (auction_id, ip_address) helps the admin "show me all
-- bidders sharing an IP on this auction" query.
CREATE INDEX IF NOT EXISTS idx_auction_bids_ip_per_auction
    ON marketplace.auction_bids (auction_id, ip_address)
    WHERE ip_address IS NOT NULL;

-- View for the admin dashboard: groups of bidders sharing an IP on a single auction.
-- Two or more distinct bidder_ids on the same IP within one auction is the
-- canonical bid-shielding signature.
CREATE OR REPLACE VIEW marketplace.suspicious_bid_groups AS
    SELECT
        auction_id,
        ip_address,
        COUNT(DISTINCT bidder_id)         AS distinct_bidder_count,
        ARRAY_AGG(DISTINCT bidder_id)     AS bidder_ids,
        MIN(bid_time)                     AS first_bid_time,
        MAX(bid_time)                     AS last_bid_time,
        COUNT(*)                          AS bid_count
    FROM marketplace.auction_bids
    WHERE ip_address IS NOT NULL
    GROUP BY auction_id, ip_address
    HAVING COUNT(DISTINCT bidder_id) >= 2;

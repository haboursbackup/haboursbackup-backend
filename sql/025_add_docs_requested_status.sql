-- Migration 025: Add 'docs_requested' to purchase_requests status machine
-- The code in purchase_request_service.py sets this status when an agent
-- requests documents from a buyer, but migration 024 omitted the constraint update.

ALTER TABLE marketplace.purchase_requests
    DROP CONSTRAINT IF EXISTS purchase_requests_status_check;

ALTER TABLE marketplace.purchase_requests
    ADD CONSTRAINT purchase_requests_status_check
    CHECK (status IN (
        'submitted',
        'agent_assigned',
        'docs_requested',
        'under_review',
        'approved',
        'rejected',
        'converted',
        'cancelled'
    ));

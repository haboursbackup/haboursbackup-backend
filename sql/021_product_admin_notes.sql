-- Migration 021: Add admin_notes to marketplace.products
-- Referenced by service code for approve/request_corrections decisions.

ALTER TABLE marketplace.products
    ADD COLUMN IF NOT EXISTS admin_notes TEXT;

COMMENT ON COLUMN marketplace.products.admin_notes IS
    'Internal admin notes attached during approval or corrections decisions. Not shown to buyers.';

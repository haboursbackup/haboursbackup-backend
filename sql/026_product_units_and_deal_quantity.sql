-- Migration 026: available_units on products, quantity on deals
-- available_units = NULL means single unique asset (e.g. one ship)
-- When units reach 0 on deal conversion, product status flips to 'sold'.
-- Seller can top up units → product returns to 'active' via the service layer.

ALTER TABLE marketplace.products
  ADD COLUMN IF NOT EXISTS available_units INTEGER
    CHECK (available_units IS NULL OR available_units > 0);

ALTER TABLE finance.deals
  ADD COLUMN IF NOT EXISTS quantity INTEGER NOT NULL DEFAULT 1
    CHECK (quantity > 0);

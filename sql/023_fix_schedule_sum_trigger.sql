-- Migration 023: Fix PL/pgSQL scoping bug in assert_schedule_sum_matches_deal
-- deal_type_v was declared in an inner block but referenced outside it —
-- PostgreSQL interpreted it as a column name, causing UndefinedColumnError
-- on every payment_schedule_items INSERT.

CREATE OR REPLACE FUNCTION finance.assert_schedule_sum_matches_deal()
RETURNS TRIGGER AS $$
DECLARE
    deal_total       NUMERIC(18, 2);
    deal_currency    TEXT;
    deal_type_v      TEXT;
    items_total      NUMERIC(18, 2);
    items_currency   TEXT;
    diff             NUMERIC(18, 2);
BEGIN
    SELECT total_price, currency, deal_type
    INTO deal_total, deal_currency, deal_type_v
    FROM finance.deals
    WHERE id = COALESCE(NEW.deal_id, OLD.deal_id);

    IF deal_total IS NULL THEN
        RETURN COALESCE(NEW, OLD);
    END IF;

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

    IF items_total > 0 AND diff > 1.00 THEN
        RAISE EXCEPTION
            'payment_schedule_items.amount total (%) does not match deal target (%) within ±1.00 tolerance for deal %',
            items_total, deal_total, COALESCE(NEW.deal_id, OLD.deal_id);
    END IF;

    IF items_currency IS NOT NULL AND deal_currency IS NOT NULL
       AND items_currency <> deal_currency THEN
        RAISE EXCEPTION
            'payment_schedule_items.currency (%) does not match deal currency (%)',
            items_currency, deal_currency;
    END IF;

    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

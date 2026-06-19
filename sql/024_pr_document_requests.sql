-- Migration 024: Create marketplace.pr_document_requests table
-- This table stores document requests that buyer agents create for purchase requests.
-- Referenced by purchase_request_service.py but was never added to the schema.

CREATE TABLE IF NOT EXISTS marketplace.pr_document_requests (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id      UUID NOT NULL REFERENCES marketplace.purchase_requests(id) ON DELETE CASCADE,
    agent_id        UUID NOT NULL REFERENCES public.profiles(id),
    document_name   TEXT NOT NULL,
    reason          TEXT,
    priority        TEXT NOT NULL DEFAULT 'required' CHECK (priority IN ('required', 'recommended')),
    status          TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'uploaded', 'approved', 'rejected', 'waived')),
    storage_path    TEXT,
    file_name       TEXT,
    fulfilled_at    TIMESTAMPTZ,
    review_notes    TEXT,
    reviewed_at     TIMESTAMPTZ,
    waive_reason    TEXT,
    waived_at       TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS pr_doc_requests_request_id_idx
    ON marketplace.pr_document_requests (request_id);

CREATE INDEX IF NOT EXISTS pr_doc_requests_agent_id_idx
    ON marketplace.pr_document_requests (agent_id);

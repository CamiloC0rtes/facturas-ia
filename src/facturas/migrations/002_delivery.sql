-- Leased relay claims and delayed retries. All dates use the DB clock.
ALTER TABLE outbox_events ADD COLUMN claim_token uuid;
ALTER TABLE outbox_events ADD COLUMN claim_until timestamptz;
ALTER TABLE outbox_events ADD COLUMN attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0);
ALTER TABLE outbox_events ADD COLUMN available_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE outbox_events ADD CONSTRAINT outbox_claim_pair
    CHECK ((claim_token IS NULL) = (claim_until IS NULL));
ALTER TABLE processing_jobs ADD COLUMN available_at timestamptz NOT NULL DEFAULT now();
CREATE INDEX outbox_ready_idx ON outbox_events (available_at, created_at)
    WHERE published_at IS NULL;
CREATE INDEX jobs_expired_lease_idx ON processing_jobs (lease_until)
    WHERE status = 'PROCESSING';
CREATE INDEX jobs_retry_idx ON processing_jobs (available_at)
    WHERE status = 'RETRY_PENDING';

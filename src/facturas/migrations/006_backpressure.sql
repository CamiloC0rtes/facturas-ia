-- PR-07b: admission backpressure support and audited DLQ replay.
-- Applied migrations 001-005 are not modified.

-- Active (non-terminal) jobs per tenant, for admission quotas.
CREATE INDEX jobs_active_tenant_idx ON processing_jobs (tenant_id, created_at)
    WHERE status IN ('PENDING','PROCESSING','RETRY_PENDING');

-- Every dead-lettered message handled by an operator. The message body is not
-- stored, only its hash and the ids it referenced.
CREATE TABLE dlq_replays (
    replay_id uuid PRIMARY KEY,
    actor text NOT NULL CHECK (length(actor) BETWEEN 1 AND 200),
    reason text NOT NULL CHECK (length(reason) BETWEEN 1 AND 1000),
    message_id text,
    body_sha256 text NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
    tenant_id uuid,
    job_id uuid,
    job_status text,
    outcome text NOT NULL CHECK (outcome IN (
        'REQUEUED_VIA_OUTBOX','DISCARDED_TERMINAL','DISCARDED_IN_PROGRESS',
        'DISCARDED_UNKNOWN_JOB','DISCARDED_INVALID')),
    created_at timestamptz NOT NULL DEFAULT now()
);

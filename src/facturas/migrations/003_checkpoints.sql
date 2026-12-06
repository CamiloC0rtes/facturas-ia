-- PR-05a: durable stage checkpoints, external-call intent markers and a
-- bounded attempt budget. Applied migrations 001/002 are not modified.
--
-- stage_artifacts rows belong to exactly one job of one tenant: outputs are
-- never shared across jobs or tenants. cache_key already covers the input hash,
-- the algorithm/schema version and previous-stage dependencies, so a changed
-- input or version simply misses and is recomputed.
CREATE TABLE stage_artifacts (
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    stage text NOT NULL CHECK (stage IN ('TEXT_READY','LLM_INTENT','EXTRACTED')),
    cache_key text NOT NULL CHECK (cache_key ~ '^[0-9a-f]{64}$'),
    input_hash text NOT NULL CHECK (input_hash ~ '^[0-9a-f]{64}$'),
    algorithm_version text NOT NULL CHECK (algorithm_version <> ''),
    job_version bigint NOT NULL CHECK (job_version > 0),
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, job_id, stage, cache_key),
    FOREIGN KEY (tenant_id, job_id) REFERENCES processing_jobs (tenant_id, job_id)
);

-- Attempt budget. attempts is incremented on every claim.
ALTER TABLE processing_jobs ADD COLUMN max_attempts integer NOT NULL DEFAULT 3
    CHECK (max_attempts > 0);
-- Version of the current attempt when it was claimed by a worker that records
-- intent before every external call. NULL (or a different version) means the
-- attempt cannot prove that no external inference happened: review, never retry.
ALTER TABLE processing_jobs ADD COLUMN checkpoint_epoch bigint;

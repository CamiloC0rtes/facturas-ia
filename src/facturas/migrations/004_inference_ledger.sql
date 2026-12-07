-- PR-06: durable inference ledger. Applied migrations 001-003 are not modified.
--
-- llm_inferences: one row per logical inference inside a tenant. fingerprint
-- covers provider, model, prompt/schema versions and the exact canonical
-- request (parameters and content). The request itself is not stored.
CREATE TABLE llm_inferences (
    tenant_id uuid NOT NULL,
    inference_id uuid NOT NULL,
    fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    provider text NOT NULL CHECK (provider <> ''),
    model text NOT NULL CHECK (model <> ''),
    prompt_version text,
    schema_version text NOT NULL CHECK (schema_version <> ''),
    status text NOT NULL DEFAULT 'PENDING' CHECK (status IN (
        'PENDING','IN_FLIGHT','COMPLETED','UNKNOWN','REJECTED','REJECTED_PERMANENT',
        'INVALID_OUTPUT','RETRY_AUTHORIZED')),
    lease_token uuid,
    lease_until timestamptz,
    current_attempt_id uuid,
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    response jsonb,
    reuse_count integer NOT NULL DEFAULT 0 CHECK (reuse_count >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, inference_id),
    UNIQUE (tenant_id, fingerprint),
    CHECK ((lease_token IS NULL) = (lease_until IS NULL)),
    CHECK ((status = 'COMPLETED') = (response IS NOT NULL))
);

-- One row per request that may have left the process. Written (SENDING) and
-- committed before the provider call. Cost is NULL unless known or estimated.
CREATE TABLE llm_attempts (
    tenant_id uuid NOT NULL,
    attempt_id uuid NOT NULL,
    inference_id uuid NOT NULL,
    job_id uuid NOT NULL,
    job_version bigint NOT NULL,
    status text NOT NULL CHECK (status IN (
        'SENDING','COMPLETED','UNKNOWN','UNKNOWN_ACKNOWLEDGED','REJECTED',
        'REJECTED_PERMANENT','INVALID_OUTPUT')),
    error_class text,
    http_status integer,
    provider_request_id text,
    input_tokens integer CHECK (input_tokens >= 0),
    output_tokens integer CHECK (output_tokens >= 0),
    cost_status text NOT NULL DEFAULT 'UNKNOWN' CHECK (cost_status IN ('KNOWN','ESTIMATED','UNKNOWN')),
    cost_amount numeric CHECK (cost_amount >= 0),
    cost_currency text CHECK (cost_currency ~ '^[A-Z]{3}$'),
    price_source text,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    PRIMARY KEY (tenant_id, attempt_id),
    FOREIGN KEY (tenant_id, inference_id) REFERENCES llm_inferences (tenant_id, inference_id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES processing_jobs (tenant_id, job_id),
    CHECK ((cost_status = 'UNKNOWN') = (cost_amount IS NULL)),
    CHECK ((cost_amount IS NULL) = (cost_currency IS NULL))
);
CREATE INDEX llm_attempts_job_idx ON llm_attempts (tenant_id, job_id);

-- Which jobs depend on which inference (including reuse), so a job blocked by
-- an unknown or rejected inference goes to review instead of looping.
CREATE TABLE job_inferences (
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    inference_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, job_id, inference_id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES processing_jobs (tenant_id, job_id),
    FOREIGN KEY (tenant_id, inference_id) REFERENCES llm_inferences (tenant_id, inference_id)
);

-- Explicit, audited human authorization to retry an UNKNOWN/INVALID inference.
CREATE TABLE llm_retry_authorizations (
    tenant_id uuid NOT NULL,
    authorization_id uuid NOT NULL,
    inference_id uuid NOT NULL,
    previous_status text NOT NULL,
    actor text NOT NULL CHECK (length(actor) BETWEEN 1 AND 200),
    reason text NOT NULL CHECK (length(reason) BETWEEN 1 AND 1000),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, authorization_id),
    FOREIGN KEY (tenant_id, inference_id) REFERENCES llm_inferences (tenant_id, inference_id)
);

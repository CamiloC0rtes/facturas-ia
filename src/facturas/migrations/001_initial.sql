-- Initial durable admission and invoice identity schema.
-- Original payload is stored transactionally in PostgreSQL for this MVP.
CREATE TABLE uploads (
    tenant_id uuid NOT NULL,
    upload_id uuid NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    filename text NOT NULL,
    media_type text NOT NULL CHECK (media_type IN ('pdf','xml','zip')),
    payload bytea NOT NULL,
    size_bytes bigint NOT NULL CHECK (size_bytes > 0 AND size_bytes = octet_length(payload)),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, upload_id)
);
CREATE TABLE processing_jobs (
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    upload_id uuid NOT NULL,
    status text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','PROCESSING','RETRY_PENDING','COMPLETED','REVIEW_REQUIRED','FAILED')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    version bigint NOT NULL DEFAULT 0 CHECK (version >= 0),
    lease_owner text,
    lease_until timestamptz,
    result jsonb,
    error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, job_id),
    FOREIGN KEY (tenant_id, upload_id) REFERENCES uploads (tenant_id, upload_id),
    CHECK ((lease_owner IS NULL) = (lease_until IS NULL))
);
CREATE TABLE request_idempotency (
    tenant_id uuid NOT NULL,
    idempotency_key text NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 200),
    request_hash text NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
    job_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, idempotency_key),
    FOREIGN KEY (tenant_id, job_id) REFERENCES processing_jobs (tenant_id, job_id)
);
CREATE TABLE invoices (
    tenant_id uuid NOT NULL,
    invoice_id uuid NOT NULL,
    cufe text CHECK (cufe ~ '^[0-9a-f]{96}$'),
    issuer_country text NOT NULL CHECK (issuer_country ~ '^[A-Z]{2}$'),
    issuer_tax_id text NOT NULL CHECK (issuer_tax_id <> ''),
    document_type text NOT NULL CHECK (document_type <> ''),
    invoice_prefix text NOT NULL,
    invoice_number text NOT NULL CHECK (invoice_number <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, invoice_id),
    UNIQUE (tenant_id, issuer_country, issuer_tax_id, document_type, invoice_prefix, invoice_number)
);
CREATE UNIQUE INDEX invoices_cufe_uq ON invoices (tenant_id, cufe) WHERE cufe IS NOT NULL;
CREATE TABLE job_invoices (
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    invoice_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, job_id, invoice_id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES processing_jobs (tenant_id, job_id),
    FOREIGN KEY (tenant_id, invoice_id) REFERENCES invoices (tenant_id, invoice_id)
);
CREATE TABLE charge_drafts (
    tenant_id uuid NOT NULL,
    invoice_id uuid NOT NULL,
    draft_id uuid NOT NULL,
    amount numeric NOT NULL CHECK (amount >= 0 AND amount < 'Infinity'::numeric),
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    debtor_tax_id text NOT NULL CHECK (debtor_tax_id <> ''),
    due_date date NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, draft_id),
    UNIQUE (tenant_id, invoice_id),
    FOREIGN KEY (tenant_id, invoice_id) REFERENCES invoices (tenant_id, invoice_id)
);
CREATE TABLE outbox_events (
    tenant_id uuid NOT NULL,
    event_id uuid NOT NULL,
    job_id uuid NOT NULL,
    event_type text NOT NULL,
    schema_version integer NOT NULL DEFAULT 1 CHECK (schema_version > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    PRIMARY KEY (tenant_id, event_id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES processing_jobs (tenant_id, job_id)
);
CREATE INDEX outbox_pending_idx ON outbox_events (created_at) WHERE published_at IS NULL;
CREATE INDEX jobs_pending_idx ON processing_jobs (status, created_at);

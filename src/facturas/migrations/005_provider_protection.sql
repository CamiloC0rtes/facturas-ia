-- PR-07a: shared provider protection. Applied migrations 001-004 are not modified.
--
-- Limits per provider/model, global (tenant_id NULL) or per tenant. NULL in a
-- dimension means "no limit on that dimension". Managed with
-- `python -m facturas.provider_guard set-limit`.
CREATE TABLE llm_limits (
    limit_id uuid PRIMARY KEY,
    provider text NOT NULL CHECK (provider <> ''),
    model text NOT NULL CHECK (model <> ''),
    tenant_id uuid,
    rpm integer CHECK (rpm > 0),
    tpm integer CHECK (tpm > 0),
    max_concurrency integer CHECK (max_concurrency > 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX llm_limits_scope_uq ON llm_limits
    (provider, model, coalesce(tenant_id, '00000000-0000-0000-0000-000000000000'::uuid));

-- Fixed one-minute windows. Tokens are reserved from an estimate before the
-- call and corrected with reported usage afterwards.
CREATE TABLE llm_limit_windows (
    limit_id uuid NOT NULL REFERENCES llm_limits (limit_id) ON DELETE CASCADE,
    window_start timestamptz NOT NULL,
    requests integer NOT NULL DEFAULT 0 CHECK (requests >= 0),
    tokens bigint NOT NULL DEFAULT 0 CHECK (tokens >= 0),
    PRIMARY KEY (limit_id, window_start)
);

-- One shared breaker per provider/model across workers and tenants.
CREATE TABLE llm_circuits (
    provider text NOT NULL,
    model text NOT NULL,
    state text NOT NULL DEFAULT 'CLOSED' CHECK (state IN ('CLOSED','OPEN','HALF_OPEN')),
    consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    open_until timestamptz,
    cooldown_seconds integer NOT NULL DEFAULT 30 CHECK (cooldown_seconds > 0),
    probe_attempt_id uuid,
    throttled_until timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, model)
);

-- Reservation made for each attempt, to correct the window with real usage.
ALTER TABLE llm_attempts ADD COLUMN reserved_tokens integer CHECK (reserved_tokens >= 0);
ALTER TABLE llm_attempts ADD COLUMN window_start timestamptz;

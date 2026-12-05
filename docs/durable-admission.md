# Durable admission (PR-03)

The legacy POST /facturas remains synchronous from the client's perspective.
POST /v2/facturas accepts a job and commits the original bytes, request key,
job and outbox event atomically. It does not execute the job; the broker and
worker are PR-04. Do not expose the legacy endpoint or this MVP publicly.

## Development setup (PowerShell)

Use a disposable database and local credentials. Keep secrets out of git.
```powershell
$env:FACTURAS_POSTGRES_PASSWORD = "replace-with-local-password"
docker compose -f compose.postgres.yml up -d
python -m pip install -e ".[dev,postgres]"
$env:FACTURAS_DATABASE_URL = "postgresql://facturas:replace-with-local-password@localhost:5432/facturas"
python -m facturas.db
$env:FACTURAS_DURABLE_TENANT = [guid]::NewGuid().ToString()
$env:FACTURAS_DURABLE_TOKEN = [guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N")
uvicorn facturas.api:app --host 127.0.0.1 --port 8000
```
Set the same tenant UUID and secret across restarts. Generate the token once
and store it securely. URL-encode special characters in database credentials.
Migrations run explicitly, not at web-server startup. With no database URL,
the new API is disabled (503). A configured but unreachable database or missing
schema prevents startup. The temporary credential binds a single server-side
tenant; no tenant header is trusted.

## Contract

```powershell
curl.exe -i -X POST http://127.0.0.1:8000/v2/facturas -H "Authorization: Bearer $env:FACTURAS_DURABLE_TOKEN" -H "Idempotency-Key: invoice-test-001" -F "archivo=@samples/factura_nativa.pdf"
```

202 with job_id, status, replayed and status_url after commit; Location points
to GET /v2/facturas/{job_id}. Reuse the same idempotency key on transport or
commit uncertainty. Same key, same bytes and media type returns the same job;
different input returns 409. Filename is display metadata. A new key may
admit another job for the same file; fiscal identity deduplication is separate.
GET requires the same credential and returns 404 for other tenants.

Defaults: 20 MiB per file, eight concurrent admitted requests and eight DB
connections per API process. These are not global quotas, nor pre-multipart
limits. The pool waits at most five seconds for a connection. There is no
durable backlog quota or automatic retention yet.

## Design decisions

- Store payload in BYTEA for MVP atomicity; revisit storage size, WAL, backups,
  retention and S3/MinIO before production. No object-store dual write yet.
- PostgreSQL unique constraints and transaction-scoped advisory locks protect
  requests and fiscal identity. Fiscal writes serialize per tenant; no locks
  are held during OCR or inference. This assumes normal READ COMMITTED
  transactions and all fiscal writers using the repository.
- FiscalIdentity requires caller-verified canonical fields; empty prefix is
  explicit absence, not unknown. CUFE syntax is not cryptographic verification.
  Existing extraction does not yet establish all canonical fields, currency or
  signature validity. Do not infer them merely to create a draft.
- Persisted draft must match exact Decimal amount, currency, debtor and due
  date. Conflicts raise and roll back. Worker must translate them to review
  and persist result/status in the same fenced transaction (next phases).
- No live charging, broker publication, or worker lease recovery in PR-03.
- Single tenant token is a temporary local-only guard, not production auth.
  TLS, per-tenant authorization, pre-body limits, quotas and retention remain.

## Testing

Use a separate disposable PostgreSQL instance (CI provides PostgreSQL 16).
Set FACTURAS_TEST_DATABASE_URL only to that test database; tests create data
and temporarily alter a constraint to inject failure. Never point it at a
production database.

```powershell
python -m pytest -q tests/test_postgres.py tests/test_api_durable.py
```

Ordinary CI without this variable skips database-dependent tests. The dedicated
PostgreSQL job runs them with a real DB and no paid provider calls.

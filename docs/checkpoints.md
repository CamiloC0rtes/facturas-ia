# Durable checkpoints (PR-05a)

Requires migrations 001–003 (`python -m facturas.db`). Builds on
docs/durable-admission.md and docs/durable-delivery.md. Local development
only; do not expose publicly.

## What changes

The worker (`python -m facturas.worker`) now persists expensive stage outputs
in `stage_artifacts` and resumes from them on a new attempt:

| Stage | When it is written | Payload |
|---|---|---|
| `TEXT_READY` | After native text/OCR of a PDF (also the PDF inside a ZIP and the CUFE cross-check PDF) | `TextoDocumento` |
| `LLM_INTENT` | Before an external inference request leaves the process | provider, model, prompt version, mode (no document content) |
| `EXTRACTED` | After structured extraction (rules, LLM or vision) | `FacturaExtraida` as JSON (Decimal as exact strings, ISO dates) |

XML parsing, validation and the final decision are cheap, local and
deterministic: they are recomputed, not checkpointed. The alternate OCR used
by vision grounding is also recomputed if an attempt is interrupted.

Each artifact belongs to one job of one tenant and is never reused across
jobs or tenants. Its `cache_key` covers the stage, the input hash
(PDF bytes for text and vision, extracted text for text extraction) and the
algorithm version (`texto-v1` with DPI and native-text threshold; extractor
name, model, prompt version, mode and output schema). A changed input or
version misses and is recomputed.

## Fencing

Every checkpoint write runs in one short transaction that first locks the job
row (`FOR SHARE`) and checks `status='PROCESSING'`, `lease_owner`, `version`
and lease validity against the database clock. A stale worker raises
`LostLease` and writes nothing. No transaction is held during OCR or provider
I/O. First writer wins on a key; intent markers are exclusive.

## Retry policy

A failed or abandoned attempt leaves `PROCESSING` through one decision, shared
by the worker (`release_after_failure`, fenced) and the reconciler
(`recover_expired`, row-locked):

1. Attempt not claimed under the intent protocol (`checkpoint_epoch` differs
   from the job version, e.g. a pre-PR-05 worker) → `REVIEW_REQUIRED`
   (`WORKER_LEASE_EXPIRED` or `PROCESSING_UNCERTAIN`).
2. Any `LLM_INTENT` without its `EXTRACTED` → `REVIEW_REQUIRED`
   (`LLM_OUTCOME_UNKNOWN`). The provider may have been charged; the outcome is
   unknown. Never retried automatically. A missing checkpoint is not treated as
   proof that no call happened.
3. `attempts >= max_attempts` (default 3) → `REVIEW_REQUIRED`
   (`ATTEMPTS_EXHAUSTED`), so a poison document reaches a person instead of
   looping.
4. Otherwise → `RETRY_PENDING` with `available_at` = exponential backoff
   (5 s base, 300 s cap, 50–100 % jitter) and a delayed outbox event in the
   same transaction.

A provider timeout or disconnection after the intent marker is case 2. A local
failure (corrupt input reaching an exception, OCR pool error, processing
deadline with no external call in flight) is case 4. A notification that
arrives before `available_at` is acknowledged without work; the delayed event
or the reconciler delivers it later.

Retry notifications reuse the `job.accepted` contract (meaning "job ready to
claim"), so workers deployed before this change still accept them. Processors
without `durable_checkpoints` (e.g. `PipelineProcessor(ocr)` without a
repository) keep PR-04 behaviour: any failure goes to review.

## Validation

`tests/test_checkpoints.py` (CI `postgres` job) uses real PostgreSQL, the real
worker and pipeline, in-process OCR with call counting and a deterministic fake
provider; no paid calls. Covered: local failure → delayed retry → resume
without repeating OCR; crash after persisted extraction → no second inference;
crash or timeout after intent → review without retry; previous intent blocks a
forced retry; stale owner and stale version cannot write; tenant isolation;
version change invalidates; exact Decimal round trip; attempt budget; legacy
claims stay conservative. Worker branches are unit-tested in
`tests/test_worker.py`.

## Not yet (PR-05b and later)

- Transactional finalization with verified fiscal identity, unique draft and
  conflict handling; `COMPLETED` is still not produced and automatic
  decisions remain converted to review (PR-05b).
- Inference ledger with attempts, usage, costs and provider reconciliation of
  `UNKNOWN` (PR-06).
- Cancelling a timed-out attempt does not stop native OCR already running in
  the process pool; a retry can overlap it (PR-07).
- Artifacts contain OCR text and extracted fields (personal data). They share
  the protection of the stored upload; retention and deletion are PR-08.

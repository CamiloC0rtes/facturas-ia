# Transactional finalization and fiscal identity (PR-05b)

Builds on docs/checkpoints.md. No new migration: it uses the `invoices`,
`job_invoices` and `charge_drafts` tables from 001. Local development only.

## Verification policy

The worker reads `FACTURAS_FISCAL_VERIFIER` at startup and refuses unknown
values.

| Value | Behaviour |
|---|---|
| unset / `none` (default) | Nothing is verified. Every automatic decision goes to review (`IDENTITY_UNVERIFIED`), as in PR-04. |
| `xml-structural-unsigned` | Accepts a complete, consistent DIAN XML (below). **Does not verify the XAdES signature or query the DIAN: a forged XML passes.** Fixtures and demos only. |

Cryptographic verification, DIAN status queries and the production identity
policy are PR-08. Do not enable the structural policy with real data or
outside a disposable environment.

## What a verified identity requires

Only `fuente == "xml_dian"` results can create a draft; PDF, LLM and vision
results never do. From the invoice XML, every field must be explicit:

- issuer country (`cac:Country/cbc:IdentificationCode` of the supplier);
- issuer NIT (digits, check digit excluded) and debtor NIT;
- document type (`cbc:InvoiceTypeCode`);
- prefix from the DIAN extension (`sts:InvoiceControl/sts:AuthorizedInvoices/sts:Prefix`);
  an explicitly empty prefix is accepted, a missing one is not, and `cbc:ID`
  must start with it and contain a consecutive after it;
- CUFE (96 hex);
- currency (`cbc:DocumentCurrencyCode`), equal to the `currencyID` of
  `PayableAmount`; never assumed to be COP;
- payable amount (positive Decimal) and due date (`DueDate` or
  `PaymentDueDate`); the 30-day default of the legacy pipeline is not used;
- every DIAN ApplicationResponse in the package says `02` and references the
  same CUFE.

The first missing or inconsistent field becomes the review reason (for example
`identidad fiscal no verificada: moneda_ausente`). The verified identity must
also match the extraction the domain rules approved (issuer, debtor, amount,
due date); otherwise `IDENTITY_INCONSISTENT`.

## One transaction

After processing (never during OCR or provider I/O), `Finalizer.finalize`:

1. locks the job row and checks owner, version and lease (`LostLease`
   otherwise: nothing is written and the message is rejected);
2. inside a savepoint, resolves the invoice by business key or CUFE, links the
   job and inserts the draft, or reuses an identical existing draft;
3. on `IdentityConflict` (CUFE or business key pointing to another invoice) or
   `DraftConflict` (different amount, currency, debtor or due date), rolls back
   only the savepoint: no invoice, link or draft from this job remains, the
   existing draft is not modified, and the job becomes `REVIEW_REQUIRED` /
   `FISCAL_CONFLICT`;
4. writes the terminal status and result in the same commit.

| Outcome | Status | error_code | result |
|---|---|---|---|
| Verified, new draft | `COMPLETED` | – | `cobro`, `borrador.creado = true` |
| Verified, invoice already had the same draft | `COMPLETED` | – | same `draft_id`, `creado = false`, warning `factura_ya_registrada` |
| Not verified / not fiscal source | `REVIEW_REQUIRED` | `IDENTITY_UNVERIFIED` | `cobro = null` |
| Verified but differs from extraction | `REVIEW_REQUIRED` | `IDENTITY_INCONSISTENT` | `cobro = null` |
| Conflict with a registered invoice | `REVIEW_REQUIRED` | `FISCAL_CONFLICT` | `cobro = null` |
| Pipeline review / rejection | `REVIEW_REQUIRED` / `FAILED` | – | as before |

`borrador` also carries `invoice_id`, `draft_id`, `moneda` and the
`verificacion` method. OCR text is still excluded from the public result.

A lost final commit leaves nothing (draft, invoice and link roll back with the
status); the lease expires and the checkpoint policy retries from persisted
stages. A lost ACK redelivers a notification for a terminal job, which is
acknowledged without work. Concurrent jobs for the same invoice serialize on a
tenant advisory lock; unique indexes are the final guard. A draft is internal
data: no real charge is ever issued.

## Validation

`tests/test_fiscal.py` (no database) covers extraction and every missing or
inconsistent field. `tests/test_finalization.py` (CI `postgres` job, real
PostgreSQL, real worker and pipeline) covers: verified invoice completes with
one draft; lost ACK; resubmission and four concurrent jobs produce one draft;
lost final commit then retry; amount, currency, debtor and both CUFE conflicts
go to review without overwriting; default policy, missing currency, DIAN
rejection and PDF never draft; a stale worker cannot finalize.

## Not yet

- Signature and DIAN verification, identity scope and multi-invoice ZIPs (PR-08).
- Authenticated human review flow that turns a review into a draft (PR-08).
- Inference ledger and costs (PR-06).

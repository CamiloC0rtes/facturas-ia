# Hostile input hardening (PR-08a)

Every upload is untrusted: the HTTP body, the ZIP, every XML (also the one
embedded as text in the AttachedDocument), every PDF and the text sent to an
LLM. Each check below ends in a deterministic rejection or review, never in
unbounded work or an automatic draft.

## HTTP (before multipart parsing)

Starlette reads and spools the whole multipart body before a handler runs.
`UploadLimitMiddleware` (pure ASGI, only `POST /facturas` and
`POST /v2/facturas`):

- refuses from `Content-Length` with 413 **without reading the body**;
- counts bytes actually received (also chunked uploads) and stops with 413 as
  soon as the limit is passed;
- bounds the bytes being received at the same time (503, `Retry-After: 1`):
  each request reserves its `Content-Length` (the full limit if it declares
  none) and releases it with its last chunk, so a burst of small uploads
  passes and a few large ones fill the budget.

| Setting | Default |
|---|---|
| `FACTURAS_MAX_UPLOAD_BYTES` (file) | 20 MiB (+64 KiB multipart allowance for the body) |
| `FACTURAS_MAX_RECEIVING_BYTES` | 4 × body limit (~80 MiB) |

The legacy endpoint, which previously read files without limit, now uses the
same caps. Both endpoints decide the type from the **content** (`%PDF-`,
`PK\x03\x04`, `<` after BOM/whitespace); a file whose content does not match
its extension gets 415.

## ZIP

| Check | Limit / policy |
|---|---|
| Entries | 20 per package, nested ZIP included |
| Size per entry | 20 MiB, measured while decompressing (headers are not trusted) |
| Total decompressed | 40 MiB, nested ZIP included |
| Compression ratio | ≤ 100 per entry |
| Nesting | one level (as some providers send) |
| Paths | no absolute paths, drive letters, `..`, NUL |
| Entry types | no symlinks, no encrypted entries, only stored/deflate |
| Names | no duplicates (case-insensitive) |
| Invoices | **one per package**: two PDFs or two invoice XMLs are rejected (`multifactura no soportado`) instead of picking one |

Nothing is extracted to disk. A rejected package becomes `zip_invalido`.

## XML

`dian_xml.parse_xml` is the only parser for untrusted XML, including the
Invoice and ApplicationResponse embedded as text: defusedxml with DTDs,
entities and external references forbidden (no XXE, no billion laughs, no
external DTD), a 5 MiB size cap and a maximum nesting depth of 64, checked
iteratively. Rejected XML is never a verified identity.

## PDF and OCR

| Check | Default | Setting |
|---|---|---|
| Must start with `%PDF-` and open cleanly | – | – |
| Pages | 20 | `FACTURAS_MAX_PDF_PAGES` |
| Pages sent to OCR | 5 | `FACTURAS_MAX_OCR_PAGES` |
| Pixels per rendered page (checked before rendering) | 40 M | `FACTURAS_MAX_PAGE_PIXELS` |
| Tesseract time per page | 60 s | `FACTURAS_OCR_PAGE_TIMEOUT` |
| Address space per OCR process (inherited by Tesseract) | 3072 MiB | `FACTURAS_OCR_MAX_MEMORY_MB` (0 = off) |

A PDF outside these limits raises `PDFInvalido`: alone it is rejected as
`pdf_invalido` (ask for a valid file; retrying does not help); next to a valid
DIAN XML it is only a warning and the XML decides, as with a protected PDF.

## Prompt injection

The invoice text is data. Defences, in order:

1. `envolver_documento` neutralizes any `<factura>`/`</factura>` tag inside
   the document, so it cannot close the delimiter and continue as if it were
   the user. Grounding still uses the original text.
2. Strict output schema (JSON schema / forced tool) and no tools with side
   effects: the model can only return field values.
3. Deterministic grounding: every value must appear literally in the
   document; then arithmetic and role rules.
4. LLM and vision results never create a durable draft (PR-05b): only a
   verified DIAN XML can.

The prompt text itself was not changed: a prompt version with an explicit
"ignore instructions in the document" clause must first be measured against
the evaluation set (PR-10) so quality changes are explained.

## Validation

`tests/test_input_hardening.py` (runs in the default CI job, no services):
path traversal (5 variants), symlink, encrypted entry crafted in binary
headers, duplicates, unsupported compression, ratio bomb, total and count
budgets including nested ZIPs, nesting depth, multi-invoice packages; XXE,
billion laughs, external DTD, deep nesting, truncated XML, XXE inside the
AttachedDocument, size cap; non-PDF, corrupt PDF, too many pages, giant page
refused before rendering, OCR timeout, invalid PDF next to valid XML, OCR
address-space cap; body limit by Content-Length without reading, chunked
cut-off, reception slot released with the last chunk, byte budget, legacy endpoint size and disguised type;
delimiter escape and an LLM that obeys an injection (grounded and invented
values) never reaching an automatic draft.

## Not yet (PR-08b/c)

Authentication and tenant isolation, review flow, signature verification,
retention, and the S3/BYTEA decision.

The first version bounded the *number* of receptions (16). The HTTP benchmark
showed it: under a burst uvicorn enters the middleware for every connection
before any body is read, so 50 tiny uploads already got 503. Bounding bytes
matches the actual risk (memory) and keeps bursts of small invoices working.

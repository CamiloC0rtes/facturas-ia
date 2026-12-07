"""Durable stage checkpoints for the worker (PR-05a).

Expensive stages persist their output so a new attempt resumes instead of
repeating them:

- TEXT_READY: native text/OCR of a PDF (local, deterministic).
- LLM_INTENT: written, fenced, BEFORE any external inference is sent, for
  adapters without the ledger protocol. Since PR-06 adapters that expose
  build_request/send/parse go through the inference ledger instead (ledger.py),
  whose SENDING attempt plays the same role and also records the response.
- EXTRACTED: structured extraction (rules, LLM or vision).

Every write checks lease owner, job version and lease validity inside one short
transaction; no transaction is held during OCR or provider I/O. A stale worker
cannot write. An intent without its extraction means the provider may have been
charged and its outcome is unknown: the job goes to review, never to a blind
retry. A full inference ledger (attempts, costs, provider reconciliation) is PR-06.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any, Awaitable, Callable

from .jobs import Job, LostLease
from .models import FacturaExtraida
from .texto import DPI_RENDER, MIN_CHARS_NATIVO, TextoDocumento

TEXT_ALGORITHM = f"texto-v1:dpi={DPI_RENDER}:min_chars={MIN_CHARS_NATIVO}"
EXTRACTION_SCHEMA = "factura-extraida-v1"
STAGES = frozenset({"TEXT_READY", "LLM_INTENT", "EXTRACTED"})


class InferenceOutcomeUnknown(Exception):
    """A previous attempt announced an external call whose result was never stored."""


@dataclass(frozen=True)
class ExternalCall:
    """Ledger-ready provider call: build the exact request, send it, parse output."""
    build: Callable[[], Awaitable[dict]]
    send: Callable[[dict], Awaitable[Any]]
    parse: Callable[[Any], tuple]


def sha256_hex(*parts: bytes) -> str:
    digest = hashlib.sha256()
    for part in parts:
        # Length-prefix each part so concatenations cannot collide.
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.hexdigest()


def cache_key(stage: str, input_hash: str, algorithm_version: str) -> str:
    return sha256_hex(b"facturas-checkpoint-v1", stage.encode(), input_hash.encode(),
                      algorithm_version.encode("utf-8"))


def extractor_version(extractor, mode: str) -> str:
    """Identity of an extraction: provider, model, prompt, mode and output schema."""
    return json.dumps([getattr(extractor, "nombre", type(extractor).__name__),
                       getattr(extractor, "modelo", None),
                       getattr(extractor, "prompt_version", None), mode, EXTRACTION_SCHEMA],
                      separators=(",", ":"))


class CheckpointRepository:
    def __init__(self, pool):
        self.pool = pool

    def for_job(self, job: Job) -> "JobCheckpoints":
        return JobCheckpoints(self.pool, job)


class JobCheckpoints:
    """Checkpoint access bound to one claimed attempt of one job."""

    def __init__(self, pool, job: Job):
        self.pool = pool
        self.job = job

    async def get(self, stage: str, key: str):
        if stage not in STAGES:
            raise ValueError("unknown stage")
        async with self.pool.connection() as conn:
            cur = await conn.execute("""
                SELECT payload FROM stage_artifacts
                WHERE tenant_id=%s AND job_id=%s AND stage=%s AND cache_key=%s
            """, (self.job.tenant_id, self.job.job_id, stage, key))
            row = await cur.fetchone()
            return row[0] if row else None

    async def put(self, stage: str, key: str, input_hash: str, algorithm_version: str,
                  payload: dict, *, exclusive: bool = False):
        """Fenced write. Returns the stored payload (the first writer wins).

        With exclusive=True an existing row raises InferenceOutcomeUnknown: used
        for intent markers, whose prior existence means a previous attempt may
        already have sent the request.
        """
        from psycopg.types.json import Jsonb
        if stage not in STAGES:
            raise ValueError("unknown stage")
        job = self.job
        async with self.pool.connection() as conn:
            async with conn.transaction():
                # FOR SHARE blocks a concurrent recovery from expiring this lease
                # until the artifact is committed or rolled back.
                cur = await conn.execute("""
                    SELECT 1 FROM processing_jobs
                    WHERE tenant_id=%s AND job_id=%s AND status='PROCESSING'
                      AND lease_owner=%s AND version=%s AND lease_until > clock_timestamp()
                    FOR SHARE
                """, (job.tenant_id, job.job_id, job.owner, job.version))
                if await cur.fetchone() is None:
                    raise LostLease()
                cur = await conn.execute("""
                    INSERT INTO stage_artifacts(tenant_id, job_id, stage, cache_key, input_hash,
                                                algorithm_version, job_version, payload)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING RETURNING payload
                """, (job.tenant_id, job.job_id, stage, key, input_hash, algorithm_version,
                      job.version, Jsonb(payload)))
                row = await cur.fetchone()
                if row is not None:
                    return row[0]
                if exclusive:
                    raise InferenceOutcomeUnknown()
                cur = await conn.execute("""
                    SELECT payload FROM stage_artifacts
                    WHERE tenant_id=%s AND job_id=%s AND stage=%s AND cache_key=%s
                """, (job.tenant_id, job.job_id, stage, key))
                return (await cur.fetchone())[0]


class DurableStages:
    """Stage hooks used by AsyncPipeline. Domain rules stay in the pipeline."""

    def __init__(self, checkpoints: JobCheckpoints, ledger=None):
        self.checkpoints = checkpoints
        self.ledger = ledger

    async def texto(self, pdf: bytes, compute) -> TextoDocumento:
        input_hash = sha256_hex(pdf)
        key = cache_key("TEXT_READY", input_hash, TEXT_ALGORITHM)
        stored = await self.checkpoints.get("TEXT_READY", key)
        if stored is not None:
            return TextoDocumento(**stored)
        doc = await compute()
        stored = await self.checkpoints.put("TEXT_READY", key, input_hash, TEXT_ALGORITHM,
                                            asdict(doc))
        return TextoDocumento(**stored)

    async def factura(self, *, extractor, mode: str, input_hash: str, external: bool,
                      compute, call: ExternalCall | None = None) -> FacturaExtraida:
        version = extractor_version(extractor, mode)
        key = cache_key("EXTRACTED", input_hash, version)
        stored = await self.checkpoints.get("EXTRACTED", key)
        if stored is not None:
            return FacturaExtraida.model_validate(stored)
        if external and self.ledger is not None and call is not None:
            from .extractores import a_modelo
            raw = await self.ledger.execute(
                self.checkpoints.job, provider=getattr(extractor, "nombre", None),
                model=getattr(extractor, "modelo", None),
                prompt_version=getattr(extractor, "prompt_version", None),
                schema_version=EXTRACTION_SCHEMA, request=await call.build(),
                send=call.send, parse=call.parse)
            factura = a_modelo(raw)
            stored = await self.checkpoints.put("EXTRACTED", key, input_hash, version,
                                                factura.model_dump(mode="json"))
            return FacturaExtraida.model_validate(stored)
        if external:
            # Durable intent before the request leaves the process. Only
            # non-sensitive metadata: no prompt, document text or images.
            await self.checkpoints.put(
                "LLM_INTENT", key, input_hash, version,
                {"provider": getattr(extractor, "nombre", None),
                 "model": getattr(extractor, "modelo", None),
                 "prompt_version": getattr(extractor, "prompt_version", None),
                 "mode": mode}, exclusive=True)
        factura = await compute()
        # JSON mode renders Decimal as exact strings and dates as ISO strings.
        stored = await self.checkpoints.put("EXTRACTED", key, input_hash, version,
                                            factura.model_dump(mode="json"))
        return FacturaExtraida.model_validate(stored)

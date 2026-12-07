"""Versioned durable admission API. Disabled without explicit configuration.

Temporary single-tenant credential: never trust a tenant header from a caller.
The production authentication/authorization layer is a later phase.
"""
from __future__ import annotations

import os
import secrets
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import APIRouter, File, Header, HTTPException, Request, Response, UploadFile
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi import Depends

from .admission import AdmissionLimits, AdmissionRepository, Backpressure, IdempotencyConflict
from .http_limits import tipo_real

router = APIRouter(prefix="/v2", tags=["durable"])
bearer = HTTPBearer(auto_error=False)


@asynccontextmanager
async def durable_resources(app):
    app.state.admission = None
    dsn = os.getenv("FACTURAS_DATABASE_URL")
    if not dsn:
        yield
        return
    from psycopg_pool import AsyncConnectionPool
    from .db import connection_kwargs
    tenant = UUID(os.environ["FACTURAS_DURABLE_TENANT"])
    token = os.environ["FACTURAS_DURABLE_TOKEN"]
    if len(token) < 32 or not token.isascii():
        raise ValueError("FACTURAS_DURABLE_TOKEN must be at least 32 ASCII characters")
    limit = int(os.getenv("FACTURAS_MAX_UPLOAD_BYTES", str(20 * 1024 * 1024)))
    concurrency = int(os.getenv("FACTURAS_DURABLE_CONCURRENCY", "8"))
    if min(limit, concurrency) < 1:
        raise ValueError("durable limits must be positive")
    admission_limits = AdmissionLimits.from_env()
    async with AsyncConnectionPool(dsn, min_size=1, max_size=concurrency, timeout=5,
                                   kwargs=connection_kwargs(), open=False) as pool:
        await pool.wait(timeout=10)
        # Migrations are explicit; fail startup if the admission schema is absent.
        async with pool.connection() as conn:
            await conn.execute("SELECT job_id FROM processing_jobs LIMIT 0")
            await conn.execute("SELECT event_id FROM outbox_events LIMIT 0")
        app.state.admission = AdmissionRepository(pool, admission_limits)
        app.state.durable_pool = pool
        app.state.durable_tenant = tenant
        app.state.durable_token = token
        app.state.durable_limit = limit
        app.state.durable_concurrency = concurrency
        app.state.durable_active = 0
        try:
            yield
        finally:
            app.state.admission = None


async def tenant_context(request: Request,
                         credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> UUID:
    state = request.app.state
    if getattr(state, "admission", None) is None:
        raise HTTPException(503, "Durable admission disabled")
    if credentials is None or not secrets.compare_digest(
        credentials.credentials.encode("utf-8"), state.durable_token.encode("utf-8")
    ):
        raise HTTPException(401, "Invalid credentials", headers={"WWW-Authenticate": "Bearer"})
    return state.durable_tenant


@router.post("/facturas", status_code=202)
async def admit(request: Request, response: Response, archivo: UploadFile = File(...),
                key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200),
                tenant: UUID = Depends(tenant_context)):
    state = request.app.state
    filename = archivo.filename or ""
    media = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if media not in {"pdf", "xml", "zip"}:
        raise HTTPException(415, "Unsupported document type")
    if not key.strip() or not filename or len(filename) > 255 or "\x00" in filename:
        raise HTTPException(400, "Invalid metadata")
    if state.durable_active >= state.durable_concurrency:
        raise HTTPException(503, "Admission capacity exhausted", headers={"Retry-After": "1"})
    state.durable_active += 1
    try:
        payload = await archivo.read(state.durable_limit + 1)
        if not payload:
            raise HTTPException(400, "Empty document")
        if len(payload) > state.durable_limit:
            raise HTTPException(413, "Document too large")
        if tipo_real(payload) != media:
            # Decided by content, never by the client's file name alone.
            raise HTTPException(415, "Content does not match the document type")
        from psycopg import Error
        from psycopg_pool import PoolTimeout
        try:
            result = await state.admission.admit(tenant, key, filename, media, payload)
        except IdempotencyConflict:
            raise HTTPException(409, "Idempotency key reused with different input") from None
        except Backpressure as exc:
            # Nothing was stored: retry later with the same key.
            raise HTTPException(exc.status_code, exc.reason,
                                headers={"Retry-After": str(exc.retry_after)}) from None
        except (Error, PoolTimeout):
            raise HTTPException(503, "Admission unavailable; retry with the same key",
                                headers={"Retry-After": "1"}) from None
        location = f"/v2/facturas/{result.job_id}"
        response.headers["Location"] = location
        return {"job_id": result.job_id, "status": result.status,
                "replayed": result.replayed, "status_url": location}
    finally:
        state.durable_active -= 1
        await archivo.close()


@router.get("/facturas/{job_id}")
async def status(request: Request, job_id: UUID, tenant: UUID = Depends(tenant_context)):
    from psycopg import Error
    from psycopg_pool import PoolTimeout
    try:
        result = await request.app.state.admission.status(tenant, job_id)
    except (Error, PoolTimeout):
        raise HTTPException(503, "Status unavailable") from None
    if result is None:
        raise HTTPException(404, "Job not found")
    return result


@router.get("/facturas/{job_id}/resultado")
async def result(request: Request, job_id: UUID, tenant: UUID = Depends(tenant_context)):
    from psycopg import Error
    from psycopg_pool import PoolTimeout
    from .jobs import TERMINAL
    try:
        item = await request.app.state.admission.result(tenant, job_id)
    except (Error, PoolTimeout):
        raise HTTPException(503, "Result unavailable") from None
    if item is None:
        raise HTTPException(404, "Job not found")
    if item["status"] not in TERMINAL:
        raise HTTPException(409, "Job not finished")
    return item

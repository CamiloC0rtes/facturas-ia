"""FastAPI entrypoint with lifespan-owned async processing resources."""
from __future__ import annotations

from contextlib import asynccontextmanager
import os

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse

from .api_durable import durable_resources, router as durable_router
from .http_limits import MULTIPART_OVERHEAD, UploadLimitMiddleware, tipo_real
from .extractores import ExtractorReglas
from .extractores_async import extractor_llm_async
from .models import Resultado
from .ocr_pool import OCRPool
from .pipeline import Pipeline
from .pipeline_async import AsyncPipeline


@asynccontextmanager
async def lifespan(app: FastAPI):
    workers = int(os.getenv("FACTURAS_OCR_WORKERS", "2"))
    threads = int(os.getenv("FACTURAS_OCR_THREADS", "1"))
    llm_limit = int(os.getenv("FACTURAS_LLM_CONCURRENCY", "10"))
    max_inflight = int(os.getenv("FACTURAS_MAX_INFLIGHT", "128"))
    upload_limit = int(os.getenv("FACTURAS_MAX_UPLOAD_BYTES", str(20 * 1024 * 1024)))
    receiving_budget = int(os.getenv("FACTURAS_MAX_RECEIVING_BYTES",
                                     str(4 * (upload_limit + MULTIPART_OVERHEAD))))
    if min(workers, threads, llm_limit, max_inflight, upload_limit, receiving_budget) < 1:
        raise ValueError("Concurrency limits must be positive")
    # Enforced by UploadLimitMiddleware before multipart parsing.
    app.state.body_limit = upload_limit + MULTIPART_OVERHEAD
    app.state.max_receiving_bytes = receiving_budget
    app.state.receiving_bytes = 0
    app.state.upload_limit = upload_limit
    llm = extractor_llm_async(os.getenv("FACTURAS_LLM"))
    try:
        pool = OCRPool(workers, threads)
        try:
            pipe = Pipeline(extractor=llm or ExtractorReglas(),
                            segundo=ExtractorReglas() if llm else None)
            app.state.pipeline = AsyncPipeline(pipe, pool, llm_concurrency=llm_limit)
            app.state.max_inflight = max_inflight
            app.state.inflight = 0
            async with durable_resources(app):
                yield
        finally:
            await pool.aclose()
    finally:
        if llm is not None:
            await llm.aclose()


app = FastAPI(title="facturas-ia", version="0.6.0", lifespan=lifespan)
app.include_router(durable_router)
app.add_middleware(UploadLimitMiddleware)


@app.get("/", include_in_schema=False)
def raiz() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.get("/health")
async def health(request: Request) -> dict:
    """Liveness: the process is up. Does not touch dependencies."""
    return {"ok": True, "extractor": request.app.state.pipeline.extractor.nombre}


@app.get("/ready")
async def ready(request: Request):
    """Readiness: can this instance accept durable work right now?

    503 when the durable API is enabled and PostgreSQL does not answer within
    2 s, or the backlog is beyond the admission limits. Disabled durable API:
    ready for the legacy endpoint only.
    """
    import asyncio
    from fastapi.responses import JSONResponse
    state = request.app.state
    admission = getattr(state, "admission", None)
    if admission is None:
        return {"ready": True, "durable": False}
    try:
        async with asyncio.timeout(2):
            async with state.durable_pool.connection() as conn:
                cur = await conn.execute("""
                    SELECT count(*), coalesce(extract(epoch FROM clock_timestamp()
                               - min(created_at) FILTER (WHERE status='PENDING')), 0)
                    FROM processing_jobs WHERE status IN ('PENDING','PROCESSING','RETRY_PENDING')
                """)
                backlog, oldest = await cur.fetchone()
    except Exception:  # noqa: BLE001 - any dependency failure means not ready
        return JSONResponse({"ready": False, "reason": "database"}, status_code=503)
    limits = admission.limits
    if limits is not None and (backlog >= limits.global_jobs or oldest > limits.max_age_seconds):
        return JSONResponse({"ready": False, "reason": "saturated"}, status_code=503,
                            headers={"Retry-After": "10"})
    return {"ready": True, "durable": True}


@app.post("/facturas", response_model=Resultado, response_model_exclude={"texto"})
async def subir_factura(request: Request, archivo: UploadFile = File(...)) -> Resultado:
    nombre = (archivo.filename or "").lower()
    if not nombre.endswith((".zip", ".xml", ".pdf")):
        raise HTTPException(415, "Se acepta .zip (PDF + XML DIAN), .xml o .pdf")
    state = request.app.state
    if state.inflight >= state.max_inflight:
        raise HTTPException(503, "Capacidad de procesamiento agotada", headers={"Retry-After": "1"})
    state.inflight += 1
    try:
        datos = await archivo.read(state.upload_limit + 1)
        if len(datos) > state.upload_limit:
            raise HTTPException(413, "Archivo demasiado grande")
        if tipo_real(datos) != nombre.rsplit(".", 1)[-1]:
            raise HTTPException(415, "El contenido no corresponde a la extensión")
        if nombre.endswith(".zip"):
            return await state.pipeline.procesar_zip(datos, archivo.filename)
        if nombre.endswith(".xml"):
            return await state.pipeline.procesar(None, archivo.filename, xml=datos)
        return await state.pipeline.procesar(datos, archivo.filename)
    finally:
        state.inflight -= 1

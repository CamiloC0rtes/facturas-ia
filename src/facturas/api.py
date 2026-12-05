"""FastAPI entrypoint with lifespan-owned async processing resources."""
from __future__ import annotations

from contextlib import asynccontextmanager
import os

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse

from .api_durable import durable_resources, router as durable_router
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
    if min(workers, threads, llm_limit, max_inflight) < 1:
        raise ValueError("Concurrency limits must be positive")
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


@app.get("/", include_in_schema=False)
def raiz() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.get("/health")
async def health(request: Request) -> dict:
    return {"ok": True, "extractor": request.app.state.pipeline.extractor.nombre}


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
        datos = await archivo.read()
        if nombre.endswith(".zip"):
            return await state.pipeline.procesar_zip(datos, archivo.filename)
        if nombre.endswith(".xml"):
            return await state.pipeline.procesar(None, archivo.filename, xml=datos)
        return await state.pipeline.procesar(datos, archivo.filename)
    finally:
        state.inflight -= 1

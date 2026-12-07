"""Regression and characterization tests for the transitional architecture."""
import asyncio

import httpx
import pytest
from facturas import api
from facturas.pipeline import Pipeline


def test_failed_processing_can_be_retried(monkeypatch):
    pipeline = Pipeline()
    attempts = 0
    def fail_once(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("simulated transient error")
        return pipeline._rechazo("test.pdf", "test", "synthetic", "test")
    monkeypatch.setattr(pipeline, "_por_pdf", fail_once)
    with pytest.raises(RuntimeError):
        pipeline.procesar(b"synthetic")
    result = pipeline.procesar(b"synthetic")
    assert attempts == 2
    assert not any(h.regla == "duplicado" for h in result.hallazgos)
    duplicate = pipeline.procesar(b"synthetic")
    assert any(h.regla == "duplicado" for h in duplicate.hallazgos)
    assert attempts == 2


def test_deduplication_state_is_process_local():
    first, second = Pipeline(), Pipeline()
    first._vistos.add("synthetic")
    assert "synthetic" not in second._vistos


def test_health_responsive_and_admission_bounded(monkeypatch):
    monkeypatch.delenv("FACTURAS_LLM", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("FACTURAS_MAX_INFLIGHT", "2")

    async def run():
        async with api.app.router.lifespan_context(api.app):
            pipe = api.app.state.pipeline
            entered = asyncio.Event()
            release = asyncio.Event()
            active = 0

            async def process(*args, **kwargs):
                nonlocal active
                active += 1
                if active == 2:
                    entered.set()
                await release.wait()
                return Pipeline()._rechazo("test.pdf", "test", "synthetic", "test")

            monkeypatch.setattr(pipe, "procesar", process)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app),
                                         base_url="http://test") as client:
                tasks = [asyncio.create_task(client.post("/facturas", files={
                    "archivo": (f"{i}.pdf", b"%PDF-test")
                })) for i in range(2)]
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    response = await asyncio.wait_for(client.get("/health"), timeout=1)
                    assert response.status_code == 200
                    excess = await client.post("/facturas", files={"archivo": ("extra.pdf", b"%PDF-test")})
                    assert excess.status_code == 503
                    assert excess.headers["Retry-After"] == "1"
                finally:
                    release.set()
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                assert all(isinstance(r, httpx.Response) and r.status_code == 200 for r in results)
                assert api.app.state.inflight == 0

    asyncio.run(run())

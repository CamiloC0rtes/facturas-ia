"""Regression and characterization tests for the transitional architecture."""
import asyncio
import threading
from time import sleep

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


def test_sync_pipeline_does_not_run_on_event_loop(monkeypatch):
    """The blocking pipeline must run off the event loop."""
    loop_thread = threading.get_ident()
    observed = []
    def process(*args, **kwargs):
        observed.append(threading.get_ident())
        sleep(0.01)
        return Pipeline()._rechazo("test.pdf", "test", "synthetic", "test")
    monkeypatch.setattr(api.pipeline, "procesar", process)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app),
                                     base_url="http://test") as client:
            response = await client.post("/facturas", files={"archivo": ("test.pdf", b"test")})
            assert response.status_code == 200
    asyncio.run(run())
    assert len(observed) == 1 and observed[0] != loop_thread


def test_health_responsive_and_pipeline_serialized(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    active = 0
    peak = 0

    def process(*args, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        entered.set()
        try:
            if not release.wait(5):
                raise RuntimeError("test gate timed out")
            return Pipeline()._rechazo("test.pdf", "test", "synthetic", "test")
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(api.pipeline, "procesar", process)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app),
                                     base_url="http://test") as client:
            tasks = [asyncio.create_task(client.post("/facturas", files={
                "archivo": (f"{i}.pdf", b"test")
            })) for i in range(3)]
            try:
                for _ in range(100):
                    if entered.is_set():
                        break
                    await asyncio.sleep(.01)
                assert entered.is_set()
                response = await asyncio.wait_for(client.get("/health"), timeout=1)
                assert response.status_code == 200
                assert not any(task.done() for task in tasks)
            finally:
                release.set()
                results = await asyncio.gather(*tasks, return_exceptions=True)
            assert all(isinstance(r, httpx.Response) and r.status_code == 200 for r in results)

    asyncio.run(run())
    assert peak == 1

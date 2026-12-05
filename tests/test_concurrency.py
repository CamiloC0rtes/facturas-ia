"""Characterization tests for the current architecture, not desired production behavior."""
import asyncio
import threading
from time import sleep

import httpx
import pytest
from facturas import api
from facturas.pipeline import Pipeline


def test_failed_processing_is_marked_seen(monkeypatch):
    pipeline = Pipeline()
    def fail(*args):
        raise RuntimeError("simulated transient error")
    monkeypatch.setattr(pipeline, "_por_pdf", fail)
    with pytest.raises(RuntimeError):
        pipeline.procesar(b"synthetic")
    result = pipeline.procesar(b"synthetic")
    assert any(h.regla == "duplicado" for h in result.hallazgos)


def test_deduplication_state_is_process_local():
    first, second = Pipeline(), Pipeline()
    first._vistos.add("synthetic")
    assert "synthetic" not in second._vistos


def test_sync_pipeline_runs_on_event_loop(monkeypatch):
    """Current defect: the sync pipeline runs in the same thread as the loop."""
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
    assert observed == [loop_thread]

"""Offline integration and concurrency tests for the async orchestration."""
import asyncio
from datetime import date

import generar_demo as demo
import pytest

from facturas.extractores import ExtractorReglas
from facturas.models import Decision
from facturas.ocr_pool import OCRPool
from facturas.pipeline import Pipeline
from facturas.pipeline_async import AsyncPipeline
from facturas.texto import TextoDocumento

HOY = date(2026, 11, 18)


def test_async_matches_sync_for_pdf_xml_and_zip():
    pdf = demo.factura_pdf()
    xml = demo.factura_xml()
    zip_bytes = demo.factura_zip()

    async def run():
        pool = OCRPool(workers=1)
        try:
            for kind, payload in (("pdf", pdf), ("xml", xml), ("zip", zip_bytes)):
                sync = Pipeline(hoy=HOY)
                async_pipe = AsyncPipeline(Pipeline(hoy=HOY), pool)
                if kind == "zip":
                    expected = sync.procesar_zip(payload)
                    actual = await async_pipe.procesar_zip(payload)
                elif kind == "xml":
                    expected = sync.procesar(None, "test.xml", xml=payload)
                    actual = await async_pipe.procesar(None, "test.xml", xml=payload)
                else:
                    expected = sync.procesar(payload)
                    actual = await async_pipe.procesar(payload)
                assert actual.model_dump() == expected.model_dump()
        finally:
            await pool.aclose()

    asyncio.run(run())


class FakeOCR:
    def __init__(self, text):
        self.text = text

    async def extraer_texto(self, pdf):
        return TextoDocumento(texto=self.text, metodo="nativo")


class FakeLLM:
    nombre = "fake"
    modelo = "offline"
    prompt_version = "offline"

    def __init__(self):
        self.calls = 0
        self.active = 0
        self.peak = 0
        self.fail_once = False

    async def extraer(self, texto):
        self.calls += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(.02)
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("transient")
            return ExtractorReglas().extraer(texto)
        finally:
            self.active -= 1


def test_concurrent_duplicates_and_llm_limit():
    from facturas.texto import extraer_texto
    text = extraer_texto(demo.factura_pdf()).texto

    async def run():
        llm = FakeLLM()
        pipe = AsyncPipeline(Pipeline(extractor=llm, hoy=HOY), FakeOCR(text), llm_concurrency=2)
        # Identical content triggers just one inference; distinct bytes represent
        # the same business identity and must still generate only one draft.
        results = await asyncio.gather(*(pipe.procesar(b"same") for _ in range(5)),
                                       *(pipe.procesar(f"other-{i}".encode()) for i in range(5)))
        assert llm.calls == 6
        assert llm.peak == 2
        assert sum(r.cobro is not None for r in results) == 1
        assert sum(any(h.regla == "duplicado" for h in r.hallazgos) for r in results) == 4
        assert sum(any(h.regla == "factura_duplicada" for h in r.hallazgos) for r in results) == 5

    asyncio.run(run())


def test_failed_reservation_can_be_retried():
    async def run():
        llm = FakeLLM()
        llm.fail_once = True
        pipe = AsyncPipeline(Pipeline(extractor=llm, hoy=HOY), FakeOCR("synthetic invoice"))
        with pytest.raises(RuntimeError, match="transient"):
            await pipe.procesar(b"same")
        result = await pipe.procesar(b"same")
        assert llm.calls == 2
        assert not any(h.regla == "duplicado" for h in result.hallazgos)
        assert not pipe._inflight

    asyncio.run(run())

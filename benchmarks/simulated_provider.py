"""Offline provider simulation: keep the real async orchestration and semaphore."""
import asyncio

from facturas.extractores import ExtractorReglas
from facturas.texto import TextoDocumento


class SimulatedExtractor:
    nombre = "benchmark"
    modelo = "simulated"
    prompt_version = "offline"

    def __init__(self, delay):
        self.delay = delay

    async def extraer(self, texto):
        await asyncio.sleep(self.delay)
        return ExtractorReglas().extraer(texto)


class SimulatedOCR:
    async def extraer_texto(self, pdf):
        return TextoDocumento(texto="Synthetic invoice " + pdf.decode("ascii"), metodo="nativo")


def install_simulation(app, delay):
    orchestrator = app.state.pipeline
    orchestrator.pipeline.extractor = SimulatedExtractor(delay)
    orchestrator.ocr = SimulatedOCR()

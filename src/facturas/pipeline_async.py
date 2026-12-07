"""Async orchestration with process-local deduplication and bounded inference.

This is not durable idempotency: the database phase will replace in-memory state.
Only the event loop owns the shared Pipeline's closing and deduplication state.

Optional `stages` (see checkpoints.DurableStages) persists text and extraction
outputs and records intent before external inference. Without it, behaviour is
unchanged for the legacy API, CLI, Streamlit and benchmarks.
"""
from __future__ import annotations

import asyncio
import hashlib

from .dian_xml import VALIDADO, cufe, leer_factura_xml, respuesta_dian
from .models import FacturaExtraida, Hallazgo, Resultado, Severidad
from .paquete import PaqueteInvalido, leer_zip
from .pipeline import Pipeline, cruzar_cufe
from .texto import PDFInvalido, PDFProtegido
from .validacion import verificar_grounding, verificar_reglas


class AsyncPipeline:
    def __init__(self, pipeline: Pipeline, ocr, *, llm_concurrency: int = 10, stages=None):
        if llm_concurrency < 1:
            raise ValueError("llm_concurrency must be positive")
        self.pipeline = pipeline
        self.ocr = ocr
        self.stages = stages
        self._llm = asyncio.Semaphore(llm_concurrency)
        self._inflight: dict[str, asyncio.Event] = {}

    @property
    def extractor(self):
        return self.pipeline.extractor

    async def procesar_zip(self, datos: bytes, nombre="factura.zip"):
        try:
            paq = await self.ocr.run(leer_zip, datos)
        except PaqueteInvalido as exc:
            return self.pipeline._rechazo(nombre, hashlib.sha256(datos).hexdigest(), "zip_invalido", str(exc))
        if paq.xml_factura is None and paq.pdf is None:
            return self.pipeline._rechazo(nombre, hashlib.sha256(datos).hexdigest(), "zip_vacio",
                                          "el ZIP no trae PDF ni XML de factura")
        return await self.procesar(paq.pdf, nombre, xml=paq.xml_factura, otros_xml=paq.otros_xml)

    async def procesar(self, pdf, nombre="factura.pdf", xml=None, otros_xml=None):
        digest = hashlib.sha256()
        digest.update(xml or b"")
        digest.update(pdf or b"")
        sha = digest.hexdigest()
        pipe = self.pipeline
        # Reserve atomically on this event loop; followers wait and re-check on failure.
        while sha in self._inflight:
            await self._inflight[sha].wait()
        if sha in pipe._vistos:
            return pipe._rechazo(nombre, sha, "duplicado", "archivo ya procesado")
        reservation = asyncio.Event()
        self._inflight[sha] = reservation
        try:
            result = await self._procesar_documento(pdf, nombre, xml, otros_xml, sha)
            pipe._vistos.add(sha)
            return result
        finally:
            del self._inflight[sha]
            reservation.set()

    async def _procesar_documento(self, pdf, nombre, xml, otros_xml, sha):
        if xml is not None:
            # Preserve the existing XML fallback for parsing errors, not failures
            # of the executor or downstream validation.
            try:
                factura, codigo, identificador = await self.ocr.run(_leer_xml, xml, otros_xml or [])
            except (ValueError, AttributeError, TypeError, ArithmeticError, SyntaxError, *_XML_PARSE_ERRORS):
                if pdf is None:
                    return self.pipeline._rechazo(nombre, sha, "xml_invalido", "el XML no es una factura UBL legible")
            else:
                return await self._por_xml(FacturaExtraida.model_validate(factura), codigo, identificador, pdf, nombre, sha)
        if pdf is None:
            return self.pipeline._rechazo(nombre, sha, "sin_pdf", "no hay PDF ni XML de factura")
        try:
            return await self._por_pdf(pdf, nombre, sha)
        except PDFInvalido as exc:
            return self.pipeline._rechazo(nombre, sha, "pdf_invalido", f"{exc}: enviar un PDF válido")

    async def _por_xml(self, factura, codigo, identificador, pdf, nombre, sha):
        pipe = self.pipeline
        hallazgos = verificar_reglas(factura, hoy=pipe.hoy)
        if codigo is None:
            hallazgos.append(Hallazgo(regla="sin_respuesta_dian", severidad=Severidad.ADVERTENCIA,
                                      mensaje="el paquete no trae la respuesta de validación de la DIAN"))
        elif codigo != VALIDADO:
            hallazgos.append(Hallazgo(regla="no_validada_dian", severidad=Severidad.ERROR,
                                      mensaje=f"la DIAN respondió código {codigo}, no 02 (validado)"))
        texto = None
        if pdf is not None:
            try:
                texto = (await self._texto(pdf)).texto
            except PDFProtegido:
                hallazgos.append(Hallazgo(regla="pdf_protegido", severidad=Severidad.ADVERTENCIA,
                                          mensaje="PDF con clave: se usó solo el XML"))
            except PDFInvalido as exc:
                hallazgos.append(Hallazgo(regla="pdf_invalido", severidad=Severidad.ADVERTENCIA,
                                          mensaje=f"{exc}: se usó solo el XML"))
            if texto is not None:
                hallazgos += cruzar_cufe(identificador, texto)
        base = dict(archivo=nombre, sha256=sha, metodo_texto="xml", fuente="xml_dian",
                    texto=texto, extractor="xml_dian")
        return pipe._cerrar(base, factura, hallazgos)

    async def _por_pdf(self, pdf, nombre, sha):
        pipe = self.pipeline
        try:
            doc = await self._texto(pdf)
        except PDFProtegido as exc:
            return pipe._rechazo(nombre, sha, "pdf_protegido", f"{exc}: enviar el ZIP con el XML o el PDF sin clave")
        preparado = pipe._preparar_desde_texto(pdf, nombre, sha, doc)
        if isinstance(preparado, Resultado):
            return preparado
        factura = await self._extraer(preparado)
        hallazgos = verificar_grounding(factura, doc.texto)
        if preparado.usar_vision and any(h.regla == "evidencia_inexistente" for h in hallazgos):
            alternate = await self.ocr.ocr_alternativo(pdf)
            hallazgos = verificar_grounding(factura, doc.texto + "\n" + alternate)
        hallazgos = pipe._validar_restante(preparado, factura, hallazgos)
        # No await between check, draft creation and commit to the local set.
        return pipe._cerrar(preparado.base, factura, hallazgos)

    async def _texto(self, pdf):
        if self.stages is None:
            return await self.ocr.extraer_texto(pdf)
        return await self.stages.texto(pdf, lambda: self.ocr.extraer_texto(pdf))

    async def _extraer(self, preparado):
        pipe = self.pipeline
        pdf, doc = preparado.pdf, preparado.doc
        from .extractores import ExtractorReglas
        if preparado.usar_vision:
            extractor, mode, external = pipe.vision, "vision", True

            async def compute():
                # Rendering happens only on a cache miss.
                images = await self.ocr.imagenes_pdf(pdf)
                async with self._llm:
                    return await pipe.vision.extraer_imagenes(images)
        else:
            extractor, mode = pipe.extractor, "texto"
            # Rules are synchronous and local; provider adapters are asynchronous.
            external = not isinstance(extractor, ExtractorReglas)

            async def compute():
                if not external:
                    return extractor.extraer(doc.texto)
                async with self._llm:
                    return await extractor.extraer(doc.texto)
        if self.stages is None:
            return await compute()
        from .checkpoints import TEXT_ALGORITHM, ExternalCall, sha256_hex
        call = None
        if external and all(hasattr(extractor, a) for a in ("build_request", "send", "parse")):
            vision = mode == "vision"

            async def build():
                if vision:
                    content = extractor.contenido_imagenes(await self.ocr.imagenes_pdf(pdf))
                else:
                    content = extractor.contenido_texto(doc.texto)
                return extractor.build_request(content, vision=vision)

            async def send(request):
                async with self._llm:
                    return await extractor.send(request)

            call = ExternalCall(build, send, extractor.parse)
        # Vision depends on the PDF bytes; text extraction on the text it reads.
        input_hash = (sha256_hex(pdf, TEXT_ALGORITHM.encode()) if mode == "vision"
                      else sha256_hex(doc.texto.encode("utf-8")))
        return await self.stages.factura(extractor=extractor, mode=mode, input_hash=input_hash,
                                         external=external, compute=compute, call=call)


from defusedxml.common import DefusedXmlException
from xml.etree.ElementTree import ParseError

_XML_PARSE_ERRORS = (DefusedXmlException, ParseError)


def _leer_xml(xml, otros):
    # Transfer plain data across spawn: parameterized Pydantic Campo types
    # are not reliably pickleable in a fresh interpreter. Decimal/date values
    # survive model_dump(mode='python') without precision loss.
    return leer_factura_xml(xml).model_dump(mode="python"), respuesta_dian(xml, *otros), cufe(xml)

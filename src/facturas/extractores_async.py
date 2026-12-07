"""Async provider adapters; sync consumers keep using extractores.py.

Each adapter separates build_request (pure), send (the only network I/O) and
parse (raw structured output, usage, provider request id), so the durable
inference ledger can record intent before send and persist the raw response
before validation. _inferir composes them exactly as before.
"""
from __future__ import annotations

import json
import os
from typing import Protocol

from .extractores import (
    ADENDA_VISION, PROMPTS, PROMPT_VERSION, SCHEMA_ESTRICTO, TOOL,
    _b64, a_modelo, envolver_documento,
)
from .models import FacturaExtraida


class ExtractorAsync(Protocol):
    nombre: str
    modelo: str
    prompt_version: str

    async def extraer(self, texto: str) -> FacturaExtraida: ...
    async def aclose(self) -> None: ...


class ExtractorOpenAIAsync:
    nombre = "openai"

    def __init__(self, modelo=None, client=None, prompt_version=None, timeout=30.0):
        self.modelo = modelo or os.getenv("FACTURAS_MODELO_OPENAI", "gpt-4.1-mini")
        self.prompt_version = prompt_version or PROMPT_VERSION
        self._owns_client = client is None
        if client is None:
            from openai import AsyncOpenAI
            client = AsyncOpenAI(timeout=timeout, max_retries=0)
        self.client = client

    def build_request(self, contenido, *, vision=False):
        return dict(
            model=self.modelo,
            temperature=0,
            messages=[
                {"role": "system", "content": PROMPTS[self.prompt_version] + (ADENDA_VISION if vision else "")},
                {"role": "user", "content": contenido},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "factura", "strict": True, "schema": SCHEMA_ESTRICTO},
            },
        )

    async def send(self, request):
        return await self.client.chat.completions.create(**request)

    @staticmethod
    def parse(resp):
        usage = getattr(resp, "usage", None)
        return (json.loads(resp.choices[0].message.content),
                {"input_tokens": getattr(usage, "prompt_tokens", None),
                 "output_tokens": getattr(usage, "completion_tokens", None)},
                getattr(resp, "id", None))

    async def _inferir(self, contenido, *, vision=False):
        raw, _, _ = self.parse(await self.send(self.build_request(contenido, vision=vision)))
        return a_modelo(raw)

    @staticmethod
    def contenido_texto(texto):
        return envolver_documento(texto)

    async def extraer(self, texto):
        return await self._inferir(self.contenido_texto(texto))

    async def aclose(self):
        if self._owns_client:
            await self.client.close()


class ExtractorClaudeAsync:
    nombre = "claude"

    def __init__(self, modelo=None, client=None, prompt_version=None, timeout=30.0):
        self.modelo = modelo or os.getenv("FACTURAS_MODELO", "claude-sonnet-5-5")
        self.prompt_version = prompt_version or PROMPT_VERSION
        self._owns_client = client is None
        if client is None:
            from anthropic import AsyncAnthropic
            client = AsyncAnthropic(timeout=timeout, max_retries=0)
        self.client = client

    def build_request(self, contenido, *, vision=False):
        return dict(
            model=self.modelo,
            max_tokens=1500,
            temperature=0,
            system=PROMPTS[self.prompt_version] + (ADENDA_VISION if vision else ""),
            tools=[TOOL],
            tool_choice={"type": "tool", "name": TOOL["name"]},
            messages=[{"role": "user", "content": contenido}],
        )

    async def send(self, request):
        return await self.client.messages.create(**request)

    @staticmethod
    def parse(resp):
        bloque = next((b for b in resp.content if b.type == "tool_use"), None)
        if bloque is None:
            raise ValueError("Claude did not return the requested extraction tool")
        usage = getattr(resp, "usage", None)
        return (bloque.input,
                {"input_tokens": getattr(usage, "input_tokens", None),
                 "output_tokens": getattr(usage, "output_tokens", None)},
                getattr(resp, "id", None))

    async def _inferir(self, contenido, *, vision=False):
        raw, _, _ = self.parse(await self.send(self.build_request(contenido, vision=vision)))
        return a_modelo(raw)

    @staticmethod
    def contenido_texto(texto):
        return envolver_documento(texto)

    async def extraer(self, texto):
        return await self._inferir(self.contenido_texto(texto))

    async def aclose(self):
        if self._owns_client:
            await self.client.close()


class ExtractorVisionOpenAIAsync(ExtractorOpenAIAsync):
    nombre = "openai_vision"

    @staticmethod
    def contenido_imagenes(imagenes):
        contenido = [{"type": "text", "text": "Extrae los datos de esta factura."}]
        contenido += [{"type": "image_url", "image_url": {
            "url": f"data:image/png;base64,{_b64(im)}", "detail": "high"
        }} for im in imagenes]
        return contenido

    async def extraer_imagenes(self, imagenes):
        return await self._inferir(self.contenido_imagenes(imagenes), vision=True)


class ExtractorVisionClaudeAsync(ExtractorClaudeAsync):
    nombre = "claude_vision"

    @staticmethod
    def contenido_imagenes(imagenes):
        contenido = [{"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": _b64(im)
        }} for im in imagenes]
        contenido.append({"type": "text", "text": "Extrae los datos de esta factura."})
        return contenido

    async def extraer_imagenes(self, imagenes):
        return await self._inferir(self.contenido_imagenes(imagenes), vision=True)


def extractor_llm_async(proveedor=None, modelo=None, prompt_version=None, *, timeout=30.0):
    proveedor = proveedor or ("openai" if os.getenv("OPENAI_API_KEY") else
                              "claude" if os.getenv("ANTHROPIC_API_KEY") else None)
    clases = {"openai": ExtractorOpenAIAsync, "claude": ExtractorClaudeAsync}
    clase = clases.get(proveedor)
    return clase(modelo=modelo, prompt_version=prompt_version, timeout=timeout) if clase else None

"""Async provider adapters; sync consumers keep using extractores.py."""
from __future__ import annotations

import json
import os
from typing import Protocol

from .extractores import (
    ADENDA_VISION, PROMPTS, PROMPT_VERSION, SCHEMA_ESTRICTO, TOOL,
    _b64, a_modelo,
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

    async def _inferir(self, contenido, *, vision=False):
        resp = await self.client.chat.completions.create(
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
        return a_modelo(json.loads(resp.choices[0].message.content))

    async def extraer(self, texto):
        return await self._inferir(f"<factura>\n{texto}\n</factura>")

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

    async def _inferir(self, contenido, *, vision=False):
        resp = await self.client.messages.create(
            model=self.modelo,
            max_tokens=1500,
            temperature=0,
            system=PROMPTS[self.prompt_version] + (ADENDA_VISION if vision else ""),
            tools=[TOOL],
            tool_choice={"type": "tool", "name": TOOL["name"]},
            messages=[{"role": "user", "content": contenido}],
        )
        bloque = next((b for b in resp.content if b.type == "tool_use"), None)
        if bloque is None:
            raise ValueError("Claude did not return the requested extraction tool")
        return a_modelo(bloque.input)

    async def extraer(self, texto):
        return await self._inferir(f"<factura>\n{texto}\n</factura>")

    async def aclose(self):
        if self._owns_client:
            await self.client.close()


class ExtractorVisionOpenAIAsync(ExtractorOpenAIAsync):
    nombre = "openai_vision"

    async def extraer_imagenes(self, imagenes):
        contenido = [{"type": "text", "text": "Extrae los datos de esta factura."}]
        contenido += [{"type": "image_url", "image_url": {
            "url": f"data:image/png;base64,{_b64(im)}", "detail": "high"
        }} for im in imagenes]
        return await self._inferir(contenido, vision=True)


class ExtractorVisionClaudeAsync(ExtractorClaudeAsync):
    nombre = "claude_vision"

    async def extraer_imagenes(self, imagenes):
        contenido = [{"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": _b64(im)
        }} for im in imagenes]
        contenido.append({"type": "text", "text": "Extrae los datos de esta factura."})
        return await self._inferir(contenido, vision=True)


def extractor_llm_async(proveedor=None, modelo=None, prompt_version=None, *, timeout=30.0):
    proveedor = proveedor or ("openai" if os.getenv("OPENAI_API_KEY") else
                              "claude" if os.getenv("ANTHROPIC_API_KEY") else None)
    clases = {"openai": ExtractorOpenAIAsync, "claude": ExtractorClaudeAsync}
    clase = clases.get(proveedor)
    return clase(modelo=modelo, prompt_version=prompt_version, timeout=timeout) if clase else None

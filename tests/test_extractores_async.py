"""Offline tests for async adapters, including payload equivalence and ownership."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from facturas.extractores import (
    ExtractorOpenAI, ExtractorClaude, ExtractorVisionOpenAI, ExtractorVisionClaude,
)
from facturas.extractores_async import (
    ExtractorOpenAIAsync, ExtractorClaudeAsync,
    ExtractorVisionOpenAIAsync, ExtractorVisionClaudeAsync,
)
from facturas.models import FacturaExtraida


@pytest.mark.parametrize("sync_cls,async_cls,provider,vision", [
    (ExtractorOpenAI, ExtractorOpenAIAsync, "openai", False),
    (ExtractorClaude, ExtractorClaudeAsync, "claude", False),
    (ExtractorVisionOpenAI, ExtractorVisionOpenAIAsync, "openai", True),
    (ExtractorVisionClaude, ExtractorVisionClaudeAsync, "claude", True),
])
def test_payload_and_result_match_sync(sync_cls, async_cls, provider, vision):
    raw = {key: {"valor": None, "evidencia": None} for key in FacturaExtraida.CAMPOS}
    raw["total"] = {"valor": "1.190.000", "evidencia": "TOTAL 1.190.000"}
    if provider == "openai":
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(raw)))])
    else:
        response = SimpleNamespace(content=[SimpleNamespace(type="tool_use", input=raw)])
    sync_create = Mock(return_value=response)
    async_create = AsyncMock(return_value=response)

    def client(create, close):
        if provider == "openai":
            return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=close)
        return SimpleNamespace(messages=SimpleNamespace(create=create), close=close)

    sync = sync_cls(modelo="test-model", client=client(sync_create, Mock()), prompt_version="v2")
    close = AsyncMock()
    adapter = async_cls(modelo="test-model", client=client(async_create, close), prompt_version="v2")
    method = "extraer_imagenes" if vision else "extraer"
    arg = [b"synthetic-image"] if vision else "synthetic invoice"
    expected = getattr(sync, method)(arg)

    async def run():
        actual = await getattr(adapter, method)(arg)
        await adapter.aclose()
        return actual

    actual = asyncio.run(run())
    assert actual.model_dump() == expected.model_dump()
    assert async_create.await_args.kwargs == sync_create.call_args.kwargs
    close.assert_not_awaited()


def test_async_openai_propagates_failure():
    create = AsyncMock(side_effect=TimeoutError("simulated"))
    adapter = ExtractorOpenAIAsync(client=SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    with pytest.raises(TimeoutError):
        asyncio.run(adapter.extraer("synthetic"))
    assert create.await_count == 1


def test_async_claude_requires_tool():
    create = AsyncMock(return_value=SimpleNamespace(content=[]))
    adapter = ExtractorClaudeAsync(client=SimpleNamespace(messages=SimpleNamespace(create=create)))
    with pytest.raises(ValueError, match="extraction tool"):
        asyncio.run(adapter.extraer("synthetic"))


@pytest.mark.parametrize("provider,cls", [
    ("openai.AsyncOpenAI", ExtractorOpenAIAsync),
    ("anthropic.AsyncAnthropic", ExtractorClaudeAsync),
])
def test_owned_client_configuration_and_close(monkeypatch, provider, cls):
    close = AsyncMock()
    factory = Mock(return_value=SimpleNamespace(close=close))
    monkeypatch.setattr(provider, factory)
    adapter = cls(timeout=12)
    factory.assert_called_once_with(timeout=12, max_retries=0)
    asyncio.run(adapter.aclose())
    close.assert_awaited_once()

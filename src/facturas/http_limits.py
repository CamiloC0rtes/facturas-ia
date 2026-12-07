"""HTTP input limits applied before multipart parsing (PR-08a).

Starlette parses (and spools) the whole multipart body before a handler runs,
so a size check inside the handler comes too late. This pure ASGI middleware,
for upload paths only:

- answers 413 from Content-Length without reading the body;
- counts the bytes actually received (also chunked uploads without
  Content-Length) and stops at the limit with 413;
- bounds the bytes being received at the same time (503 + Retry-After)
  before reading anything: each request reserves its Content-Length (or the
  full limit when it declares none) and releases it with its last chunk.
  Many small uploads pass; a handful of large ones fill the budget. Processing
  has its own limits (in-flight cap, admission quotas).

Limits are read from app.state at request time (set by the lifespan) so tests
and deployments can change them without re-importing the app.
"""
from __future__ import annotations

import json

MULTIPART_OVERHEAD = 64 * 1024
DEFAULT_BODY_LIMIT = 20 * 1024 * 1024 + MULTIPART_OVERHEAD


class _TooLarge(Exception):
    pass


async def _reject(send, status: int, detail: str, headers=()):
    body = json.dumps({"detail": detail}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                            (b"connection", b"close"), *headers]})
    await send({"type": "http.response.body", "body": body})


class UploadLimitMiddleware:
    def __init__(self, app, paths=("/facturas", "/v2/facturas")):
        self.app = app
        self.paths = frozenset(paths)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" \
                or scope.get("path") not in self.paths:
            await self.app(scope, receive, send)
            return
        state = scope["app"].state
        limit = getattr(state, "body_limit", DEFAULT_BODY_LIMIT)
        budget = getattr(state, "max_receiving_bytes", 4 * limit)
        declared = None
        for name, value in scope.get("headers", ()):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    await _reject(send, 400, "Invalid Content-Length")
                    return
                if declared > limit:
                    await _reject(send, 413, "Request body too large")
                    return
        reserve = declared if declared is not None else limit
        receiving = getattr(state, "receiving_bytes", 0)
        if receiving and receiving + reserve > budget:
            await _reject(send, 503, "Upload capacity exhausted", [(b"retry-after", b"1")])
            return
        state.receiving_bytes = receiving + reserve
        received = 0
        started = False
        holding = True

        def release():
            nonlocal holding
            if holding:
                holding = False
                state.receiving_bytes -= reserve

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    release()
                    raise _TooLarge()
                if not message.get("more_body", False):
                    release()  # body complete: reception slot no longer needed
            elif message["type"] == "http.disconnect":
                release()
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _TooLarge:
            if not started:
                await _reject(send, 413, "Request body too large")
        finally:
            release()


def tipo_real(datos: bytes) -> str | None:
    """Media type from content, not from the file name."""
    if datos[:5] == b"%PDF-":
        return "pdf"
    if datos[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip"
    inicio = datos.lstrip(b"\xef\xbb\xbf \r\n\t")[:1]
    if inicio == b"<":
        return "xml"
    return None

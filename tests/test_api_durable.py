import asyncio
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from facturas.db import migrate

TOKEN = "integration-only-" + "x" * 32


def test_durable_api_disabled(monkeypatch):
    monkeypatch.delenv("FACTURAS_DATABASE_URL", raising=False)
    from facturas.api import app
    with TestClient(app) as client:
        response = client.post("/v2/facturas", headers={"Idempotency-Key": "key"},
                               files={"archivo": ("f.pdf", b"%PDF-fixture")})
        assert response.status_code == 503
        assert client.get("/health").status_code == 200


def test_durable_api_contract(monkeypatch):
    dsn = os.getenv("FACTURAS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires disposable PostgreSQL database")
    asyncio.run(migrate(dsn))
    tenant = str(uuid4())
    monkeypatch.setenv("FACTURAS_DATABASE_URL", dsn)
    monkeypatch.setenv("FACTURAS_DURABLE_TENANT", tenant)
    monkeypatch.setenv("FACTURAS_DURABLE_TOKEN", TOKEN)
    monkeypatch.setenv("FACTURAS_MAX_UPLOAD_BYTES", "16")
    # Shared test databases keep jobs from other tests; backpressure is tested
    # separately in test_backpressure.py.
    monkeypatch.setenv("FACTURAS_MAX_GLOBAL_BACKLOG", str(10 ** 9))
    monkeypatch.setenv("FACTURAS_MAX_BACKLOG_AGE_SECONDS", str(10 ** 9))
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "FACTURAS_LLM"):
        monkeypatch.delenv(key, raising=False)
    from facturas.api import app
    headers = {"Authorization": f"Bearer {TOKEN}", "Idempotency-Key": "same"}
    files = {"archivo": ("f.pdf", b"%PDF-fixture")}
    with TestClient(app) as client:
        assert client.post("/v2/facturas", headers={"Idempotency-Key": "same"},
                           files=files).status_code == 401
        response = client.post("/v2/facturas", headers=headers, files=files)
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["status"] == "PENDING" and body["replayed"] is False
        location = response.headers["Location"]
        assert location == body["status_url"]
        replay = client.post("/v2/facturas", headers=headers, files=files)
        assert replay.status_code == 202
        assert replay.json()["job_id"] == body["job_id"]
        assert replay.json()["replayed"] is True
        assert client.post("/v2/facturas", headers=headers,
                           files={"archivo": ("f.pdf", b"%PDF-other")}).status_code == 409
        assert client.post("/v2/facturas", headers=headers,
                           files={"archivo": ("f.pdf", b"x" * 17)}).status_code == 413
        assert client.post("/v2/facturas", headers=headers,
                           files={"archivo": ("f.exe", b"x")}).status_code == 415
        assert client.get(location).status_code == 401
        assert client.get(location, headers=headers).json()["status"] == "PENDING"
    with TestClient(app) as client:
        assert client.get(location, headers=headers).json()["job_id"] == body["job_id"]
    monkeypatch.setenv("FACTURAS_DURABLE_TENANT", str(uuid4()))
    with TestClient(app) as client:
        assert client.get(location, headers=headers).status_code == 404

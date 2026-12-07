"""Integration tests: the real app against Postgres + pgvector, with fake embeddings/Claude/SMTP.

Needs TEST_DATABASE_URL (default: the docker-compose database). Skipped if it is unreachable.
"""

import copy
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import psycopg
import pytest

from app.config import Settings
from app.main import create_app
from app.notify import Email
from app.rag.answer import Answer, Citation, Source
from app.rag.embeddings import HashEmbedder
from tests.helpers import fixture_text, rename_status_field, shipment_spec

TEST_DB = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:5435/contractguard_test"
)
TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

pytestmark = pytest.mark.db


class FakeAnswers:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[Source]]] = []

    async def answer(self, question: str, sources: list[Source]) -> Answer:
        self.calls.append((question, sources))
        return Answer("It is a string.", [Citation(0, sources[0].content[:20])], "fake-model", "end_turn")


class FakeEmail:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[Email] = []
        self.fail = fail

    async def send(self, email: Email) -> None:
        if self.fail:
            raise ConnectionRefusedError("smtp down")
        self.sent.append(email)


@pytest.fixture
async def ctx() -> AsyncIterator[dict[str, Any]]:
    try:
        conn = await psycopg.AsyncConnection.connect(TEST_DB, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("test database not reachable (docker compose up -d)")
    async with conn:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    answers, email = FakeAnswers(), FakeEmail()
    settings = Settings(
        database_url=TEST_DB,
        platform_api_token=TOKEN,
        alert_default_email="oncall@example.com",
        _env_file=None,
    )
    app = create_app(settings, embedder=HashEmbedder(), answers=answers, email=email)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield {"client": client, "answers": answers, "email": email, "svc": app.state.service}


SHIPMENT_CONSUMERS = {
    "service": "shipment-service",
    "owner": "shipments-team",
    "owner_email": "shipments@example.com",
    "http_consumers": {"tracking-service": ["GET /shipments/{id}"]},
}
TRACKING_CONSUMERS = {"service": "tracking-service", "owner_email": "tracking@example.com"}
TRACKING_SPEC = {"openapi": "3.1.0", "info": {"title": "t", "version": "1"}, "paths": {}}


async def register(client: httpx.AsyncClient, spec: Any, version: str, **extra: Any) -> httpx.Response:
    body = {"service": "shipment-service", "spec": spec, "version": version, "consumers": SHIPMENT_CONSUMERS}
    return await client.post("/contracts", json={**body, **extra}, headers=AUTH)


async def test_auth_is_required(ctx: dict[str, Any]) -> None:
    r = await ctx["client"].post("/diff", json={"newSpec": shipment_spec()})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "UNAUTHORIZED"
    assert r.json()["error"]["correlationId"]


async def test_first_registration_has_no_changes(ctx: dict[str, Any]) -> None:
    r = await register(ctx["client"], fixture_text("shipment-openapi.yaml"), "1.0.0", gitSha="a" * 40)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "created" and body["previousVersion"] is None
    assert body["changes"] == [] and body["notifications"] == []


async def test_same_spec_again_is_unchanged(ctx: dict[str, Any]) -> None:
    await register(ctx["client"], shipment_spec(), "1.0.0")
    r = await register(ctx["client"], shipment_spec(), "1.0.1")
    assert r.json()["status"] == "unchanged" and r.json()["version"] == "1.0.0"


async def test_breaking_change_is_stored_and_consumer_is_emailed(ctx: dict[str, Any]) -> None:
    client = ctx["client"]
    await client.post(
        "/contracts",
        json={"service": "tracking-service", "spec": TRACKING_SPEC, "consumers": TRACKING_CONSUMERS},
        headers=AUTH,
    )
    await register(client, shipment_spec(), "1.0.0")
    r = await register(client, rename_status_field(shipment_spec()), "1.1.0", gitSha="b" * 40)

    body = r.json()
    assert body["hasBreakingChanges"] and body["previousVersion"] == "1.0.0"
    impacted = [c for c in body["changes"] if c["impactedConsumers"]]
    assert impacted and all(c["endpoint"] == "GET /shipments/{id}" for c in impacted)
    assert body["notifications"] == [
        {
            "consumer": "tracking-service",
            "recipients": ["tracking@example.com", "shipments@example.com"],
            "status": "sent",
            "error": None,
        }
    ]
    [email] = ctx["email"].sent
    assert email.to == ["tracking@example.com"] and email.cc == ["shipments@example.com"]
    assert "shipment-service 1.1.0 affects tracking-service" in email.subject
    assert "status" in email.body

    history = (await client.get("/services/shipment-service/changes?severity=breaking", headers=AUTH)).json()
    assert history and {h["version"] for h in history} == {"1.1.0"}
    versions = (await client.get("/services/shipment-service/versions", headers=AUTH)).json()
    assert [v["version"] for v in versions] == ["1.1.0", "1.0.0"]
    assert versions[0]["breaking"] > 0
    services = (await client.get("/services", headers=AUTH)).json()
    latest = {s["name"]: s["latestVersion"] for s in services}
    assert latest["shipment-service"] == "1.1.0"
    assert len(latest["tracking-service"]) == 12  # no version sent: labelled with the spec hash prefix


async def test_unknown_consumer_owner_falls_back_to_default_email(ctx: dict[str, Any]) -> None:
    await register(ctx["client"], shipment_spec(), "1.0.0")
    r = await register(ctx["client"], rename_status_field(shipment_spec()), "1.1.0")
    [n] = r.json()["notifications"]
    assert n["recipients"] == ["oncall@example.com", "shipments@example.com"]


async def test_reverting_a_change_is_a_new_version(ctx: dict[str, Any]) -> None:
    await register(ctx["client"], shipment_spec(), "1.0.0")
    await register(ctx["client"], rename_status_field(shipment_spec()), "1.1.0")
    r = await register(ctx["client"], shipment_spec(), "1.2.0")
    assert r.json()["status"] == "created" and r.json()["previousVersion"] == "1.1.0"


async def test_non_breaking_change_sends_no_email(ctx: dict[str, Any]) -> None:
    await register(ctx["client"], shipment_spec(), "1.0.0")
    new = copy.deepcopy(shipment_spec())
    new["components"]["schemas"]["Shipment"]["properties"]["note"] = {"type": "string"}
    r = await register(ctx["client"], new, "1.0.1")
    assert not r.json()["hasBreakingChanges"] and r.json()["notifications"] == []
    assert ctx["email"].sent == []


async def test_diff_two_specs_without_storing(ctx: dict[str, Any]) -> None:
    r = await ctx["client"].post(
        "/diff",
        json={
            "oldSpec": shipment_spec(),
            "newSpec": rename_status_field(shipment_spec()),
            "consumers": SHIPMENT_CONSUMERS,
        },
        headers=AUTH,
    )
    body = r.json()
    assert r.status_code == 200 and body["hasBreakingChanges"] and body["summary"]["breaking"] > 0
    assert any(c["impactedConsumers"] == ["tracking-service"] for c in body["changes"])
    assert (await ctx["client"].get("/services", headers=AUTH)).json() == []


async def test_diff_against_latest_registered(ctx: dict[str, Any]) -> None:
    client = ctx["client"]
    r = await client.post(
        "/diff", json={"service": "shipment-service", "newSpec": shipment_spec()}, headers=AUTH
    )
    assert r.status_code == 404
    await register(client, shipment_spec(), "1.0.0")
    r = await client.post(
        "/diff",
        json={"service": "shipment-service", "newSpec": rename_status_field(shipment_spec())},
        headers=AUTH,
    )
    assert r.json()["baseVersion"] == "1.0.0" and r.json()["hasBreakingChanges"]
    assert any(c["impactedConsumers"] for c in r.json()["changes"])


async def test_invalid_spec_and_body_errors(ctx: dict[str, Any]) -> None:
    client = ctx["client"]
    r = await client.post(
        "/diff", json={"oldSpec": "swagger: '2.0'", "newSpec": shipment_spec()}, headers=AUTH
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_SPEC"
    r = await client.post("/contracts", json={"spec": shipment_spec()}, headers=AUTH)
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    r = await client.post("/contracts", json={"service": "Bad Name", "spec": shipment_spec()}, headers=AUTH)
    assert r.status_code == 422
    r = await client.post(
        "/contracts",
        json={"service": "x", "spec": shipment_spec(), "consumers": {"service": "y"}},
        headers=AUTH,
    )
    assert r.status_code == 422 and "not 'x'" in r.json()["error"]["message"]


async def test_body_limit(ctx: dict[str, Any]) -> None:
    big = {"newSpec": "x" * 2_100_000}
    r = await ctx["client"].post("/diff", json=big, headers=AUTH)
    assert r.status_code == 413 and r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


async def test_ask_retrieves_relevant_chunks_and_answers(ctx: dict[str, Any]) -> None:
    client = ctx["client"]
    await register(client, shipment_spec(), "1.0.0")
    r = await register(client, rename_status_field(shipment_spec()), "1.1.0")
    assert r.json()["searchIndex"] == "updating"  # built in the background, after the response
    await ctx["svc"].wait_for_indexing()

    r = await client.post(
        "/ask", json={"question": "What breaking changes affect tracking-service?"}, headers=AUTH
    )
    body = r.json()
    assert r.status_code == 200, body
    assert body["answer"] == "It is a string." and body["model"] == "fake-model"
    assert body["citations"][0]["sourceIndex"] == 0
    kinds = {s["kind"] for s in body["sources"]}
    assert "change" in kinds
    assert all(s["version"] == "1.1.0" for s in body["sources"])  # endpoint chunks were replaced


async def test_ask_with_no_contracts_returns_error_without_calling_claude(ctx: dict[str, Any]) -> None:
    r = await ctx["client"].post("/ask", json={"question": "what is status?"}, headers=AUTH)
    assert r.json()["answer"] is None and r.json()["answerError"]
    assert ctx["answers"].calls == []


async def test_health_ready_and_correlation_id(ctx: dict[str, Any]) -> None:
    client = ctx["client"]
    assert (await client.get("/health")).json() == {"status": "ok"}
    r = await client.get("/ready", headers={"X-Correlation-Id": "abc-123"})
    assert r.json() == {"status": "ready"} and r.headers["x-correlation-id"] == "abc-123"


async def test_ui_is_served_with_security_headers(ctx: dict[str, Any]) -> None:
    client = ctx["client"]
    r = await client.get("/")
    assert r.status_code == 200 and "<title>ContractGuard</title>" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    js = await client.get("/static/app.js")
    assert js.status_code == 200 and "innerHTML" not in js.text.split("\n", 3)[-1]
    assert (await client.get("/static/app.css")).status_code == 200


async def test_interrupted_indexing_is_redone_at_startup(ctx: dict[str, Any]) -> None:
    client, svc = ctx["client"], ctx["svc"]
    await register(client, shipment_spec(), "1.0.0")
    await svc.wait_for_indexing()
    async with svc.pool.connection() as conn:
        await conn.execute("DELETE FROM chunks")  # as if the process died before indexing finished

    await svc.reindex_interrupted()
    await svc.wait_for_indexing()

    r = await client.post("/ask", json={"question": "GET /shipments/{id} fields"}, headers=AUTH)
    assert r.json()["sources"] and all(s["version"] == "1.0.0" for s in r.json()["sources"])
    again = await register(client, shipment_spec(), "1.0.0")
    assert again.json()["searchIndex"] == "current"

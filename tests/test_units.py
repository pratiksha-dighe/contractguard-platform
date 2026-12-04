from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest

from app.consumers import endpoint_key, find_impacts, parse_consumers
from app.diff.engine import diff_specs
from app.rag.answer import AnswerError, ClaudeAnswerGenerator, Source
from app.rag.chunking import change_chunks, endpoint_chunks
from app.service import check_service_name, consumers_by_endpoint
from app.specs import SpecError, load_openapi, spec_hash
from tests.helpers import fixture_text, rename_status_field, shipment_spec

# --- specs / consumers ------------------------------------------------------------------------------


def test_load_openapi_accepts_yaml_text_and_rejects_non_openapi() -> None:
    assert load_openapi(fixture_text("shipment-openapi.yaml"))["openapi"].startswith("3.")
    with pytest.raises(SpecError, match="OpenAPI 3"):
        load_openapi("swagger: '2.0'\npaths: {}")
    with pytest.raises(SpecError, match="mapping"):
        load_openapi("- a list")


def test_yaml_aliases_are_rejected() -> None:
    with pytest.raises(SpecError, match="aliases"):
        load_openapi("openapi: 3.1.0\nx: &a {k: v}\ny: *a\npaths: {}")


def test_spec_hash_ignores_key_order() -> None:
    assert spec_hash({"a": 1, "b": {"c": 2, "d": 3}}) == spec_hash({"b": {"d": 3, "c": 2}, "a": 1})


def test_parse_consumers_handles_empty_sections_and_extra_keys() -> None:
    c = parse_consumers(fixture_text("tracking-consumers.yaml"))
    assert c.service == "tracking-service" and c.http_consumers == {}
    with pytest.raises(SpecError, match="consumers is invalid"):
        parse_consumers({"owner_email": "not-an-email"})


def test_endpoint_key_normalizes_method_and_param_names() -> None:
    assert endpoint_key("get /shipments/{shipmentId}") == "GET /shipments/{}"
    assert endpoint_key("GET /shipments/{id}/") == "GET /shipments/{}"
    assert endpoint_key("nonsense") is None


def test_find_impacts_only_for_declared_endpoints_and_not_info() -> None:
    changes = diff_specs(shipment_spec(), rename_status_field(shipment_spec())).changes
    consumers = parse_consumers(fixture_text("shipment-consumers.yaml"))
    impacts = find_impacts(changes, consumers.http_consumers)

    assert impacts, "tracking-service reads GET /shipments/{id}"
    assert {i.consumer for i in impacts} == {"tracking-service"}
    assert {i.endpoint for i in impacts} == {"GET /shipments/{id}"}
    assert all(changes[i.change_index].severity != "info" for i in impacts)


def test_service_names_are_validated() -> None:
    assert check_service_name("shipment-service") == "shipment-service"
    for bad in ("", "Upper", "a/b", "x" * 101, "-lead"):
        with pytest.raises(SpecError):
            check_service_name(bad)


# --- chunking ---------------------------------------------------------------------------------------


def test_endpoint_chunks_describe_fields_and_consumers() -> None:
    uses = consumers_by_endpoint({"tracking-service": ["GET /shipments/{id}"]})
    chunks = {c.endpoint: c for c in endpoint_chunks("shipment-service", "1.0.0", shipment_spec(), uses)}

    get = chunks["GET /shipments/{id}"]
    assert "Service: shipment-service (contract version 1.0.0)" in get.content
    assert "- status: string" in get.content
    assert "Used by: tracking-service" in get.content
    assert "Used by: no declared consumers" in chunks["POST /shipments"].content


def test_change_chunks_skip_added_endpoints_and_list_affected_consumers() -> None:
    changes = diff_specs(shipment_spec(), rename_status_field(shipment_spec())).changes
    chunks = change_chunks(
        "shipment-service", "1.1.0", "abcdef1234567890", changes, {0: ["tracking-service"]}
    )

    assert len(chunks) == len(changes)
    assert "Severity: BREAKING" in chunks[0].content
    assert "(git abcdef123456)" in chunks[0].content
    assert "Affected consumers: tracking-service" in chunks[0].content


# --- Claude answers (fake client; no network) -------------------------------------------------------

SOURCES = [
    Source("shipment-service", "1.0.0", "endpoint", "GET /shipments/{id}", "t", "status: string", 0.03)
]


class FakeMessages:
    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.response, self.error, self.calls = response, error, []  # type: ignore[var-annotated]

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response


def fake_client(messages: FakeMessages) -> Any:
    return SimpleNamespace(beta=SimpleNamespace(messages=messages))


async def test_answer_sends_documents_with_citations_and_parses_them() -> None:
    cite = SimpleNamespace(document_index=0, cited_text="status: string")
    response = SimpleNamespace(
        model="claude-opus-5-5",
        stop_reason="end_turn",
        content=[
            SimpleNamespace(type="text", text="`status` is a string.", citations=[cite, cite]),
            SimpleNamespace(type="text", text=" Done.", citations=None),
        ],
    )
    messages = FakeMessages(response)
    answer = await ClaudeAnswerGenerator("claude-opus-5-5", fake_client(messages)).answer(
        "what is status?", SOURCES
    )

    assert answer.text == "`status` is a string. Done."
    assert [(c.source_index, c.cited_text) for c in answer.citations] == [(0, "status: string")]
    sent = messages.calls[0]
    doc = sent["messages"][0]["content"][0]
    assert doc["type"] == "document" and doc["citations"] == {"enabled": True}
    assert sent["messages"][0]["content"][-1] == {"type": "text", "text": "what is status?"}
    assert sent["model"] == "claude-opus-5-5"


async def test_refusal_returns_no_text() -> None:
    response = SimpleNamespace(model="m", stop_reason="refusal", content=[])
    answer = await ClaudeAnswerGenerator("m", fake_client(FakeMessages(response))).answer("q?", SOURCES)
    assert answer.text is None and answer.stop_reason == "refusal"


async def test_api_errors_become_answer_errors() -> None:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    error = anthropic.AuthenticationError("bad key", response=httpx.Response(401, request=request), body=None)
    with pytest.raises(AnswerError, match="credentials"):
        await ClaudeAnswerGenerator("m", fake_client(FakeMessages(error=error))).answer("q?", SOURCES)


async def test_missing_credentials_become_answer_error() -> None:
    error = TypeError('"Could not resolve authentication method. Expected one of api_key, ..."')
    with pytest.raises(AnswerError, match="not configured"):
        await ClaudeAnswerGenerator("m", fake_client(FakeMessages(error=error))).answer("q?", SOURCES)

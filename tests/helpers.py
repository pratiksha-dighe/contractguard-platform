import copy
from pathlib import Path
from typing import Any

import yaml

FIXTURES = Path(__file__).parent / "fixtures"


def shipment_spec() -> dict[str, Any]:
    return yaml.safe_load((FIXTURES / "shipment-openapi.yaml").read_text())  # type: ignore[no-any-return]


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text()


def rename_status_field(spec: dict[str, Any]) -> dict[str, Any]:
    """The demo's 'unannounced change': Shipment.status renamed to shipmentStatus."""
    new = copy.deepcopy(spec)
    shipment = new["components"]["schemas"]["Shipment"]
    shipment["properties"]["shipmentStatus"] = shipment["properties"].pop("status")
    shipment["required"] = [("shipmentStatus" if r == "status" else r) for r in shipment["required"]]
    return new


def op_spec(
    *,
    params: list[dict[str, Any]] | None = None,
    body: dict[str, Any] | None = None,
    response: dict[str, Any] | None = None,
    path: str = "/items/{id}",
    method: str = "post",
) -> dict[str, Any]:
    op: dict[str, Any] = {"responses": {"200": {"description": "ok"}}}
    if params is not None:
        op["parameters"] = params
    if body is not None:
        op["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
    if response is not None:
        op["responses"]["200"]["content"] = {"application/json": {"schema": response}}
    return {"openapi": "3.1.0", "info": {"title": "t", "version": "1"}, "paths": {path: {method: op}}}

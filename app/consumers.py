"""consumers.yaml: which services call which endpoints, and who to tell when they break."""

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, ValidationError

from app.diff.engine import Change, normalize_path
from app.specs import SpecError, load_document


class ConsumersFile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    service: str | None = None
    owner: str | None = None
    owner_email: EmailStr | None = None
    http_consumers: dict[str, list[str]] = Field(default_factory=dict)
    event_consumers: dict[str, list[str]] = Field(default_factory=dict)


def parse_consumers(value: dict[str, Any] | str | None) -> ConsumersFile:
    if value is None:
        return ConsumersFile()
    doc = load_document(value, "consumers")
    # YAML `{}` and empty sections come through as None.
    for key in ("http_consumers", "event_consumers"):
        if doc.get(key) is None:
            doc[key] = {}
    try:
        return ConsumersFile.model_validate(doc)
    except ValidationError as exc:
        raise SpecError(f"consumers is invalid: {exc.errors(include_url=False)}") from exc


def endpoint_key(endpoint: str) -> str | None:
    """'get /shipments/{shipmentId}' -> 'GET /shipments/{}'."""
    parts = endpoint.strip().split(None, 1)
    if len(parts) != 2:
        return None
    return f"{parts[0].upper()} {normalize_path(parts[1])}"


@dataclass(frozen=True)
class Impact:
    change_index: int
    consumer: str
    endpoint: str


def find_impacts(changes: list[Change], http_consumers: dict[str, list[str]]) -> list[Impact]:
    """Breaking and warning changes on an endpoint that a consumer declared it calls."""
    uses: dict[str, list[str]] = {}
    for consumer, endpoints in http_consumers.items():
        for e in endpoints or []:
            key = endpoint_key(e)
            if key:
                uses.setdefault(key, []).append(consumer)
    impacts: list[Impact] = []
    for i, change in enumerate(changes):
        if change.severity == "info" or not change.endpoint:
            continue
        key = endpoint_key(change.endpoint)
        for consumer in sorted(set(uses.get(key or "", []))):
            impacts.append(Impact(i, consumer, change.endpoint))
    return impacts

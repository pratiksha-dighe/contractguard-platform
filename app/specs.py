"""Parsing of OpenAPI specs and consumers.yaml sent by CI (as JSON objects or YAML/JSON text)."""

import hashlib
import json
from typing import Any

import yaml
from yaml.nodes import Node


class SpecError(ValueError):
    """The document could not be parsed or is not the expected shape."""


class _NoAliasSafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects YAML anchors/aliases, which can expand into huge documents."""

    def compose_node(self, parent: Node | None, index: int) -> Node | None:
        if self.check_event(yaml.AliasEvent):
            raise SpecError("YAML aliases (*anchor) are not supported")
        return super().compose_node(parent, index)


def load_document(value: dict[str, Any] | str, what: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        loaded = yaml.load(value, Loader=_NoAliasSafeLoader)  # noqa: S506 - safe loader subclass
    except yaml.YAMLError as exc:
        raise SpecError(f"{what} is not valid YAML or JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise SpecError(f"{what} must be a mapping/object")
    return loaded


def load_openapi(value: dict[str, Any] | str) -> dict[str, Any]:
    spec = load_document(value, "spec")
    version = str(spec.get("openapi", ""))
    if not version.startswith("3."):
        raise SpecError("spec must be an OpenAPI 3.x document (missing or unsupported 'openapi' field)")
    if not isinstance(spec.get("paths"), dict):
        raise SpecError("spec must have a 'paths' object")
    return spec


def spec_hash(spec: dict[str, Any]) -> str:
    """Stable hash of a spec's content, independent of key order and formatting."""
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()

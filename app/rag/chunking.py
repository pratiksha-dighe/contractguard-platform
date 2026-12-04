"""Turns a contract into small, self-describing text chunks for retrieval.

One chunk per endpoint (parameters, request and response fields with types) and one per recorded
change. Each chunk names its service and version so an answer can cite where a fact came from.
"""

from dataclasses import dataclass
from typing import Any

from app.diff.engine import HTTP_METHODS, Change, _Resolver, _types, normalize_path

MAX_FIELD_LINES = 60


@dataclass(frozen=True)
class ChunkIn:
    kind: str  # "endpoint" | "change"
    endpoint: str | None
    title: str
    content: str


def _type_label(s: dict[str, Any]) -> str:
    label = "|".join(sorted(_types(s))) or "any"
    if s.get("format"):
        label += f" ({s['format']})"
    if s.get("enum"):
        label += f", one of {', '.join(map(str, s['enum']))}"
    return label


def _fields(r: _Resolver, schema: Any, prefix: str, out: list[str], depth: int = 0) -> None:
    if depth > 6 or len(out) >= MAX_FIELD_LINES:
        return
    s = r.schema(schema)
    types = _types(s)
    if "array" in types:
        _fields(r, s.get("items"), f"{prefix}[]", out, depth + 1)
        return
    required = set(s.get("required") or [])
    for name, child in (s.get("properties") or {}).items():
        c = r.schema(child)
        path = f"{prefix}.{name}" if prefix else name
        req = "required" if name in required else "optional"
        out.append(f"- {path}: {_type_label(c)}, {req}")
        if len(out) >= MAX_FIELD_LINES:
            out.append("- ...")
            return
        _fields(r, child, path, out, depth + 1)


def endpoint_chunks(
    service: str, version: str, spec: dict[str, Any], consumers_by_endpoint: dict[str, list[str]]
) -> list[ChunkIn]:
    """consumers_by_endpoint is keyed like 'GET /shipments/{}' (see consumers.endpoint_key)."""
    r = _Resolver(spec)
    chunks: list[ChunkIn] = []
    for path, item in (spec.get("paths") or {}).items():
        item = r.deref(item)
        if not isinstance(item, dict):
            continue
        for method in HTTP_METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            endpoint = f"{method.upper()} {path}"
            lines = [f"Service: {service} (contract version {version})", f"Endpoint: {endpoint}"]
            if op.get("summary"):
                lines.append(f"Summary: {op['summary']}")
            if op.get("description"):
                lines.append(f"Description: {str(op['description']).strip()}")
            if op.get("deprecated"):
                lines.append("Deprecated: yes")

            params = [r.deref(p) for p in [*(item.get("parameters") or []), *(op.get("parameters") or [])]]
            params = [p for p in params if isinstance(p, dict) and "name" in p]
            if params:
                lines.append("Parameters:")
                for p in params:
                    req = "required" if p.get("required") else "optional"
                    lines.append(
                        f"- {p['name']} ({p.get('in')}): {_type_label(r.schema(p.get('schema')))}, {req}"
                    )

            body = r.deref(op.get("requestBody")) if op.get("requestBody") else None
            if isinstance(body, dict):
                for media, content in (body.get("content") or {}).items():
                    req = "required" if body.get("required") else "optional"
                    lines.append(f"Request body ({media}, {req}):")
                    fields: list[str] = []
                    _fields(r, (content or {}).get("schema"), "", fields)
                    lines.extend(fields or ["- (no fields described)"])

            for code, resp in (op.get("responses") or {}).items():
                resp = r.deref(resp)
                if not isinstance(resp, dict):
                    continue
                lines.append(f"Response {code}: {resp.get('description', '').strip()}")
                for _media, content in (resp.get("content") or {}).items():
                    fields = []
                    _fields(r, (content or {}).get("schema"), "", fields)
                    lines.extend(fields)
                    break  # first media type is enough

            users = consumers_by_endpoint.get(f"{method.upper()} {normalize_path(path)}", [])
            lines.append(f"Used by: {', '.join(users) if users else 'no declared consumers'}")
            chunks.append(ChunkIn("endpoint", endpoint, f"{service} {endpoint}", "\n".join(lines)))
    return chunks


def change_chunks(
    service: str, version: str, git_sha: str | None, changes: list[Change], impacted: dict[int, list[str]]
) -> list[ChunkIn]:
    chunks = []
    sha = f" (git {git_sha[:12]})" if git_sha else ""
    for i, c in enumerate(changes):
        if c.severity == "info" and c.kind == "endpoint.added":
            continue  # the endpoint chunk already covers new endpoints
        consumers = impacted.get(i, [])
        content = "\n".join(
            [
                f"Contract change in {service}, version {version}{sha}",
                f"Severity: {c.severity.upper()}",
                f"Endpoint: {c.endpoint or 'n/a'}",
                f"Location: {c.location}",
                f"Change: {c.message}",
                f"Affected consumers: {', '.join(consumers) if consumers else 'none declared'}",
            ]
        )
        title = f"{service} {c.severity} change: {c.message}"[:300]
        chunks.append(ChunkIn("change", c.endpoint, title, content))
    return chunks

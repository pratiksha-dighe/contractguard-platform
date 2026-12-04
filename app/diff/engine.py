"""Deterministic breaking-change detection between two OpenAPI 3.x specs.

No AI is involved: every rule below is plain code, so results are repeatable and explainable.

Severity:
  breaking - existing clients can fail (e.g. a response field they read was removed)
  warning  - may affect clients depending on how they are written (e.g. a new enum value in a response)
  info     - additive or relaxing change (e.g. a new optional field)

Direction matters: in a *request* the service must keep accepting what it accepted before; in a
*response* it must keep returning what it returned before.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

Severity = Literal["breaking", "warning", "info"]
Direction = Literal["request", "response"]

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "options", "head", "trace")
MAX_DEPTH = 15
_PATH_PARAM = re.compile(r"\{[^}/]+\}")
_SEVERITY_ORDER = {"breaking": 0, "warning": 1, "info": 2}


@dataclass(frozen=True)
class Change:
    severity: Severity
    kind: str
    method: str | None
    path: str | None
    location: str
    message: str

    @property
    def endpoint(self) -> str | None:
        return f"{self.method} {self.path}" if self.method and self.path else None


@dataclass
class DiffResult:
    changes: list[Change] = field(default_factory=list)

    @property
    def has_breaking(self) -> bool:
        return any(c.severity == "breaking" for c in self.changes)

    def count(self, severity: Severity) -> int:
        return sum(1 for c in self.changes if c.severity == severity)


def normalize_path(path: str) -> str:
    """/shipments/{id} and /shipments/{shipmentId} are the same endpoint."""
    return _PATH_PARAM.sub("{}", path.rstrip("/") or "/")


class _Resolver:
    """Resolves local $refs (#/components/...) and merges allOf. External refs are treated as unknown."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec

    def deref(self, node: Any, seen: frozenset[str] = frozenset()) -> Any:
        while isinstance(node, dict) and isinstance(node.get("$ref"), str):
            ref = node["$ref"]
            if not ref.startswith("#/") or ref in seen:
                return {}
            seen = seen | {ref}
            target: Any = self.spec
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                target = target.get(part, {}) if isinstance(target, dict) else {}
            node = target
        return node

    def schema(self, node: Any) -> dict[str, Any]:
        s = self.deref(node)
        if not isinstance(s, dict):
            return {}
        if "allOf" not in s:
            return s
        merged = {k: v for k, v in s.items() if k != "allOf"}
        props: dict[str, Any] = dict(merged.get("properties") or {})
        required: set[str] = set(merged.get("required") or [])
        for sub in s.get("allOf") or []:
            sub_s = self.schema(sub)
            props.update(sub_s.get("properties") or {})
            required.update(sub_s.get("required") or [])
            if "type" not in merged and "type" in sub_s:
                merged["type"] = sub_s["type"]
        merged["properties"] = props
        merged["required"] = sorted(required)
        return merged


def _types(s: dict[str, Any]) -> frozenset[str]:
    t = s.get("type")
    types: set[str] = set(t) if isinstance(t, list) else ({t} if isinstance(t, str) else set())
    if not types:
        if "properties" in s:
            types.add("object")
        elif "items" in s:
            types.add("array")
    if types and s.get("nullable") is True:  # OpenAPI 3.0
        types.add("null")
    return frozenset(types)


def _fmt(types: frozenset[str]) -> str:
    return "|".join(sorted(types)) or "any"


class _Differ:
    def __init__(self, old: dict[str, Any], new: dict[str, Any]) -> None:
        self.old = _Resolver(old)
        self.new = _Resolver(new)
        self.changes: list[Change] = []
        self.method: str | None = None
        self.path: str | None = None

    def add(self, severity: Severity, kind: str, location: str, message: str) -> None:
        self.changes.append(Change(severity, kind, self.method, self.path, location, message))

    # ---- endpoints -------------------------------------------------------------------------------

    def operations(self, r: _Resolver) -> dict[tuple[str, str], tuple[str, dict[str, Any], list[Any]]]:
        ops: dict[tuple[str, str], tuple[str, dict[str, Any], list[Any]]] = {}
        for path, item in (r.spec.get("paths") or {}).items():
            item = r.deref(item)
            if not isinstance(item, dict):
                continue
            path_params = item.get("parameters") or []
            for method in HTTP_METHODS:
                op = item.get(method)
                if isinstance(op, dict):
                    ops[(method.upper(), normalize_path(path))] = (path, op, path_params)
        return ops

    def run(self) -> DiffResult:
        old_ops, new_ops = self.operations(self.old), self.operations(self.new)
        for key in sorted(old_ops.keys() | new_ops.keys(), key=lambda k: (k[1], k[0])):
            method = key[0]
            if key not in new_ops:
                self.method, self.path = method, old_ops[key][0]
                self.add(
                    "breaking", "endpoint.removed", "endpoint", f"Endpoint {method} {self.path} was removed"
                )
                continue
            self.method, self.path = method, new_ops[key][0]
            if key not in old_ops:
                self.add("info", "endpoint.added", "endpoint", f"Endpoint {method} {self.path} was added")
                continue
            self.operation(old_ops[key], new_ops[key])
        self.changes.sort(key=lambda c: (_SEVERITY_ORDER[c.severity], c.path or "", c.method or ""))
        return DiffResult(self.changes)

    def operation(
        self,
        old: tuple[str, dict[str, Any], list[Any]],
        new: tuple[str, dict[str, Any], list[Any]],
    ) -> None:
        old_op, new_op = old[1], new[1]
        if new_op.get("deprecated") and not old_op.get("deprecated"):
            self.add("warning", "endpoint.deprecated", "endpoint", "Endpoint is now deprecated")
        self.parameters(old, new)
        self.request_body(old_op.get("requestBody"), new_op.get("requestBody"))
        self.responses(old_op.get("responses") or {}, new_op.get("responses") or {})

    # ---- parameters ------------------------------------------------------------------------------

    def _params(
        self, r: _Resolver, path: str, op: dict[str, Any], path_params: list[Any]
    ) -> dict[tuple[str, str], Any]:
        """Parameters keyed by (location, name). Path parameters are keyed by their position in the
        URL template, so renaming {id} to {shipmentId} is not reported as remove + add."""
        template = re.findall(r"\{([^}/]+)\}", path)
        params: dict[tuple[str, str], Any] = {}
        for p in [*path_params, *(op.get("parameters") or [])]:  # operation-level wins
            p = r.deref(p)
            if not (isinstance(p, dict) and "name" in p and "in" in p):
                continue
            where, name = str(p["in"]), str(p["name"])
            if where == "header":
                name = name.lower()  # header names are case-insensitive
            elif where == "path" and name in template:
                name = f"#{template.index(name)}"
            params[(where, name)] = p
        return params

    def parameters(
        self,
        old: tuple[str, dict[str, Any], list[Any]],
        new: tuple[str, dict[str, Any], list[Any]],
    ) -> None:
        old_ps, new_ps = self._params(self.old, *old), self._params(self.new, *new)
        for key in sorted(old_ps.keys() | new_ps.keys()):
            where, name = key
            o, n = old_ps.get(key), new_ps.get(key)
            label = (n or o or {}).get("name", name)
            loc = f"{where} parameter '{label}'"
            if n is None:
                self.add("warning", "request.parameter.removed", loc, f"The {loc} was removed")
            elif o is None:
                if n.get("required"):
                    self.add("breaking", "request.parameter.required_added", loc, f"New required {loc}")
                else:
                    self.add("info", "request.parameter.added", loc, f"New optional {loc}")
            else:
                if n.get("required") and not o.get("required"):
                    self.add("breaking", "request.parameter.now_required", loc, f"The {loc} is now required")
                elif o.get("required") and not n.get("required") and where != "path":
                    self.add("info", "request.parameter.now_optional", loc, f"The {loc} is now optional")
                self.schema(o.get("schema"), n.get("schema"), loc, "request", 0)

    # ---- request body ----------------------------------------------------------------------------

    def request_body(self, old_rb: Any, new_rb: Any) -> None:
        o = self.old.deref(old_rb) if old_rb else None
        n = self.new.deref(new_rb) if new_rb else None
        loc = "request body"
        if not o and not n:
            return
        if not o:
            assert n is not None
            if n.get("required"):
                self.add("breaking", "request.body.required_added", loc, "A required request body was added")
            else:
                self.add("info", "request.body.added", loc, "An optional request body was added")
            return
        if not n:
            self.add("warning", "request.body.removed", loc, "The request body was removed")
            return
        if n.get("required") and not o.get("required"):
            self.add("breaking", "request.body.now_required", loc, "The request body is now required")
        old_c, new_c = o.get("content") or {}, n.get("content") or {}
        for media in sorted(old_c.keys() - new_c.keys()):
            self.add(
                "breaking",
                "request.media_type.removed",
                f"{loc} ({media})",
                f"Media type {media} is no longer accepted",
            )
        for media in sorted(old_c.keys() & new_c.keys()):
            self.schema(
                (old_c[media] or {}).get("schema"), (new_c[media] or {}).get("schema"), loc, "request", 0
            )

    # ---- responses -------------------------------------------------------------------------------

    def responses(self, old_raw: dict[str, Any], new_raw: dict[str, Any]) -> None:
        # YAML parses an unquoted 200: as an int key.
        old = {str(k).upper(): v for k, v in old_raw.items()}
        new = {str(k).upper(): v for k, v in new_raw.items()}

        def success(codes: dict[str, Any]) -> set[str]:
            return {c for c in codes if c.startswith("2")}

        old_ok, new_ok = success(old), success(new)
        for code in sorted(old_ok - new_ok):
            self.add(
                "breaking",
                "response.status.removed",
                f"response {code}",
                f"Success response {code} was removed",
            )
        for code in sorted(new_ok - old_ok):
            self.add(
                "info", "response.status.added", f"response {code}", f"Success response {code} was added"
            )
        for code in sorted(old_ok & new_ok):
            o = self.old.deref(old[code]) or {}
            n = self.new.deref(new[code]) or {}
            old_c, new_c = o.get("content") or {}, n.get("content") or {}
            for media in sorted(old_c.keys() - new_c.keys()):
                self.add(
                    "breaking",
                    "response.media_type.removed",
                    f"response {code} ({media})",
                    f"Response {code} no longer returns {media}",
                )
            for media in sorted(old_c.keys() & new_c.keys()):
                self.schema(
                    (old_c[media] or {}).get("schema"),
                    (new_c[media] or {}).get("schema"),
                    f"response {code} body",
                    "response",
                    0,
                )

    # ---- schemas ---------------------------------------------------------------------------------

    def schema(self, old: Any, new: Any, loc: str, direction: Direction, depth: int) -> None:
        if depth > MAX_DEPTH or old is None or new is None:
            return
        o, n = self.old.schema(old), self.new.schema(new)
        ot, nt = _types(o), _types(n)

        if ot and nt and ot != nt:
            # Request: new must accept everything old accepted. Response: new may only return what old did.
            widened = ot <= nt
            ok = widened if direction == "request" else nt <= ot
            if ok:
                self.add(
                    "info",
                    f"{direction}.type.relaxed",
                    loc,
                    f"Type of {loc} changed from {_fmt(ot)} to {_fmt(nt)}",
                )
            else:
                self.add(
                    "breaking",
                    f"{direction}.type.changed",
                    loc,
                    f"Type of {loc} changed from {_fmt(ot)} to {_fmt(nt)}",
                )
            if not (ot & nt) - {"null"}:
                return  # nothing comparable left

        if o.get("format") != n.get("format") and o.get("format") and n.get("format"):
            self.add(
                "warning",
                f"{direction}.format.changed",
                loc,
                f"Format of {loc} changed from {o['format']} to {n['format']}",
            )

        self.enum(o, n, loc, direction)

        for comb in ("oneOf", "anyOf"):
            if (comb in o or comb in n) and json.dumps(
                o.get(comb), sort_keys=True, default=str
            ) != json.dumps(n.get(comb), sort_keys=True, default=str):
                self.add(
                    "warning",
                    f"{direction}.{comb}.changed",
                    loc,
                    f"The {comb} alternatives of {loc} changed",
                )

        if "object" in ot & nt or (o.get("properties") or n.get("properties")):
            self.properties(o, n, loc, direction, depth)
        if "array" in ot & nt:
            self.schema(o.get("items"), n.get("items"), f"{loc}[]", direction, depth + 1)

    def enum(self, o: dict[str, Any], n: dict[str, Any], loc: str, direction: Direction) -> None:
        if "enum" not in o and "enum" not in n:
            return
        if "enum" not in n:
            if direction == "response":
                self.add(
                    "warning",
                    "response.enum.removed_constraint",
                    loc,
                    f"{loc} is no longer limited to a fixed set of values",
                )
            return
        if "enum" not in o:
            if direction == "request":
                self.add(
                    "breaking", "request.enum.added_constraint", loc, f"{loc} now only accepts {n['enum']}"
                )
            return
        old_vals, new_vals = {json.dumps(v) for v in o["enum"]}, {json.dumps(v) for v in n["enum"]}
        removed = sorted(json.loads(v) for v in old_vals - new_vals)
        added = sorted(json.loads(v) for v in new_vals - old_vals)
        if direction == "request":
            if removed:
                self.add("breaking", "request.enum.value_removed", loc, f"{loc} no longer accepts {removed}")
            if added:
                self.add("info", "request.enum.value_added", loc, f"{loc} now also accepts {added}")
        else:
            if added:
                self.add(
                    "warning",
                    "response.enum.value_added",
                    loc,
                    f"{loc} can now return {added}; check consumers handle it",
                )
            if removed:
                self.add("info", "response.enum.value_removed", loc, f"{loc} no longer returns {removed}")

    def properties(
        self, o: dict[str, Any], n: dict[str, Any], loc: str, direction: Direction, depth: int
    ) -> None:
        old_p, new_p = o.get("properties") or {}, n.get("properties") or {}
        old_req, new_req = set(o.get("required") or []), set(n.get("required") or [])
        for name in sorted(old_p.keys() | new_p.keys()):
            ploc = f"{loc}.{name}"
            if name not in new_p:
                if direction == "response":
                    self.add(
                        "breaking",
                        "response.property.removed",
                        ploc,
                        f"Property '{name}' was removed from {loc}",
                    )
                elif n.get("additionalProperties") is False:
                    self.add(
                        "breaking",
                        "request.property.removed",
                        ploc,
                        f"Property '{name}' is no longer accepted in {loc}",
                    )
                else:
                    self.add(
                        "warning",
                        "request.property.removed",
                        ploc,
                        f"Property '{name}' was removed from {loc} and may be ignored",
                    )
            elif name not in old_p:
                if direction == "request" and name in new_req:
                    self.add(
                        "breaking",
                        "request.property.required_added",
                        ploc,
                        f"New required property '{name}' in {loc}",
                    )
                else:
                    self.add(
                        "info",
                        f"{direction}.property.added",
                        ploc,
                        f"New {'optional ' if direction == 'request' else ''}property '{name}' in {loc}",
                    )
            else:
                was, now = name in old_req, name in new_req
                if direction == "request" and now and not was:
                    self.add(
                        "breaking",
                        "request.property.now_required",
                        ploc,
                        f"Property '{name}' in {loc} is now required",
                    )
                elif direction == "response" and was and not now:
                    self.add(
                        "breaking",
                        "response.property.now_optional",
                        ploc,
                        f"Property '{name}' in {loc} is no longer always returned",
                    )
                self.schema(old_p[name], new_p[name], ploc, direction, depth + 1)


def diff_specs(old: dict[str, Any], new: dict[str, Any]) -> DiffResult:
    """Compares two OpenAPI 3.x specs. `old` may be empty ({}) for a first registration."""
    return _Differ(old or {"paths": {}}, new).run()

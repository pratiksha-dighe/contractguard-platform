import copy

from app.diff.engine import diff_specs
from tests.helpers import op_spec, rename_status_field, shipment_spec


def kinds(result, severity=None):  # type: ignore[no-untyped-def]
    return sorted(c.kind for c in result.changes if severity is None or c.severity == severity)


def obj(props, required=()):  # type: ignore[no-untyped-def]
    return {"type": "object", "properties": props, "required": list(required)}


# --- the real shipment-service contract ------------------------------------------------------------


def test_identical_specs_have_no_changes() -> None:
    assert diff_specs(shipment_spec(), shipment_spec()).changes == []


def test_renamed_response_field_is_breaking_on_every_endpoint_returning_it() -> None:
    result = diff_specs(shipment_spec(), rename_status_field(shipment_spec()))

    assert result.has_breaking
    removed = [c for c in result.changes if c.kind == "response.property.removed"]
    # Shipment is returned by create (201 + 200), get, list (items[]) and update status.
    assert {c.endpoint for c in removed} == {
        "POST /shipments",
        "GET /shipments",
        "GET /shipments/{id}",
        "PATCH /shipments/{id}/status",
    }
    get_one = next(c for c in removed if c.endpoint == "GET /shipments/{id}")
    assert get_one.location == "response 200 body.status"
    assert any(c.location == "response 200 body.items[].status" for c in removed)
    # The new field is additive.
    assert "response.property.added" in kinds(result, "info")


def test_first_registration_reports_everything_as_added() -> None:
    result = diff_specs({}, shipment_spec())
    assert not result.has_breaking
    assert set(kinds(result)) == {"endpoint.added"}


# --- endpoints ---------------------------------------------------------------------------------------


def test_removed_endpoint_is_breaking_and_added_is_info() -> None:
    old = shipment_spec()
    new = copy.deepcopy(old)
    del new["paths"]["/shipments/{id}/status"]
    new["paths"]["/shipments/{id}/cancel"] = {"post": {"responses": {"200": {"description": "ok"}}}}

    result = diff_specs(old, new)

    assert kinds(result, "breaking") == ["endpoint.removed"]
    assert kinds(result, "info") == ["endpoint.added"]


def test_renaming_a_path_parameter_is_not_a_change() -> None:
    old = op_spec(params=[{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}])
    new = op_spec(
        path="/items/{itemId}",
        params=[{"name": "itemId", "in": "path", "required": True, "schema": {"type": "string"}}],
    )
    assert diff_specs(old, new).changes == []


# --- parameters -------------------------------------------------------------------------------------


def test_parameter_rules() -> None:
    q = {"name": "q", "in": "query", "schema": {"type": "string"}}
    old = op_spec(params=[q])

    assert kinds(diff_specs(old, op_spec(params=[{**q, "required": True}]))) == [
        "request.parameter.now_required"
    ]
    assert kinds(diff_specs(old, op_spec(params=[]))) == ["request.parameter.removed"]
    new_required = {"name": "x", "in": "query", "required": True, "schema": {"type": "string"}}
    assert kinds(diff_specs(old, op_spec(params=[q, new_required])), "breaking") == [
        "request.parameter.required_added"
    ]
    new_optional = {"name": "x", "in": "query", "schema": {"type": "string"}}
    assert kinds(diff_specs(old, op_spec(params=[q, new_optional]))) == ["request.parameter.added"]


def test_header_names_are_case_insensitive() -> None:
    old = op_spec(params=[{"name": "X-Tenant", "in": "header", "schema": {"type": "string"}}])
    new = op_spec(params=[{"name": "x-tenant", "in": "header", "schema": {"type": "string"}}])
    assert diff_specs(old, new).changes == []


# --- request bodies ---------------------------------------------------------------------------------


def test_request_body_rules() -> None:
    base = obj({"name": {"type": "string"}}, ["name"])

    added_required = obj({"name": {"type": "string"}, "sku": {"type": "string"}}, ["name", "sku"])
    assert kinds(diff_specs(op_spec(body=base), op_spec(body=added_required))) == [
        "request.property.required_added"
    ]

    added_optional = obj({"name": {"type": "string"}, "sku": {"type": "string"}}, ["name"])
    assert kinds(diff_specs(op_spec(body=base), op_spec(body=added_optional))) == ["request.property.added"]

    relaxed = obj({"name": {"type": "string"}})
    assert diff_specs(op_spec(body=base), op_spec(body=relaxed)).changes == []

    strict_removed = {**obj({}), "additionalProperties": False}
    assert kinds(diff_specs(op_spec(body=base), op_spec(body=strict_removed)), "breaking") == [
        "request.property.removed"
    ]


def test_request_type_widening_is_ok_but_narrowing_breaks() -> None:
    narrow = op_spec(body=obj({"n": {"type": "integer"}}))
    wide = op_spec(body=obj({"n": {"type": ["integer", "string"]}}))
    assert kinds(diff_specs(narrow, wide)) == ["request.type.relaxed"]
    assert kinds(diff_specs(wide, narrow)) == ["request.type.changed"]


def test_request_enum_rules() -> None:
    old = op_spec(body=obj({"s": {"type": "string", "enum": ["A", "B"]}}))
    assert kinds(diff_specs(old, op_spec(body=obj({"s": {"type": "string", "enum": ["A"]}})))) == [
        "request.enum.value_removed"
    ]
    assert kinds(diff_specs(old, op_spec(body=obj({"s": {"type": "string", "enum": ["A", "B", "C"]}})))) == [
        "request.enum.value_added"
    ]


# --- responses --------------------------------------------------------------------------------------


def test_response_rules() -> None:
    base = obj({"id": {"type": "string"}, "status": {"type": "string"}}, ["id", "status"])

    no_longer_guaranteed = obj({"id": {"type": "string"}, "status": {"type": "string"}}, ["id"])
    assert kinds(diff_specs(op_spec(response=base), op_spec(response=no_longer_guaranteed))) == [
        "response.property.now_optional"
    ]

    nullable = obj({"id": {"type": "string"}, "status": {"type": ["string", "null"]}}, ["id", "status"])
    assert kinds(diff_specs(op_spec(response=base), op_spec(response=nullable))) == ["response.type.changed"]
    # ...and dropping null from a response is fine.
    assert kinds(diff_specs(op_spec(response=nullable), op_spec(response=base))) == ["response.type.relaxed"]


def test_new_response_enum_value_is_a_warning() -> None:
    old = op_spec(response=obj({"s": {"type": "string", "enum": ["A"]}}))
    new = op_spec(response=obj({"s": {"type": "string", "enum": ["A", "B"]}}))
    assert kinds(diff_specs(old, new)) == ["response.enum.value_added"]
    assert diff_specs(old, new).changes[0].severity == "warning"


def test_removed_success_status_is_breaking() -> None:
    old = op_spec()
    new = copy.deepcopy(old)
    new["paths"]["/items/{id}"]["post"]["responses"] = {"201": {"description": "created"}}
    assert kinds(diff_specs(old, new)) == ["response.status.added", "response.status.removed"]


def test_refs_allof_and_recursive_schemas() -> None:
    node = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "child": {"$ref": "#/components/schemas/Node"}},
    }
    old = op_spec(
        response={"allOf": [{"$ref": "#/components/schemas/Node"}, obj({"extra": {"type": "string"}})]}
    )
    old["components"] = {"schemas": {"Node": node}}
    new = copy.deepcopy(old)
    del new["components"]["schemas"]["Node"]["properties"]["id"]

    result = diff_specs(old, new)  # must terminate despite Node -> Node recursion

    assert "response.property.removed" in kinds(result, "breaking")
    assert any(c.location == "response 200 body.id" for c in result.changes)

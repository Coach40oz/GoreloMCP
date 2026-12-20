"""tools/clients.py: list_clients, get_client, create_client, update_client, list_client_types, list_client_custom_fields,
the client location tools and the client web domain tools."""

import copy
import json
import pickle
import re
from pathlib import Path

import httpx
import pytest
from conftest import (
    TEST_TRACE_ID,
    call_tool,
    call_tool_error,
    envelope,
    error_envelope,
    list_tools,
    in_order,
    make_ctx,
    paged_envelope,
    paged_responder,
    pagination,
)
from fastmcp.exceptions import ToolError

import tools._common as common_module
import tools.clients as clients_module
from gorelo_client import FORBIDDEN_OPS, GoreloAPIError
from tools._common import REGISTRY, build_body

pytestmark = pytest.mark.anyio

CLIENTS = "/v1/clients"
CLIENT_9101 = "/v1/clients/9101"  # update_client: the id is in the path only (the command has no Id)
LOCATIONS = "/v1/clients/9101/locations"
CLIENT_SCALE = "1 Active, 3 Credit hold, 4 Archived"

LOCATION_CREATE_PARAMS = [
    "client_id", "name", "phone_country_code", "phone", "phone_ext", "address1", "address2", "city", "state", "country",
    "postal_code", "time_zone", "primary_contact_id", "billing_contact_ids", "is_default", "is_default_billing",
]
LOCATION_UPDATE_PARAMS = [
    "client_id", "location_id", *LOCATION_CREATE_PARAMS[1:14], "remove_billing_contact_ids", *LOCATION_CREATE_PARAMS[14:],
    "clear_fields",
]

TOOLS = {
    # name: (kind, ops, destructive_hint, parameters in order, required parameters)
    "list_clients": (
        "read", ["GET /v1/clients"], False,
        ["query", "status_ids", "group_ids", "created_since", "created_before", "updated_since", "updated_before", "page_size", "cursor"],
        [],
    ),
    "get_client": ("read", ["GET /v1/clients/{clientId}"], False, ["client_id"], ["client_id"]),
    "create_client": (
        "write", ["POST /v1/clients"], False,
        [
            "name", "location_name", "billing_name", "alternate_name", "domain", "location_phone_country_code",
            "location_phone", "location_phone_ext", "location_address1", "location_address2", "location_city",
            "location_state", "location_country", "location_postal_code", "location_time_zone", "client_type_id",
        ],
        ["name", "location_name"],
    ),
    "update_client": (
        "write", ["GET /v1/clients/{clientId}", "PATCH /v1/clients/{clientId}"], True,
        ["client_id", "name", "status_id", "billing_name", "alternate_name", "clear_alternate_name", "custom_properties", "clear_custom_property_ids", "group_ids", "client_type_id"],
        ["client_id"],
    ),
    "list_client_locations": (
        "read", ["GET /v1/clients/{clientId}/locations"], False, ["client_id"], ["client_id"]
    ),
    "list_client_types": ("read", ["GET /v1/clients/types"], False, [], []),
    "list_client_custom_fields": ("read", ["GET /v1/clients/custom-fields"], False, [], []),
    "get_client_location": (
        "read", ["GET /v1/clients/{clientId}/locations/{locationId}"], False,
        ["client_id", "location_id"], ["client_id", "location_id"],
    ),
    "create_client_location": (
        "write", ["POST /v1/clients/{clientId}/locations", "GET /v1/clients/{clientId}/locations/{locationId}"], False,
        LOCATION_CREATE_PARAMS, ["client_id", "name"],
    ),
    "update_client_location": (
        "write", ["PATCH /v1/clients/{clientId}/locations/{locationId}", "GET /v1/clients/{clientId}/locations/{locationId}"],
        True, LOCATION_UPDATE_PARAMS, ["client_id", "location_id"],
    ),
    "create_client_domain": (
        "write", ["POST /v1/clients/{clientId}/domains", "GET /v1/clients/{clientId}"], False,
        ["client_id", "name", "expiration_date"], ["client_id", "name"],
    ),
    "update_client_domain": (
        "write", ["PATCH /v1/clients/{clientId}/domains/{domainId}", "GET /v1/clients/{clientId}"], True,
        ["client_id", "domain_id", "name", "expiration_date", "reset_expiration_date"], ["client_id", "domain_id"],
    ),
}

# The two gated tools: registered only when deletes are enabled, kind "destructive", and always with confirm.
GATED_TOOLS = {
    "delete_client_location": (
        ["DELETE /v1/clients/{clientId}/locations/{locationId}"], ["client_id", "location_id", "confirm"],
    ),
    "delete_client_domain": (
        ["DELETE /v1/clients/{clientId}/domains/{domainId}"], ["client_id", "domain_id", "confirm"],
    ),
}


@pytest.fixture
def server(server_factory):
    return server_factory(toolsets={"core"})


def client_record(client_id=9101, name="Example Co", **extra):
    record = {
        "Id": client_id,
        "Name": name,
        "BillingName": "",
        "AlternateName": "",
        "Status": {"Id": 1, "Name": "Active"},
        "Domains": [],
        "CreatedOn": "2026-01-01T00:00:00Z",
        "UpdatedOn": None,
        "IsDefault": None,
    }
    record.update(extra)
    return record


def location_record(location_id=9001, client_id=9101, **extra):
    record = {
        "Id": location_id,
        "ClientId": client_id,
        "Name": "Head Office",
        "Address1": "1 Main St",
        "City": "Springfield",
        "PhoneCountryCode": "US",
        "Phone": "5555550142",
        "IsDefault": True,
        "IsDefaultBilling": True,
    }
    record.update(extra)
    return record


def custom_property(field_id, *, is_set=True, value="x", **extra):
    """One CustomPropertyValue of the single client record (the list rows carry none): Id, Variable, Name, Type, Value, IsSet."""
    row = {
        "Id": field_id,
        "Variable": f"field_{field_id}",
        "Name": f"Field {field_id}",
        "Type": {"Id": 1, "Name": "Text"},
        "Value": value,
        "IsSet": is_set,
    }
    row.update(extra)
    return row


def client_with_custom_properties(saved=(), cleared=(), client_id=9101, **extra):
    """The client record Gorelo answers an update with: a CustomProperties row per field, IsSet true for the ids in
    `saved` and false for the ids in `cleared` (a cleared field shows its default, or null)."""
    rows = [custom_property(field_id) for field_id in saved]
    rows += [custom_property(field_id, is_set=False, value=None) for field_id in cleared]
    return client_record(client_id, CustomProperties=rows, **extra)


def trace(text):
    return f"{text} [trace {TEST_TRACE_ID}]"


# --------------------------------------------------------------------------
# Declarations
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_each_tool_is_declared_as_documented(name, spec_index):
    kind, ops, destructive, _params, _required = TOOLS[name]
    spec = next(s for s in REGISTRY.specs if s.name == name)
    assert (spec.toolset, spec.kind, spec.ops, spec.destructive_hint) == ("core", kind, ops, destructive)
    assert all(op in spec_index.ops for op in spec.ops)
    assert not set(spec.ops) & FORBIDDEN_OPS


@pytest.mark.parametrize("name", sorted(TOOLS))
async def test_each_tool_exposes_exactly_the_documented_parameters(name, server):
    _kind, _ops, _destructive, params, required = TOOLS[name]
    tool = next(t for t in await list_tools(server) if t.name == name)
    assert list(tool.inputSchema["properties"]) == params
    assert tool.inputSchema.get("required", []) == required
    assert all(p.get("description") for p in tool.inputSchema["properties"].values())


@pytest.mark.parametrize("name", sorted(TOOLS))
async def test_annotations_follow_the_kind_and_the_overwrite_rule(name, server):
    kind, _ops, destructive, _params, _required = TOOLS[name]
    tool = next(t for t in await list_tools(server) if t.name == name)
    assert tool.annotations.readOnlyHint is (kind == "read")
    assert tool.annotations.destructiveHint is destructive
    assert tool.annotations.idempotentHint is (kind == "read")


def has_body_field(spec_index, op, path):
    fields = op.body["fields"]
    parts = path.split(".")
    for position, part in enumerate(parts):
        entry = fields.get(part)
        if entry is None:
            return False
        if position < len(parts) - 1:
            fields = spec_index.schema(entry["ref"])["fields"]
    return True


@pytest.mark.parametrize("name", ["create_client", "update_client"])
def test_every_field_map_path_is_a_body_field_of_the_op(name, spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == name)
    op = spec_index.op(next(declared for declared in spec.ops if not declared.startswith("GET ")))  # the write, not the read
    assert spec.field_map
    for param, path in spec.field_map.items():
        if param == "client_id":  # update_client: the path placeholder, kept for error naming; never a body field
            assert name == "update_client" and path in op.path_placeholders
            assert not has_body_field(spec_index, op, path) and "Id" not in op.body["fields"]
            continue
        assert has_body_field(spec_index, op, path), f"{name}: {param} -> {path} is not in {op.key}"


@pytest.mark.parametrize("name", ["get_client", "list_client_locations"])
def test_the_field_map_of_an_id_tool_names_the_path_placeholder(name, spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == name)
    op = spec_index.op(spec.ops[0])
    assert list(spec.field_map) == ["client_id"]
    assert set(spec.field_map.values()) == set(op.path_placeholders)


@pytest.mark.parametrize("name", ["list_clients"])
def test_every_query_name_of_a_list_tool_is_a_query_param_of_the_op(name, spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == name)
    op = spec_index.op(spec.ops[0])
    allowed = {q.lower() for q in op.query_params}
    assert {path.lower() for path in spec.field_map.values()} == allowed


# reads of 1.5.0 that state "Resolve ids first:" and "Side effects: None (read-only)." like the other new reads
TEMPLATE_READS = {"list_client_types", "list_client_custom_fields", "get_client_location"}


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_docstrings_follow_the_template(name):
    spec = next(s for s in REGISTRY.specs if s.name == name)
    doc = spec.fn.__doc__
    if name in TEMPLATE_READS:  # the 1.5.0 reads say so explicitly
        assert "Resolve ids first:" in doc and "Side effects: None (read-only)." in doc
    else:
        assert (TOOLS[name][0] == "write") == ("Side effects:" in doc)  # only writes have side effects to state
    assert ("Paging:" in doc) == (name == "list_clients")


@pytest.mark.parametrize("name", ["get_client", "update_client", "list_client_locations"])
async def test_the_client_id_description_names_the_tool_that_resolves_it(name, server):
    tool = next(t for t in await list_tools(server) if t.name == name)
    assert "list_clients" in tool.inputSchema["properties"]["client_id"]["description"]


def flat(text):
    return " ".join(text.split())


def test_the_single_client_is_the_list_row_plus_custom_properties_in_the_spec(spec_index):
    """The module text says the single record (ClientResponse) is the list row (ClientListItemResponse) PLUS
    CustomProperties, which the list leaves out on purpose (contract 1b1c0cec0e9a; before it the two were the same
    fields). If Gorelo changes either shape, this fails and the get_client and list_clients texts have to follow."""
    assert spec_index.op("GET /v1/clients").response["data"] == "[ClientListItemResponse]"
    assert spec_index.op("GET /v1/clients/{clientId}").response["data"] == "ClientResponse"
    assert spec_index.op("PATCH /v1/clients/{clientId}").response["data"] == "ClientResponse"
    assert spec_index.op("POST /v1/clients").response["data"] == "ClientResponse"
    row, record = spec_index.schema("ClientListItemResponse")["fields"], spec_index.schema("ClientResponse")["fields"]
    assert {"Id", "Name", "AlternateName", "BillingName", "Status", "Domains"} <= set(row)
    assert "CustomProperties" not in row
    assert set(record) == set(row) | {"CustomProperties"}
    assert {name: record[name] for name in row} == row  # every list field is the same field in the single record
    custom = record["CustomProperties"]
    assert (custom["type"], custom["items"]["ref"], custom["nullable"]) == ("array", "CustomPropertyValue", False)
    value = spec_index.schema("CustomPropertyValue")
    assert set(value["fields"]) == {"Id", "Variable", "Name", "Type", "Value", "IsSet", "IsHidden"} and not value["additional_properties"]
    assert value["fields"]["Value"]["nullable"] is True and value["fields"]["IsSet"]["type"] == "boolean"
    # contract a7954b24844b: IsHidden is a plain boolean that an older rendering may lack (the schema has no required list)
    assert value["fields"]["IsHidden"] == {"type": "boolean", "nullable": False} and value["required"] == []
    doc = flat(clients_module.__doc__)
    assert "ClientListItemResponse" in doc and "the same fields as the single record" not in doc
    assert "is that list shape PLUS CustomProperties, which the list deliberately leaves out" in doc
    assert "CustomPropertyValue {Id, Variable, Name, Type, Value, IsSet, IsHidden}" in doc


def test_the_docstrings_carry_the_documented_facts():
    listing = flat(clients_module.list_clients.__doc__)
    # contract e15cb5a18ec2: "when omitted, inactive (2) clients are excluded, and when supplied only the listed statuses are returned"
    assert "Archived clients are left out unless status_ids asks for status 4; deleted clients are never listed" in listing
    create = flat(clients_module.create_client.__doc__)
    assert "creates a real client" in create and "cannot delete clients" in create
    update = flat(clients_module.update_client.__doc__)
    assert "only custom fields and alternate_name (clear_alternate_name, unverified live, so check) can be cleared" in update
    assert "overwrites current values" in update
    assert "Custom fields: ids from get_client's CustomProperties, values are text whatever the Type" in update
    # a field that already held a value read IsSet true before the update, so the answer cannot prove an ignored one:
    # the model compares the returned Values itself (there is no read before the write)
    assert "Compare each returned CustomProperties Value with what you sent; tell the user if one differs" in update
    assert "A hidden field (IsHidden) shows no Value: only IsSet is checked (see warning)" in update
    assert "status_id 4 (Archived) hides the client from default lists" in update
    assert "Update a client's name, status, billing name, alternate name or custom fields" in update
    assert "group_ids REPLACES the whole group list" in update
    # contract 1b1c0cec0e9a: the single record has the custom fields, the list rows leave them out
    assert "Rows carry GroupIds and the main phone (Phone, PhoneCountryCode, PhoneExt: the phone of the default location, null when it has none) but leave out CustomProperties: get_client has them" in listing
    assert "phone" not in update.lower()  # update_client has no phone field and its text makes no phone claim (1.7.5 check)
    record = flat(clients_module.get_client.__doc__)
    assert "The record includes GroupIds (the groups the client is subscribed to), the main phone (Phone, PhoneCountryCode, PhoneExt: the phone of the default location, null when it has none) and CustomProperties (each client custom field: Id, Name, Type, Value, IsSet" in record
    assert "IsHidden true when the Value is hidden from the API and always null" in record
    assert "A deleted client is a 404 like an unknown id; an Archived client is returned" in record


LATEST_SPEC = Path(__file__).resolve().parent.parent / "backups" / "swagger-latest.json"


@pytest.mark.skipif(not LATEST_SPEC.exists(), reason="backups/swagger-latest.json is missing")
def test_the_client_status_scale_and_filter_promises_are_the_ones_in_the_spec_text():
    """spec/spec_index.json keeps no description text, so the scale list_clients and update_client check locally is pinned
    to the texts of the full OpenAPI snapshot (contract a7954b24844b). On 2026-10-14 the filter said inactive (2) clients are
    excluded when StatusIds is omitted; since 2026-10-17 the scale is 1 Active, 3 Credit hold, 4 Archived and Archived is the
    status the default leaves out."""
    spec = json.loads(LATEST_SPEC.read_text(encoding="utf-8"))
    parameters = spec["paths"]["/v1/clients"]["get"]["parameters"]
    text = " ".join(next(p for p in parameters if p["name"] == "StatusIds")["description"].split())
    assert text == (
        "Comma-separated client status ids to include: 1 Active, 3 Credit hold, 4 Archived. Default excludes Archived; "
        "when supplied, only the listed statuses are returned. Any other value is a 400. Up to 100 values. Deleted clients "
        "are never listed."
    )
    scale = {int(n): label for n, label in re.findall(r"(\d+) ([A-Za-z ]+?)(?:,|\.)", text.split("include:")[1].split("Default")[0])}
    assert scale == clients_module.CLIENT_STATUS_LABELS and clients_module.STATUS_IDS_MAX == 100
    update = " ".join(spec["components"]["schemas"]["UpdateClientCommand"]["properties"]["StatusId"]["description"].split())
    assert update == (
        "New status id: 1 Active, 3 Credit hold, 4 Archived. Leave null to keep the current value. Any other value is a 400; "
        "to delete a client use DELETE /v1/clients/{clientId}."
    )
    one = " ".join(spec["paths"]["/v1/clients/{clientId}"]["get"]["description"].split())
    assert "A deleted client is not found (404), the same as an id that does not exist. An Archived client is returned." in one


async def test_the_status_ids_description_gives_the_scale_and_says_what_omitting_it_does(server):
    tool = next(t for t in await list_tools(server) if t.name == "list_clients")
    text = flat(tool.inputSchema["properties"]["status_ids"]["description"])
    assert text == ("1 Active, 3 Credit hold, 4 Archived, up to 100. Omit it and Archived clients are left out; "
                    "give it and only those are returned.")
    assert "inactive" not in text.lower() and "status 2" not in text and len(text) <= 160


async def test_the_status_id_description_gives_the_scale_and_says_archived_hides_the_client(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client")
    text = flat(tool.inputSchema["properties"]["status_id"]["description"])
    assert text == ("1 Active, 3 Credit hold, 4 Archived; any other value is refused. Archived hides the client from "
                    "default lists.")
    assert "list_agents" not in text and "like a delete" not in text and len(text) <= 160


async def test_the_custom_property_parameters_are_advertised_with_the_shape_of_their_entries(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client")
    props = tool.inputSchema["properties"]
    entry = props["custom_properties"]["items"]
    assert props["custom_properties"]["type"] == "array" and entry["type"] == "object"
    assert entry["additionalProperties"] is False  # a key besides id and value is refused
    assert {name: definition["type"] for name, definition in entry["properties"].items()} == {
        "id": "integer", "value": "string",
    }
    # id is the only required key: a missing value must reach the tool, which says to use clear_custom_property_ids (a bare
    # schema error would not); the compacted schema shows no default and no null branch for it
    assert entry["required"] == ["id"] and entry["properties"]["value"] == {"type": "string"}
    assert props["clear_custom_property_ids"]["type"] == "array"
    assert props["clear_custom_property_ids"]["items"] == {"type": "integer"}
    assert tool.inputSchema["required"] == ["client_id"]  # both are optional
    assert not any("anyOf" in p or "default" in p for p in props.values())


async def test_the_custom_property_texts_say_where_ids_come_from_how_to_clear_and_what_a_required_field_does(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client")
    props = tool.inputSchema["properties"]
    saving = flat(props["custom_properties"]["description"])
    clearing = flat(props["clear_custom_property_ids"]["description"])
    assert "[{id, value}]" in saving and "non-blank text" in saving
    assert "To remove a value use clear_custom_property_ids" in saving
    assert "each id once" in saving and "Gorelo checks Number, Checkbox, Dropdown values" in saving
    assert "the saved value goes and the field shows its default again" in clearing
    assert "A required field cannot be cleared to nothing" in clearing
    # core tool texts stay short (tests/test_tools_meta.py caps a parameter at 160 and a tool at 700, update_client 810)
    assert len(saving) <= 160 and len(clearing) <= 160 and len(flat(tool.description)) <= 810


def test_only_the_array_is_in_the_field_map_because_the_tool_relabels_its_own_custom_property_errors():
    # Gorelo counts the items of the one CustomProperties array (the saved entries first, then the cleared ones), so the
    # tool names the parameter and the custom field itself (see the relabelling tests below); the map only has the array
    spec = next(s for s in REGISTRY.specs if s.name == "update_client")
    assert spec.field_map["custom_properties"] == "CustomProperties"
    # build_body is given the whole array under custom_properties and never sees the ids of the other parameter
    assert clients_module.UPDATE_FIELD_MAP["custom_properties"] == "CustomProperties"
    assert "clear_custom_property_ids" not in clients_module.UPDATE_FIELD_MAP
    assert "clear_custom_property_ids" not in spec.field_map
    assert set(spec.field_map) - set(clients_module.UPDATE_FIELD_MAP) == {"client_id"}


def test_build_body_keeps_a_null_inside_the_custom_properties_list():
    # the cleared entries are {Id, Value: null}; build_body only judges the list itself, never what is inside it
    body = build_body(
        {"custom_properties": [{"Id": 5, "Value": "x"}, {"Id": 7, "Value": None}]}, clients_module.UPDATE_FIELD_MAP
    )
    assert body == {"CustomProperties": [{"Id": 5, "Value": "x"}, {"Id": 7, "Value": None}]}


def test_the_custom_property_entry_and_its_clear_are_the_ones_the_spec_text_describes(spec_index):
    update = spec_index.schema("CustomPropertyUpdate")
    assert set(update["fields"]) == {"Id", "Value"} and update["additional_properties"] is False
    assert update["fields"]["Id"]["nullable"] is False and update["fields"]["Value"]["nullable"] is True
    assert spec_index.schema("UpdateClientCommand")["additional_properties"] is False
    assert not spec_index.op("POST /v1/clients").body["fields"].get("CustomProperties")  # none on create


def raw_text(*path):
    node = json.loads(LATEST_SPEC.read_text(encoding="utf-8"))
    for key in path:
        node = node[key]
    return " ".join(node.split())


@pytest.mark.skipif(not LATEST_SPEC.exists(), reason="backups/swagger-latest.json is missing")
def test_the_custom_property_promises_are_the_ones_in_the_spec_text():
    """spec/spec_index.json keeps no description text, so what update_client and get_client rely on is pinned to the full
    OpenAPI snapshot (contract 1b1c0cec0e9a): a null Value clears, an empty string saves an empty value, IsSet says whether
    a value is saved, and the list leaves the custom properties out. If Gorelo rewords one, the tool texts are re-read."""
    schemas = ("components", "schemas")
    on_update = raw_text(*schemas, "UpdateClientCommand", "properties", "CustomProperties", "description")
    assert "an entry present updates that field's value, one absent from the array is left untouched" in on_update
    assert "omitting `CustomProperties` entirely leaves all custom properties untouched" in on_update
    assert "clears the saved value so the field falls back to its default; an empty string saves an empty value" in on_update
    assert "On a required field, either is rejected when it would leave the field with no value" in on_update
    on_value = raw_text(*schemas, "CustomPropertyUpdate", "properties", "Value", "description")
    assert "`null` clears the saved value, so the field falls back to its default" in on_value
    assert "an empty string saves an empty value" in on_value and "rejected with a 400 on a required field" in on_value
    is_set = raw_text(*schemas, "CustomPropertyValue", "properties", "IsSet", "description")
    assert "True when a value is saved on this record" in is_set
    assert "A saved value that happens to equal the default is still true" in is_set
    effective = raw_text(*schemas, "CustomPropertyValue", "properties", "Value", "description")
    assert "the value saved on this record, else the field's default, else null" in effective
    assert "Always a string regardless of Type" in effective
    assert "the list shape plus its custom properties, which the list deliberately leaves out" in raw_text(
        *schemas, "ClientResponse", "description"
    )
    assert "CustomProperties" not in json.loads(LATEST_SPEC.read_text(encoding="utf-8"))["components"]["schemas"][
        "ClientListItemResponse"
    ]["properties"]


@pytest.mark.skipif(not LATEST_SPEC.exists(), reason="backups/swagger-latest.json is missing")
def test_the_hidden_custom_field_promises_are_the_ones_in_the_spec_text():
    """IsHidden (contract a7954b24844b, 2026-10-17): the provider hides a field's value from the API, Value is then always
    null, and IsSet is still reported. The texts of this module rely on that, and on the rule that a repeated id in
    CustomProperties is a 400. The release notes of 2026-10-16 also say Gorelo checks Number, Checkbox and Dropdown values;
    the spec text does not, so no local rule is pinned to it, and the word Checkbox must stay out of these two schemas
    until Gorelo publishes the check (then this fails on purpose and the texts are re-read)."""
    schemas = ("components", "schemas")
    hidden = raw_text(*schemas, "CustomPropertyValue", "properties", "IsHidden", "description")
    assert "True when the service provider has hidden this field's value from the API" in hidden
    assert "`Value` is then always null, whether or not a value is saved" in hidden
    assert "The value can still be written through the API" in hidden
    assert "Reported for hidden fields too" in raw_text(*schemas, "CustomPropertyValue", "properties", "IsSet", "description")
    assert "Always null when `IsHidden` is true" in raw_text(*schemas, "CustomPropertyValue", "properties", "Value", "description")
    assert "Each custom field id may appear once; a repeated id is a 400" in raw_text(
        *schemas, "UpdateClientCommand", "properties", "CustomProperties", "description"
    )
    spec = json.loads(LATEST_SPEC.read_text(encoding="utf-8"))["components"]["schemas"]
    assert "Checkbox" not in json.dumps(spec["UpdateClientCommand"]["properties"]["CustomProperties"])
    assert "Checkbox" not in json.dumps(spec["CustomPropertyUpdate"])


# --------------------------------------------------------------------------
# list_clients
# --------------------------------------------------------------------------


async def test_list_clients_with_no_filters_sends_only_the_page_size(server, mock_gorelo):
    rows = [client_record(9102, "Sample Corp"), client_record(9101)]
    mock_gorelo.on("GET", CLIENTS, paged_envelope(rows, total_count=40))
    result = await call_tool(server, "list_clients")
    request = mock_gorelo.last
    assert (request.method, request.path, request.query) == ("GET", CLIENTS, {"PageSize": "200"})
    assert request.content == b""
    assert result == {
        "items": rows,
        "count": 2,
        "total_count": 40,
        "has_more": False,
        "next_cursor": None,
        "page_size": 200,
        "filters": {},
    }


async def test_list_clients_sends_every_filter_under_its_spec_name(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([client_record()], next_cursor="c2", total_count=60))
    result = await call_tool(
        server,
        "list_clients",
        {
            "query": "acme",
            "status_ids": [1, 3],
            "created_since": "2026-01-01T00:00:00Z",
            "created_before": "2026-02-01T09:00:00-05:00",
            "updated_since": "2026-03-01T00:00:00+00:00",
            "updated_before": "2026-04-01T12:30:15.250000Z",
            "page_size": 50,
            "cursor": "c1",
        },
    )
    assert mock_gorelo.last.query == {
        "Query": "acme",
        "StatusIds": "1,3",
        "CreatedSince": "2026-01-01T00:00:00Z",
        "CreatedBefore": "2026-02-01T14:00:00Z",
        "UpdatedSince": "2026-03-01T00:00:00Z",
        "UpdatedBefore": "2026-04-01T12:30:15.250000Z",
        "PageSize": "50",
        "Cursor": "c1",
    }
    assert result["page_size"] == 50 and result["has_more"] is True and result["next_cursor"] == "c2"
    assert result["total_count"] == 60
    assert result["filters"] == {
        "query": "acme",
        "status_ids": [1, 3],
        "created_since": "2026-01-01T00:00:00Z",
        "created_before": "2026-02-01T14:00:00Z",
        "updated_since": "2026-03-01T00:00:00Z",
        "updated_before": "2026-04-01T12:30:15.250000Z",
    }


async def test_list_clients_never_sends_a_name_the_op_does_not_have(server, mock_gorelo, spec_index):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([client_record()]))
    await call_tool(
        server,
        "list_clients",
        {"query": "a", "status_ids": [1], "created_since": "2026-01-01T00:00:00Z", "cursor": "c1"},
    )
    assert set(mock_gorelo.last.query) <= set(spec_index.op("GET /v1/clients").query_params)


async def test_list_clients_follows_the_cursor_with_the_same_filters(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_responder([[client_record(1)], [client_record(2)]], total_count=2))
    first = await call_tool(server, "list_clients", {"query": "a", "page_size": 1})
    assert first["has_more"] is True and first["next_cursor"] == "c1"
    second = await call_tool(server, "list_clients", {"query": "a", "page_size": 1, "cursor": first["next_cursor"]})
    assert second["has_more"] is False and second["next_cursor"] is None
    assert second["items"] == [client_record(2)]
    assert [r.query for r in mock_gorelo.requests] == [
        {"Query": "a", "PageSize": "1"},
        {"Query": "a", "PageSize": "1", "Cursor": "c1"},
    ]


@pytest.mark.parametrize("asked, sent", [(500, 200), (200, 200), (1, 1), (0, 1), (-5, 1), (7, 7)])
async def test_list_clients_clamps_page_size_and_reports_the_size_used(server, mock_gorelo, asked, sent):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([client_record()]))
    result = await call_tool(server, "list_clients", {"page_size": asked})
    assert mock_gorelo.last.query["PageSize"] == str(sent) and result["page_size"] == sent


async def test_list_clients_reports_an_empty_page_as_an_empty_page(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, envelope([], pagination(None, 0, has_more=False)))
    result = await call_tool(server, "list_clients", {"query": "nobody"})
    assert result["items"] == [] and result["count"] == 0 and result["total_count"] == 0
    assert result["filters"] == {"query": "nobody"}


@pytest.mark.parametrize("statuses, sent", [([1], "1"), ([3], "3"), ([4], "4"), ([1, 3, 4], "1,3,4"), ([4, 4], "4,4")])
async def test_list_clients_accepts_each_status_of_the_scale_and_sends_it_comma_joined(server, mock_gorelo, statuses, sent):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([client_record()]))
    result = await call_tool(server, "list_clients", {"status_ids": statuses})
    request = mock_gorelo.last
    assert (request.method, request.path, request.query) == ("GET", CLIENTS, {"StatusIds": sent, "PageSize": "200"})
    assert result["filters"] == {"status_ids": statuses}


@pytest.mark.parametrize(
    "statuses, fragment",
    [
        ([2], f"status_ids[0]: expected {CLIENT_SCALE}, got 2"),
        ([1, 5], f"status_ids[1]: expected {CLIENT_SCALE}, got 5"),
        ([0], f"status_ids[0]: expected {CLIENT_SCALE}, got 0"),
        ([-3], f"status_ids[0]: expected {CLIENT_SCALE}, got -3"),
        ([2**63], "status_ids[0]: expected a positive whole number such as 123, got a number above "),
        ([1] * 101, "status_ids: at most 100 values, got 101"),
    ],
)
async def test_list_clients_refuses_a_status_off_the_scale_or_too_many_before_any_http(server, mock_gorelo, statuses, fragment):
    assert fragment in await call_tool_error(server, "list_clients", {"status_ids": statuses})
    assert mock_gorelo.requests == []


async def test_list_clients_sends_group_ids_comma_joined_and_echoes_them(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([client_record(GroupIds=[4, 9])]))
    result = await call_tool(server, "list_clients", {"group_ids": [9, 4], "status_ids": [1]})
    request = mock_gorelo.last
    assert (request.method, request.path) == ("GET", CLIENTS)
    assert request.query == {"StatusIds": "1", "GroupIds": "9,4", "PageSize": "200"}
    assert result["filters"] == {"status_ids": [1], "group_ids": [9, 4]}
    assert result["items"][0]["GroupIds"] == [4, 9]
    await call_tool(server, "list_clients", {})
    assert "GroupIds" not in mock_gorelo.last.query


@pytest.mark.parametrize(
    "groups, fragment",
    [
        ([], "group_ids: expected at least one id, got an empty list"),
        ([0], "group_ids[0]: expected a positive whole number"),
        ([4, -1], "group_ids[1]: expected a positive whole number"),
        ([4] * 101, "group_ids: at most 100 values, got 101"),
    ],
)
async def test_list_clients_refuses_bad_group_ids_before_any_http(server, mock_gorelo, groups, fragment):
    assert fragment in await call_tool_error(server, "list_clients", {"group_ids": groups})
    assert mock_gorelo.requests == []


async def test_list_clients_accepts_exactly_100_status_values(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([client_record()]))
    await call_tool(server, "list_clients", {"status_ids": [1] * 100})
    assert mock_gorelo.last.query["StatusIds"] == ",".join(["1"] * 100)


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"query": "  "}, "query: must not be empty or whitespace only"),
        ({"status_ids": []}, "status_ids: expected at least one id, got an empty list"),
        ({"status_ids": [3, 0]}, "status_ids[1]: expected 1 Active, 3 Credit hold, 4 Archived, got 0"),
        ({"status_ids": [-2]}, "status_ids[0]: expected 1 Active, 3 Credit hold, 4 Archived, got -2"),
        ({"created_since": "2026-01-01T00:00:00"}, "created_since: '2026-01-01T00:00:00' has no UTC offset"),
        ({"created_before": "2026-01-01"}, "created_before: '2026-01-01' has no UTC offset"),
        ({"updated_since": "yesterday"}, "updated_since: 'yesterday' is not an ISO 8601 datetime"),
        ({"updated_before": "  "}, "updated_before: expected an ISO 8601 datetime with a UTC offset"),
        ({"cursor": " "}, "cursor: must not be empty or whitespace only"),
    ],
)
async def test_list_clients_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, arguments, fragment):
    text = await call_tool_error(server, "list_clients", arguments)
    assert fragment in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "property_name, param",
    [("StatusIds", "status_ids"), ("GroupIds", "group_ids"), ("PageSize", "page_size"), ("CreatedSince", "created_since"), ("Query", "query"), ("cursor", "cursor")],
)
async def test_list_clients_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("GET", CLIENTS, error_envelope(400, [("070101", "Rejected value.", property_name)]))
    text = await call_tool_error(server, "list_clients", {})
    assert text == trace(f"Gorelo rejected list_clients (HTTP 400, code 070101): {param}: Rejected value.")


async def test_list_clients_refuses_the_legacy_lowercase_body_instead_of_returning_zero_rows(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, {"data": [{"id": 1, "name": "Acme"}], "nextCursor": None, "hasMore": False})
    text = await call_tool_error(server, "list_clients", {})
    assert text.startswith("Gorelo returned an unexpected response for list_clients") and "refusing to guess" in text


async def test_list_clients_refuses_a_page_with_rows_but_no_pagination(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, envelope([client_record()]))
    text = await call_tool_error(server, "list_clients", {})
    assert "paged response without Pagination" in text


# --------------------------------------------------------------------------
# get_client
# --------------------------------------------------------------------------


async def test_get_client_reads_one_client_and_returns_the_record_unchanged(server, mock_gorelo):
    record = client_record(
        Domains=[{"Id": 5, "Name": "example.invalid", "ExpirationDate": "2027-01-31", "Status": {"Id": 1, "Name": "Active"}}]
    )
    mock_gorelo.on("GET", "/v1/clients/9101", envelope(record))
    result = await call_tool(server, "get_client", {"client_id": 9101})
    assert result == record
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", "/v1/clients/9101", {}, b"")
    assert len(mock_gorelo.requests) == 1


async def test_get_client_maps_a_missing_client_to_a_tool_error(server, mock_gorelo):
    mock_gorelo.on("GET", "/v1/clients/99999", error_envelope(404, [("070404", "Client not found.")]))
    text = await call_tool_error(server, "get_client", {"client_id": 99999})
    assert text == trace("Gorelo rejected get_client (HTTP 404, code 070404): Client not found.")


@pytest.mark.parametrize("property_name", ["clientId", "ClientId"])
async def test_get_client_maps_a_gorelo_error_about_the_id_to_client_id(server, mock_gorelo, property_name):
    mock_gorelo.on("GET", "/v1/clients/9101", error_envelope(400, [("070101", "The id is not valid.", property_name)]))
    text = await call_tool_error(server, "get_client", {"client_id": 9101})
    assert text == trace("Gorelo rejected get_client (HTTP 400, code 070101): client_id: The id is not valid.")


@pytest.mark.parametrize("bad", [0, -3])
async def test_get_client_rejects_an_id_that_cannot_exist_naming_client_id(server, mock_gorelo, bad):
    text = await call_tool_error(server, "get_client", {"client_id": bad})
    assert text.startswith("client_id: expected a positive whole number")
    assert mock_gorelo.requests == []


async def test_get_client_rejects_a_non_numeric_id_before_any_http_call(server, mock_gorelo):
    text = await call_tool_error(server, "get_client", {"client_id": "abc"})
    assert "client_id" in text
    assert mock_gorelo.requests == []


async def test_get_client_refuses_a_success_without_data(server, mock_gorelo):
    mock_gorelo.on("GET", "/v1/clients/9101", envelope(None))
    text = await call_tool_error(server, "get_client", {"client_id": 9101})
    assert "Data is null" in text


@pytest.mark.parametrize("data, found", [({}, "an empty object"), ([client_record()], "a list of 1 item"), (True, "a boolean"), ("x", "a string")])
async def test_get_client_refuses_a_record_that_is_not_an_object(server, mock_gorelo, data, found):
    mock_gorelo.on("GET", "/v1/clients/9101", envelope(data))
    text = await call_tool_error(server, "get_client", {"client_id": 9101})
    assert text.startswith("Gorelo returned an unexpected response for get_client: GET /v1/clients/{clientId}: expected Data to be a non-empty object")
    assert f"but got {found}" in text and "refusing to guess" in text
    assert "write may have been applied" not in text  # a read: nothing to verify


# --------------------------------------------------------------------------
# create_client
# --------------------------------------------------------------------------


async def test_create_client_sends_only_the_two_required_fields_when_nothing_else_is_given(server, mock_gorelo):
    created = client_record(9112, "MCPTEST-1")
    mock_gorelo.on("POST", CLIENTS, envelope(created))
    result = await call_tool(server, "create_client", {"name": "MCPTEST-1", "location_name": "HQ"})
    assert result == created
    assert len(mock_gorelo.requests) == 1
    request = mock_gorelo.last
    assert (request.method, request.path, request.query) == ("POST", CLIENTS, {})
    assert request.json == {"Name": "MCPTEST-1", "Location": {"Name": "HQ"}}


async def test_create_client_nests_every_location_field_under_location(server, mock_gorelo):
    mock_gorelo.on("POST", CLIENTS, envelope(client_record(9113, "MCPTEST-2")))
    await call_tool(
        server,
        "create_client",
        {
            "name": "MCPTEST-2",
            "location_name": "Head Office",
            "billing_name": "MCPTEST-2 Billing LLC",
            "alternate_name": "MCPTEST Two",
            "domain": "example.invalid",
            "location_phone_country_code": "US",
            "location_phone": "5555550142",
            "location_phone_ext": "12",
            "location_address1": "1 Main St",
            "location_address2": "Suite 4",
            "location_city": "Springfield",
            "location_state": "CA",
            "location_country": "United States",
            "location_postal_code": "00000",
            "location_time_zone": "UTC",
        },
    )
    assert mock_gorelo.last.json == {
        "Name": "MCPTEST-2",
        "BillingName": "MCPTEST-2 Billing LLC",
        "AlternateName": "MCPTEST Two",
        "Domain": "example.invalid",
        "Location": {
            "Name": "Head Office",
            "PhoneCountryCode": "US",
            "Phone": "5555550142",
            "PhoneExt": "12",
            "Address1": "1 Main St",
            "Address2": "Suite 4",
            "City": "Springfield",
            "State": "CA",
            "Country": "United States",
            "PostalCode": "00000",
            "TimeZone": "UTC",
        },
    }


@pytest.mark.parametrize("region", ["US", "CA", "GB"])
async def test_create_client_accepts_an_iso_region_with_a_phone(server, mock_gorelo, region):
    mock_gorelo.on("POST", CLIENTS, envelope(client_record(9114, "MCPTEST-3")))
    await call_tool(
        server,
        "create_client",
        {"name": "MCPTEST-3", "location_name": "HQ", "location_phone": "5550142", "location_phone_country_code": region},
    )
    assert mock_gorelo.last.json["Location"] == {"Name": "HQ", "PhoneCountryCode": region, "Phone": "5550142"}


async def test_create_client_does_not_invent_a_country_code_for_a_phone(server, mock_gorelo):
    text = await call_tool_error(
        server, "create_client", {"name": "MCPTEST-3", "location_name": "HQ", "location_phone": "5555550142"}
    )
    assert text.startswith("location_phone_country_code: required when location_phone is given")
    assert "assumes none" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("dial_code", ["1", "+1", "us", "USA", " US", ""])
async def test_create_client_rejects_a_dial_code_or_a_badly_written_region(server, mock_gorelo, dial_code):
    text = await call_tool_error(
        server,
        "create_client",
        {"name": "A", "location_name": "HQ", "location_phone": "5550142", "location_phone_country_code": dial_code},
    )
    assert text.startswith("location_phone_country_code: expected a 2 letter ISO region code in capitals")
    assert "dial codes like 1 or +1 are not accepted" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"name": "", "location_name": "HQ"}, "name: must not be empty or whitespace only"),
        ({"name": "  ", "location_name": "HQ"}, "name: must not be empty or whitespace only"),
        ({"name": "A", "location_name": ""}, "location_name: must not be empty or whitespace only"),
        ({"name": "A", "location_name": "HQ", "billing_name": " "}, "billing_name: must not be empty or whitespace only"),
        ({"name": "A", "location_name": "HQ", "domain": ""}, "domain: must not be empty or whitespace only"),
        ({"name": "A", "location_name": "HQ", "location_city": ""}, "location_city: must not be empty or whitespace only"),
    ],
)
async def test_create_client_rejects_blank_text_naming_the_parameter(server, mock_gorelo, arguments, fragment):
    text = await call_tool_error(server, "create_client", arguments)
    assert fragment in text
    assert mock_gorelo.requests == []


async def test_create_client_requires_a_name_and_a_location_name(server, mock_gorelo):
    assert "name" in await call_tool_error(server, "create_client", {"location_name": "HQ"})
    assert "location_name" in await call_tool_error(server, "create_client", {"name": "A"})
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "property_name, param",
    [
        ("Phone", "location_phone"),
        ("Location.Phone", "location_phone"),
        ("PhoneCountryCode", "location_phone_country_code"),
        ("Location.Name", "location_name"),
        ("Name", "name or location_name"),
        ("Domain", "domain"),
        ("BillingName", "billing_name"),
        ("PostalCode", "location_postal_code"),
        ("Location.TimeZone", "location_time_zone"),
    ],
)
async def test_create_client_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("POST", CLIENTS, error_envelope(400, [("070101", "Value is not valid.", property_name)]))
    text = await call_tool_error(server, "create_client", {"name": "A", "location_name": "HQ"})
    assert text == trace(f"Gorelo rejected create_client (HTTP 400, code 070101): {param}: Value is not valid.")


async def test_create_client_shows_every_notification(server, mock_gorelo):
    notes = [("070101", "Phone is not valid.", "Phone"), ("070101", "Domain is not valid.", "Domain")]
    mock_gorelo.on("POST", CLIENTS, error_envelope(400, notes))
    text = await call_tool_error(server, "create_client", {"name": "A", "location_name": "HQ"})
    assert "location_phone: Phone is not valid.; domain: Domain is not valid." in text


async def test_create_client_reports_a_body_gorelo_could_not_read_without_inventing_a_parameter(server, mock_gorelo):
    mock_gorelo.on("POST", CLIENTS, error_envelope(400, [("070201", "Invalid or malformed request body.")]))
    text = await call_tool_error(server, "create_client", {"name": "A", "location_name": "HQ"})
    assert text == trace("Gorelo rejected create_client (HTTP 400, code 070201): Invalid or malformed request body.")


async def test_create_client_that_times_out_says_gorelo_did_not_confirm_and_is_not_retried(server, mock_gorelo):
    mock_gorelo.on("POST", CLIENTS, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "create_client", {"name": "A", "location_name": "HQ"})
    assert text.startswith("Gorelo did not confirm create_client") and "Verify with a read before retrying" in text
    assert len(mock_gorelo.requests) == 1


async def test_create_client_after_a_server_error_says_the_client_may_exist(server, mock_gorelo):
    mock_gorelo.on("POST", CLIENTS, httpx.Response(500, text="boom", headers={"content-type": "text/plain"}))
    text = await call_tool_error(server, "create_client", {"name": "A", "location_name": "HQ"})
    assert "The change may or may not have been applied" in text
    assert len(mock_gorelo.requests) == 1


@pytest.mark.parametrize(
    "data, problem",
    [
        (None, "Data is null, not an object with an Id"),
        ({}, "Data is an object without an Id"),
        ([], "Data is an empty list, not an object with an Id"),
        (False, "Data is a boolean, not an object with an Id"),
        (True, "Data is a boolean, not an object with an Id"),
        ("ok", "Data is a string, not an object with an Id"),
        ({"Name": "A"}, "Data is an object without an Id"),
        ({"Id": None}, "Data.Id is null"),
        ({"Id": 0}, "Data.Id is zero or negative"),
        ({"Id": -3}, "Data.Id is zero or negative"),
        ({"Id": True}, "Data.Id is a boolean"),
        ({"Id": ""}, "Data.Id is blank"),
        ({"Id": 1.5}, "Data.Id is a decimal number"),
    ],
)
async def test_create_client_refuses_an_answer_that_is_not_a_record_with_an_id(server, mock_gorelo, data, problem):
    # created_id(): a write whose answer cannot be used raises (shape, write_unconfirmed), never returns success
    mock_gorelo.on("POST", CLIENTS, envelope(data))
    text = await call_tool_error(server, "create_client", {"name": "A", "location_name": "HQ"})
    assert text.startswith("Gorelo returned an unexpected response for create_client: POST /v1/clients: ")
    assert f"Gorelo reported success but the answer carries no usable Id for the record ({problem})" in text
    assert "the write may have been applied, so verify it with a read before repeating it" in text
    assert len(mock_gorelo.requests) == 1  # never repeated by the tool


async def test_create_client_passes_through_a_record_that_only_carries_the_id(server, mock_gorelo):
    mock_gorelo.on("POST", CLIENTS, envelope({"Id": 9115}))
    assert await call_tool(server, "create_client", {"name": "A", "location_name": "HQ"}) == {"Id": 9115}
    assert len(mock_gorelo.requests) == 1


# --------------------------------------------------------------------------
# update_client
# --------------------------------------------------------------------------


async def test_update_client_puts_the_id_in_the_path_and_sends_only_the_given_field(server, mock_gorelo):
    updated = client_record(9101, "Example Co Renamed")
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(updated))
    result = await call_tool(server, "update_client", {"client_id": 9101, "name": "Example Co Renamed"})
    assert result == updated
    request = mock_gorelo.last
    assert (request.method, request.path, request.query) == ("PATCH", CLIENT_9101, {})
    assert request.json == {"Name": "Example Co Renamed"}


async def test_update_client_sends_no_id_in_the_body_and_the_id_only_in_the_path(server, mock_gorelo):
    # contract e15cb5a18ec2: PATCH /v1/clients/{clientId}, and UpdateClientCommand has no Id field
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record(9101, "Renamed")))
    mock_gorelo.on("PATCH", "/v1/clients/9200", envelope(client_record(9200, "Other", AlternateName="x")))
    await call_tool(server, "update_client", {"client_id": 9101, "name": "Renamed"})
    await call_tool(server, "update_client", {"client_id": 9200, "alternate_name": "x"})
    first, second = mock_gorelo.requests
    assert (first.method, first.path, first.raw_path) == ("PATCH", CLIENT_9101, CLIENT_9101)
    assert first.json == {"Name": "Renamed"}
    assert (second.method, second.path) == ("PATCH", "/v1/clients/9200")
    assert second.json == {"AlternateName": "x"}
    for request in (first, second):
        assert "Id" not in request.json and "ClientId" not in request.json and "clientId" not in request.json
    assert not any(r.path == CLIENTS for r in mock_gorelo.requests)  # never the removed collection form


def test_update_client_declares_the_published_operation_and_no_override_is_involved(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "update_client")
    assert spec.ops == ["GET /v1/clients/{clientId}", "PATCH /v1/clients/{clientId}"]  # the read before a custom field write
    for declared in spec.ops:
        assert declared in spec_index.ops and declared not in spec_index.override_ops  # published, not swapped in
        assert not spec_index.ops[declared].is_live_override
    assert "PATCH /v1/clients" not in spec_index.ops  # the collection form is gone from the published spec
    op = spec_index.op("PATCH /v1/clients/{clientId}")
    assert op.path_params == {"clientId": {"type": "integer", "format": "int64"}}
    # GroupIds is new in contract 05200951c89e, ClientTypeId in 6c30770dffc0
    assert set(op.body["fields"]) == {
        "Name", "StatusId", "BillingName", "AlternateName", "CustomProperties", "GroupIds", "ClientTypeId",
    }
    assert op.body["required"] == []
    assert "Id" not in op.body["fields"]
    custom = op.body["fields"]["CustomProperties"]  # contract 1b1c0cec0e9a: an upsert by Id, null Value clears
    assert (custom["type"], custom["items"]["ref"], custom["nullable"]) == ("array", "CustomPropertyUpdate", True)
    doc = clients_module.__doc__ or ""
    assert "PATCH /v1/clients/{clientId}" in doc and "no Id field" in doc and "section retired" in doc


async def test_update_client_reports_a_405_as_an_error_never_as_a_success(server, mock_gorelo):
    # what the retired collection form answered; if Gorelo ever moves the operation again this must stay loud
    mock_gorelo.on("PATCH", CLIENT_9101, httpx.Response(405, headers={"Allow": "GET, POST"}))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "name": "N"})
    assert text.startswith("Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{clientId}: ")
    assert "HTTP 405" in text and len(mock_gorelo.requests) == 1


async def test_update_client_makes_no_read_before_the_write(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record()))
    await call_tool(server, "update_client", {"client_id": 9101, "billing_name": "Example Co Billing"})
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("PATCH", CLIENT_9101)]


async def test_update_client_sends_group_ids_as_the_full_list_with_a_single_patch(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record(GroupIds=[4, 9])))
    result = await call_tool(server, "update_client", {"client_id": 9101, "group_ids": [4, 9]})
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("PATCH", CLIENT_9101)]  # no read: no custom field sent
    assert mock_gorelo.last.json == {"GroupIds": [4, 9]}
    assert result["GroupIds"] == [4, 9]
    await call_tool(server, "update_client", {"client_id": 9101, "name": "N"})
    assert mock_gorelo.last.json == {"Name": "N"}  # omitted means unchanged, never sent


async def test_update_client_group_ids_with_a_custom_field_keeps_the_read_write_read_flow(server, mock_gorelo):
    answer = client_with_custom_properties(saved=[5], GroupIds=[4])
    arguments = {"custom_properties": [{"id": 5, "value": "Gold"}]}
    route_update(mock_gorelo, arguments, envelope(answer))
    await call_tool(server, "update_client", {"client_id": 9101, "group_ids": [4], **arguments})
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]
    assert mock_gorelo.calls("PATCH")[-1].json == {"GroupIds": [4], "CustomProperties": [{"Id": 5, "Value": "Gold"}]}


@pytest.mark.parametrize(
    "groups, fragment",
    [
        ([], "group_ids: expected at least one id, got an empty list"),
        ([0], "group_ids[0]: expected a positive whole number"),
        ([4, -2], "group_ids[1]: expected a positive whole number"),
        ([4] * 101, "group_ids: at most 100 values, got 101"),
    ],
)
async def test_update_client_refuses_bad_group_ids_before_any_request(server, mock_gorelo, groups, fragment):
    assert fragment in await call_tool_error(server, "update_client", {"client_id": 9101, "group_ids": groups})
    assert mock_gorelo.requests == []


async def test_update_client_names_group_ids_when_gorelo_rejects_the_groups(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, error_envelope(400, [("070101", "Group 77 is not active.", "GroupIds")]))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "group_ids": [77]})
    assert text == trace("Gorelo rejected update_client (HTTP 400, code 070101): group_ids: Group 77 is not active.")


async def test_update_client_group_ids_text_says_it_replaces_the_list_and_empty_is_refused(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client")
    text = flat(tool.inputSchema["properties"]["group_ids"]["description"])
    assert "FULL group list" in text and "replaces the current one" in text and "get_client's GroupIds" in text and "[] is refused" in text
    assert "list_org_groups" in text and len(text) <= 160


async def test_update_client_sends_all_four_changes_under_their_pascal_names(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record()))
    await call_tool(
        server,
        "update_client",
        {"client_id": 9101, "name": "N", "status_id": 3, "billing_name": "B", "alternate_name": "A"},
    )
    assert mock_gorelo.last.json == {"Name": "N", "StatusId": 3, "BillingName": "B", "AlternateName": "A"}


@pytest.mark.parametrize(
    "arguments, body",
    [
        ({"status_id": 3}, {"StatusId": 3}),
        ({"alternate_name": "MCPTEST-ALT"}, {"AlternateName": "MCPTEST-ALT"}),
        ({"billing_name": "Invoices Inc"}, {"BillingName": "Invoices Inc"}),
    ],
)
async def test_update_client_never_sends_a_field_that_was_not_given(server, mock_gorelo, arguments, body):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record()))
    await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert mock_gorelo.last.json == body


async def test_update_client_with_nothing_to_change_is_a_local_error(server, mock_gorelo):
    text = await call_tool_error(server, "update_client", {"client_id": 9101})
    assert text == (
        "nothing to update: pass at least one of name, status_id, billing_name, alternate_name, group_ids, "
        "client_type_id, custom_properties, clear_custom_property_ids or clear_alternate_name (only the fields you pass are changed)"
    )
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("param", ["name", "billing_name"])
@pytest.mark.parametrize("blank", ["", "   "])
async def test_update_client_rejects_blank_name_and_billing_name_and_says_why_without_claiming_the_api_cannot_clear(server, mock_gorelo, param, blank):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, param: blank})
    reason = {
        "name": "a client always has a name",
        "billing_name": "the published spec keeps the current value for a null or empty billing name",
    }[param]
    assert text == f"{param}: must not be empty; {reason}, so omit {param} to keep the current value"
    assert "cannot clear client fields" not in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("blank", ["", "   "])
async def test_update_client_refuses_a_blank_alternate_name_and_points_to_clear_alternate_name(server, mock_gorelo, blank):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "alternate_name": blank})
    assert text == (
        "alternate_name: must not be empty; to remove the alternate name pass clear_alternate_name=true "
        "(the published spec says an empty string clears it)"
    )
    assert "cannot clear" not in text
    assert mock_gorelo.requests == []


async def test_update_client_clears_the_alternate_name_with_an_empty_string_as_the_spec_says(server, mock_gorelo):
    # UpdateClientCommand.AlternateName: "Leave null to keep the current value; send an empty string to clear it."
    # (contract 05200951c89e onward; NOT yet verified live on PATCH /v1/clients/{clientId})
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record(AlternateName=None)))
    result = await call_tool(server, "update_client", {"client_id": 9101, "clear_alternate_name": True})
    request = mock_gorelo.last
    assert (request.method, request.path, request.query) == ("PATCH", CLIENT_9101, {})
    assert request.json == {"AlternateName": ""} and len(mock_gorelo.requests) == 1
    assert "warning" not in result


async def test_a_clear_can_ride_along_with_other_changes(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record(AlternateName="")))
    result = await call_tool(
        server, "update_client",
        {"client_id": 9101, "name": "N", "billing_name": "B", "clear_alternate_name": True},
    )
    assert mock_gorelo.last.json == {"Name": "N", "BillingName": "B", "AlternateName": ""}
    assert "warning" not in result


@pytest.mark.parametrize("still", ["Old trading name"], ids=["still-set"])
async def test_a_clear_whose_answer_still_shows_a_name_adds_a_warning(server, mock_gorelo, still):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record(AlternateName=still)))
    result = await call_tool(server, "update_client", {"client_id": 9101, "clear_alternate_name": True})
    assert result["AlternateName"] == still
    assert result["warning"] == (
        "alternate_name was sent as an empty string to clear it (the published spec says that clears it; it has not been "
        "verified live), but Gorelo's answer still shows an alternate name. Check with get_client and tell the user whether "
        "it was cleared."
    )
    assert still not in result["warning"]


async def test_a_clear_whose_answer_has_no_alternate_name_field_adds_a_warning(server, mock_gorelo):
    record = client_record()
    record.pop("AlternateName", None)
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(record))
    result = await call_tool(server, "update_client", {"client_id": 9101, "clear_alternate_name": True})
    assert "does not show AlternateName" in result["warning"]


async def test_a_plain_update_never_adds_the_clear_warning(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record(AlternateName="Still here")))
    assert "warning" not in await call_tool(server, "update_client", {"client_id": 9101, "name": "N"})


def test_the_clear_warning_is_added_next_to_another_warning_of_the_record():
    # the custom field path returns its second read, which may carry a warning of its own (a hidden field)
    record = {"Id": 1, "AlternateName": "Old", "warning": "Custom field(s) 5 could not be read."}
    out = clients_module._with_clear_warning(record, ["alternate_name"])
    assert out["warning"].startswith("Custom field(s) 5 could not be read. alternate_name was sent as an empty string")
    assert clients_module._with_clear_warning(record, []) is record


async def test_a_value_and_a_clear_of_the_alternate_name_in_one_call_are_refused_with_no_request(server, mock_gorelo):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "alternate_name": "X", "clear_alternate_name": True})
    assert text == "alternate_name: cannot be given a value and cleared in the same call"
    assert mock_gorelo.requests == []


async def test_clear_alternate_name_false_is_the_same_as_not_asking(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record()))
    await call_tool(server, "update_client", {"client_id": 9101, "name": "N", "clear_alternate_name": False})
    assert mock_gorelo.last.json == {"Name": "N"}
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "clear_alternate_name": False})
    assert text.startswith("nothing to update: pass at least one of")


@pytest.mark.parametrize("bad", ["true", "yes", 1, 0], ids=["text-true", "text-yes", "number-1", "number-0"])
async def test_clear_alternate_name_is_a_strict_boolean(server, mock_gorelo, bad):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "clear_alternate_name": bad})
    assert "clear_alternate_name" in text and "valid boolean" in text
    assert mock_gorelo.requests == []


async def test_update_client_offers_one_clear_for_the_plain_fields_the_alternate_name_and_says_it_is_unverified(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client")
    props = tool.inputSchema["properties"]
    assert "clear_fields" not in props  # the clear is its own boolean, only for the alternate name
    assert props["clear_alternate_name"]["type"] == "boolean" and "default" not in props["clear_alternate_name"]
    assert "not yet verified live" in props["clear_alternate_name"]["description"] and len(props["clear_alternate_name"]["description"]) <= 160
    assert "clear_alternate_name" not in tool.inputSchema.get("required", [])
    assert "clear_custom_property_ids" in props


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"client_id": 0, "name": "N"}, "client_id: expected a positive whole number"),
        ({"client_id": -1, "name": "N"}, "client_id: expected a positive whole number"),
    ],
)
async def test_update_client_rejects_a_client_id_that_cannot_exist(server, mock_gorelo, arguments, fragment):
    assert fragment in await call_tool_error(server, "update_client", arguments)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", [0, -1, -999])
async def test_update_client_refuses_zero_and_negative_status_ids_with_the_scale_and_sends_nothing(server, mock_gorelo, bad):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "name": "N", "status_id": bad})
    assert text == f"status_id: expected {CLIENT_SCALE}, got {bad}"
    assert mock_gorelo.requests == []


async def test_update_client_rejects_a_status_id_above_the_largest_gorelo_id(server, mock_gorelo):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "status_id": 2**63})
    assert text.startswith("status_id: expected a positive whole number such as 123, got a number above ")
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("status", [1, 3, 4])
async def test_update_client_sends_each_status_of_the_scale(server, mock_gorelo, status):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record()))
    await call_tool(server, "update_client", {"client_id": 9101, "status_id": status})
    assert mock_gorelo.last.json == {"StatusId": status} and len(mock_gorelo.requests) == 1


@pytest.mark.parametrize("bad", [2, 5, 999, 10**6])
async def test_update_client_refuses_a_status_off_the_scale_before_any_http(server, mock_gorelo, bad):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "status_id": bad})
    assert text == f"status_id: expected {CLIENT_SCALE}, got {bad}"
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "property_name, param",
    [
        ("clientId", "client_id"), ("ClientId", "client_id"), ("Name", "name"), ("StatusId", "status_id"),
        ("BillingName", "billing_name"), ("AlternateName", "alternate_name"),
    ],
)
async def test_update_client_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("PATCH", CLIENT_9101, error_envelope(400, [("070101", "Value is not valid.", property_name)]))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "name": "N"})
    assert text == trace(f"Gorelo rejected update_client (HTTP 400, code 070101): {param}: Value is not valid.")


async def test_update_client_on_a_missing_client_is_a_tool_error(server, mock_gorelo):
    mock_gorelo.on("PATCH", "/v1/clients/99999", error_envelope(404, [("070404", "Client not found.")]))
    text = await call_tool_error(server, "update_client", {"client_id": 99999, "name": "N"})
    assert text == trace("Gorelo rejected update_client (HTTP 404, code 070404): Client not found.")


async def test_update_client_that_times_out_is_not_retried_and_says_to_verify(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "name": "N"})
    assert text.startswith("Gorelo did not confirm update_client") and "Verify with a read before retrying" in text
    assert len(mock_gorelo.requests) == 1


@pytest.mark.parametrize(
    "data, found",
    [(None, "null"), ({}, "an empty object"), ([], "an empty list"), (False, "a boolean"), (True, "a boolean"), ("ok", "a string")],
)
async def test_update_client_refuses_an_answer_that_is_not_the_client_record(server, mock_gorelo, data, found):
    # expect_object(): null, {}, false and the rest raise (shape, write_unconfirmed), never return success
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(data))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "name": "N"})
    assert text.startswith("Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{clientId}: ")
    assert f"expected Data to be a non-empty object but got {found}" in text
    assert "the write may have been applied, so verify it with a read before repeating it" in text
    assert len(mock_gorelo.requests) == 1


async def test_update_client_passes_through_a_record_that_only_carries_the_id(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope({"Id": 9101}))
    assert await call_tool(server, "update_client", {"client_id": 9101, "name": "N"}) == {"Id": 9101}


# --------------------------------------------------------------------------
# update_client: custom properties (contract 1b1c0cec0e9a)
# --------------------------------------------------------------------------

SAVE_5 = {"custom_properties": [{"id": 5, "value": "SECRET-VALUE"}]}
CLEAR_7 = {"clear_custom_property_ids": [7]}
SAVE_5_CLEAR_7 = {**SAVE_5, **CLEAR_7}
EMPTY_VALUE = (
    "must be text that is not empty or blank. To remove a saved value pass its id in clear_custom_property_ids "
    "(custom_properties never sends an empty or null value)"
)
POSITIVE = "expected a positive whole number such as 123"
NO_VALUE_5 = "custom field(s) 5 show no text value, although they were sent with one"


async def call_update_directly(client_factory, **kwargs):
    """Call the decorated update_client itself (no pydantic in front of it): for what the schema normally pre-empts."""
    async with client_factory() as client:
        return await clients_module.update_client(make_ctx(client), **kwargs)


def prior_fields(arguments):
    """The CustomProperties that the read before the write answers for a call: exactly the fields the call names, a saved
    field unset and a cleared field set, so that the answers of client_with_custom_properties change nothing else."""
    rows = [custom_property(item["id"], is_set=False, value=None) for item in arguments.get("custom_properties", [])]
    rows += [custom_property(identifier, value="before") for identifier in arguments.get("clear_custom_property_ids", [])]
    return rows


def route_update(mock_gorelo, arguments, answer, *, prior=None, after=None, second=None, second_reads=1, client_id=9101):
    """Serve what update_client asks Gorelo for when it writes custom fields: the read of the client, the PATCH, and the
    read of the client again (one more read than that is an unmatched request and fails the test).

    `answer` is a response spec for the PATCH (envelope(...), error_envelope(...), an exception). `prior` is the list of
    CustomProperties the first read shows (by default prior_fields(arguments)); `after` is the client record the second
    read shows (by default the record the PATCH answers with, when it answers with an envelope of an object); `second`
    is a response spec for the second read as it is (an error, an exception, an odd envelope) and wins over `after`;
    `second_reads` is how many times Gorelo is asked for it (2 for a refused connection, which a read tries once more).
    A PATCH that fails has no second read."""
    rows = prior_fields(arguments) if prior is None else prior
    if after is None and isinstance(answer, dict) and answer.get("IsSuccess") is True and isinstance(answer.get("Data"), dict):
        after = answer["Data"]
    reads = [envelope(client_record(client_id, CustomProperties=rows))]
    if second is not None:
        reads.extend([second] * second_reads)
    elif after is not None:
        reads.append(envelope(after))
    mock_gorelo.on("GET", f"/v1/clients/{client_id}", in_order(*reads))
    mock_gorelo.on("PATCH", f"/v1/clients/{client_id}", answer)


async def test_update_client_saves_custom_properties_as_id_and_value_entries_and_returns_the_answer(server, mock_gorelo):
    answer = client_with_custom_properties(saved=[5, 9])
    arguments = {"custom_properties": [{"id": 5, "value": "Gold"}, {"id": 9, "value": "2026-10-14"}]}
    route_update(mock_gorelo, arguments, envelope(answer))
    result = await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert result == answer  # the record Gorelo answered, unchanged
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [
        ("GET", CLIENT_9101), ("PATCH", CLIENT_9101), ("GET", CLIENT_9101)  # the client is read, written and read again
    ]
    request = mock_gorelo.calls("PATCH")[-1]
    assert (request.method, request.path, request.query, request.raw_path) == ("PATCH", CLIENT_9101, {}, CLIENT_9101)
    # only custom properties were given, so nothing else is sent (and the client id is in the path only)
    assert request.json == {"CustomProperties": [{"Id": 5, "Value": "Gold"}, {"Id": 9, "Value": "2026-10-14"}]}


@pytest.mark.parametrize("shown, warns", [(None, False), ("Old trading name", True)], ids=["cleared", "still-set"])
async def test_a_clear_of_the_alternate_name_together_with_a_custom_field_sends_both_and_checks_the_second_read(
    server, mock_gorelo, shown, warns
):
    answer = client_with_custom_properties(saved=[5])
    answer["AlternateName"] = shown
    arguments = {"custom_properties": [{"id": 5, "value": "Gold"}]}
    route_update(mock_gorelo, arguments, envelope(answer))
    result = await call_tool(server, "update_client", {"client_id": 9101, "clear_alternate_name": True, **arguments})
    assert mock_gorelo.calls("PATCH")[-1].json == {"AlternateName": "", "CustomProperties": [{"Id": 5, "Value": "Gold"}]}
    assert ("still shows an alternate name" in result.get("warning", "")) is warns


async def test_update_client_clears_a_custom_field_with_a_real_json_null(server, mock_gorelo):
    answer = client_with_custom_properties(cleared=[7, 8])
    arguments = {"clear_custom_property_ids": [7, 8]}
    route_update(mock_gorelo, arguments, envelope(answer))
    result = await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert result == answer
    request = mock_gorelo.calls("PATCH")[-1]
    assert (request.method, request.path, request.query) == ("PATCH", CLIENT_9101, {})
    assert request.json == {"CustomProperties": [{"Id": 7, "Value": None}, {"Id": 8, "Value": None}]}
    # null on the wire: not the text "null", not an empty string and not a missing Value
    assert request.content.count(b"null") == 2 and b'""' not in request.content and request.content.count(b'"Value"') == 2


async def test_update_client_sends_the_saved_entries_first_then_the_cleared_ones_whatever_the_argument_order(
    server, mock_gorelo
):
    arguments = {
        "clear_custom_property_ids": [8, 7],
        "custom_properties": [{"id": 9, "value": "b"}, {"id": 5, "value": "a"}],
    }
    route_update(mock_gorelo, arguments, envelope(client_with_custom_properties(saved=[9, 5], cleared=[8, 7])))
    await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert mock_gorelo.calls("PATCH")[-1].json == {
        "CustomProperties": [
            {"Id": 9, "Value": "b"}, {"Id": 5, "Value": "a"}, {"Id": 8, "Value": None}, {"Id": 7, "Value": None},
        ]
    }


@pytest.mark.parametrize(
    "arguments, answer",
    [
        (SAVE_5, client_with_custom_properties(saved=[5])),
        (CLEAR_7, client_with_custom_properties(cleared=[7])),
        (SAVE_5_CLEAR_7, client_with_custom_properties(saved=[5], cleared=[7])),
    ],
)
async def test_update_client_with_only_custom_properties_works_and_is_not_nothing_to_update(
    server, mock_gorelo, arguments, answer
):
    route_update(mock_gorelo, arguments, envelope(answer))
    assert await call_tool(server, "update_client", {"client_id": 9101, **arguments}) == answer
    assert [set(r.json) for r in mock_gorelo.calls("PATCH")] == [{"CustomProperties"}]  # no other field is sent


async def test_update_client_sends_custom_properties_beside_the_four_plain_fields(server, mock_gorelo):
    arguments = {
        "name": "N", "status_id": 3, "billing_name": "B", "alternate_name": "A",
        "custom_properties": [{"id": 5, "value": "v"}], "clear_custom_property_ids": [7],
    }
    route_update(mock_gorelo, arguments, envelope(client_with_custom_properties(saved=[5], cleared=[7], Name="N")))
    result = await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert mock_gorelo.calls("PATCH")[-1].json == {
        "Name": "N", "StatusId": 3, "BillingName": "B", "AlternateName": "A",
        "CustomProperties": [{"Id": 5, "Value": "v"}, {"Id": 7, "Value": None}],
    }
    assert result["Name"] == "N" and [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]  # one write


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(" padded ", id="padded"),
        pytest.param("line one\nline two", id="two-lines"),
        pytest.param("\u00dcn\u00efc\u00f6d\u00e9 \u2713", id="unicode"),
        pytest.param("0", id="zero-as-text"),
        pytest.param("false", id="false-as-text"),
        pytest.param("null", id="null-as-text"),
        pytest.param("[]", id="brackets"),
        pytest.param("<b>x</b>", id="markup"),
        pytest.param("a" * 5000, id="5000-characters"),
    ],
)
async def test_update_client_sends_a_custom_value_exactly_as_given_as_text(server, mock_gorelo, text):
    # "null", "0" and "false" are words here, never a JSON null, a number or a boolean; nothing is trimmed or reshaped
    arguments = {"custom_properties": [{"id": 5, "value": text}]}
    route_update(mock_gorelo, arguments, envelope(client_with_custom_properties(saved=[5])))
    await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert mock_gorelo.calls("PATCH")[-1].json == {"CustomProperties": [{"Id": 5, "Value": text}]}


async def test_update_client_accepts_the_largest_gorelo_id_for_a_custom_field(server, mock_gorelo):
    biggest = 2**63 - 1
    arguments = {"custom_properties": [{"id": biggest, "value": "v"}], "clear_custom_property_ids": [1]}
    route_update(mock_gorelo, arguments, envelope(client_with_custom_properties(saved=[biggest], cleared=[1])))
    await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert mock_gorelo.calls("PATCH")[-1].json["CustomProperties"] == [{"Id": biggest, "Value": "v"}, {"Id": 1, "Value": None}]


async def test_update_client_accepts_the_entry_model_and_a_plain_object_alike(client_factory, mock_gorelo):
    entries = [clients_module.CustomPropertySet(id=5, value="a"), {"id": 6, "value": "b"}]
    route_update(
        mock_gorelo, {"custom_properties": [{"id": 5}, {"id": 6}]}, envelope(client_with_custom_properties(saved=[5, 6]))
    )
    await call_update_directly(client_factory, client_id=9101, custom_properties=entries)
    assert mock_gorelo.calls("PATCH")[-1].json == {"CustomProperties": [{"Id": 5, "Value": "a"}, {"Id": 6, "Value": "b"}]}


async def test_an_explicit_null_for_both_custom_property_parameters_means_not_given(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record()))
    await call_tool(
        server,
        "update_client",
        {"client_id": 9101, "name": "N", "custom_properties": None, "clear_custom_property_ids": None},
    )
    assert mock_gorelo.last.json == {"Name": "N"}  # and the answer is not checked for custom properties
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]  # a plain update reads nothing first
    text = await call_tool_error(
        server, "update_client", {"client_id": 9101, "custom_properties": None, "clear_custom_property_ids": None}
    )
    assert text.startswith("nothing to update: pass at least one of")


@pytest.mark.parametrize("entry", [{"id": 7}, {"id": 7, "value": None}])
async def test_an_entry_with_no_value_gets_the_guided_message_through_the_client_not_a_schema_error(
    server, mock_gorelo, entry
):
    # {"id": 7} used to stop at the schema ("Field required"); now it reaches the tool, which says how to clear a field
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "custom_properties": [entry]})
    assert text == f"custom_properties (item 1, value): {EMPTY_VALUE}"
    assert "validation error" not in text and "Field required" not in text
    assert mock_gorelo.requests == []


def test_the_entry_model_defaults_value_to_none_so_a_missing_value_is_the_tools_to_judge():
    entry = clients_module.CustomPropertySet(id=7)
    assert entry.value is None and entry.model_dump() == {"id": 7, "value": None}
    assert clients_module.CustomPropertySet.model_fields["id"].is_required()
    assert not clients_module.CustomPropertySet.model_fields["value"].is_required()


# -- local validation: every refusal is before any HTTP call --------------------------------------------------------

LOCAL_CUSTOM_ERRORS = [
    pytest.param(
        {"custom_properties": []},
        "custom_properties: expected at least one object with id and value, got an empty list "
        "(omit custom_properties if you save no custom field)",
        id="custom-properties-empty-list",
    ),
    pytest.param(
        {"clear_custom_property_ids": []},
        "clear_custom_property_ids: expected at least one id, got an empty list "
        "(omit clear_custom_property_ids if you have no ids to give)",
        id="clear-empty-list",
    ),
    pytest.param(
        {"custom_properties": [{"id": 0, "value": "x"}]},
        f"custom_properties (item 1, id): {POSITIVE}, got zero or a negative number",
        id="id-zero",
    ),
    pytest.param(
        {"custom_properties": [{"id": 4, "value": "x"}, {"id": -3, "value": "x"}]},
        f"custom_properties (item 2, id): {POSITIVE}, got zero or a negative number",
        id="second-id-negative",
    ),
    pytest.param(
        {"custom_properties": [{"id": 2**63, "value": "x"}]},
        f"custom_properties (item 1, id): {POSITIVE}, got a number above 9223372036854775807",
        id="id-beyond-int64",
    ),
    pytest.param(
        {"clear_custom_property_ids": [4, 0]},
        f"clear_custom_property_ids[1]: {POSITIVE}, got zero or a negative number",
        id="clear-id-zero",
    ),
    pytest.param(
        {"clear_custom_property_ids": [-1]},
        f"clear_custom_property_ids[0]: {POSITIVE}, got zero or a negative number",
        id="clear-id-negative",
    ),
    pytest.param(
        {"clear_custom_property_ids": [2**63]},
        f"clear_custom_property_ids[0]: {POSITIVE}, got a number above 9223372036854775807",
        id="clear-id-beyond-int64",
    ),
    pytest.param({"custom_properties": [{"id": 5, "value": ""}]}, f"custom_properties (item 1, value): {EMPTY_VALUE}", id="empty-value"),
    pytest.param({"custom_properties": [{"id": 5, "value": " "}]}, f"custom_properties (item 1, value): {EMPTY_VALUE}", id="blank-value"),
    pytest.param({"custom_properties": [{"id": 5, "value": "\t \n"}]}, f"custom_properties (item 1, value): {EMPTY_VALUE}", id="whitespace-value"),
    pytest.param({"custom_properties": [{"id": 5, "value": None}]}, f"custom_properties (item 1, value): {EMPTY_VALUE}", id="null-value"),
    pytest.param({"custom_properties": [{"id": 7}]}, f"custom_properties (item 1, value): {EMPTY_VALUE}", id="value-key-missing"),
    pytest.param(
        {"custom_properties": [{"id": 4, "value": "ok"}, {"id": 7}]},
        f"custom_properties (item 2, value): {EMPTY_VALUE}",
        id="second-value-key-missing",
    ),
    pytest.param(
        {"custom_properties": [{"id": 4, "value": "ok"}, {"id": 5, "value": "  "}]},
        f"custom_properties (item 2, value): {EMPTY_VALUE}",
        id="second-value-blank",
    ),
    pytest.param(
        {"custom_properties": [{"id": 5, "value": "a"}, {"id": 6, "value": "b"}, {"id": 5, "value": "c"}]},
        "custom_properties (item 3, id): custom field 5 is already in item 1; give each id once",
        id="id-twice-in-custom-properties",
    ),
    pytest.param(
        {"clear_custom_property_ids": [5, 6, 5]},
        "clear_custom_property_ids[2]: custom field 5 is already at [0]; give each id once",
        id="id-twice-in-clear",
    ),
    pytest.param(
        {"custom_properties": [{"id": 4, "value": "a"}, {"id": 5, "value": "b"}], "clear_custom_property_ids": [6, 5]},
        "clear_custom_property_ids[1]: custom field 5 is also in custom_properties (item 2); "
        "an id is either saved or cleared in one call, not both",
        id="same-id-saved-and-cleared",
    ),
]


@pytest.mark.parametrize("arguments, fragment", LOCAL_CUSTOM_ERRORS)
async def test_update_client_custom_property_local_errors_name_the_parameter_and_send_nothing(
    server, mock_gorelo, arguments, fragment
):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert fragment in text
    assert mock_gorelo.requests == []


async def test_update_client_reports_a_bad_plain_field_before_a_bad_custom_property(server, mock_gorelo):
    text = await call_tool_error(
        server, "update_client", {"client_id": 9101, "name": " ", "custom_properties": [{"id": 0, "value": "x"}]}
    )
    assert text.startswith("name: must not be empty")
    assert mock_gorelo.requests == []


SCHEMA_CUSTOM_REFUSALS = [
    pytest.param({"custom_properties": [{"id": True, "value": "x"}]}, "custom_properties.0.id", "valid integer", id="id-true"),
    pytest.param({"custom_properties": [{"id": "5", "value": "x"}]}, "custom_properties.0.id", "valid integer", id="id-digit-string"),
    pytest.param({"custom_properties": [{"id": 5.0, "value": "x"}]}, "custom_properties.0.id", "valid integer", id="id-decimal"),
    pytest.param({"custom_properties": [{"id": "abc", "value": "x"}]}, "custom_properties.0.id", "valid integer", id="id-text"),
    pytest.param({"custom_properties": [{"value": "x"}]}, "custom_properties.0.id", "Field required", id="id-missing"),
    pytest.param({"custom_properties": [{"id": 5, "value": 42}]}, "custom_properties.0.value", "valid string", id="value-number"),
    pytest.param({"custom_properties": [{"id": 5, "value": True}]}, "custom_properties.0.value", "valid string", id="value-true"),
    pytest.param({"custom_properties": [{"id": 5, "value": "x", "name": "n"}]}, "custom_properties.0.name", "Extra inputs are not permitted", id="unknown-key"),
    pytest.param({"custom_properties": [{"id": 5, "value": "x", "Id": 5}]}, "custom_properties.0.Id", "Extra inputs are not permitted", id="pascal-key"),
    pytest.param({"custom_properties": ["x"]}, "custom_properties.0", "valid dictionary", id="item-text"),
    pytest.param({"custom_properties": [5]}, "custom_properties.0", "valid dictionary", id="item-number"),
    pytest.param({"custom_properties": [[5, "x"]]}, "custom_properties.0", "valid dictionary", id="item-list"),
    pytest.param({"custom_properties": [None]}, "custom_properties.0", "valid dictionary", id="item-null"),
    pytest.param({"custom_properties": {"id": 5, "value": "x"}}, "custom_properties", "valid list", id="one-object-not-a-list"),
    pytest.param({"custom_properties": "5=x"}, "custom_properties", "valid list", id="text-not-a-list"),
    pytest.param({"clear_custom_property_ids": [True]}, "clear_custom_property_ids.0", "valid integer", id="clear-true"),
    pytest.param({"clear_custom_property_ids": ["5"]}, "clear_custom_property_ids.0", "valid integer", id="clear-digit-string"),
    pytest.param({"clear_custom_property_ids": [5.0]}, "clear_custom_property_ids.0", "valid integer", id="clear-decimal"),
    pytest.param({"clear_custom_property_ids": [1, True]}, "clear_custom_property_ids.1", "valid integer", id="clear-second-true"),
    pytest.param({"clear_custom_property_ids": "5"}, "clear_custom_property_ids", "valid list", id="clear-text-not-a-list"),
    pytest.param({"clear_custom_property_ids": 5}, "clear_custom_property_ids", "valid list", id="clear-number-not-a-list"),
]


@pytest.mark.parametrize("arguments, where, phrase", SCHEMA_CUSTOM_REFUSALS)
async def test_the_schema_refuses_a_wrongly_typed_custom_property_naming_where_before_the_tool_runs(
    server, mock_gorelo, arguments, where, phrase
):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert where in text and phrase in text
    assert mock_gorelo.requests == []


DIRECT_CUSTOM_REFUSALS = [
    pytest.param({"custom_properties": [{"id": True, "value": "x"}]}, f"custom_properties (item 1, id): {POSITIVE}, got a boolean", id="id-true"),
    pytest.param({"custom_properties": [{"id": "5", "value": "x"}]}, f"custom_properties (item 1, id): {POSITIVE}, got a string", id="id-digit-string"),
    pytest.param({"custom_properties": [{"id": 5.0, "value": "x"}]}, f"custom_properties (item 1, id): {POSITIVE}, got a decimal number", id="id-decimal"),
    pytest.param({"custom_properties": [{"value": "x"}]}, f"custom_properties (item 1, id): {POSITIVE}, got null", id="id-missing"),
    pytest.param({"custom_properties": [{"id": 5}]}, f"custom_properties (item 1, value): {EMPTY_VALUE}", id="value-missing"),
    pytest.param({"custom_properties": [{"id": 5, "value": 42}]}, "custom_properties (item 1, value): must be text, got a number (a number or a date is written as text)", id="value-number"),
    pytest.param({"custom_properties": [{"id": 5, "value": True}]}, "custom_properties (item 1, value): must be text, got a boolean", id="value-true"),
    pytest.param({"custom_properties": [{"id": 5, "value": ["a"]}]}, "custom_properties (item 1, value): must be text, got a list of 1 item", id="value-list"),
    pytest.param({"custom_properties": [{"id": 5, "value": "x", "extra": 1}]}, "custom_properties (item 1): unknown field(s) extra; allowed: id, value", id="unknown-key"),
    pytest.param({"custom_properties": [{"id": 5, "value": "x", "Value": "y", "Id": 5}]}, "custom_properties (item 1): unknown field(s) Id, Value; allowed: id, value", id="pascal-keys-are-unknown"),
    pytest.param({"custom_properties": ["x"]}, "custom_properties (item 1): must be an object with id and value, got a string", id="item-text"),
    pytest.param({"custom_properties": [{"id": 5, "value": "x"}, 7]}, "custom_properties (item 2): must be an object with id and value, got a number", id="second-item-number"),
    pytest.param({"custom_properties": [None]}, "custom_properties (item 1): must be an object with id and value, got null", id="item-null"),
    pytest.param({"custom_properties": [[5, "x"]]}, "custom_properties (item 1): must be an object with id and value, got a list of 2 items", id="item-list"),
    pytest.param({"custom_properties": "5=x"}, "custom_properties: expected a list of objects with id and value, got a string", id="not-a-list-text"),
    pytest.param({"custom_properties": {"id": 5, "value": "x"}}, "custom_properties: expected a list of objects with id and value, got an object", id="not-a-list-object"),
    pytest.param({"custom_properties": 5}, "custom_properties: expected a list of objects with id and value, got a number", id="not-a-list-number"),
    pytest.param({"clear_custom_property_ids": [True]}, f"clear_custom_property_ids[0]: {POSITIVE}, got a boolean", id="clear-true"),
    pytest.param({"clear_custom_property_ids": [3, "5"]}, f"clear_custom_property_ids[1]: {POSITIVE}, got a string", id="clear-digit-string"),
    pytest.param({"clear_custom_property_ids": "5"}, "clear_custom_property_ids: expected a list of ids such as [123, 456], got a string", id="clear-not-a-list"),
]


@pytest.mark.parametrize("overrides, fragment", DIRECT_CUSTOM_REFUSALS)
async def test_update_client_refuses_directly_what_the_schema_normally_pre_empts(
    client_factory, mock_gorelo, overrides, fragment
):
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **overrides)
    assert fragment in str(caught.value)
    assert mock_gorelo.requests == []


async def test_a_refusal_never_echoes_the_value_the_caller_gave(client_factory, mock_gorelo):
    with pytest.raises(ToolError) as caught:
        await call_update_directly(
            client_factory, client_id=9101, custom_properties=[{"id": 5, "value": "SECRET-VALUE", "bad": "SECRET-KEY-VALUE"}]
        )
    assert "SECRET-VALUE" not in str(caught.value) and "SECRET-KEY-VALUE" not in str(caught.value)
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, custom_properties=[{"id": "SECRET-ID", "value": "x"}])
    assert "SECRET-ID" not in str(caught.value)
    assert mock_gorelo.requests == []


# -- the second read must show the custom fields as they were sent ------------------------------------------------------------
#
# After the PATCH the tool reads the client again (the same GET as before the write, so the same rendering) and runs its checks
# on that read; the PATCH answer is another rendering that was never compared with a read, and only has to be an object.
# route_update serves the record of each case below as that second read.

UNCONFIRMED_ANSWERS = [
    pytest.param(SAVE_5, client_record(CustomProperties=[]), "no entry for custom field(s) 5", id="empty-list"),
    pytest.param(SAVE_5, client_with_custom_properties(saved=[6]), "no entry for custom field(s) 5", id="another-field-only"),
    pytest.param(SAVE_5_CLEAR_7, client_with_custom_properties(), "no entry for custom field(s) 5, 7", id="both-missing"),
    pytest.param(SAVE_5_CLEAR_7, client_with_custom_properties(cleared=[7]), "no entry for custom field(s) 5", id="the-saved-one-missing"),
    pytest.param(SAVE_5_CLEAR_7, client_with_custom_properties(saved=[5]), "no entry for custom field(s) 7", id="the-cleared-one-missing"),
    pytest.param(SAVE_5, client_with_custom_properties(cleared=[5]), "IsSet is not true for custom field(s) 5, which were sent with a value", id="saved-but-not-set"),
    pytest.param(CLEAR_7, client_with_custom_properties(saved=[7]), "IsSet is not false for custom field(s) 7, which were sent to be cleared", id="cleared-but-still-set"),
    pytest.param(
        SAVE_5_CLEAR_7,
        client_with_custom_properties(saved=[7], cleared=[5]),
        "IsSet is not true for custom field(s) 5, which were sent with a value; "
        "IsSet is not false for custom field(s) 7, which were sent to be cleared",
        id="both-inverted",
    ),
    pytest.param(
        {"custom_properties": [{"id": 5, "value": "a"}, {"id": 6, "value": "b"}], "clear_custom_property_ids": [7, 8]},
        client_with_custom_properties(saved=[5, 7], cleared=[6, 9]),
        "no entry for custom field(s) 8; IsSet is not true for custom field(s) 6, which were sent with a value; "
        "IsSet is not false for custom field(s) 7, which were sent to be cleared",
        id="several-things-wrong-each-field-named",
    ),
    # A saved field is confirmed by IsSet true AND a Value that is non-blank text (this tool never sends an empty value, so an
    # empty one is not what was sent); a non-blank Value is not compared with what was sent.
    pytest.param(SAVE_5, client_record(CustomProperties=[custom_property(5, value=None)]), NO_VALUE_5, id="saved-value-null"),
    pytest.param(SAVE_5, client_record(CustomProperties=[custom_property(5, value="")]), NO_VALUE_5, id="saved-value-empty"),
    pytest.param(SAVE_5, client_record(CustomProperties=[custom_property(5, value=" \t\n")]), NO_VALUE_5, id="saved-value-blank"),
    pytest.param(SAVE_5, client_record(CustomProperties=[{"Id": 5, "IsSet": True}]), NO_VALUE_5, id="saved-value-missing"),
    pytest.param(
        {"custom_properties": [{"id": 41, "value": "Gold"}]},
        client_record(CustomProperties=[{"Id": 41, "Value": "", "IsSet": True}]),
        "custom field(s) 41 show no text value, although they were sent with one",
        id="is-set-true-but-the-value-is-empty",
    ),
    pytest.param(
        SAVE_5,
        client_record(CustomProperties=[custom_property(5, is_set=False, value="")]),
        "IsSet is not true for custom field(s) 5, which were sent with a value",
        id="not-set-and-no-value-is-one-problem",
    ),
    pytest.param(
        {"custom_properties": [{"id": 5, "value": "a"}, {"id": 6, "value": "b"}]},
        client_record(CustomProperties=[custom_property(5), custom_property(6, value=None)]),
        "custom field(s) 6 show no text value, although they were sent with one",
        id="the-second-saved-field-has-no-value",
    ),
    pytest.param(
        {"custom_properties": [{"id": 5, "value": "a"}, {"id": 6, "value": "b"}]},
        client_record(CustomProperties=[custom_property(6, value=None), custom_property(5, value="")]),
        "custom field(s) 5, 6 show no text value, although they were sent with one",
        id="both-saved-fields-have-no-value",
    ),
    pytest.param(
        {"custom_properties": [{"id": 5, "value": "a"}, {"id": 6, "value": "b"}], "clear_custom_property_ids": [7]},
        client_record(CustomProperties=[custom_property(5, value=""), custom_property(6, is_set=False), custom_property(7)]),
        "IsSet is not true for custom field(s) 6, which were sent with a value; "
        "custom field(s) 5 show no text value, although they were sent with one; "
        "IsSet is not false for custom field(s) 7, which were sent to be cleared",
        id="no-value-and-the-other-problems-together",
    ),
]

UNCONFIRMED_TEXT = (
    "Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{{clientId}}: the update was sent, but a "
    "read of the client after it does not confirm the custom fields that were sent ({detail}). Gorelo answered with "
    "success; the update may have been applied, so verify it with a read before repeating it (get_client(client_id=9101))"
)


@pytest.mark.parametrize("arguments, record, detail", UNCONFIRMED_ANSWERS)
async def test_update_client_refuses_a_second_read_that_does_not_show_the_custom_fields_as_sent(
    server, mock_gorelo, arguments, record, detail
):
    route_update(mock_gorelo, arguments, envelope(record))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert text == UNCONFIRMED_TEXT.format(detail=detail)
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]  # the tool never repeats the write
    assert "SECRET-VALUE" not in text  # a value is never echoed
    assert "The update was applied" not in text  # it answered with success; whether it took effect is for a read to say


async def test_the_unconfirmed_custom_property_error_is_the_house_write_unconfirmed_shape_error(client_factory, mock_gorelo):
    route_update(mock_gorelo, SAVE_5, envelope(client_record()), after=client_record(CustomProperties=[]))
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **SAVE_5)
    cause = caught.value.__cause__
    assert isinstance(cause, GoreloAPIError)
    assert (cause.kind, cause.write_unconfirmed, cause.status, cause.op_key) == ("shape", True, 200, "PATCH /v1/clients/{clientId}")
    assert cause.notifications == [] and cause.trace_id is None
    assert "verify it with a read before repeating it (get_client(client_id=9101))" in str(cause)


async def test_update_client_accepts_a_second_read_that_shows_each_field_as_sent_and_lists_others(server, mock_gorelo):
    answer = client_record(
        CustomProperties=[
            custom_property(3, value="untouched"),
            custom_property(5),
            custom_property(7, is_set=False, value="the field's default"),
            custom_property(9, is_set=False, value=None),
        ]
    )
    # the fields that were not sent (3 and 9) come back exactly as the read before the write showed them
    prior = [custom_property(3, value="untouched"), custom_property(5, is_set=False, value=None), custom_property(7),
             custom_property(9, is_set=False, value=None)]
    route_update(mock_gorelo, SAVE_5_CLEAR_7, envelope(answer), prior=prior)
    result = await call_tool(server, "update_client", {"client_id": 9101, **SAVE_5_CLEAR_7})
    assert result == answer
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


@pytest.mark.parametrize(
    "sent, shown",
    [("2026-10-14", "14/10/2026"), ("1", "1.0"), ("yes", "Yes"), ("a  b", "a b"), ("Gold", "Silver")],
)
async def test_update_client_does_not_compare_a_non_blank_value_because_gorelo_shows_display_text(
    server, mock_gorelo, sent, shown
):
    # A number or a date may come back normalised, so a non-blank Value is not compared with what was sent (the last pair
    # is not even close: an ignored update on a field that held no value reads the same as a new one, which is why the
    # update_client text tells the model to compare the returned Values itself). A blank Value is another matter, see above.
    answer = client_record(CustomProperties=[custom_property(5, value=shown)])
    arguments = {"custom_properties": [{"id": 5, "value": sent}]}
    route_update(mock_gorelo, arguments, envelope(answer))
    result = await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert result == answer


@pytest.mark.parametrize(
    "data",
    [client_record(), {"Id": 9101}, client_record(CustomProperties=None), client_record(CustomProperties="odd"), client_record(CustomProperties=[])],
)
async def test_update_client_checks_no_custom_property_when_none_was_sent(server, mock_gorelo, data):
    # a plain update behaves as it did before custom properties: whatever the answer says about them is passed through
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(data))
    assert await call_tool(server, "update_client", {"client_id": 9101, "name": "N"}) == data
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]


@pytest.mark.parametrize(
    "patch_answer",
    [
        pytest.param({"Id": 9101}, id="only-an-id"),
        pytest.param(client_record(), id="no-custom-properties"),
        pytest.param(client_record(CustomProperties=None), id="null-custom-properties"),
        pytest.param(client_record(CustomProperties=[]), id="no-custom-fields-at-all"),
        pytest.param(client_record(CustomProperties=[custom_property(5, is_set=False, value=None)]), id="the-field-looks-unset-here"),
        pytest.param(client_record(CustomProperties="odd"), id="not-a-list"),
    ],
)
async def test_the_patch_answer_is_another_rendering_and_proves_nothing_either_way(server, mock_gorelo, patch_answer):
    # A correct write must not raise the alarm because the PATCH answer has no CustomProperties or renders a field another
    # way; only the second read, which has the rendering of the first, is compared with it.
    second = client_with_custom_properties(saved=[5])
    route_update(mock_gorelo, SAVE_5, envelope(patch_answer), after=second)
    assert await call_tool(server, "update_client", {"client_id": 9101, **SAVE_5}) == second
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


async def test_the_second_read_is_what_the_tool_returns_not_the_patch_answer(server, mock_gorelo):
    first = [custom_property(5, is_set=False, value=None), custom_property(6, value="kept", Name="Notes")]
    second = client_record(CustomProperties=[custom_property(5, value="Gold"), custom_property(6, value="kept", Name="Notes")], Name="Renamed")
    stale = client_record(Name="a stale rendering", CustomProperties=[custom_property(5)])
    route_update(mock_gorelo, {"name": "Renamed", **SAVE_5}, envelope(stale), prior=first, after=second)
    result = await call_tool(server, "update_client", {"client_id": 9101, "name": "Renamed", **SAVE_5})
    assert result == second and result["Name"] == "Renamed"


async def test_a_wipe_that_the_patch_answer_does_not_show_is_found_by_the_second_read(server, mock_gorelo):
    # a replace can wipe a field while the PATCH answer still lists everything as it was
    arguments = {"custom_properties": [{"id": 41, "value": "Gold"}]}
    still_there = answer_after(SAVED_41)
    wiped = answer_after({**SAVED_41, 42: {"IsSet": False, "Value": None}, 44: {"IsSet": False, "Value": None}})
    route_update(mock_gorelo, arguments, envelope(still_there), prior=BEFORE, after=wiped)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert f'custom field 42 ("{OWNER}") was set to "Alpha", now reads unset' in text
    assert f'custom field 44 ("{NOTES}") was set to "Keep me", now reads unset' in text


# -- Gorelo's own errors: the tool names the parameter, the item and the custom field, then Gorelo's own name ---------------
#
# Gorelo counts the items of the one CustomProperties array that was sent: the saved entries first, then the cleared ones.
# Whether its number is the 0-based position in the array that was sent is not known, so every label ends with Gorelo's own
# name, without brackets ("; Gorelo: CustomProperties 1 Value"), so that a reader can see Gorelo's own PropertyName. The field
# map cannot know which list an item belongs to, so update_client relabels the PropertyName itself. A value is never named
# (SAVE_5 carries one that must not show up), a custom field id is.

TWO_SAVED = {"custom_properties": [{"id": 5, "value": "a"}, {"id": 9, "value": "b"}]}
TWO_CLEARED = {"clear_custom_property_ids": [7, 8]}
TWO_AND_TWO = {**TWO_SAVED, **TWO_CLEARED}  # on the wire: item 0 is field 5, 1 is 9 (saved), 2 is 7, 3 is 8 (cleared)
BOTH_NAMES = "custom_properties or clear_custom_property_ids"


async def rejected(server, mock_gorelo, arguments, *notes, status=400):
    """The error text of an update_client call that Gorelo answers with `notes`, each (PropertyName, message)."""
    route_update(mock_gorelo, arguments, error_envelope(status, [("070101", message, prop) for prop, message in notes]))
    return await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})


LABELS = [
    # an index that fits: the parameter, the item, the custom field, Gorelo's sub-field, then Gorelo's own name
    pytest.param(TWO_AND_TWO, "CustomProperties[0].Value", "custom_properties (item 1, custom field 5, Value; Gorelo: CustomProperties 0 Value)", id="first-saved"),
    pytest.param(TWO_AND_TWO, "CustomProperties[1].Value", "custom_properties (item 2, custom field 9, Value; Gorelo: CustomProperties 1 Value)", id="second-saved"),
    pytest.param(TWO_AND_TWO, "CustomProperties[1].Id", "custom_properties (item 2, custom field 9, Id; Gorelo: CustomProperties 1 Id)", id="second-saved-id"),
    pytest.param(TWO_AND_TWO, "CustomProperties[2].Value", "clear_custom_property_ids (item 1, custom field 7, Value; Gorelo: CustomProperties 2 Value)", id="first-cleared"),
    pytest.param(TWO_AND_TWO, "CustomProperties[3].Value", "clear_custom_property_ids (item 2, custom field 8, Value; Gorelo: CustomProperties 3 Value)", id="second-cleared"),
    pytest.param(TWO_AND_TWO, "CustomProperties[3]", "clear_custom_property_ids (item 2, custom field 8; Gorelo: CustomProperties 3)", id="second-cleared-without-a-field"),
    pytest.param(TWO_AND_TWO, "customproperties[3].value", "clear_custom_property_ids (item 2, custom field 8, value; Gorelo: customproperties 3 value)", id="lower-case"),
    pytest.param(TWO_AND_TWO, "CUSTOMPROPERTIES[0].VALUE", "custom_properties (item 1, custom field 5, VALUE; Gorelo: CUSTOMPROPERTIES 0 VALUE)", id="upper-case"),
    pytest.param(TWO_AND_TWO, " CustomProperties[1].Value ", "custom_properties (item 2, custom field 9, Value; Gorelo: CustomProperties 1 Value)", id="spaces-around-the-name"),
    pytest.param(TWO_AND_TWO, "CustomProperties[1].Value.Text", "custom_properties (item 2, custom field 9, Value.Text; Gorelo: CustomProperties 1 Value Text)", id="deeper-path"),
    pytest.param(TWO_SAVED, "CustomProperties[1].Value", "custom_properties (item 2, custom field 9, Value; Gorelo: CustomProperties 1 Value)", id="two-saved-only"),
    pytest.param(TWO_CLEARED, "CustomProperties[1].Value", "clear_custom_property_ids (item 2, custom field 8, Value; Gorelo: CustomProperties 1 Value)", id="two-cleared-only"),
    pytest.param(SAVE_5, "CustomProperties[0].Value", "custom_properties (item 1, custom field 5, Value; Gorelo: CustomProperties 0 Value)", id="one-saved"),
    pytest.param(CLEAR_7, "CustomProperties[0].Value", "clear_custom_property_ids (item 1, custom field 7, Value; Gorelo: CustomProperties 0 Value)", id="one-cleared"),
    # an index that fits with a tail that is not a plain dotted name: placed all the same, the tail only in Gorelo's name
    pytest.param(SAVE_5_CLEAR_7, "CustomProperties[1].", "clear_custom_property_ids (item 1, custom field 7; Gorelo: CustomProperties 1)", id="a-cleared-entry-with-a-trailing-dot"),
    pytest.param(TWO_AND_TWO, "CustomProperties[2].Value[1]", "clear_custom_property_ids (item 1, custom field 7; Gorelo: CustomProperties 2 Value 1)", id="an-index-in-the-tail"),
    pytest.param(TWO_AND_TWO, "CustomProperties[2][0]", "clear_custom_property_ids (item 1, custom field 7; Gorelo: CustomProperties 2 0)", id="a-second-index"),
    pytest.param(TWO_AND_TWO, "CustomProperties[0].Value[1].Text", "custom_properties (item 1, custom field 5; Gorelo: CustomProperties 0 Value 1 Text)", id="an-index-inside-a-longer-tail"),
    # no usable item number: several entries sent cannot be told apart, so the sent ids are listed
    pytest.param(TWO_AND_TWO, "CustomProperties.Value", f"{BOTH_NAMES} (Value of one of custom fields 5, 9, 7, 8; Gorelo: CustomProperties Value)", id="no-index-and-a-tail"),
    pytest.param(TWO_AND_TWO, "CustomProperties", f"{BOTH_NAMES} (one of custom fields 5, 9, 7, 8; Gorelo: CustomProperties)", id="bare-array"),
    pytest.param(TWO_AND_TWO, "CustomProperties[]", f"{BOTH_NAMES} (one of custom fields 5, 9, 7, 8; Gorelo: CustomProperties)", id="empty-index"),
    pytest.param(TWO_AND_TWO, "CustomProperties[].Value", f"{BOTH_NAMES} (Value of one of custom fields 5, 9, 7, 8; Gorelo: CustomProperties Value)", id="empty-index-with-value"),
    pytest.param(TWO_AND_TWO, "CustomProperties[x]", f"{BOTH_NAMES} (one of custom fields 5, 9, 7, 8; Gorelo: CustomProperties x)", id="index-is-text"),
    pytest.param(TWO_AND_TWO, "CustomProperties[-1].Value", f"{BOTH_NAMES} (one of custom fields 5, 9, 7, 8; Gorelo: CustomProperties -1 Value)", id="negative-index"),
    pytest.param(TWO_AND_TWO, "CustomProperties[1.5]", f"{BOTH_NAMES} (one of custom fields 5, 9, 7, 8; Gorelo: CustomProperties 1 5)", id="decimal-index"),
    pytest.param(TWO_AND_TWO, "CustomProperties[0", f"{BOTH_NAMES} (one of custom fields 5, 9, 7, 8; Gorelo: CustomProperties 0)", id="unclosed-index"),
    pytest.param(TWO_AND_TWO, "Value", f"{BOTH_NAMES} (Value of one of custom fields 5, 9, 7, 8; Gorelo: Value)", id="bare-value"),
    pytest.param(TWO_SAVED, "Value", "custom_properties (Value of one of custom fields 5, 9; Gorelo: Value)", id="two-saved-bare-value"),
    pytest.param(TWO_CLEARED, "Value", "clear_custom_property_ids (Value of one of custom fields 7, 8; Gorelo: Value)", id="two-cleared-bare-value"),
    pytest.param(TWO_CLEARED, "CustomProperties", "clear_custom_property_ids (one of custom fields 7, 8; Gorelo: CustomProperties)", id="two-cleared-bare-array"),
    # a bare Id may be the client's own: the command has an Id too, bound from the route, so it is never pinned on a field
    pytest.param(TWO_AND_TWO, "Id", "Id (client_id, or one of custom fields 5, 9, 7, 8; Gorelo: Id)", id="bare-id"),
    pytest.param(SAVE_5, "Id", "Id (client_id, or one of custom fields 5; Gorelo: Id)", id="bare-id-one-entry"),
    pytest.param(TWO_AND_TWO, "id", "id (client_id, or one of custom fields 5, 9, 7, 8; Gorelo: id)", id="bare-id-lower-case"),
    # one entry sent: a name with no usable item number can only be that entry
    pytest.param(SAVE_5, "Value", "custom_properties (item 1, custom field 5, Value; Gorelo: Value)", id="one-saved-bare-value"),
    pytest.param(SAVE_5, "CustomProperties", "custom_properties (item 1, custom field 5; Gorelo: CustomProperties)", id="one-saved-bare-array"),
    pytest.param(SAVE_5, "CustomProperties.Value", "custom_properties (item 1, custom field 5, Value; Gorelo: CustomProperties Value)", id="one-saved-no-index-and-a-tail"),
    pytest.param(CLEAR_7, "Value", "clear_custom_property_ids (item 1, custom field 7, Value; Gorelo: Value)", id="one-cleared-bare-value"),
    pytest.param(CLEAR_7, "CustomProperties", "clear_custom_property_ids (item 1, custom field 7; Gorelo: CustomProperties)", id="one-cleared-bare-array"),
    # an index past the entries keeps Gorelo's own number under the parameter(s) that were sent; it never crashes
    pytest.param(TWO_AND_TWO, "CustomProperties[4].Value", f"{BOTH_NAMES} (item 5, Value; Gorelo: CustomProperties 4 Value)", id="past-the-end-both-lists"),
    pytest.param(TWO_AND_TWO, "CustomProperties[4]", f"{BOTH_NAMES} (item 5; Gorelo: CustomProperties 4)", id="past-the-end-without-a-field"),
    pytest.param(TWO_AND_TWO, "CustomProperties[4].Value[1]", f"{BOTH_NAMES} (item 5; Gorelo: CustomProperties 4 Value 1)", id="past-the-end-with-an-index-in-the-tail"),
    pytest.param(SAVE_5, "CustomProperties[1].Value", "custom_properties (item 2, Value; Gorelo: CustomProperties 1 Value)", id="past-the-end-saved-only"),
    pytest.param(CLEAR_7, "CustomProperties[3].Value", "clear_custom_property_ids (item 4, Value; Gorelo: CustomProperties 3 Value)", id="past-the-end-cleared-only"),
    pytest.param(TWO_AND_TWO, "CustomProperties[999999999999999999].Id", f"{BOTH_NAMES} (item 1000000000000000000, Id; Gorelo: CustomProperties 999999999999999999 Id)", id="past-the-end-18-digits"),
    # more than 18 digits is no item number: past the end, never converted
    pytest.param(TWO_AND_TWO, "CustomProperties[1234567890123456789].Value", f"{BOTH_NAMES} (item past the end, Value; Gorelo: CustomProperties 1234567890123456789 Value)", id="past-the-end-19-digits"),
    pytest.param(SAVE_5, "CustomProperties[1234567890123456789]", "custom_properties (item past the end; Gorelo: CustomProperties 1234567890123456789)", id="past-the-end-19-digits-saved-only"),
]


@pytest.mark.parametrize("arguments, property_name, label", LABELS)
async def test_update_client_names_the_parameter_the_item_and_the_custom_field_of_a_gorelo_error(
    server, mock_gorelo, arguments, property_name, label
):
    text = await rejected(server, mock_gorelo, arguments, (property_name, "Value is not valid."))
    assert text == trace(f"Gorelo rejected update_client (HTTP 400, code 070101): {label}: Value is not valid.")
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]  # the read, then the one write
    assert "SECRET-VALUE" not in text  # a custom field id is named, a value never is
    # the model-facing label has no bracket (the shared error text would try to read it as a path), and it ends with
    # Gorelo's own name, so the number the tool read as a position can always be checked
    shown = text.split("): ", 1)[1].rsplit(": Value is not valid.", 1)[0]
    assert "[" not in shown and "]" not in shown and shown.count("; Gorelo: ") == 1 and shown.endswith(")")


def test_the_raw_name_is_the_name_gorelo_sent_with_brackets_and_dots_turned_into_spaces():
    assert clients_module._gorelo_name("CustomProperties[1].Value") == "CustomProperties 1 Value"
    assert clients_module._gorelo_name("CustomProperties[2][0]") == "CustomProperties 2 0"
    assert clients_module._gorelo_name("CustomProperties[1].") == "CustomProperties 1"
    assert clients_module._gorelo_name("CustomProperties[]") == "CustomProperties"
    assert clients_module._gorelo_name("Value") == "Value"
    assert clients_module._gorelo_name(" Custom  Properties\n[x] ") == "Custom Properties x"
    long = clients_module._gorelo_name("CustomProperties[" + "9" * 5000 + "].Value")
    assert len(long) == clients_module._RAW_NAME_MAX and long.endswith("...") and "[" not in long


@pytest.mark.parametrize(
    "property_name, nothing_but",
    [
        ("CustomProperties[0].Id", "CustomProperties 0 Id"),
        ("CustomProperties[0].Value", "CustomProperties 0 Value"),
        ("CustomProperties[0]", "CustomProperties 0"),
        ("CustomProperties", "CustomProperties"),
        ("Value", "Value"),
        ("Id", "Id"),
    ],
)
async def test_a_call_with_one_entry_shows_gorelos_raw_name_in_the_label_and_keeps_its_message_and_trace(
    server, mock_gorelo, property_name, nothing_but
):
    arguments = {"custom_properties": [{"id": 9_000_000_000_000, "value": "MCPTEST-20991231000000"}]}
    text = await rejected(server, mock_gorelo, arguments, (property_name, "The custom field does not exist."))
    assert text.startswith("Gorelo rejected update_client (HTTP 400, code 070101): ")
    detail = text.partition("): ")[2]  # what Gorelo said, after the lead
    assert detail.startswith(("custom_properties (item 1, custom field 9000000000000", "Id (client_id"))
    assert f"Gorelo: {nothing_but})" in detail
    assert detail.endswith(f"The custom field does not exist. [trace {TEST_TRACE_ID}]")
    assert "MCPTEST-20991231000000" not in text  # the value that was sent is never named


@pytest.mark.parametrize(
    "property_name, shown",
    [
        ("CustomPropertiesX", "CustomPropertiesX"),
        ("CustomProperties_Value", "CustomProperties_Value"),
        ("Variable", "Variable"),
        ("Name", "name"),
        ("StatusId", "status_id"),
        ("clientId", "client_id"),
    ],
)
async def test_update_client_leaves_a_name_that_is_not_about_the_array_to_the_generic_text(
    server, mock_gorelo, property_name, shown
):
    # nothing is guessed about a name that does not start with CustomProperties as a name of its own
    text = await rejected(server, mock_gorelo, TWO_AND_TWO, (property_name, "Rejected."))
    assert text == trace(f"Gorelo rejected update_client (HTTP 400, code 070101): {shown}: Rejected.")


async def test_update_client_relabels_each_notification_by_itself_and_keeps_the_others(server, mock_gorelo):
    text = await rejected(
        server,
        mock_gorelo,
        {"name": "N", **TWO_AND_TWO},
        ("CustomProperties[1].Value", "Bad value."),
        ("Name", "Name is too long."),
        ("CustomProperties[3].Value", "Required."),
        ("StatusId", "Unknown status."),
        ("Value", "Also bad."),
        ("CustomProperties[2][0]", "Odd."),
    )
    assert text == trace(
        "Gorelo rejected update_client (HTTP 400, code 070101): "
        "custom_properties (item 2, custom field 9, Value; Gorelo: CustomProperties 1 Value): Bad value.; "
        "name: Name is too long.; "
        "clear_custom_property_ids (item 2, custom field 8, Value; Gorelo: CustomProperties 3 Value): Required.; "
        "status_id: Unknown status.; "
        f"{BOTH_NAMES} (Value of one of custom fields 5, 9, 7, 8; Gorelo: Value): Also bad.; "
        "clear_custom_property_ids (item 1, custom field 7; Gorelo: CustomProperties 2 0): Odd."
    )


async def test_update_client_shows_gorelos_refusal_to_clear_a_required_field_against_the_cleared_id(server, mock_gorelo):
    note = "Custom field 'Tier' is required and cannot be left without a value."
    text = await rejected(server, mock_gorelo, {**SAVE_5, **CLEAR_7}, ("CustomProperties[1].Value", note))
    assert text == trace(
        "Gorelo rejected update_client (HTTP 400, code 070101): "
        f"clear_custom_property_ids (item 1, custom field 7, Value; Gorelo: CustomProperties 1 Value): {note}"
    )
    assert mock_gorelo.last.json == {"CustomProperties": [{"Id": 5, "Value": "SECRET-VALUE"}, {"Id": 7, "Value": None}]}


async def test_update_client_does_not_relabel_when_no_custom_property_was_sent(server, mock_gorelo):
    # the generic text keeps its map: custom_properties is the array's parameter
    text = await rejected(server, mock_gorelo, {"name": "N"}, ("CustomProperties[0].Value", "Rejected."))
    assert text == trace("Gorelo rejected update_client (HTTP 400, code 070101): custom_properties (item 1, Value): Rejected.")


@pytest.mark.parametrize("status, kind", [(400, "http"), (404, "http"), (200, "envelope")])
async def test_a_relabelled_error_keeps_its_kind_status_trace_flag_codes_and_messages(
    client_factory, mock_gorelo, status, kind
):
    notes = [("070101", "Bad value.", "CustomProperties[1].Value"), ("070102", "Other.", "Name")]
    route_update(mock_gorelo, TWO_AND_TWO, error_envelope(status, notes))
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, name="N", **TWO_AND_TWO)
    relabelled = caught.value.__cause__
    original = relabelled.__cause__
    assert isinstance(relabelled, GoreloAPIError) and isinstance(original, GoreloAPIError) and relabelled is not original
    for attribute in ("message", "status", "op_key", "kind", "trace_id", "write_unconfirmed"):
        assert getattr(relabelled, attribute) == getattr(original, attribute), attribute
    assert (relabelled.status, relabelled.kind, relabelled.trace_id) == (status, kind, TEST_TRACE_ID)
    assert relabelled.write_unconfirmed is False  # Gorelo says nothing was applied
    assert [(n["code"], n["message"]) for n in relabelled.notifications] == [("070101", "Bad value."), ("070102", "Other.")]
    assert [n["property"] for n in relabelled.notifications] == [
        "custom_properties (item 2, custom field 9, Value; Gorelo: CustomProperties 1 Value)",
        "Name",
    ]
    assert [n["property"] for n in original.notifications] == ["CustomProperties[1].Value", "Name"]  # the original is untouched
    text = str(caught.value)
    assert text.endswith(f"[trace {TEST_TRACE_ID}]")
    assert "may have applied the change" not in text


@pytest.mark.parametrize("status", [400, 500])
async def test_an_absurd_index_keeps_the_status_the_trace_and_the_advice_of_the_error(server, mock_gorelo, status):
    # int() refuses more than 4300 digits: neither the tool's relabelling nor the shared error text may turn Gorelo's error
    # into a crash, or the model loses the status, the trace and the advice to verify a write with a read
    huge = "9" * 5000
    text = await rejected(
        server, mock_gorelo, TWO_AND_TWO,
        (f"CustomProperties[{huge}].Value", "Bad."),
        (f"Name[{huge}].First", "Also bad."),  # a name the tool does not touch: the shared text keeps it as Gorelo wrote it
        status=status,
    )
    assert text.endswith(f"[trace {TEST_TRACE_ID}]")
    # the raw name is cut at 80 characters: "CustomProperties " and 60 nines, then three dots
    label = f"{BOTH_NAMES} (item past the end, Value; Gorelo: CustomProperties " + "9" * 60 + "...)"
    assert f"{label}: Bad." in text
    assert f"Name[{huge}].First: Also bad." in text
    if status == 400:
        assert "(HTTP 400, code 070101)" in text and "verify it with a read" not in text.lower()
    else:  # a 5xx may have been applied: the error that lists what the fields held, with the same advice
        assert "Gorelo answered HTTP 500 (code 070101): " in text and "Before the update this tool read" in text
        assert "may or may not have been applied, so verify it with a read before repeating it" in text


def test_relabelling_returns_the_error_itself_when_there_is_nothing_to_rename():
    about_name = GoreloAPIError(
        "m", status=400, op_key=clients_module.UPDATE_OP, kind="http", notifications=[{"Code": "1", "Message": "x", "PropertyName": "Name"}]
    )
    assert clients_module._relabel_custom_property_errors(about_name, [5], [7]) is about_name
    no_notifications = GoreloAPIError("t", kind="timeout", write_unconfirmed=True)
    assert clients_module._relabel_custom_property_errors(no_notifications, [5], [7]) is no_notifications
    about_array = GoreloAPIError("m", status=400, kind="http", notifications=[{"Code": "1", "Message": "x", "PropertyName": "Value"}])
    assert clients_module._relabel_custom_property_errors(about_array, [], []) is about_array  # nothing was sent for it
    assert clients_module._relabel_custom_property_errors(about_array, [5], []) is not about_array


@pytest.mark.parametrize(
    "prop",
    [
        pytest.param(None, id="none"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="blank"),
        pytest.param(5, id="a-number"),
        pytest.param(["Value"], id="a-list"),
        pytest.param({"Value": 1}, id="an-object"),
        pytest.param("Variable", id="another-nested-name"),
        pytest.param("Name", id="another-field"),
        pytest.param("CustomPropertiesX", id="a-longer-name"),
        pytest.param("CustomProperties_Value", id="a-longer-name-with-an-underscore"),
        pytest.param("Custom Properties[0].Value", id="a-space-in-the-name"),
        pytest.param("XCustomProperties[0].Value", id="a-longer-name-in-front"),
        pytest.param("Properties[0].Value", id="a-shorter-name"),
    ],
)
def test_a_property_name_that_is_not_about_the_array_has_no_label(prop):
    assert clients_module._custom_property_label(prop, [5], [7]) is None


@pytest.mark.parametrize("digits", [18, 19, 4300, 4301, 5000, 50000])
def test_an_index_of_any_length_gets_a_short_label_and_is_never_converted_past_18_digits(digits):
    label = clients_module._custom_property_label("CustomProperties[" + "9" * digits + "].Value", [5], [7])
    assert label is not None and len(label) < 200 and "[" not in label
    assert ("item past the end" in label) is (digits > 18)
    assert ("item 1000000000000000000" in label) is (digits == 18)


def test_a_long_tail_is_left_out_of_the_label_and_only_the_cut_raw_name_carries_it():
    prop = "CustomProperties[0].Value" + ".x" * 3000
    label = clients_module._custom_property_label(prop, [5], [7])
    assert label is not None and len(label) < 200 and "[" not in label
    assert label.startswith("custom_properties (item 1, custom field 5; Gorelo: CustomProperties 0 Value x x x") and label.endswith("...)")


def test_the_cap_on_an_item_number_is_the_one_of_the_shared_error_text():
    assert clients_module._INDEX_DIGITS_MAX == common_module._PATH_INDEX_DIGITS_MAX == 18


async def test_update_client_on_a_missing_client_with_custom_properties_fails_at_the_read_and_writes_nothing(server, mock_gorelo):
    mock_gorelo.on("GET", "/v1/clients/99999", error_envelope(404, [("070404", "Client not found.")]))
    text = await call_tool_error(server, "update_client", {"client_id": 99999, **SAVE_5})
    assert text == trace("Gorelo rejected update_client (HTTP 404, code 070404): Client not found.")
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("GET", "/v1/clients/99999")]


# -- the read before the write: ids must be listed there, other custom fields must come back unchanged ------------------------
#
# The published text says CustomProperties is an upsert (a field left out keeps its value); if Gorelo applied it as a
# replace, an update of one field would silently wipe the others. So update_client reads the client
# first (only when it is about to write a custom field), refuses an id the client does not have before anything is sent, and
# compares the answer with what it read. The previous values are shown on purpose when something else changed (they are the
# user's own data and are needed to restore them); the values the caller sent are never echoed (SAVE_41 carries one).

SAVE_41 = {"custom_properties": [{"id": 41, "value": "SECRET-VALUE"}]}
OWNER, SEATS, NOTES = "Contract owner", "Seats", "Notes"
BEFORE = [  # what the client holds before the call: 41 unset, 42 set, 43 unset (its default shows), 44 set
    custom_property(41, is_set=False, value=None, Name="Region"),
    custom_property(42, value="Alpha", Name=OWNER),
    custom_property(43, is_set=False, value="dflt", Name=SEATS),
    custom_property(44, value="Keep me", Name=NOTES),
]


def answer_after(changes=None, *, drop=(), add=(), **extra):
    """BEFORE as an answer: each field in `changes` ({id: keys to override}) changed, each id in `drop` left out, `add` appended."""
    rows = [{**row, **(changes or {}).get(row["Id"], {})} for row in BEFORE if row["Id"] not in drop]
    return client_record(CustomProperties=rows + list(add), **extra)


SAVED_41 = {41: {"IsSet": True, "Value": "Gold"}}  # the field the call sets, as a read of the client shows it


def route_read(mock_gorelo, spec, client_id=9101):
    """Serve only the read before the write (a test that must see no PATCH registers no PATCH route)."""
    mock_gorelo.on("GET", f"/v1/clients/{client_id}", spec)


async def test_a_bad_status_id_is_refused_before_the_client_is_read_for_custom_fields(server, mock_gorelo):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "status_id": 2, **SAVE_41})
    assert text == f"status_id: expected {CLIENT_SCALE}, got 2"
    assert mock_gorelo.requests == []


async def test_custom_properties_are_written_between_two_reads_of_the_client_and_the_second_read_is_returned(server, mock_gorelo):
    arguments = {"custom_properties": [{"id": 41, "value": "Gold"}], "clear_custom_property_ids": [44]}
    after = answer_after({41: SAVED_41[41], 44: {"IsSet": False, "Value": None}})
    # the PATCH answer is another rendering that is never compared with a read: here it is not even a client record
    route_update(mock_gorelo, arguments, envelope({"Id": 9101}), prior=BEFORE, after=after)
    assert await call_tool(server, "update_client", {"client_id": 9101, **arguments}) == after  # the second read
    first, write, second = mock_gorelo.requests
    for read in (first, second):  # the same operation twice: the two renderings can be compared
        assert (read.method, read.path, read.raw_path, read.query, read.content) == ("GET", CLIENT_9101, CLIENT_9101, {}, b"")
    assert (write.method, write.path, write.raw_path, write.query) == ("PATCH", CLIENT_9101, CLIENT_9101, {})
    assert write.json == {"CustomProperties": [{"Id": 41, "Value": "Gold"}, {"Id": 44, "Value": None}]}


@pytest.mark.parametrize(
    "arguments",
    [{"name": "N"}, {"status_id": 3}, {"billing_name": "B", "alternate_name": "A"}, {"name": "N", "custom_properties": None}],
)
async def test_a_plain_update_sends_no_read(server, mock_gorelo, arguments):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record()))
    await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("PATCH", CLIENT_9101)]


async def test_the_plain_fields_travel_with_the_custom_ones_after_one_read(server, mock_gorelo):
    arguments = {"name": "N", **SAVE_41}
    route_update(mock_gorelo, arguments, envelope(answer_after(SAVED_41, Name="N")), prior=BEFORE)
    await call_tool(server, "update_client", {"client_id": 9101, **arguments})
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]
    assert mock_gorelo.calls("PATCH")[-1].json == {"Name": "N", "CustomProperties": [{"Id": 41, "Value": "SECRET-VALUE"}]}


@pytest.mark.parametrize(
    "spec, text",
    [
        pytest.param(error_envelope(404, [("070404", "Client not found.")]), trace("Gorelo rejected update_client (HTTP 404, code 070404): Client not found."), id="not-found"),
        pytest.param(error_envelope(500, [("070101", "Something broke.")]), trace("Gorelo rejected update_client (HTTP 500, code 070101): Something broke."), id="server-error"),
        pytest.param(
            error_envelope(403, [("080203", "API key does not have 'Clients' scope")]),
            trace("Gorelo rejected update_client (HTTP 403, code 080203): the API key does not have the 'Clients' scope. Grant it on the API key in Gorelo, then retry"),
            id="scope",
        ),
        pytest.param(
            httpx.ReadTimeout("slow"),
            "Gorelo did not answer update_client (the request timed out). This was a read, so retrying is safe.",
            id="timeout",
        ),
        pytest.param(
            envelope(None),
            "Gorelo returned an unexpected response for update_client: GET /v1/clients/{clientId}: "
            "Gorelo reported success but Data is null; refusing to guess",
            id="success-without-data",
        ),
    ],
)
@pytest.mark.parametrize("arguments", [SAVE_41, CLEAR_7, {"name": "N", **SAVE_41}])
async def test_a_read_that_fails_raises_its_own_error_and_nothing_is_written(server, mock_gorelo, spec, text, arguments):
    route_read(mock_gorelo, spec)  # no PATCH route: a PATCH would fail the test
    assert await call_tool_error(server, "update_client", {"client_id": 9101, **arguments}) == text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]
    assert "applied" not in text  # a read: there is nothing that may have been applied


UNREADABLE = (
    "Gorelo returned an unexpected response for update_client: GET /v1/clients/{{clientId}}: {detail}; nothing was written, "
    "because the state of the custom fields before the update is unknown"
)


def without(row, key):
    return {name: value for name, value in row.items() if name != key}


UNREADABLE_CLIENTS = [
    pytest.param(envelope({}), "expected Data to be a non-empty object but got an empty object", id="data-empty"),
    pytest.param(envelope([]), "expected Data to be a non-empty object but got an empty list", id="data-a-list"),
    pytest.param(envelope("x"), "expected Data to be a non-empty object but got a string", id="data-text"),
    pytest.param(envelope(client_record()), "the client record has no CustomProperties", id="no-custom-properties"),
    pytest.param(envelope(client_record(CustomProperties=None)), "the client's CustomProperties is null, not a list", id="null"),
    pytest.param(envelope(client_record(CustomProperties={"Id": 41})), "the client's CustomProperties is an object, not a list", id="an-object"),
    pytest.param(envelope(client_record(CustomProperties="41")), "the client's CustomProperties is a string, not a list", id="text"),
    pytest.param(envelope(client_record(CustomProperties=[None])), "CustomProperties item 1 is null, not an object", id="a-null-item"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41), "x"])), "CustomProperties item 2 is a string, not an object", id="a-text-item"),
    pytest.param(envelope(client_record(CustomProperties=[[41]])), "CustomProperties item 1 is a list of 1 item, not an object", id="a-list-item"),
    pytest.param(envelope(client_record(CustomProperties=[without(custom_property(41), "Id")])), "CustomProperties item 1 has no integer Id", id="no-id"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41), custom_property("42")])), "CustomProperties item 2 has no integer Id", id="id-as-text"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41.0)])), "CustomProperties item 1 has no integer Id", id="id-as-a-decimal"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(True)])), "CustomProperties item 1 has no integer Id", id="id-true"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(None)])), "CustomProperties item 1 has no integer Id", id="id-null"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41), custom_property(41)])), "custom field 41 is listed more than once", id="an-id-twice"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41, is_set=None)])), "custom field 41 has no boolean IsSet", id="is-set-null"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41, is_set="true")])), "custom field 41 has no boolean IsSet", id="is-set-text"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41, is_set=1)])), "custom field 41 has no boolean IsSet", id="is-set-one"),
    pytest.param(envelope(client_record(CustomProperties=[without(custom_property(41), "IsSet")])), "custom field 41 has no boolean IsSet", id="no-is-set"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41, value=42)])), "custom field 41 has a Value that is neither text nor null", id="value-a-number"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41, value=True)])), "custom field 41 has a Value that is neither text nor null", id="value-true"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41, value=["x"])])), "custom field 41 has a Value that is neither text nor null", id="value-a-list"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41, IsHidden=None)])), "custom field 41 has an IsHidden that is neither true nor false", id="is-hidden-null"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41, IsHidden="true")])), "custom field 41 has an IsHidden that is neither true nor false", id="is-hidden-text"),
    pytest.param(envelope(client_record(CustomProperties=[custom_property(41, IsHidden=1)])), "custom field 41 has an IsHidden that is neither true nor false", id="is-hidden-one"),
]


@pytest.mark.parametrize("arguments", [SAVE_41, CLEAR_7])
@pytest.mark.parametrize("spec, detail", UNREADABLE_CLIENTS)
async def test_a_read_that_cannot_be_used_raises_a_shape_error_and_nothing_is_written(server, mock_gorelo, spec, detail, arguments):
    route_read(mock_gorelo, spec)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert text == UNREADABLE.format(detail=detail)
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


async def test_an_unusable_read_is_a_shape_error_that_is_not_write_unconfirmed(client_factory, mock_gorelo):
    # nothing was sent, so there is nothing to verify: the flag stays off (an unconfirmed write would say "may have been applied")
    route_read(mock_gorelo, envelope(client_record()))
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **SAVE_41)
    cause = caught.value.__cause__
    assert isinstance(cause, GoreloAPIError)
    assert (cause.kind, cause.write_unconfirmed, cause.status, cause.op_key) == ("shape", False, 200, "GET /v1/clients/{clientId}")
    assert "applied" not in str(caught.value) and "nothing was written" in str(caught.value)


def test_a_record_without_is_hidden_reads_as_not_hidden_and_a_boolean_is_taken_as_it_is():
    # IsHidden is optional (an older rendering has none, so absent means not hidden); when it is present it is a boolean,
    # and the Value of a hidden field is dropped whatever it is
    fields = clients_module._custom_fields_of(
        client_record(
            CustomProperties=[
                custom_property(1),
                custom_property(2, IsHidden=False),
                custom_property(3, value="LEAK", IsHidden=True),
                custom_property(4, is_set=False, value=None, IsHidden=True),
            ]
        )
    )
    assert [(identifier, field.hidden) for identifier, field in fields.items()] == [(1, False), (2, False), (3, True), (4, True)]
    assert fields[1].value == "x"
    assert fields[3].value is None and fields[3].is_set is True  # the out-of-contract text is dropped
    assert fields[4].is_set is False


async def test_a_client_with_no_custom_fields_has_an_empty_list_and_every_id_is_unknown(server, mock_gorelo):
    route_read(mock_gorelo, envelope(client_record(CustomProperties=[])))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == "custom_properties (item 1, id): custom field 41 is not a custom field of client 9101 (get_client lists them)"
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


UNKNOWN_ID = "custom field {id} is not a custom field of client 9101 (get_client lists them)"


@pytest.mark.parametrize(
    "arguments, text",
    [
        pytest.param(
            {"custom_properties": [{"id": 9000000000000, "value": "x"}]},
            "custom_properties (item 1, id): " + UNKNOWN_ID.format(id=9000000000000),
            id="saved",
        ),
        pytest.param(
            {"custom_properties": [{"id": 41, "value": "ok"}, {"id": 99, "value": "x"}]},
            "custom_properties (item 2, id): " + UNKNOWN_ID.format(id=99),
            id="second-saved",
        ),
        pytest.param({"clear_custom_property_ids": [777]}, "clear_custom_property_ids[0]: " + UNKNOWN_ID.format(id=777), id="cleared"),
        pytest.param(
            {"clear_custom_property_ids": [42, 777]}, "clear_custom_property_ids[1]: " + UNKNOWN_ID.format(id=777), id="second-cleared"
        ),
        pytest.param(
            {"custom_properties": [{"id": 98, "value": "x"}, {"id": 41, "value": "y"}, {"id": 97, "value": "z"}], "clear_custom_property_ids": [96, 42, 95]},
            "custom_properties (item 1, id): " + UNKNOWN_ID.format(id=98) + "; custom_properties (item 3, id): " + UNKNOWN_ID.format(id=97)
            + "; clear_custom_property_ids[0]: " + UNKNOWN_ID.format(id=96) + "; clear_custom_property_ids[2]: " + UNKNOWN_ID.format(id=95),
            id="every-unknown-id-in-one-message",
        ),
        pytest.param(
            {"name": "N", "status_id": 3, "custom_properties": [{"id": 98, "value": "x"}]},
            "custom_properties (item 1, id): " + UNKNOWN_ID.format(id=98),
            id="the-plain-fields-are-not-written-either",
        ),
    ],
)
async def test_an_id_the_client_does_not_have_is_refused_locally_before_anything_is_written(server, mock_gorelo, arguments, text):
    route_read(mock_gorelo, envelope(client_record(CustomProperties=BEFORE)))  # no PATCH route: a PATCH would fail the test
    assert await call_tool_error(server, "update_client", {"client_id": 9101, **arguments}) == text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


async def test_the_local_checks_come_before_the_read(server, mock_gorelo):
    # a bad id or a blank value is refused with no request at all, as before: the read is only for what passed them
    for arguments, fragment in (
        ({"custom_properties": [{"id": 0, "value": "x"}]}, "custom_properties (item 1, id): " + POSITIVE),
        ({"custom_properties": [{"id": 41, "value": " "}]}, "custom_properties (item 1, value): must be text"),
        ({"clear_custom_property_ids": [41], "custom_properties": [{"id": 41, "value": "x"}]}, "also in custom_properties"),
    ):
        assert fragment in await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert mock_gorelo.requests == []


# -- the errors for an update that was sent and answered with success: what each one says ---------------------------------
#
# Three things can be wrong after a 2xx PATCH: the read of the client after it shows other custom fields changed or the
# sent ones not as sent; the answer to the PATCH cannot be used as the client record; the read after it fails or cannot be
# used. The read after runs whatever the PATCH answer looks like. When it fails or cannot be used, the error lists what
# every custom field held before (the first read), because nothing else holds those values any more if the update was
# applied as a replace.

CLOSING = (
    "Gorelo answered with success; the update may have been applied, so verify it with a read before repeating it "
    "(get_client(client_id=9101))"
)
ASK_FIRST = "ask before putting anything back: another user or an automation may have made the change. "
ONE_CALL_HEAD = (
    "To put the fields back, make ONE update_client call that lists every field to put back together with the values "
    "you meant to set in this call (a call for one field alone could wipe the others again): "
    "update_client(client_id=9101, {arguments})"
)
ONE_CALL_TAIL = ", to which you add the custom_properties and clear_custom_property_ids you meant to send in this call. "
KEEP_ONLY_WHAT_IS_SET = " (in clear_custom_property_ids keep only the fields that hold a value now)"
EMPTY_NOTE = "Custom field(s) {ids} were set to an empty value, which this tool cannot send: {fix} in the Gorelo app. "
REQUIRED_NOTE = "If Gorelo refuses to clear one of the unset fields (a required field), fix that one in the Gorelo app. "
ALSO = "The read after the update also does not confirm the fields that were sent ({problems}). "
ANSWER_ALSO = "The answer to the update also cannot be used as the client record: {detail}. "


def advice(set_before, unset_before, empty_before, *, from_the_first_read, hidden_before=()):
    """What follows the order to ask first: the ONE call (previous values filled in) and the notes for the Gorelo app.
    `set_before` is [(id, previous text)], `unset_before`, `empty_before` and `hidden_before` (the fields that held a value
    Gorelo hides from the API) are lists of ids; `from_the_first_read` is true when it is not known which of those fields
    changed (the read after the update failed)."""
    arguments = []
    if set_before:
        entries = ", ".join('{"id": %d, "value": %s}' % (identifier, json.dumps(text)) for identifier, text in set_before)
        arguments.append(f"custom_properties=[{entries}]")
    if unset_before:
        arguments.append("clear_custom_property_ids=[" + ", ".join(str(identifier) for identifier in unset_before) + "]")
    text = ""
    if arguments:
        keep = KEEP_ONLY_WHAT_IS_SET if from_the_first_read and unset_before else ""
        text += ONE_CALL_HEAD.format(arguments=", ".join(arguments)) + keep + ONE_CALL_TAIL
    if empty_before:
        text += EMPTY_NOTE.format(
            ids=", ".join(str(identifier) for identifier in empty_before),
            fix="if they differ, fix them" if from_the_first_read else "fix them",
        )
    if hidden_before:
        text += HIDDEN_RESTORE_NOTE.format(
            ids=", ".join(str(identifier) for identifier in hidden_before),
            fix="if they differ, fix them" if from_the_first_read else "fix them",
        )
    if unset_before:
        text += REQUIRED_NOTE
    return text


COLLATERAL = (
    "Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{{clientId}}: the update was sent, but a "
    "read of the client after it does not show custom fields that were not in this call as they were before it "
    "({shown}). Tell the user at once, and " + ASK_FIRST + "{restore}{also}" + CLOSING
)
UNCHECKED = (
    "Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{{clientId}}: the update was sent, but the "
    "custom fields cannot be checked: {why}. {answer}Before the update this tool read the client's custom fields: "
    "{states}. Compare that list with get_client(client_id=9101). {restore}" + CLOSING
)
IF_CHANGED = "If a custom field that was not in this call has changed, tell the user at once, and " + ASK_FIRST
BEFORE_STATES = (  # BEFORE, as the error lists it
    f'custom field 41 ("Region") was unset; custom field 42 ("{OWNER}") was set to "Alpha"; '
    f'custom field 43 ("{SEATS}") was unset; custom field 44 ("{NOTES}") was set to "Keep me"'
)


def unchecked(
    why,
    *,
    set_before=(),
    unset_before=(),
    empty_before=(),
    answer=None,
    unsent=True,
    states=BEFORE_STATES,
    hidden_before=(),
    unseen=None,
):
    """The whole text for a read after the update that failed or cannot be used, by default for the client of BEFORE.
    `unsent` is false when every custom field of the client was in the call (nothing else to put back). `unseen` is the
    ids that the hidden-field note names: the note comes before the restore, and is written whether or not unsent is true."""
    restore = ""
    if unsent:
        restore = IF_CHANGED + advice(
            set_before, unset_before, empty_before, from_the_first_read=True, hidden_before=hidden_before
        )
    if unseen:
        restore = HIDDEN_NOTE.format(ids=unseen) + restore
    return UNCHECKED.format(
        why=why,
        answer=ANSWER_ALSO.format(detail=answer) if answer else "",
        states=states,
        restore=restore,
    )


def collateral(shown, *, set_before=(), unset_before=(), empty_before=(), also=None, answer=None):
    """The whole text for fields that changed without being sent. `also` is what the read after the update says is wrong
    with the fields that were sent, `answer` what is wrong with the answer to the update."""
    after_the_advice = (ALSO.format(problems=also) if also else "") + (ANSWER_ALSO.format(detail=answer) if answer else "")
    restore = advice(set_before, unset_before, empty_before, from_the_first_read=False)
    return COLLATERAL.format(shown=shown, restore=restore, also=after_the_advice)


SECOND_READ_FAILS = [
    pytest.param(
        error_envelope(404, [("070404", "Client not found.")]), "the read of the client after it answered HTTP 404", id="not-found"
    ),
    pytest.param(
        error_envelope(500, [("070101", "Something broke.")]), "the read of the client after it answered HTTP 500", id="server-error"
    ),
    pytest.param(
        error_envelope(403, [("080203", "API key does not have 'Clients' scope")]),
        "the read of the client after it answered HTTP 403",
        id="scope",
    ),
    pytest.param(
        error_envelope(200, [("070101", "Odd.")]), "the read of the client after it reported a failure", id="a-failure-in-a-success-status"
    ),
    pytest.param(httpx.ReadTimeout("slow"), "the read of the client after it timed out", id="timeout"),
    pytest.param(httpx.ConnectError("down"), "the connection failed during the read of the client after it", id="connection"),
    pytest.param(envelope(None), "the read of the client after it returned an answer that cannot be used", id="success-without-data"),
]
# the calls, each with the fields of BEFORE that it leaves out, as the error puts them in its one call
SEND_42_AND_CLEAR_43 = {
    "custom_properties": [{"id": 42, "value": "SECRET-VALUE-2"}],
    "clear_custom_property_ids": [43],
}
SEND_EVERY_FIELD = {
    "custom_properties": [{"id": 41, "value": "SECRET-VALUE-3"}, {"id": 42, "value": "SECRET-VALUE-4"}],
    "clear_custom_property_ids": [43, 44],
}
UNCHECKED_CALLS = [
    pytest.param(SAVE_41, {"set_before": [(42, "Alpha"), (44, "Keep me")], "unset_before": [43]}, id="one-field-sent"),
    pytest.param(
        SEND_42_AND_CLEAR_43, {"set_before": [(44, "Keep me")], "unset_before": [41]}, id="a-saved-and-a-cleared-field-sent"
    ),
    pytest.param(SEND_EVERY_FIELD, {"unsent": False}, id="every-field-sent-so-nothing-else-to-put-back"),
]


@pytest.mark.parametrize("arguments, expected", UNCHECKED_CALLS)
@pytest.mark.parametrize("spec, why", SECOND_READ_FAILS)
async def test_a_read_after_the_write_that_fails_lists_what_every_custom_field_held_before(
    server, mock_gorelo, spec, why, arguments, expected
):
    # a read whose connection is refused is sent once more (1.4.2); the PATCH is still sent once and never repeated
    second_reads = 2 if isinstance(spec, httpx.ConnectError) else 1
    route_update(mock_gorelo, arguments, envelope({"Id": 9101}), prior=BEFORE, second=spec, second_reads=second_reads)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert text == unchecked(why, **expected)
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"] + ["GET"] * second_reads
    assert "SECRET-VALUE" not in text and "The update was applied" not in text  # what the caller sent is never echoed


@pytest.mark.parametrize("arguments, expected", UNCHECKED_CALLS[:2])
@pytest.mark.parametrize("spec, detail", UNREADABLE_CLIENTS)
async def test_a_read_after_the_write_that_cannot_be_used_lists_what_every_custom_field_held_before(
    server, mock_gorelo, spec, detail, arguments, expected
):
    # the same shapes that make the read before the write unusable (see above); here the update was already sent
    route_update(mock_gorelo, arguments, envelope({"Id": 9101}), prior=BEFORE, second=spec)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert text == unchecked(f"the read of the client after it cannot be used: {detail}", **expected)
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


async def test_the_list_of_what_the_fields_held_covers_every_field_in_the_order_of_the_first_read(server, mock_gorelo):
    prior = [
        custom_property(7, value="seven", Name=None),
        custom_property(5, is_set=False, value="a default", Name="Five"),
        custom_property(9, value="", Name="Nine"),
        custom_property(6, value='say "hi"  twice\t', Name='Six "6"'),
    ]
    arguments = {"custom_properties": [{"id": 7, "value": "SECRET-VALUE"}]}
    route_update(mock_gorelo, arguments, envelope({"Id": 9101}), prior=prior, second=httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    states = (
        'custom field 7 was set to "seven"; custom field 5 ("Five") was unset; custom field 9 ("Nine") was set to an '
        'empty value; custom field 6 ("Six \\"6\\"") was set to "say \\"hi\\" \\u0020twice\\t"'
    )
    assert f"read the client's custom fields: {states}. Compare that list with get_client(client_id=9101). " in text
    # the fields that were not in the call, with the one call built from the first read (field 9 holds nothing to send)
    assert (
        'update_client(client_id=9101, custom_properties=[{"id": 6, "value": "say \\"hi\\" \\u0020twice\\t"}], '
        "clear_custom_property_ids=[5])" + KEEP_ONLY_WHAT_IS_SET + ONE_CALL_TAIL
    ) in text
    assert "Custom field(s) 9 were set to an empty value, which this tool cannot send: if they differ, fix them" in text
    assert "SECRET-VALUE" not in text


@pytest.mark.parametrize(
    "arguments",
    [pytest.param(SAVE_41, id="a-saved-field"), pytest.param({"clear_custom_property_ids": [41]}, id="a-cleared-field")],
)
async def test_a_field_of_the_call_is_listed_with_what_it_held_but_never_put_in_the_call_to_restore(server, mock_gorelo, arguments):
    # the sent field is in the list (the model compares it too) and is not among the fields to put back: the call that
    # the model makes adds what it meant to set for it
    prior = [custom_property(41, value="before", Name="Region"), custom_property(42, value="Alpha", Name=OWNER)]
    route_update(mock_gorelo, arguments, envelope({"Id": 9101}), prior=prior, second=httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert 'custom field 41 ("Region") was set to "before"' in text
    assert 'custom_properties=[{"id": 42, "value": "Alpha"}])' in text and '"id": 41' not in text


async def test_unset_fields_alone_make_a_call_with_only_clear_custom_property_ids(server, mock_gorelo):
    prior = [custom_property(41, value="before", Name="Region"), custom_property(43, is_set=False, value="dflt", Name=SEATS)]
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, second=httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == unchecked(
        "the read of the client after it timed out",
        states=f'custom field 41 ("Region") was set to "before"; custom field 43 ("{SEATS}") was unset',
        unset_before=[43],
    )
    assert "update_client(client_id=9101, clear_custom_property_ids=[43])" + KEEP_ONLY_WHAT_IS_SET in text


async def test_a_field_with_an_empty_value_alone_leaves_no_call_to_offer_only_the_note_for_the_gorelo_app(server, mock_gorelo):
    prior = [custom_property(41, value="before", Name="Region"), custom_property(45, value="", Name="Blank one")]
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, second=httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == unchecked(
        "the read of the client after it timed out",
        states='custom field 41 ("Region") was set to "before"; custom field 45 ("Blank one") was set to an empty value',
        empty_before=[45],
    )
    assert "update_client(client_id=9101," not in text


async def test_the_unchecked_error_is_a_collateral_change_error_whose_log_text_holds_no_value(client_factory, mock_gorelo):
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=BEFORE, second=error_envelope(500, [("070101", "Something broke.")]))
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **SAVE_41)
    error = caught.value.__cause__
    assert isinstance(error, clients_module.CollateralChangeError) and isinstance(error, GoreloAPIError)
    assert (error.kind, error.write_unconfirmed, error.status, error.op_key) == ("shape", True, 200, "PATCH /v1/clients/{clientId}")
    assert error.notifications == [] and error.trace_id is None
    assert "Alpha" in str(error) and "Keep me" in str(error)  # the model needs what the fields held ...
    assert error.log_summary == (  # ... the log gets the operation, the client and the field ids
        "PATCH /v1/clients/{clientId} on client 9101: the custom fields could not be checked after the update; "
        "previous states of custom field(s) 41, 42, 43, 44 withheld from the log"
    )
    for held in ("Alpha", "Keep me", OWNER, NOTES, SEATS, "Region", "SECRET-VALUE"):
        assert held not in error.log_summary
    read = error.__cause__  # the failure of the read after the update, for whoever debugs it
    assert isinstance(read, GoreloAPIError) and (read.status, read.op_key) == (500, "GET /v1/clients/{clientId}")


async def test_the_unchecked_error_of_a_read_that_cannot_be_used_has_no_cause_but_still_a_log_text(client_factory, mock_gorelo):
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=BEFORE, second=envelope(client_record()))
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **SAVE_41)
    error = caught.value.__cause__
    assert isinstance(error, clients_module.CollateralChangeError) and error.__cause__ is None
    assert "the read of the client after it cannot be used: the client record has no CustomProperties" in str(error)
    assert error.log_summary.endswith("previous states of custom field(s) 41, 42, 43, 44 withheld from the log")


# -- a copy of an error that holds what custom fields held is the same error ---------------------------------------------------
#
# GoreloAPIError.__reduce__ rebuilds a plain GoreloAPIError, so a copy or a pickle of the alarm would keep the message (with
# the previous values) and lose log_summary: the log filter would then print the copy with its traceback. The alarm has a
# __reduce__ of its own that keeps the class and everything it carries.

COPIES = [
    pytest.param(copy.copy, id="copy"),
    pytest.param(copy.deepcopy, id="deepcopy"),
    *[
        pytest.param(lambda error, protocol=protocol: pickle.loads(pickle.dumps(error, protocol=protocol)), id=f"pickle-{protocol}")
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1)
    ],
]
LICENCE_KEY = "LICENCE-KEY-7f3a"


def errors_that_hold_previous_values():
    """Both errors that list what custom fields held, built the way update_client builds them."""
    held = clients_module._CustomField("Licence", True, LICENCE_KEY)
    changed = clients_module._collateral_error([(42, held, "now reads unset")], ["a problem"], 9101, "an answer problem")
    unchecked_ = clients_module._unchecked_error({42: held}, "the read of the client after it timed out", [41], None, 9101)
    failure = GoreloAPIError(
        "PATCH /v1/clients/{clientId}: HTTP 500: boom", status=500, op_key="PATCH /v1/clients/{clientId}", kind="http",
        notifications=[{"code": "070101", "message": "boom", "property": "Name"}], trace_id="00-trace", write_unconfirmed=True,
    )
    not_confirmed_ = clients_module._unconfirmed_patch_error({42: held}, failure, [41], 9101)
    return {"changed": changed, "unchecked": unchecked_, "not-confirmed": not_confirmed_}


@pytest.mark.parametrize("which", ["changed", "unchecked", "not-confirmed"])
@pytest.mark.parametrize("make_copy", COPIES)
def test_a_copy_of_an_error_that_holds_previous_values_keeps_its_class_its_log_text_and_everything_else(make_copy, which):
    error = errors_that_hold_previous_values()[which]
    assert LICENCE_KEY in str(error) and LICENCE_KEY not in error.log_summary
    error.trace_id = "00-trace"  # whatever is set after the construction travels too
    error.notifications.append({"code": "070101", "message": "m", "property": "p"})
    duplicate = make_copy(error)
    assert duplicate is not error and type(duplicate) is clients_module.CollateralChangeError
    assert duplicate.log_summary == error.log_summary and LICENCE_KEY not in duplicate.log_summary
    assert (str(duplicate), duplicate.message, duplicate.args) == (str(error), error.message, error.args)
    assert (duplicate.kind, duplicate.status, duplicate.op_key, duplicate.write_unconfirmed) == (
        "shape", {"changed": 200, "unchecked": 200, "not-confirmed": 500}[which], "PATCH /v1/clients/{clientId}", True
    )
    assert duplicate.trace_id == "00-trace" and duplicate.notifications == error.notifications
    assert duplicate.__dict__ == error.__dict__


@pytest.mark.parametrize("make_copy", COPIES)
def test_a_copy_of_a_plain_gorelo_error_is_still_a_plain_gorelo_error(make_copy):
    # the base class keeps its own __reduce__; the alarm's must not leak into it
    plain = GoreloAPIError("PATCH /v1/clients/{clientId}: boom", status=500, op_key="PATCH /v1/clients/{clientId}", kind="http")
    duplicate = make_copy(plain)
    assert type(duplicate) is GoreloAPIError and not hasattr(duplicate, "log_summary")
    assert (duplicate.message, duplicate.status, duplicate.kind) == (plain.message, 500, "http")


@pytest.mark.parametrize(
    "kind, status, why",
    [
        ("rate_limit", 429, "the read of the client after it was rate limited (HTTP 429)"),
        ("envelope", 200, "the read of the client after it reported a failure"),
        ("http", 502, "the read of the client after it answered HTTP 502"),
        ("http", None, "the read of the client after it failed"),
        ("spec", None, "the read of the client after it failed"),
        ("timeout", None, "the read of the client after it timed out"),
        ("transport", None, "the connection failed during the read of the client after it"),
        ("shape", 200, "the read of the client after it returned an answer that cannot be used"),
    ],
)
def test_the_failure_of_the_read_after_is_worded_without_anything_from_its_answer(kind, status, why):
    err = GoreloAPIError("SECRET-VALUE came back in the body", status=status, op_key="GET /v1/clients/{clientId}", kind=kind)
    assert clients_module._read_failure(err) == why


# -- the PATCH ends in a timeout, a connection error or a 5xx: Gorelo may have applied the update ---------------------------
#
# The failure says nothing about the custom fields, but the tool holds what every one of them held before (the first read),
# and under an update applied as a replace those values would be lost for good. So the error keeps the standard meaning (it
# may or may not have been applied: verify it with a read before repeating it) and lists them, like the error for a second
# read that fails. A 4xx refusal and a failure envelope are Gorelo saying that nothing was applied: they stay as they are.

TRACE_OF_AN_ENVELOPE = f" [trace {TEST_TRACE_ID}]"
NOT_CONFIRMED = (
    "Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{{clientId}}: the update was sent, but "
    "Gorelo did not confirm it: {why}. Before the update this tool read the client's custom fields: {states}. "
    "Compare that list with get_client(client_id=9101). {restore}"
    "Gorelo did not confirm the update; it may or may not have been applied, so verify it with a read before repeating "
    "it (get_client(client_id=9101)){trace}"
)


def not_confirmed(
    why,
    *,
    trace="",
    set_before=(),
    unset_before=(),
    empty_before=(),
    unsent=True,
    states=BEFORE_STATES,
    hidden_before=(),
    unseen=None,
):
    """The whole text for a PATCH that ended in a failure Gorelo did not settle, for the client of BEFORE by default.
    `unseen` is the ids that the hidden-field note names (see unchecked)."""
    restore = ""
    if unsent:
        restore = IF_CHANGED + advice(
            set_before, unset_before, empty_before, from_the_first_read=True, hidden_before=hidden_before
        )
    if unseen:
        restore = HIDDEN_NOTE.format(ids=unseen) + restore
    return NOT_CONFIRMED.format(why=why, states=states, restore=restore, trace=trace)


PATCH_FAILURES = [
    pytest.param(httpx.ReadTimeout("slow"), "the request timed out", "", id="timeout"),
    pytest.param(httpx.ReadError("down"), "the connection failed", "", id="connection-error"),  # made, then lost
    pytest.param(
        error_envelope(500, [("070101", "Something broke.")]),
        "Gorelo answered HTTP 500 (code 070101): Something broke",
        TRACE_OF_AN_ENVELOPE,
        id="500-with-a-note",
    ),
    pytest.param(error_envelope(503, []), "Gorelo answered HTTP 503", TRACE_OF_AN_ENVELOPE, id="503-without-notes"),
    pytest.param(
        error_envelope(500, [("070101", "One."), ("070102", "Two."), ("070101", "Three."), ("070103", "Four.")]),
        "Gorelo answered HTTP 500 (code 070101/070102/070103): One.; Two.; Three.; and 1 more",
        TRACE_OF_AN_ENVELOPE,
        id="500-with-four-notes",
    ),
    pytest.param(
        httpx.Response(502, content=b"<html>bad gateway</html>", headers={"content-type": "text/html"}),
        "unexpected response shape; refusing to guess (HTTP 502, a body that is not JSON, content-type text/html, 24 bytes)",
        "",
        id="502-page",
    ),
    pytest.param(
        httpx.Response(504, content=b""),
        "unexpected response shape; refusing to guess (HTTP 504, an empty body, content-type no content-type, 0 bytes)",
        "",
        id="504-empty-body",
    ),
]


@pytest.mark.parametrize("arguments, expected", UNCHECKED_CALLS)
@pytest.mark.parametrize("spec, why, trace_text", PATCH_FAILURES)
async def test_a_patch_that_ends_without_an_answer_lists_what_every_custom_field_held_before(
    server, mock_gorelo, spec, why, trace_text, arguments, expected
):
    route_update(mock_gorelo, arguments, spec, prior=BEFORE)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert text == not_confirmed(why, trace=trace_text, **expected)
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]  # sent once, never repeated, no read after it
    assert "SECRET-VALUE" not in text  # what the caller sent is never echoed
    assert "may or may not have been applied" in text and text.count("verify it with a read before repeating it") == 1


async def test_a_patch_whose_connection_was_never_made_is_a_plain_refusal_not_a_collateral_change_warning(server, mock_gorelo):
    # httpx.ConnectError: nothing reached Gorelo, so nothing may have changed and there is nothing to put back
    arguments = {"custom_properties": [{"id": 41, "value": "SECRET-VALUE"}]}
    route_update(mock_gorelo, arguments, httpx.ConnectError("down"), prior=BEFORE)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert text == (
        "Gorelo could not be reached for update_client (the connection was never established). "
        "Nothing was sent, so repeating it is safe."
    )
    assert "SECRET-VALUE" not in text and "may or may not have been applied" not in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_a_patch_that_ends_in_a_5xx_keeps_the_labels_of_gorelos_notifications(server, mock_gorelo):
    arguments = {"custom_properties": [{"id": 41, "value": "SECRET-VALUE"}], "clear_custom_property_ids": [44]}
    note = "Custom field 'Notes' is required."
    spec = error_envelope(500, [("070101", note, "CustomProperties[1].Value"), ("070102", "Other.", "Name")])
    route_update(mock_gorelo, arguments, spec, prior=BEFORE)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    label = "clear_custom_property_ids (item 1, custom field 44, Value; Gorelo: CustomProperties 1 Value)"
    assert f"Gorelo did not confirm it: Gorelo answered HTTP 500 (code 070101/070102): {label}: {note}; Name: Other. " in text
    assert text.endswith(TRACE_OF_AN_ENVELOPE)


async def test_the_unconfirmed_patch_error_is_a_collateral_change_error_that_keeps_what_the_failure_carried(
    client_factory, mock_gorelo
):
    notes = [("070101", "Bad value.", "CustomProperties[1].Value"), ("070102", "Other.", "Name")]
    route_update(mock_gorelo, TWO_AND_TWO, error_envelope(500, notes))
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, name="N", **TWO_AND_TWO)
    error = caught.value.__cause__
    assert isinstance(error, clients_module.CollateralChangeError) and isinstance(error, GoreloAPIError)
    assert (error.kind, error.write_unconfirmed, error.status, error.op_key, error.trace_id) == (
        "shape", True, 500, "PATCH /v1/clients/{clientId}", TEST_TRACE_ID
    )
    assert [(n["code"], n["message"]) for n in error.notifications] == [("070101", "Bad value."), ("070102", "Other.")]
    assert [n["property"] for n in error.notifications] == [
        "custom_properties (item 2, custom field 9, Value; Gorelo: CustomProperties 1 Value)",
        "Name",
    ]
    original = error.__cause__  # the failure itself, as the client raised it
    assert isinstance(original, GoreloAPIError) and not isinstance(original, clients_module.CollateralChangeError)
    assert (original.kind, original.status, original.write_unconfirmed) == ("http", 500, True)
    assert [n["property"] for n in original.notifications] == ["CustomProperties[1].Value", "Name"]
    assert error.log_summary == (  # the kind of failure and the field ids, nothing Gorelo said
        "PATCH /v1/clients/{clientId} on client 9101: the update was not confirmed (HTTP 500); "
        "previous states of custom field(s) 5, 9, 7, 8 withheld from the log"
    )
    assert "Bad value" not in error.log_summary and "SECRET-VALUE" not in error.log_summary


@pytest.mark.parametrize(
    "spec, how, cause_kind",
    [
        pytest.param(httpx.ReadTimeout("slow"), "timeout", "timeout", id="timeout"),
        pytest.param(httpx.ReadError("down"), "connection error", "transport", id="connection-error"),
        pytest.param(httpx.Response(502, content=b"<html>x</html>"), "HTTP 502", "shape", id="502-page"),
    ],
)
async def test_the_unconfirmed_patch_error_without_notifications_has_a_log_text_of_the_kind_only(
    client_factory, mock_gorelo, spec, how, cause_kind
):
    route_update(mock_gorelo, SAVE_41, spec, prior=BEFORE)
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **SAVE_41)
    error = caught.value.__cause__
    assert isinstance(error, clients_module.CollateralChangeError) and error.write_unconfirmed is True
    assert error.notifications == [] and error.trace_id is None and error.__cause__.kind == cause_kind
    assert error.status == (None if cause_kind != "shape" else 502)
    assert error.log_summary == (
        f"PATCH /v1/clients/{{clientId}} on client 9101: the update was not confirmed ({how}); "
        "previous states of custom field(s) 41, 42, 43, 44 withheld from the log"
    )


@pytest.mark.parametrize("status", [200, 400, 404, 409, 422])
async def test_a_refusal_stays_the_standard_text_and_lists_nothing(server, mock_gorelo, status):
    # a 4xx and a failure envelope in a success status are Gorelo saying that nothing was applied
    text = await rejected(server, mock_gorelo, SAVE_41, ("CustomProperties[0].Value", "Bad."), status=status)
    assert text == trace(
        f"Gorelo rejected update_client (HTTP {status}, code 070101): "
        "custom_properties (item 1, custom field 41, Value; Gorelo: CustomProperties 0 Value): Bad."
    )
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_a_refusal_is_not_a_collateral_change_error(client_factory, mock_gorelo):
    route_update(mock_gorelo, SAVE_41, error_envelope(400, [("070101", "Bad.")]))
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **SAVE_41)
    assert type(caught.value.__cause__) is GoreloAPIError and not hasattr(caught.value.__cause__, "log_summary")


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param(httpx.ReadTimeout("slow"), id="timeout"),
        pytest.param(error_envelope(500, [("070101", "Something broke.")]), id="500"),
        pytest.param(httpx.Response(502, content=b"<html>x</html>"), id="502-page"),
    ],
)
async def test_a_plain_update_that_ends_without_an_answer_keeps_the_standard_text_and_reads_nothing(server, mock_gorelo, spec):
    mock_gorelo.on("PATCH", CLIENT_9101, spec)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "name": "N"})
    assert "Before the update this tool read" not in text and "Verify with a read before retrying" in text
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]


# -- an answer to the PATCH that cannot be used is one more problem in the text, not a stop ------------------------------------

EMPTY_BODY = "unexpected response shape; refusing to guess (an empty body, content-type no content-type, 0 bytes)"
NOT_AN_OBJECT = "expected Data to be a non-empty object but got {found}"
PATCH_ANSWERS = [  # what the PATCH answers with a 2xx status, and what update_client says is wrong with it
    pytest.param(envelope(None), NOT_AN_OBJECT.format(found="null"), id="data-null"),
    pytest.param(envelope({}), NOT_AN_OBJECT.format(found="an empty object"), id="data-an-empty-object"),
    pytest.param(envelope([]), NOT_AN_OBJECT.format(found="an empty list"), id="data-an-empty-list"),
    pytest.param(envelope([{"Id": 9101}]), NOT_AN_OBJECT.format(found="a list of 1 item"), id="data-a-list"),
    pytest.param(envelope("ok"), NOT_AN_OBJECT.format(found="a string"), id="data-a-string"),
    pytest.param(envelope(True), NOT_AN_OBJECT.format(found="a boolean"), id="data-a-boolean"),
    pytest.param(envelope(7), NOT_AN_OBJECT.format(found="a number"), id="data-a-number"),
    pytest.param(httpx.Response(200, content=b""), EMPTY_BODY, id="an-empty-body"),
    pytest.param(httpx.Response(204), EMPTY_BODY, id="no-content"),
    pytest.param(
        httpx.Response(200, content=b"<html>bad</html>", headers={"content-type": "text/html"}),
        "unexpected response shape; refusing to guess (a body that is not JSON, content-type text/html, 16 bytes)",
        id="a-page",
    ),
    pytest.param(
        httpx.Response(200, json=[1, 2]),
        "unexpected response shape; refusing to guess (JSON a list instead of an envelope, content-type application/json)",
        id="a-bare-list",
    ),
    pytest.param(
        httpx.Response(200, json={"title": "Odd"}),
        "unexpected response shape; refusing to guess (a JSON object without a boolean IsSuccess, content-type "
        "application/json) [title: Odd]",
        id="an-object-without-is-success",
    ),
]
ANSWER_ONLY = (
    "Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{{clientId}}: the update was sent, and a "
    "read of the client after it shows no problem with the custom fields, but the answer to the update cannot be used as "
    "the client record: {detail}. " + CLOSING
)
PROBLEMS_ONLY = (
    "Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{{clientId}}: the update was sent, but a "
    "read of the client after it does not confirm the custom fields that were sent ({problems}). {also}" + CLOSING
)
NOT_SET_41 = "IsSet is not true for custom field(s) 41, which were sent with a value"
FEW_ANSWERS = [PATCH_ANSWERS[0], PATCH_ANSWERS[7]]  # one Data that is not an object, one body with no envelope


@pytest.mark.parametrize("spec, detail", PATCH_ANSWERS)
async def test_an_answer_that_cannot_be_used_is_the_only_problem_when_the_second_read_is_fine(server, mock_gorelo, spec, detail):
    route_update(mock_gorelo, SAVE_41, spec, prior=BEFORE, after=answer_after(SAVED_41))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == ANSWER_ONLY.format(detail=detail)
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]  # the second read ran: the answer is no stop
    assert "SECRET-VALUE" not in text and "The update was applied" not in text


@pytest.mark.parametrize("spec, detail", FEW_ANSWERS)
async def test_an_answer_that_cannot_be_used_comes_after_the_problems_with_the_sent_fields(server, mock_gorelo, spec, detail):
    route_update(mock_gorelo, SAVE_41, spec, prior=BEFORE, after=answer_after({}))  # 41 reads unset
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == PROBLEMS_ONLY.format(problems=NOT_SET_41, also=ANSWER_ALSO.format(detail=detail))
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


@pytest.mark.parametrize("spec, detail", PATCH_ANSWERS)
async def test_an_answer_that_cannot_be_used_does_not_hide_a_wipe_the_second_read_shows(server, mock_gorelo, spec, detail):
    # the case this exists for: the update was applied as a replace and its answer says nothing; the first read holds
    # the values that are gone, so they are in the alarm
    wiped = answer_after({**SAVED_41, 42: {"IsSet": False, "Value": None}, 44: {"IsSet": False, "Value": None}})
    route_update(mock_gorelo, SAVE_41, spec, prior=BEFORE, after=wiped)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    shown = f'{WIPED_42}; custom field 44 ("{NOTES}") was set to "Keep me", now reads unset'
    assert text == collateral(shown, set_before=[(42, "Alpha"), (44, "Keep me")], answer=detail)
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


@pytest.mark.parametrize("spec, detail", PATCH_ANSWERS)
async def test_an_answer_that_cannot_be_used_is_listed_in_the_error_when_the_second_read_fails_too(server, mock_gorelo, spec, detail):
    route_update(mock_gorelo, SAVE_41, spec, prior=BEFORE, second=error_envelope(500, [("070101", "Something broke.")]))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == unchecked(
        "the read of the client after it answered HTTP 500",
        set_before=[(42, "Alpha"), (44, "Keep me")],
        unset_before=[43],
        answer=detail,
    )
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


@pytest.mark.parametrize("spec, detail", FEW_ANSWERS)
async def test_an_answer_that_cannot_be_used_is_listed_in_the_error_when_the_second_read_cannot_be_used(server, mock_gorelo, spec, detail):
    route_update(mock_gorelo, SAVE_41, spec, prior=BEFORE, second=envelope(client_record()))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == unchecked(
        "the read of the client after it cannot be used: the client record has no CustomProperties",
        set_before=[(42, "Alpha"), (44, "Keep me")],
        unset_before=[43],
        answer=detail,
    )


async def test_an_answer_that_cannot_be_used_is_not_marked_when_there_is_nothing_to_withhold(client_factory, mock_gorelo):
    route_update(mock_gorelo, SAVE_41, envelope(None), prior=BEFORE, after=answer_after(SAVED_41))
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **SAVE_41)
    error = caught.value.__cause__
    assert isinstance(error, GoreloAPIError) and not isinstance(error, clients_module.CollateralChangeError)
    assert (error.kind, error.write_unconfirmed, error.status, error.op_key) == ("shape", True, 200, "PATCH /v1/clients/{clientId}")
    assert not hasattr(error, "log_summary")


@pytest.mark.parametrize(
    "data, expected",
    [
        ({"Id": 9101}, None),
        ({"Id": 9101, "CustomProperties": None}, None),
        (None, "expected Data to be a non-empty object but got null"),
        ({}, "expected Data to be a non-empty object but got an empty object"),
        ([], "expected Data to be a non-empty object but got an empty list"),
        (["x", "y"], "expected Data to be a non-empty object but got a list of 2 items"),
        ("SECRET-VALUE", "expected Data to be a non-empty object but got a string"),
        (b"bytes", "expected Data to be a non-empty object but got binary data"),
    ],
)
def test_a_patch_answer_can_be_used_when_it_is_a_non_empty_object_and_is_never_quoted_when_it_is_not(data, expected):
    assert clients_module._unusable_patch_answer(data) == expected


def shape_error(status, *, kind="shape", op=clients_module.UPDATE_OP, message="unexpected response shape; refusing to guess (an empty body)"):
    return GoreloAPIError(f"{op}: {message}", status=status, op_key=op, kind=kind, write_unconfirmed=True)


@pytest.mark.parametrize(
    "err, expected",
    [
        pytest.param(shape_error(200), "unexpected response shape; refusing to guess (an empty body)", id="200"),
        pytest.param(shape_error(204), "unexpected response shape; refusing to guess (an empty body)", id="204"),
        pytest.param(shape_error(299), "unexpected response shape; refusing to guess (an empty body)", id="299"),
        pytest.param(shape_error(199), None, id="below-2xx"),
        pytest.param(shape_error(300), None, id="3xx"),
        pytest.param(shape_error(502), None, id="a-gateway-page-is-no-2xx"),
        pytest.param(shape_error(None), None, id="no-status"),
        pytest.param(shape_error(200, kind="envelope"), None, id="a-failure-envelope-is-a-refusal"),
        pytest.param(shape_error(200, kind="http"), None, id="http"),
        pytest.param(shape_error(200, kind="timeout"), None, id="timeout"),
        pytest.param(shape_error(200, op="GET /v1/clients/{clientId}"), None, id="another-operation"),
        pytest.param(shape_error(200, message="x   y\n z"), "x y z", id="whitespace-is-squeezed-as-in-the-error"),
    ],
)
def test_only_a_2xx_answer_with_no_gorelo_envelope_in_it_counts_as_an_answer_that_cannot_be_read(err, expected):
    assert clients_module._unreadable_patch_answer(err) == expected


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param(httpx.Response(200, content=b""), id="an-empty-body"),
        pytest.param(httpx.Response(200, json=[1]), id="a-bare-list"),
    ],
)
async def test_a_plain_update_with_an_answer_that_cannot_be_read_stays_an_error_with_no_read(server, mock_gorelo, spec):
    # no custom field is written, so there is nothing to check: the update behaves as it did before custom fields
    mock_gorelo.on("PATCH", CLIENT_9101, spec)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "name": "N"})
    assert text.startswith("Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{clientId}: unexpected response shape")
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]


# (a) a saved field that was set before and still shows its previous value although a different text was sent

STILL = (
    "custom field(s) {ids} still show their previous value (if you wrote the same value another way, nothing is wrong; "
    "otherwise Gorelo ignored it)"
)
STILL_42 = STILL.format(ids="42")
SAVE_42 = {"custom_properties": [{"id": 42, "value": "Beta"}]}


def unconfirmed(detail):
    return UNCONFIRMED_TEXT.format(detail=detail)


@pytest.mark.parametrize(
    "arguments, changes, detail",
    [
        pytest.param(SAVE_42, {}, STILL_42, id="the-second-read-still-shows-the-previous-value"),
        pytest.param(SAVE_42, {42: {"Value": "Beta"}}, None, id="the-second-read-shows-the-new-text"),
        pytest.param(SAVE_42, {42: {"Value": "BETA"}}, None, id="the-second-read-shows-a-reformatted-text"),
        pytest.param(SAVE_42, {42: {"Value": "Alpha "}}, None, id="the-second-read-differs-from-the-previous-value-however-little"),
        pytest.param({"custom_properties": [{"id": 42, "value": "Alpha"}]}, {}, None, id="the-same-text-sent-again-is-no-change"),
        pytest.param({"custom_properties": [{"id": 43, "value": "Beta"}]}, {43: {"IsSet": True}}, None, id="a-field-that-was-unset-has-no-previous-value-to-keep"),
        pytest.param({"custom_properties": [{"id": 43, "value": "dflt"}]}, {43: {"IsSet": True}}, None, id="a-new-text-equal-to-the-default-is-fine"),
        pytest.param(
            {"custom_properties": [{"id": 42, "value": "Beta"}, {"id": 44, "value": "New"}]},
            {44: {"Value": "New"}},
            STILL_42,
            id="only-the-unchanged-one-is-named",
        ),
        pytest.param(
            {"custom_properties": [{"id": 42, "value": "Beta"}, {"id": 44, "value": "New"}]},
            {},
            STILL.format(ids="42, 44"),
            id="both-unchanged",
        ),
        pytest.param(
            SAVE_42,
            {42: {"IsSet": False}},
            "IsSet is not true for custom field(s) 42, which were sent with a value",
            id="not-set-is-reported-by-is-set-only",
        ),
        pytest.param(
            {"custom_properties": [{"id": 42, "value": "Beta"}], "clear_custom_property_ids": [44]},
            {},
            f"{STILL_42}; IsSet is not false for custom field(s) 44, which were sent to be cleared",
            id="with-the-other-problems-in-their-order",
        ),
    ],
)
async def test_a_saved_field_that_still_shows_its_previous_value_is_not_confirmed(server, mock_gorelo, arguments, changes, detail):
    answer = answer_after(changes)
    route_update(mock_gorelo, arguments, envelope({"Id": 9101}), prior=BEFORE, after=answer)  # the PATCH answer proves nothing
    if detail is None:
        assert await call_tool(server, "update_client", {"client_id": 9101, **arguments}) == answer
    else:
        text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
        assert text == unconfirmed(detail)
        assert "The update was applied" not in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


async def test_a_previous_value_that_was_empty_is_not_a_value_to_keep(server, mock_gorelo):
    # the field held an empty text; a read that still shows nothing is "no text value", not "the previous value"
    prior = [custom_property(42, value="", Name=OWNER)]
    after = client_record(CustomProperties=[custom_property(42, value="")])
    route_update(mock_gorelo, SAVE_42, envelope({"Id": 9101}), prior=prior, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_42})
    assert text == unconfirmed("custom field(s) 42 show no text value, although they were sent with one")


async def test_an_id_listed_twice_in_the_second_read_cannot_be_checked_whichever_row_is_right(server, mock_gorelo):
    rows = [custom_property(42), custom_property(42, is_set=False), *[r for r in BEFORE if r["Id"] != 42]]
    route_update(mock_gorelo, SAVE_42, envelope({"Id": 9101}), prior=BEFORE, after=client_record(CustomProperties=rows))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_42})
    assert text == unchecked(
        "the read of the client after it cannot be used: custom field 42 is listed more than once",
        set_before=[(44, "Keep me")],
        unset_before=[41, 43],
    )


# (b) a field that was not in the call must come back as the first read showed it

WIPED_42 = f'custom field 42 ("{OWNER}") was set to "Alpha", now reads unset'
SET_43 = f'custom field 43 ("{SEATS}") was unset, now reads set'
CHANGED_44 = f'custom field 44 ("{NOTES}") was set to "Keep me", now shows a different value'
GONE_44 = f'custom field 44 ("{NOTES}") was set to "Keep me", now missing from that read'

@pytest.mark.parametrize(
    "answer, shown, set_before, unset_before",
    [
        pytest.param(answer_after({**SAVED_41, 42: {"IsSet": False, "Value": None}}), WIPED_42, [(42, "Alpha")], [], id="a-set-field-was-wiped"),
        pytest.param(answer_after({**SAVED_41, 43: {"IsSet": True}}), SET_43, [], [43], id="an-unset-field-was-set"),
        pytest.param(answer_after({**SAVED_41, 44: {"Value": "Changed"}}), CHANGED_44, [(44, "Keep me")], [], id="a-value-changed"),
        pytest.param(
            answer_after({**SAVED_41, 43: {"Value": "other default"}}),
            f'custom field 43 ("{SEATS}") was unset, now shows a different value',
            [],
            [43],
            id="the-value-of-an-unset-field-changed",
        ),
        pytest.param(answer_after(SAVED_41, drop=(44,)), GONE_44, [(44, "Keep me")], [], id="a-field-is-missing"),
        pytest.param(
            answer_after({**SAVED_41, 42: {"IsSet": False, "Value": None}, 43: {"IsSet": True}}),
            f"{WIPED_42}; {SET_43}",
            [(42, "Alpha")],
            [43],
            id="two-fields-in-the-order-of-the-read",
        ),
    ],
)
async def test_a_field_that_was_not_in_the_call_and_changed_is_one_loud_error_with_how_to_restore_it(
    server, mock_gorelo, answer, shown, set_before, unset_before
):
    # the PATCH answer is the unchanged client: only the read after the write shows what happened
    route_update(mock_gorelo, SAVE_41, envelope(answer_after(SAVED_41)), prior=BEFORE, after=answer)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == collateral(shown, set_before=set_before, unset_before=unset_before)
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]
    assert "SECRET-VALUE" not in text  # the value the caller sent is never echoed
    assert "The update was applied" not in text and "may or may not have been applied" not in text


async def test_fields_the_second_read_adds_and_fields_that_come_back_unchanged_are_no_problem(server, mock_gorelo):
    answer = answer_after(SAVED_41, add=[custom_property(50, value="new field", Name="Added meanwhile")])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=BEFORE, after=answer)
    assert await call_tool(server, "update_client", {"client_id": 9101, **SAVE_41}) == answer


async def test_the_fields_that_were_sent_are_not_collateral_whatever_they_show(server, mock_gorelo):
    # 41 and 44 were sent (one saved, one cleared): only the checks of sent fields apply to them, not the unchanged rule
    arguments = {"custom_properties": [{"id": 41, "value": "Gold"}], "clear_custom_property_ids": [44]}
    after = answer_after({**SAVED_41, 44: {"IsSet": False, "Value": "dflt"}})
    route_update(mock_gorelo, arguments, envelope({"Id": 9101}), prior=BEFORE, after=after)
    assert await call_tool(server, "update_client", {"client_id": 9101, **arguments}) == after


async def test_collateral_comes_first_when_the_sent_fields_have_problems_too(server, mock_gorelo):
    after = answer_after({41: {"IsSet": False}, 42: {"IsSet": False, "Value": None}})  # 41 not set, 42 wiped
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=BEFORE, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    also = "IsSet is not true for custom field(s) 41, which were sent with a value"
    assert text == collateral(WIPED_42, set_before=[(42, "Alpha")], also=also)
    assert text.index("Tell the user at once") < text.index("also does not confirm")


async def test_a_second_read_that_lists_no_field_at_all_shows_every_field_not_sent_as_missing(server, mock_gorelo):
    route_update(mock_gorelo, SAVE_41, envelope(answer_after(SAVED_41)), prior=BEFORE, after=client_record(CustomProperties=[]))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    shown = (
        f'custom field 42 ("{OWNER}") was set to "Alpha", now missing from that read; '
        f'custom field 43 ("{SEATS}") was unset, now missing from that read; '
        f'custom field 44 ("{NOTES}") was set to "Keep me", now missing from that read'
    )
    assert text == collateral(
        shown, set_before=[(42, "Alpha"), (44, "Keep me")], unset_before=[43], also="no entry for custom field(s) 41"
    )


async def test_a_set_field_with_an_empty_previous_value_cannot_be_restored_by_this_tool(server, mock_gorelo):
    prior = [*BEFORE, custom_property(45, value="", Name="Blank one")]
    after = client_record(CustomProperties=[*answer_after(SAVED_41)["CustomProperties"], custom_property(45, is_set=False, value=None, Name="Blank one")])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    shown = 'custom field 45 ("Blank one") was set to an empty value, now reads unset'
    assert text == collateral(shown, empty_before=[45])  # nothing a call could put back: the Gorelo app it is
    assert "update_client(client_id=9101," not in text


async def test_an_empty_previous_value_is_left_out_of_the_one_restore_call_and_named_for_the_gorelo_app(server, mock_gorelo):
    prior = [*BEFORE, custom_property(45, value="", Name="Blank one")]
    rows = answer_after({**SAVED_41, 42: {"IsSet": False, "Value": None}})["CustomProperties"]
    after = client_record(CustomProperties=[*rows, custom_property(45, is_set=False, value=None, Name="Blank one")])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    shown = f'{WIPED_42}; custom field 45 ("Blank one") was set to an empty value, now reads unset'
    assert text == collateral(shown, set_before=[(42, "Alpha")], empty_before=[45])
    assert '"id": 45' not in text


async def test_a_field_without_a_name_is_listed_by_its_id_alone(server, mock_gorelo):
    prior = [custom_property(41, is_set=False, value=None), custom_property(42, value="Alpha", Name=None)]
    after = client_record(CustomProperties=[custom_property(41), custom_property(42, is_set=False, value=None, Name=None)])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == collateral('custom field 42 was set to "Alpha", now reads unset', set_before=[(42, "Alpha")])


@pytest.mark.parametrize(
    "previous, shown",
    [
        pytest.param("plain", '"plain"', id="plain"),
        pytest.param('say "hi"', '"say \\"hi\\""', id="quotes"),
        pytest.param("two\nlines\tand a tab", '"two\\nlines\\tand a tab"', id="newline-and-tab"),
        pytest.param("a  b", '"a \\u0020b"', id="two-spaces"),
        pytest.param("x     y", '"x \\u0020\\u0020\\u0020\\u0020y"', id="a-run-of-spaces"),
        pytest.param(" padded ", '" padded "', id="spaces-at-the-ends"),
        pytest.param("a\u00a0b", '"a\\u00a0b"', id="non-breaking-space"),
        pytest.param("\u00dcn\u00efc\u00f6d\u00e9 \u2713", '"\u00dcn\u00efc\u00f6d\u00e9 \u2713"', id="unicode"),
        pytest.param("back\\slash", '"back\\\\slash"', id="backslash"),
    ],
)
async def test_a_previous_value_is_shown_as_a_json_string_that_survives_the_error_text_unchanged(server, mock_gorelo, previous, shown):
    # GoreloAPIError squeezes whitespace; the value must still be restorable exactly, so it is written as a JSON string
    prior = [custom_property(41, is_set=False, value=None), custom_property(42, value=previous, Name=OWNER)]
    after = client_record(CustomProperties=[custom_property(41), custom_property(42, is_set=False, value=None, Name=OWNER)])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert f'custom field 42 ("{OWNER}") was set to {shown}, now reads unset' in text
    quoted = text.split("was set to ", 1)[1].split(", now reads unset", 1)[0]
    assert json.loads(quoted) == previous  # a JSON parser reads the shown text back as the exact previous value
    assert f'custom_properties=[{{"id": 42, "value": {shown}}}]' in text  # and the same text is in the restore call


async def test_the_one_restore_call_names_the_client_and_lists_every_field_to_put_back(server, mock_gorelo):
    after = answer_after({**SAVED_41, 42: {"IsSet": False, "Value": None}, 43: {"IsSet": True}, 44: {"Value": "x"}})
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=BEFORE, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text.count("update_client(client_id=9101,") == 1  # ONE call, never one per field
    call = text.split("update_client(client_id=9101,", 1)[1].split(")), to which", 1)[0]
    assert 'custom_properties=[{"id": 42, "value": "Alpha"}, {"id": 44, "value": "Keep me"}]' in call
    assert "clear_custom_property_ids=[43]" in call
    assert "ask before putting anything back: another user or an automation may have made the change" in text
    assert "together with the values you meant to set in this call" in text
    assert "may or may not have been applied" not in text  # it is known: the update was sent and answered with success


async def test_the_restore_call_in_the_text_passes_the_tools_own_validation_with_the_exact_previous_values(server, mock_gorelo):
    previous = 'say "hi"  twice\t\n'
    prior = [*BEFORE[:3], custom_property(44, value=previous, Name=NOTES)]
    rows = answer_after({**SAVED_41, 42: {"IsSet": False, "Value": None}, 43: {"IsSet": True}, 44: {"IsSet": False, "Value": None}})
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=rows)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    found = re.search(r"update_client\(client_id=9101, custom_properties=(\[.*\]), clear_custom_property_ids=(\[[0-9, ]*\])\)", text)
    assert found, text
    entries, cleared = json.loads(found.group(1)), json.loads(found.group(2))
    assert entries == [{"id": 42, "value": "Alpha"}, {"id": 44, "value": previous}] and cleared == [43]
    assert clients_module._custom_property_changes(entries, cleared) == ([(42, "Alpha"), (44, previous)], [43])


async def test_the_collateral_error_is_a_write_unconfirmed_shape_error_about_the_patch(client_factory, mock_gorelo):
    after = answer_after({**SAVED_41, 42: {"IsSet": False, "Value": None}, 43: {"IsSet": True}})
    route_update(mock_gorelo, SAVE_41, envelope(answer_after(SAVED_41)), prior=BEFORE, after=after)
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **SAVE_41)
    cause = caught.value.__cause__
    assert isinstance(cause, clients_module.CollateralChangeError) and isinstance(cause, GoreloAPIError)
    assert (cause.kind, cause.write_unconfirmed, cause.status, cause.op_key) == ("shape", True, 200, "PATCH /v1/clients/{clientId}")
    assert cause.notifications == [] and cause.trace_id is None
    assert str(caught.value).startswith("Gorelo returned an unexpected response for update_client: PATCH /v1/clients/{clientId}: ")
    # the text for the server log: the operation, the client and the field ids, and no value at all
    assert cause.log_summary == (
        "PATCH /v1/clients/{clientId} on client 9101: custom field(s) 42, 43 changed without being sent; "
        "previous values withheld from the log"
    )
    assert "Alpha" not in cause.log_summary and OWNER not in cause.log_summary


@pytest.mark.parametrize(
    "flow",
    ["collateral", "only-the-sent-fields", "cannot-be-checked", "only-the-answer", "answer-and-collateral", "answer-and-unchecked"],
)
async def test_every_error_after_a_sent_update_ends_with_the_same_sentence_and_never_says_it_was_applied(server, mock_gorelo, flow):
    wiped = answer_after({**SAVED_41, 42: {"IsSet": False, "Value": None}})
    if flow == "collateral":
        route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=BEFORE, after=wiped)
    elif flow == "only-the-sent-fields":
        route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=BEFORE, after=answer_after({}))
    elif flow == "cannot-be-checked":
        route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=BEFORE, second=httpx.ReadTimeout("slow"))
    elif flow == "only-the-answer":
        route_update(mock_gorelo, SAVE_41, envelope(None), prior=BEFORE, after=answer_after(SAVED_41))
    elif flow == "answer-and-collateral":
        route_update(mock_gorelo, SAVE_41, envelope(None), prior=BEFORE, after=wiped)
    else:
        route_update(mock_gorelo, SAVE_41, envelope(None), prior=BEFORE, second=httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text.endswith(CLOSING)
    assert text.count("verify it with a read before repeating it") == 1  # the house sentence is not added a second time
    assert "The update was applied" not in text and "may or may not have been applied" not in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


async def test_a_gorelo_error_of_the_write_is_still_relabelled_after_the_read(server, mock_gorelo):
    text = await rejected(server, mock_gorelo, {"custom_properties": [{"id": 41, "value": "x"}], "clear_custom_property_ids": [44]},
                          ("CustomProperties[1].Value", "Custom field 'Notes' is required."))
    assert text == trace(
        "Gorelo rejected update_client (HTTP 400, code 070101): clear_custom_property_ids (item 1, custom field 44, Value; "
        "Gorelo: CustomProperties 1 Value): Custom field 'Notes' is required."
    )


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param(error_envelope(400, [("070101", "Bad.")]), id="rejected"),
        pytest.param(error_envelope(500, [("070101", "Boom.")]), id="server-error"),
        pytest.param(httpx.ReadTimeout("slow"), id="timeout"),
        pytest.param(httpx.ConnectError("down"), id="connection"),
        pytest.param(httpx.Response(502, content=b"<html>bad gateway</html>"), id="a-gateway-page"),
        pytest.param(error_envelope(200, [("070101", "Refused in a success status.")]), id="a-failure-envelope-in-a-2xx"),
    ],
)
async def test_a_write_that_fails_is_not_followed_by_a_read(server, mock_gorelo, spec):
    route_update(mock_gorelo, SAVE_41, spec)  # no second read is served: asking for one would fail the test
    await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_the_description_says_the_client_is_read_first(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client")
    text = flat(tool.description)
    assert "It reads the client first: ids must be listed there, and other custom fields must come back unchanged." in text
    assert len(text) <= 810  # update_client's override of the 700 core cap (tests/test_tools_meta.py)
    assert "GET" not in text  # the operation is declared, not explained to the model


@pytest.mark.parametrize(
    "arguments",
    [
        {"custom_properties": [{"id": 5, "value": "a"}, {"id": 5, "value": "c"}]},
        {"clear_custom_property_ids": [5, 5]},
        {"custom_properties": [{"id": 5, "value": "a"}], "clear_custom_property_ids": [5]},
    ],
    ids=["repeated-saved", "repeated-cleared", "saved-and-cleared"],
)
async def test_the_repeated_id_messages_say_gorelo_refuses_it_too(server, mock_gorelo, arguments):
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert text.endswith("(Gorelo refuses a repeated id with a 400 too)")
    assert mock_gorelo.requests == []


def test_the_module_text_names_the_hidden_rules_and_the_status_scale():
    doc = flat(clients_module.__doc__)
    assert "IsHidden (contract a7954b24844b" in doc
    assert "is confirmed by IsSet alone" in doc
    assert "Gorelo refuses a repeated id with a 400 as well" in doc
    assert "1 Active, 3 Credit hold, 4 Archived" in doc
    assert "release notes of 2026-10-16" in doc


async def test_the_update_description_stays_within_the_core_cap_and_names_the_hidden_rule(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client")
    text = flat(tool.description)
    assert len(text) <= 810  # update_client override, see tests/test_tools_meta.py
    assert "A hidden field (IsHidden) shows no Value: only IsSet is checked (see warning)." in text
    assert "GET" not in text


# -- hidden custom fields (contract a7954b24844b): IsHidden true, Value always null, IsSet still reported ----------------------

LICENCE = "Licence"
HIDDEN_STATE = "was set (its value is hidden from the API and could not be read)"
HIDDEN_NOTE = (
    "Custom field(s) {ids} are hidden from the API (IsHidden true): only whether they hold a value (IsSet) can be read, "
    "so a change of their value cannot be seen; check them in the Gorelo app if it matters. "
)
HIDDEN_RESTORE_NOTE = (
    "Custom field(s) {ids} were set to a value that Gorelo hides from the API, which this tool could not read, so it cannot "
    "offer it back: {fix} in the Gorelo app, or ask the user for the value and write it with update_client. "
)
UNREAD_WARNING = (
    "custom field(s) {ids} are hidden from the API (IsHidden true): Gorelo confirms that a value is saved (IsSet true) but "
    "never shows it, so the value you sent was not read back and could not be checked. Check it in the Gorelo app if it matters."
)


def hidden(field_id, *, is_set=True, **extra):
    """A hidden custom field as Gorelo shows it: IsHidden true and Value null whether or not a value is saved."""
    return custom_property(field_id, is_set=is_set, value=None, IsHidden=True, **extra)


HIDDEN_BEFORE = [  # 41 unset (sent by SAVE_41), 42 set, 45 hidden and set
    custom_property(41, is_set=False, value=None, Name="Region"),
    custom_property(42, value="Alpha", Name=OWNER),
    hidden(45, Name=LICENCE),
]
HIDDEN_STATES = (  # HIDDEN_BEFORE, as an error that lists the states puts it
    f'custom field 41 ("Region") was unset; custom field 42 ("{OWNER}") was set to "Alpha"; '
    f'custom field 45 ("{LICENCE}") {HIDDEN_STATE}'
)


async def test_a_saved_hidden_field_is_confirmed_by_is_set_alone_and_the_result_says_its_value_was_not_read_back(
    server, mock_gorelo
):
    prior = [hidden(41, is_set=False), custom_property(42, value="Alpha", Name=OWNER)]
    after = client_record(CustomProperties=[hidden(41), custom_property(42, value="Alpha", Name=OWNER)])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=after)
    result = await call_tool(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert result == {**after, "warning": UNREAD_WARNING.format(ids="41")}
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]
    # a hidden field can be written: the value goes to Gorelo, and neither the record nor the warning repeats it
    assert mock_gorelo.calls("PATCH")[-1].json == {"CustomProperties": [{"Id": 41, "Value": "SECRET-VALUE"}]}
    assert "SECRET-VALUE" not in json.dumps(result)


async def test_a_saved_hidden_field_that_was_set_before_is_not_called_unchanged(server, mock_gorelo):
    # an update that Gorelo ignored looks the same as one that wrote the value: the warning says that only IsSet is seen
    prior = [hidden(41)]
    after = client_record(CustomProperties=[hidden(41)])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=after)
    result = await call_tool(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert result == {**after, "warning": UNREAD_WARNING.format(ids="41")}


async def test_a_saved_hidden_field_that_is_not_set_is_reported_by_is_set_only(server, mock_gorelo):
    after = client_record(CustomProperties=[hidden(41, is_set=False)])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == UNCONFIRMED_TEXT.format(detail="IsSet is not true for custom field(s) 41, which were sent with a value")
    assert "no text value" not in text  # a hidden field is never judged by its Value


async def test_a_hidden_saved_field_does_not_excuse_a_plain_one_with_no_value(server, mock_gorelo):
    arguments = {"custom_properties": [{"id": 41, "value": "a"}, {"id": 43, "value": "b"}]}
    prior = [hidden(41, is_set=False), custom_property(43, is_set=False, value=None)]
    after = client_record(CustomProperties=[hidden(41), custom_property(43, value=None)])
    route_update(mock_gorelo, arguments, envelope({"Id": 9101}), prior=prior, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **arguments})
    assert text == UNCONFIRMED_TEXT.format(detail="custom field(s) 43 show no text value, although they were sent with one")


async def test_a_cleared_hidden_field_is_confirmed_by_is_set_false_and_needs_no_warning(server, mock_gorelo):
    prior = [hidden(7)]
    after = client_record(CustomProperties=[hidden(7, is_set=False)])
    route_update(mock_gorelo, CLEAR_7, envelope({"Id": 9101}), prior=prior, after=after)
    result = await call_tool(server, "update_client", {"client_id": 9101, **CLEAR_7})
    assert result == after
    assert "warning" not in result  # nothing is saved, so there is nothing to read back: IsSet false is the whole fact


async def test_a_cleared_hidden_field_that_is_still_set_is_not_confirmed(server, mock_gorelo):
    after = client_record(CustomProperties=[hidden(7)])
    route_update(mock_gorelo, CLEAR_7, envelope({"Id": 9101}), after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **CLEAR_7})
    assert text == UNCONFIRMED_TEXT.format(detail="IsSet is not false for custom field(s) 7, which were sent to be cleared")


async def test_an_unsent_hidden_field_that_is_unchanged_is_no_problem_and_adds_no_warning(server, mock_gorelo):
    after = client_record(
        CustomProperties=[custom_property(41, Name="Region"), custom_property(42, value="Alpha", Name=OWNER), hidden(45, Name=LICENCE)]
    )
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=HIDDEN_BEFORE, after=after)
    result = await call_tool(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert result == after
    assert "warning" not in result  # 45 was not sent and shows the same IsSet, so there is nothing to say about it


async def test_a_value_that_gorelo_shows_for_a_hidden_field_is_ignored_and_never_quoted_in_an_error(server, mock_gorelo):
    prior = [hidden(41, is_set=False), custom_property(45, value="LEAK-1", IsHidden=True, Name=LICENCE)]
    after = client_record(CustomProperties=[custom_property(41), custom_property(45, value="LEAK-2", IsHidden=True, Name=LICENCE)])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=after)
    # the second read is Gorelo's own record: it passes through unchanged, and a hidden field that is not saved adds no warning
    assert await call_tool(server, "update_client", {"client_id": 9101, **SAVE_41}) == after


async def test_a_value_that_gorelo_shows_for_a_hidden_field_is_not_echoed_in_an_error(server, mock_gorelo):
    prior = [hidden(41, is_set=False), custom_property(45, value="LEAK-1", IsHidden=True, Name=LICENCE)]
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, second=httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert "LEAK-1" not in text and HIDDEN_STATE in text


async def test_an_older_answer_without_is_hidden_behaves_exactly_as_before(server, mock_gorelo):
    # rows with no IsHidden key at all (an older rendering): the same success as before, and no warning
    prior = [custom_property(41, is_set=False, value=None)]
    after = client_record(CustomProperties=[custom_property(41)])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=after)
    assert await call_tool(server, "update_client", {"client_id": 9101, **SAVE_41}) == after


async def test_get_client_returns_hidden_fields_unchanged(server, mock_gorelo):
    record = client_record(CustomProperties=[hidden(5), hidden(7, is_set=False)])
    mock_gorelo.on("GET", CLIENT_9101, envelope(record))
    result = await call_tool(server, "get_client", {"client_id": 9101})
    assert result == record
    assert [(row["Id"], row["IsHidden"], row["Value"]) for row in result["CustomProperties"]] == [(5, True, None), (7, True, None)]


async def test_an_unsent_hidden_field_that_lost_its_value_is_reported_without_a_value_to_put_back(server, mock_gorelo):
    after = client_record(
        CustomProperties=[
            custom_property(41),
            custom_property(42, value="Alpha", Name=OWNER),
            hidden(45, is_set=False, Name=LICENCE),
        ]
    )
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=HIDDEN_BEFORE, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    shown = f'custom field 45 ("{LICENCE}") {HIDDEN_STATE}, now reads unset'
    restore = HIDDEN_RESTORE_NOTE.format(ids="45", fix="fix them") + HIDDEN_NOTE.format(ids="45")
    assert text == COLLATERAL.format(shown=shown, restore=restore, also="")
    assert '"id": 45' not in text and "update_client(client_id=9101," not in text  # there is no value to put back


async def test_an_unsent_unset_hidden_field_that_became_set_may_be_cleared_back(server, mock_gorelo):
    prior = [custom_property(41, is_set=False, value=None, Name="Region"), hidden(45, is_set=False, Name=LICENCE)]
    after = client_record(CustomProperties=[custom_property(41), hidden(45, Name=LICENCE)])
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=prior, after=after)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    shown = f'custom field 45 ("{LICENCE}") was unset, now reads set'
    restore = advice([], [45], [], from_the_first_read=False) + HIDDEN_NOTE.format(ids="45")
    assert text == COLLATERAL.format(shown=shown, restore=restore, also="")


async def test_the_error_for_a_second_read_that_fails_lists_a_hidden_field_without_a_value(server, mock_gorelo):
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=HIDDEN_BEFORE, second=httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == unchecked(
        "the read of the client after it timed out",
        states=HIDDEN_STATES,
        set_before=[(42, "Alpha")],
        hidden_before=[45],
        unseen="45",
    )
    assert '"id": 45' not in text


async def test_the_error_for_a_patch_that_is_not_confirmed_lists_a_hidden_field_without_a_value(server, mock_gorelo):
    route_update(mock_gorelo, SAVE_41, httpx.ReadTimeout("slow"), prior=HIDDEN_BEFORE)
    text = await call_tool_error(server, "update_client", {"client_id": 9101, **SAVE_41})
    assert text == not_confirmed(
        "the request timed out",
        states=HIDDEN_STATES,
        set_before=[(42, "Alpha")],
        hidden_before=[45],
        unseen="45",
    )


async def test_the_log_text_of_a_hidden_field_error_holds_no_state_and_no_value(client_factory, mock_gorelo):
    after = client_record(
        CustomProperties=[
            custom_property(41),
            custom_property(42, value="Alpha", Name=OWNER),
            hidden(45, is_set=False, Name=LICENCE),
        ]
    )
    route_update(mock_gorelo, SAVE_41, envelope({"Id": 9101}), prior=HIDDEN_BEFORE, after=after)
    with pytest.raises(ToolError) as caught:
        await call_update_directly(client_factory, client_id=9101, **SAVE_41)
    cause = caught.value.__cause__
    assert isinstance(cause, clients_module.CollateralChangeError)
    assert cause.log_summary == (
        "PATCH /v1/clients/{clientId} on client 9101: custom field(s) 45 changed without being sent; "
        "previous values withheld from the log"
    )
    assert "hidden" not in cause.log_summary


def test_a_hidden_field_is_compared_on_is_set_alone():
    F = clients_module._CustomField
    before = {
        1: F("A", True, None, True),  # hidden, set
        2: F("B", True, None, True),  # hidden, set
        3: F("C", True, "x"),  # shown, set
        4: F("D", True, "x"),  # shown, set
        5: F("E", True, None, True),  # hidden, set
    }
    after = {
        1: F("A", True, None, True),  # unchanged
        2: F("B", False, None, True),  # IsSet changed
        3: F("C", True, None, True),  # now hidden: its value is not compared
        4: F("D", True, "y"),  # the value changed
        5: F("E", True, "ignored", False),  # hidden before: its value is not compared
    }
    changes = clients_module._collateral_changes(before, after, set())
    assert [(identifier, now) for identifier, _, now in changes] == [(2, "now reads unset"), (4, "now shows a different value")]
    # a field that the read after does not list at all is still a change, hidden or not
    missing = {identifier: field for identifier, field in after.items() if identifier != 5}
    changes = clients_module._collateral_changes(before, missing, set())
    assert [(identifier, now) for identifier, _, now in changes] == [
        (2, "now reads unset"),
        (4, "now shows a different value"),
        (5, "now missing from that read"),
    ]


def test_held_words_a_hidden_field_without_its_value():
    F = clients_module._CustomField
    assert clients_module._held(F("A", True, None, True)) == (HIDDEN_STATE, "hidden")
    assert clients_module._held(F("A", False, None, True)) == ("was unset", "unset")
    assert clients_module._held(F("A", True, "x")) == ('was set to "x"', "text")


def test_the_hidden_notes_are_one_neutral_sentence_each():
    assert clients_module._hidden_note([45, 46]) == HIDDEN_NOTE.format(ids="45, 46")
    assert clients_module._unread_warning([41]) == UNREAD_WARNING.format(ids="41")


# -- the records the other tools return carry (or leave out) the custom properties as Gorelo sends them ----------------


async def test_get_client_returns_the_custom_properties_of_the_record_unchanged(server, mock_gorelo):
    record = client_with_custom_properties(saved=[5], cleared=[7])
    mock_gorelo.on("GET", CLIENT_9101, envelope(record))
    result = await call_tool(server, "get_client", {"client_id": 9101})
    assert result == record
    assert [(row["Id"], row["IsSet"]) for row in result["CustomProperties"]] == [(5, True), (7, False)]
    assert mock_gorelo.last.query == {} and len(mock_gorelo.requests) == 1


async def test_list_clients_rows_are_passed_through_as_they_are_with_no_custom_properties_added(server, mock_gorelo):
    rows = [client_record(9102), client_record(9101)]
    mock_gorelo.on("GET", CLIENTS, paged_envelope(rows))
    result = await call_tool(server, "list_clients")
    assert result["items"] == rows and all("CustomProperties" not in row for row in result["items"])
    assert len(mock_gorelo.requests) == 1  # no GET of each client to fetch them


async def test_create_client_returns_the_record_with_its_custom_properties_unchanged(server, mock_gorelo):
    created = client_with_custom_properties(cleared=[5], client_id=9116, Name="MCPTEST-4")
    mock_gorelo.on("POST", CLIENTS, envelope(created))
    assert await call_tool(server, "create_client", {"name": "MCPTEST-4", "location_name": "HQ"}) == created
    assert mock_gorelo.last.json == {"Name": "MCPTEST-4", "Location": {"Name": "HQ"}}  # CreateClientCommand has none


# --------------------------------------------------------------------------
# list_client_locations
# --------------------------------------------------------------------------


async def test_list_client_locations_makes_a_plain_get_with_no_query_string(server, mock_gorelo):
    rows = [location_record(9001), location_record(9002, IsDefault=False, Name="Annex")]
    mock_gorelo.on("GET", LOCATIONS, envelope(rows))
    result = await call_tool(server, "list_client_locations", {"client_id": 9101})
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", LOCATIONS, {}, b"")
    assert "?" not in request.url  # the old pageSize=200 made Gorelo answer 400
    assert result == {"items": rows, "count": 2}


async def test_list_client_locations_returns_an_empty_list_as_an_empty_list(server, mock_gorelo):
    mock_gorelo.on("GET", LOCATIONS, envelope([]))
    assert await call_tool(server, "list_client_locations", {"client_id": 9101}) == {"items": [], "count": 0}


async def test_list_client_locations_has_no_paging_parameters(server):
    tool = next(t for t in await list_tools(server) if t.name == "list_client_locations")
    assert set(tool.inputSchema["properties"]) == {"client_id"}


async def test_list_client_locations_refuses_a_paged_looking_answer(server, mock_gorelo):
    mock_gorelo.on("GET", LOCATIONS, envelope({"Items": []}))
    text = await call_tool_error(server, "list_client_locations", {"client_id": 9101})
    assert "expected Data to be a list but got an object" in text


async def test_list_client_locations_maps_a_missing_client_to_a_tool_error(server, mock_gorelo):
    mock_gorelo.on("GET", "/v1/clients/99999/locations", error_envelope(404, [("070404", "Client not found.")]))
    text = await call_tool_error(server, "list_client_locations", {"client_id": 99999})
    assert text == trace("Gorelo rejected list_client_locations (HTTP 404, code 070404): Client not found.")


@pytest.mark.parametrize("property_name", ["clientId", "ClientId"])
async def test_list_client_locations_maps_a_gorelo_error_about_the_id_to_client_id(server, mock_gorelo, property_name):
    mock_gorelo.on("GET", LOCATIONS, error_envelope(400, [("070101", "The id is not valid.", property_name)]))
    text = await call_tool_error(server, "list_client_locations", {"client_id": 9101})
    assert text == trace("Gorelo rejected list_client_locations (HTTP 400, code 070101): client_id: The id is not valid.")


@pytest.mark.parametrize("bad", [0, -1])
async def test_list_client_locations_rejects_an_id_that_cannot_exist_naming_client_id(server, mock_gorelo, bad):
    text = await call_tool_error(server, "list_client_locations", {"client_id": bad})
    assert text.startswith("client_id: expected a positive whole number")
    assert mock_gorelo.requests == []


# --------------------------------------------------------------------------
# Strict ids: JSON true, "5" and 5.0 are refused before the tool runs
# --------------------------------------------------------------------------

STRICT_CASES = [
    ("get_client", {"client_id": 9101}, "client_id"),
    ("list_client_locations", {"client_id": 9101}, "client_id"),
    ("update_client", {"client_id": 9101, "name": "N"}, "client_id"),
    ("update_client", {"client_id": 9101, "status_id": 3}, "status_id"),
]


@pytest.mark.parametrize("name, arguments, param", STRICT_CASES)
@pytest.mark.parametrize("bad", [True, False, "5", "abc", 5.0, 5.5, [5]])
async def test_a_single_id_is_strict_and_nothing_is_sent(server, mock_gorelo, name, arguments, param, bad):
    text = await call_tool_error(server, name, {**arguments, param: bad})
    assert param in text and "valid integer" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("name", ["get_client", "list_client_locations", "update_client"])
async def test_the_required_client_id_cannot_be_null(server, mock_gorelo, name):
    text = await call_tool_error(server, name, {"client_id": None, "name": "N"} if name == "update_client" else {"client_id": None})
    assert "client_id" in text and "valid integer" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", [[True], ["5"], [5.0], [1, True], "5", 5])
async def test_the_status_id_list_is_strict_item_by_item(server, mock_gorelo, bad):
    text = await call_tool_error(server, "list_clients", {"status_ids": bad})
    assert "status_ids" in text and ("valid integer" in text or "valid list" in text)
    assert mock_gorelo.requests == []


async def test_an_explicit_null_for_an_optional_id_is_still_accepted(server, mock_gorelo):
    # the schema no longer advertises null for optional parameters, but validation still accepts it
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record()))
    mock_gorelo.on("GET", CLIENTS, paged_envelope([client_record()]))
    await call_tool(server, "update_client", {"client_id": 9101, "name": "N", "status_id": None, "billing_name": None})
    assert mock_gorelo.last.json == {"Name": "N"}
    await call_tool(server, "list_clients", {"status_ids": None, "query": None, "cursor": None})
    assert mock_gorelo.last.query == {"PageSize": "200"}


async def test_the_optional_parameters_default_to_null_without_advertising_a_null_branch(server):
    # The server compacts every advertised schema (server.compact_input_schema, see test_schema_compaction.py): an
    # optional parameter shows only its real type and description, with no null branch and no "default": null.
    # It is optional because it is not in "required"; the declared type is a plain `X | None`, so null is accepted.
    tool = next(t for t in await list_tools(server) if t.name == "list_clients")
    props = tool.inputSchema["properties"]
    assert props["status_ids"]["type"] == "array" and "default" not in props["status_ids"]
    assert props["status_ids"]["items"] == {"type": "integer"}
    assert props["query"]["type"] == "string" and "default" not in props["query"]
    assert [p for p, definition in props.items() if "default" in definition] == ["page_size"]
    assert not tool.inputSchema.get("required")
    assert all("anyOf" not in p for p in props.values())


# --------------------------------------------------------------------------
# Contract 6c30770dffc0 (release 1.5.0): client types, client custom fields, ClientTypeId
# --------------------------------------------------------------------------

TYPES = "/v1/clients/types"
CUSTOM_FIELDS = "/v1/clients/custom-fields"


@pytest.fixture
def gated_server(server_factory):
    """core toolset with the gated tools registered."""
    return server_factory(toolsets={"core"}, destructive=True)


async def test_list_client_types_reads_the_unpaged_list_with_no_query(server, mock_gorelo):
    rows = [
        {"Id": 1, "Name": "Business", "CreatedOn": None, "UpdatedOn": None, "IsBuiltIn": True},
        {"Id": 9, "Name": "Partner", "CreatedOn": None, "UpdatedOn": None, "IsBuiltIn": False},
    ]
    mock_gorelo.on("GET", TYPES, envelope(rows))
    result = await call_tool(server, "list_client_types", {})
    assert result == {"items": rows, "count": 2}
    assert (mock_gorelo.last.method, mock_gorelo.last.path, mock_gorelo.last.query) == ("GET", TYPES, {})


async def test_list_client_types_refuses_a_non_list_answer(server, mock_gorelo):
    mock_gorelo.on("GET", TYPES, envelope({"Items": []}))
    assert "expected Data to be a list" in await call_tool_error(server, "list_client_types", {})


async def test_list_client_custom_fields_reads_the_unpaged_list_and_an_empty_tenant_is_count_zero(server, mock_gorelo):
    mock_gorelo.on("GET", CUSTOM_FIELDS, envelope([]))
    assert await call_tool(server, "list_client_custom_fields", {}) == {"items": [], "count": 0}
    assert (mock_gorelo.last.method, mock_gorelo.last.path, mock_gorelo.last.query) == ("GET", CUSTOM_FIELDS, {})


async def test_list_client_custom_fields_returns_the_rows_unchanged(server, mock_gorelo):
    rows = [{
        "Id": 4, "Variable": "contract_ref", "Name": "Contract ref", "Type": {"Id": 3, "Name": "Dropdown"},
        "Description": None, "IsRequired": True, "DefaultValue": "A", "Options": ["A", "B"], "IsHidden": False,
        "CreatedOn": None, "UpdatedOn": None,
    }]
    mock_gorelo.on("GET", CUSTOM_FIELDS, envelope(rows))
    assert (await call_tool(server, "list_client_custom_fields", {}))["items"] == rows


def test_the_two_lookup_tools_say_what_their_ids_feed():
    types = flat(clients_module.list_client_types.__doc__)
    assert "client_type_id" in types and "create_client" in types and "update_client" in types
    fields = flat(clients_module.list_client_custom_fields.__doc__)
    assert "custom_properties" in fields and "clear_custom_property_ids" in fields and "update_client" in fields


async def test_create_client_sends_client_type_id_as_clienttypeid(server, mock_gorelo):
    mock_gorelo.on("POST", CLIENTS, envelope(client_record(9120, "MCPTEST-T", ClientTypeId=9)))
    result = await call_tool(server, "create_client", {"name": "MCPTEST-T", "location_name": "HQ", "client_type_id": 9})
    assert mock_gorelo.last.json == {"Name": "MCPTEST-T", "ClientTypeId": 9, "Location": {"Name": "HQ"}}
    assert result["ClientTypeId"] == 9


async def test_create_client_without_a_type_sends_none_and_invents_none(server, mock_gorelo):
    mock_gorelo.on("POST", CLIENTS, envelope(client_record(9121, "MCPTEST-U")))
    await call_tool(server, "create_client", {"name": "MCPTEST-U", "location_name": "HQ"})
    assert "ClientTypeId" not in mock_gorelo.last.json


@pytest.mark.parametrize("bad", [0, -1, True, "3", 2.5])
async def test_client_type_id_must_be_a_strict_positive_id_on_create_and_update(server, mock_gorelo, bad):
    text = await call_tool_error(server, "create_client", {"name": "N", "location_name": "HQ", "client_type_id": bad})
    assert "client_type_id" in text
    text = await call_tool_error(server, "update_client", {"client_id": 9101, "client_type_id": bad})
    assert "client_type_id" in text
    assert mock_gorelo.requests == []


async def test_update_client_sends_client_type_id_alone_as_one_patch_with_no_read(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record(9101, ClientTypeId=9)))
    result = await call_tool(server, "update_client", {"client_id": 9101, "client_type_id": 9})
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("PATCH", CLIENT_9101)]
    assert mock_gorelo.last.json == {"ClientTypeId": 9}
    assert result["ClientTypeId"] == 9


async def test_update_client_type_id_travels_with_the_other_fields(server, mock_gorelo):
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record(9101)))
    await call_tool(server, "update_client", {"client_id": 9101, "name": "New", "client_type_id": 2, "status_id": 3})
    assert mock_gorelo.last.json == {"Name": "New", "StatusId": 3, "ClientTypeId": 2}


async def test_update_client_with_a_type_and_a_custom_field_keeps_the_read_check_read_flow(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENT_9101, in_order(
        envelope(client_with_custom_properties(saved=(), cleared=(5,))),
        envelope(client_with_custom_properties(saved=(5,), ClientTypeId=2)),
    ))
    mock_gorelo.on("PATCH", CLIENT_9101, envelope(client_record(9101)))
    result = await call_tool(
        server, "update_client",
        {"client_id": 9101, "client_type_id": 2, "custom_properties": [{"id": 5, "value": "x"}]},
    )
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]
    assert mock_gorelo.calls("PATCH", CLIENT_9101)[0].json == {
        "ClientTypeId": 2, "CustomProperties": [{"Id": 5, "Value": "x"}]
    }
    assert result["ClientTypeId"] == 2


@pytest.mark.parametrize("tool, arguments", [
    ("create_client", {"name": "N", "location_name": "HQ", "client_type_id": 99}),
    ("update_client", {"client_id": 9101, "client_type_id": 99}),
])
async def test_a_gorelo_error_about_the_client_type_names_client_type_id(server, mock_gorelo, tool, arguments):
    route = ("POST", CLIENTS) if tool == "create_client" else ("PATCH", CLIENT_9101)
    mock_gorelo.on(*route, error_envelope(400, [("070101", "Client type 99 does not exist.", "ClientTypeId")]))
    text = await call_tool_error(server, tool, arguments)
    assert text == trace(f"Gorelo rejected {tool} (HTTP 400, code 070101): client_type_id: Client type 99 does not exist.")


async def test_update_client_offers_no_way_to_clear_the_type(server):
    # the spec text of UpdateClientCommand.ClientTypeId: "Leave null to keep the current value."
    tool = next(t for t in await list_tools(server) if t.name == "update_client")
    assert "clear_fields" not in tool.inputSchema["properties"]  # only the alternate name has a clear, and it is a boolean
    assert "cannot be cleared" in tool.inputSchema["properties"]["client_type_id"]["description"]
    assert "list_client_types" in tool.inputSchema["properties"]["client_type_id"]["description"]
    create = next(t for t in await list_tools(server) if t.name == "create_client")
    assert "list_client_types" in create.inputSchema["properties"]["client_type_id"]["description"]


@pytest.mark.skipif(not LATEST_SPEC.exists(), reason="backups/swagger-latest.json is missing")
def test_the_spec_text_says_the_type_is_kept_when_null_and_the_location_and_domain_rules():
    """The promises the client tools make about null, 409 and clears are pinned to the raw spec text (contract 6c30770dffc0)."""
    spec = json.loads(LATEST_SPEC.read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]
    text = lambda value: " ".join(value.split())  # noqa: E731
    assert "Leave null to keep the current value" in text(schemas["UpdateClientCommand"]["properties"]["ClientTypeId"]["description"])
    patch = text(spec["paths"]["/v1/clients/{clientId}/locations/{locationId}"]["patch"]["description"])
    assert "null clears a clearable one" in patch and "answers 409" in patch
    clearable = {
        name for name, prop in schemas["UpdateClientLocationCommand"]["properties"].items()
        if "Send null to clear it" in text(prop["description"])
    }
    assert clearable == {
        "PhoneCountryCode", "Phone", "PhoneExt", "Address1", "Address2", "City", "State", "Country", "PostalCode",
        "TimeZone", "PrimaryContactId",
    }
    assert "[] clears them" in text(schemas["UpdateClientLocationCommand"]["properties"]["BillingContactIds"]["description"])
    delete = text(spec["paths"]["/v1/clients/{clientId}/locations/{locationId}"]["delete"]["description"])
    assert "default location, its default billing location or its only location" in delete
    assert "open tickets, assets, active contacts, contracts, products or bundles" in delete
    assert "Deleting an already-deleted location succeeds" in delete
    domain = text(spec["paths"]["/v1/clients/{clientId}/domains/{domainId}"]["patch"]["description"])
    assert "null returns the expiry to the registry's date" in domain
    assert "appears in the client's Domains" in text(spec["paths"]["/v1/clients/{clientId}/domains"]["post"]["description"])


# --------------------------------------------------------------------------
# Client locations
# --------------------------------------------------------------------------

LOC_9001 = "/v1/clients/9101/locations/9001"
LOC_9005 = "/v1/clients/9101/locations/9005"


def full_location(location_id=9005, **extra):
    record = location_record(location_id, IsDefault=False, IsDefaultBilling=False, Name="Branch")
    record.update(extra)
    return record


async def test_get_client_location_reads_the_single_location(server, mock_gorelo):
    mock_gorelo.on("GET", LOC_9001, envelope(location_record()))
    result = await call_tool(server, "get_client_location", {"client_id": 9101, "location_id": 9001})
    assert result == location_record()
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", LOC_9001, {}, b"")


async def test_get_client_location_maps_a_404_and_the_ids(server, mock_gorelo):
    mock_gorelo.on("GET", LOC_9001, in_order(
        error_envelope(404, [("070202", "The requested resource was not found.")]),
        error_envelope(400, [("070101", "The id is not valid.", "locationId")]),
    ))
    text = await call_tool_error(server, "get_client_location", {"client_id": 9101, "location_id": 9001})
    assert text == trace("Gorelo rejected get_client_location (HTTP 404, code 070202): The requested resource was not found.")
    text = await call_tool_error(server, "get_client_location", {"client_id": 9101, "location_id": 9001})
    assert text == trace("Gorelo rejected get_client_location (HTTP 400, code 070101): location_id: The id is not valid.")


@pytest.mark.parametrize("arguments, param", [
    ({"client_id": 0, "location_id": 1}, "client_id"),
    ({"client_id": 1, "location_id": 0}, "location_id"),
    ({"client_id": 1, "location_id": True}, "location_id"),
    ({"client_id": "1", "location_id": 1}, "client_id"),
])
async def test_get_client_location_refuses_bad_ids_before_any_http(server, mock_gorelo, arguments, param):
    assert param in await call_tool_error(server, "get_client_location", arguments)
    assert mock_gorelo.requests == []


async def test_get_client_location_refuses_an_empty_answer(server, mock_gorelo):
    mock_gorelo.on("GET", LOC_9001, envelope(None))
    await call_tool_error(server, "get_client_location", {"client_id": 9101, "location_id": 9001})


EVERY_LOCATION_ARGUMENT = {
    "client_id": 9101, "name": "Branch Office", "phone_country_code": "NZ", "phone": "09 123 4567", "phone_ext": "12",
    "address1": "12 Queen Street", "address2": "Level 2", "city": "Auckland", "state": "Auckland", "country": "New Zealand",
    "postal_code": "1010", "time_zone": "Pacific/Auckland", "primary_contact_id": 501, "billing_contact_ids": [502, 503],
    "is_default": True, "is_default_billing": False,
}
EVERY_LOCATION_BODY = {
    "Name": "Branch Office", "PhoneCountryCode": "NZ", "Phone": "09 123 4567", "PhoneExt": "12",
    "Address1": "12 Queen Street", "Address2": "Level 2", "City": "Auckland", "State": "Auckland",
    "Country": "New Zealand", "PostalCode": "1010", "TimeZone": "Pacific/Auckland", "PrimaryContactId": 501,
    "BillingContactIds": [502, 503], "IsDefault": True, "IsDefaultBilling": False,
}


async def test_create_client_location_sends_every_field_under_its_pascal_name_then_reads_it_back(server, mock_gorelo):
    mock_gorelo.on("POST", LOCATIONS, envelope(full_location(9005)))
    mock_gorelo.on("GET", LOC_9005, envelope(full_location(9005, Name="Branch Office")))
    result = await call_tool(server, "create_client_location", EVERY_LOCATION_ARGUMENT)
    post, get = mock_gorelo.requests
    assert (post.method, post.path, post.query) == ("POST", LOCATIONS, {})
    assert post.json == EVERY_LOCATION_BODY
    assert (get.method, get.path, get.query) == ("GET", LOC_9005, {})
    assert result == full_location(9005, Name="Branch Office")  # the read-back, not the POST answer


async def test_create_client_location_with_only_the_required_fields_sends_only_those(server, mock_gorelo):
    mock_gorelo.on("POST", LOCATIONS, envelope(full_location(9005)))
    mock_gorelo.on("GET", LOC_9005, envelope(full_location(9005)))
    await call_tool(server, "create_client_location", {"client_id": 9101, "name": "Annex"})
    assert mock_gorelo.calls("POST", LOCATIONS)[0].json == {"Name": "Annex"}


async def test_create_client_location_sends_the_default_flags_false_when_the_caller_says_false(server, mock_gorelo):
    mock_gorelo.on("POST", LOCATIONS, envelope(full_location(9005)))
    mock_gorelo.on("GET", LOC_9005, envelope(full_location(9005)))
    await call_tool(server, "create_client_location", {"client_id": 9101, "name": "A", "is_default": False})
    assert mock_gorelo.calls("POST", LOCATIONS)[0].json == {"Name": "A", "IsDefault": False}


async def test_create_client_location_returns_id_and_a_warning_when_the_read_back_fails(server, mock_gorelo):
    mock_gorelo.on("POST", LOCATIONS, envelope(full_location(9005)))
    mock_gorelo.on("GET", LOC_9005, error_envelope(500, [("090500", "Internal error.")]))
    result = await call_tool(server, "create_client_location", {"client_id": 9101, "name": "Annex"})
    assert result["Id"] == 9005 and "the write succeeded; re-reading it failed" in result["warning"]
    assert "Do not repeat the write" in result["warning"]
    assert len(mock_gorelo.calls("POST", LOCATIONS)) == 1


@pytest.mark.parametrize("answer", [None, {}, True, [], {"Name": "x"}])
async def test_create_client_location_without_an_id_in_the_answer_is_a_write_unconfirmed_error(server, mock_gorelo, answer):
    mock_gorelo.on("POST", LOCATIONS, envelope(answer))
    text = await call_tool_error(server, "create_client_location", {"client_id": 9101, "name": "Annex"})
    assert "may have been applied" in text or "Verify" in text
    assert [r.method for r in mock_gorelo.requests] == ["POST"]


@pytest.mark.parametrize(
    "extra, fragment",
    [
        ({"name": "  "}, "name:"),
        ({"phone": "09 123 4567"}, "phone_country_code: required when phone is given"),
        ({"phone_country_code": "NZ"}, "phone_country_code: Gorelo refuses a region code without its phone number"),
        ({"phone": "09 123", "phone_country_code": "64"}, "phone_country_code: expected a 2 letter ISO region code"),
        ({"phone": "09 123", "phone_country_code": "nz"}, "phone_country_code: expected a 2 letter ISO region code"),
        ({"city": ""}, "city:"),
        ({"address1": "  "}, "address1:"),
        ({"billing_contact_ids": []}, "billing_contact_ids: must not be an empty list"),
        ({"billing_contact_ids": list(range(1, 102))}, "billing_contact_ids: at most 100 values"),
        ({"billing_contact_ids": [0]}, "billing_contact_ids"),
        ({"primary_contact_id": 0}, "primary_contact_id"),
        ({"primary_contact_id": True}, "primary_contact_id"),
        ({"is_default": "yes"}, "is_default"),
        ({"is_default_billing": 1}, "is_default_billing"),
        ({"client_id": 0}, "client_id"),
    ],
)
async def test_create_client_location_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, extra, fragment):
    text = await call_tool_error(server, "create_client_location", {"client_id": 9101, "name": "Annex", **extra})
    assert fragment in text and mock_gorelo.requests == []


async def test_create_client_location_requires_client_id_and_name(server, mock_gorelo):
    for missing in ("client_id", "name"):
        arguments = {"client_id": 9101, "name": "Annex"}
        del arguments[missing]
        assert missing in await call_tool_error(server, "create_client_location", arguments)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("property_name, param", [
    ("Name", "name"), ("PhoneCountryCode", "phone_country_code"), ("Phone", "phone"), ("PhoneExt", "phone_ext"),
    ("Address1", "address1"), ("Address2", "address2"), ("City", "city"), ("State", "state"), ("Country", "country"),
    ("PostalCode", "postal_code"), ("TimeZone", "time_zone"), ("PrimaryContactId", "primary_contact_id"),
    ("BillingContactIds", "billing_contact_ids"), ("IsDefault", "is_default"), ("IsDefaultBilling", "is_default_billing"),
    ("clientId", "client_id"),
])
async def test_create_client_location_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("POST", LOCATIONS, error_envelope(400, [("070101", "Value is not valid.", property_name)]))
    text = await call_tool_error(server, "create_client_location", {"client_id": 9101, "name": "Annex"})
    assert text == trace(f"Gorelo rejected create_client_location (HTTP 400, code 070101): {param}: Value is not valid.")


async def test_create_client_location_on_the_internal_client_shows_the_409(server, mock_gorelo):
    mock_gorelo.on("POST", LOCATIONS, error_envelope(409, [("070409", "The internal client's locations are managed in Gorelo.")]))
    text = await call_tool_error(server, "create_client_location", {"client_id": 9101, "name": "Annex"})
    assert "HTTP 409" in text and "managed in Gorelo" in text
    assert [r.method for r in mock_gorelo.requests] == ["POST"]


async def test_create_client_location_that_times_out_says_gorelo_did_not_confirm_and_is_not_repeated(server, mock_gorelo):
    mock_gorelo.on("POST", LOCATIONS, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "create_client_location", {"client_id": 9101, "name": "Annex"})
    assert text.startswith("Gorelo did not confirm create_client_location") and "Verify with a read before retrying" in text
    assert [r.method for r in mock_gorelo.requests] == ["POST"]


def test_create_client_location_text_carries_the_spec_rules():
    doc = flat(clients_module.create_client_location.__doc__)
    assert "MOVE that flag from the client's current default location" in doc
    assert "active contacts of this client" in doc and "The internal client answers 409" in doc
    assert "Side effects:" in doc


async def test_update_client_location_sends_only_the_changed_fields_then_reads_it_back(server, mock_gorelo):
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record(Name="Renamed")))
    mock_gorelo.on("GET", LOC_9001, envelope(location_record(Name="Renamed")))
    result = await call_tool(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "name": "Renamed"})
    patch, get = mock_gorelo.requests
    assert (patch.method, patch.path, patch.query) == ("PATCH", LOC_9001, {})
    assert patch.json == {"Name": "Renamed"}
    assert (get.method, get.path) == ("GET", LOC_9001)
    assert result == location_record(Name="Renamed")


async def test_update_client_location_sends_every_field_under_its_pascal_name(server, mock_gorelo):
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    mock_gorelo.on("GET", LOC_9001, envelope(location_record(BillingContactIds="[]")))
    arguments = {**EVERY_LOCATION_ARGUMENT, "location_id": 9001}
    await call_tool(server, "update_client_location", arguments)
    assert mock_gorelo.calls("PATCH", LOC_9001)[0].json == EVERY_LOCATION_BODY


async def test_update_client_location_clear_fields_send_null_for_each_clearable_field(server, mock_gorelo):
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    mock_gorelo.on("GET", LOC_9001, envelope(location_record()))
    clearable = list(clients_module.LOCATION_CLEARABLE)
    await call_tool(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "clear_fields": clearable})
    body = mock_gorelo.calls("PATCH", LOC_9001)[0].json
    assert body == {
        "PhoneCountryCode": None, "Phone": None, "PhoneExt": None, "Address1": None, "Address2": None, "City": None,
        "State": None, "Country": None, "PostalCode": None, "TimeZone": None, "PrimaryContactId": None,
    }
    assert "Name" not in body and "IsDefault" not in body and "IsDefaultBilling" not in body and "BillingContactIds" not in body


async def test_update_client_location_offers_clear_only_for_what_the_spec_clears_with_null(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client_location")
    items = tool.inputSchema["properties"]["clear_fields"]["items"]
    assert set(items["enum"]) == {
        "phone_country_code", "phone", "phone_ext", "address1", "address2", "city", "state", "country", "postal_code",
        "time_zone", "primary_contact_id",
    }
    assert not {"name", "is_default", "is_default_billing", "billing_contact_ids"} & set(items["enum"])


async def test_update_client_location_empty_billing_contact_list_clears_with_an_empty_array(server, mock_gorelo):
    # a location with no billing contact answers the text "[]": [] then drops nothing, so nothing has to be named
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    mock_gorelo.on("GET", LOC_9001, envelope(location_record(BillingContactIds="[]")))
    await call_tool(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "billing_contact_ids": []})
    assert mock_gorelo.calls("PATCH", LOC_9001)[0].json == {"BillingContactIds": []}


async def test_update_client_location_sends_false_default_flags_and_the_409_is_gorelos(server, mock_gorelo):
    mock_gorelo.on("PATCH", LOC_9001, error_envelope(409, [("070409", "The default location cannot be cleared.", "IsDefault")]))
    text = await call_tool_error(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "is_default": False})
    assert mock_gorelo.calls("PATCH", LOC_9001)[0].json == {"IsDefault": False}
    assert text == trace("Gorelo rejected update_client_location (HTTP 409, code 070409): is_default: The default location cannot be cleared.")


async def test_update_client_location_with_a_changed_phone_does_not_invent_a_region(server, mock_gorelo):
    # a stored region may exist: whether the location has one is Gorelo's to say
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    mock_gorelo.on("GET", LOC_9001, envelope(location_record()))
    await call_tool(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "phone": "2025550142"})
    assert mock_gorelo.calls("PATCH", LOC_9001)[0].json == {"Phone": "2025550142"}


@pytest.mark.parametrize(
    "extra, fragment",
    [
        ({}, "nothing to update: pass at least one of name, phone_country_code"),
        ({"clear_fields": []}, "clear_fields: must not be an empty list"),
        ({"name": " "}, "name:"),
        ({"city": ""}, 'city: must be text that is not empty or whitespace only; to remove the stored value pass clear_fields=["city"]'),
        ({"phone_country_code": "1"}, "phone_country_code: expected a 2 letter ISO region code"),
        ({"city": "X", "clear_fields": ["city"]}, "city: cannot be given a value and listed in clear_fields"),
        ({"phone_country_code": "NZ", "clear_fields": ["phone"]}, "phone_country_code: cannot be set while phone is cleared"),
        ({"phone": "09 1", "clear_fields": ["phone_country_code"]}, "phone_country_code: cannot be cleared while phone is given"),
        ({"billing_contact_ids": list(range(1, 102))}, "billing_contact_ids: at most 100 values"),
        ({"billing_contact_ids": [-1]}, "billing_contact_ids"),
        ({"primary_contact_id": 0}, "primary_contact_id"),
        ({"is_default": "true"}, "is_default"),
        ({"clear_fields": ["name"]}, "clear_fields"),
        ({"clear_fields": ["is_default"]}, "clear_fields"),
        ({"clear_fields": ["billing_contact_ids"]}, "clear_fields"),
        ({"location_id": 0}, "location_id"),
    ],
)
async def test_update_client_location_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, extra, fragment):
    text = await call_tool_error(server, "update_client_location", {"client_id": 9101, "location_id": 9001, **extra})
    assert fragment in text and mock_gorelo.requests == []


def test_the_location_clear_list_names_the_reason_for_what_it_refuses():
    for name, fragment in (
        ("billing_contact_ids", "billing_contact_ids=[]"),
        ("is_default", "only moves by marking another location"),
        ("is_default_billing", "only moves by marking another location"),
        ("name", "pass a new name instead"),
    ):
        with pytest.raises(ValueError, match=re.escape(fragment)):
            clients_module._location_clear_list([name])
    assert clients_module._location_clear_list(["city", "city", "phone"]) == ["city", "phone"]
    with pytest.raises(ValueError, match="cannot be cleared; allowed"):
        clients_module._location_clear_list(["nope"])


@pytest.mark.parametrize("property_name, param", [
    ("Name", "name"), ("PhoneCountryCode", "phone_country_code"), ("PrimaryContactId", "primary_contact_id"),
    ("BillingContactIds", "billing_contact_ids"), ("IsDefaultBilling", "is_default_billing"),
    ("locationId", "location_id"), ("clientId", "client_id"),
])
async def test_update_client_location_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("PATCH", LOC_9001, error_envelope(400, [("070101", "Value is not valid.", property_name)]))
    text = await call_tool_error(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "name": "X"})
    assert text == trace(f"Gorelo rejected update_client_location (HTTP 400, code 070101): {param}: Value is not valid.")


async def test_update_client_location_a_404_is_gorelos_and_nothing_is_read_back(server, mock_gorelo):
    mock_gorelo.on("PATCH", LOC_9001, error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "name": "X"})
    assert "HTTP 404" in text and [r.method for r in mock_gorelo.requests] == ["PATCH"]


async def test_update_client_location_returns_id_and_warning_when_the_read_back_fails(server, mock_gorelo):
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    mock_gorelo.on("GET", LOC_9001, error_envelope(500, [("090500", "Internal error.")]))
    result = await call_tool(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "name": "X"})
    assert result["Id"] == 9001 and "Do not repeat the write" in result["warning"]


@pytest.mark.parametrize("answer", [None, {}, False, []])
async def test_update_client_location_with_no_record_in_the_answer_is_a_write_unconfirmed_error(server, mock_gorelo, answer):
    mock_gorelo.on("PATCH", LOC_9001, envelope(answer))
    text = await call_tool_error(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "name": "X"})
    assert "may have been applied" in text or "Verify" in text
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]


async def test_update_client_location_that_times_out_is_not_repeated(server, mock_gorelo):
    mock_gorelo.on("PATCH", LOC_9001, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "name": "X"})
    assert text.startswith("Gorelo did not confirm update_client_location") and "Verify with a read before retrying" in text
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]


def test_update_client_location_text_carries_the_spec_rules():
    doc = flat(clients_module.update_client_location.__doc__)
    assert "name and the two default flags cannot be cleared (the default only moves by marking another location)" in doc
    assert "billing_contact_ids replaces the whole list ([] clears)" in doc
    assert "a contact taken off the billing list leaves the client's contracts" in doc


async def test_the_location_tools_name_the_tools_that_resolve_their_ids(server):
    tools = {t.name: t for t in await list_tools(server)}
    for name in ("get_client_location", "create_client_location", "update_client_location"):
        assert "list_clients" in tools[name].inputSchema["properties"]["client_id"]["description"]
    for name in ("get_client_location", "update_client_location"):
        assert "list_client_locations" in tools[name].inputSchema["properties"]["location_id"]["description"]
    for name in ("create_client_location", "update_client_location"):
        for param in ("primary_contact_id", "billing_contact_ids"):
            description = tools[name].inputSchema["properties"][param]["description"]
            assert "list_contacts" in description and ("ACTIVE" in description or "active" in description), (name, param)


async def test_location_ids_given_as_text_or_booleans_are_refused_by_the_schema(server, mock_gorelo):
    for tool, base in (
        ("get_client_location", {}),
        ("update_client_location", {"name": "X"}),
    ):
        for bad in (True, "9001", 9001.5):
            text = await call_tool_error(server, tool, {"client_id": 9101, "location_id": bad, **base})
            assert "location_id" in text
    assert mock_gorelo.requests == []


# ---- update_client_location reads the billing contacts first and refuses to drop one silently ----


def with_billing(text, **extra):
    return location_record(BillingContactIds=text, **extra)


async def test_update_client_location_with_billing_contacts_reads_the_location_then_writes_then_reads_back(server, mock_gorelo):
    mock_gorelo.on("GET", LOC_9001, in_order(envelope(with_billing("41,42")), envelope(with_billing("41,42,43"))))
    mock_gorelo.on("PATCH", LOC_9001, envelope(with_billing("41,42")))
    result = await call_tool(
        server, "update_client_location", {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [41, 42, 43]}
    )
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("GET", LOC_9001), ("PATCH", LOC_9001), ("GET", LOC_9001)]
    assert mock_gorelo.requests[0].query == {} and mock_gorelo.requests[0].content == b""
    assert mock_gorelo.requests[1].json == {"BillingContactIds": [41, 42, 43]}
    assert result == with_billing("41,42,43")  # nothing was taken off: no note, no warning


async def test_update_client_location_without_billing_contacts_does_not_read_first(server, mock_gorelo):
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    mock_gorelo.on("GET", LOC_9001, envelope(location_record()))
    await call_tool(server, "update_client_location", {"client_id": 9101, "location_id": 9001, "city": "Tacoma"})
    assert [r.method for r in mock_gorelo.requests] == ["PATCH", "GET"]


async def test_a_billing_list_that_drops_a_current_contact_is_refused_before_any_patch(server, mock_gorelo):
    mock_gorelo.on("GET", LOC_9001, envelope(with_billing("41,42")))
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    text = await call_tool_error(
        server, "update_client_location", {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [41]}
    )
    assert "billing_contact_ids:" in text and "billing contact(s) 42 would be removed" in text
    assert "current list: 41, 42" in text and "remove_billing_contact_ids" in text and "client's contracts" in text
    assert "Nothing was changed" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]  # the read only: no PATCH


async def test_naming_the_dropped_contact_in_remove_billing_contact_ids_allows_it_and_the_result_confirms_it(server, mock_gorelo):
    mock_gorelo.on("GET", LOC_9001, in_order(envelope(with_billing("41,42")), envelope(with_billing("41"))))
    mock_gorelo.on("PATCH", LOC_9001, envelope(with_billing("41")))
    result = await call_tool(
        server,
        "update_client_location",
        {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [41], "remove_billing_contact_ids": [42]},
    )
    assert mock_gorelo.calls("PATCH", LOC_9001)[0].json == {"BillingContactIds": [41]}
    assert "remove_billing_contact_ids" not in mock_gorelo.calls("PATCH", LOC_9001)[0].json
    assert result["BillingContactIds"] == "41"
    assert result["note"] == "billing contact(s) 42 are taken off this location, and so off the client's contracts"
    assert "warning" not in result


async def test_clearing_the_billing_contacts_needs_every_current_id_named(server, mock_gorelo):
    arguments = {"client_id": 9101, "location_id": 9001, "billing_contact_ids": []}
    mock_gorelo.on("GET", LOC_9001, envelope(with_billing("[41, 42]")))
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    text = await call_tool_error(server, "update_client_location", arguments)
    assert "billing contact(s) 41, 42 would be removed" in text and "billing_contact_ids=[] needs every current id" in text
    text = await call_tool_error(server, "update_client_location", {**arguments, "remove_billing_contact_ids": [41]})
    assert "billing contact(s) 42 would be removed" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "GET"]  # two refusals, no PATCH


async def test_clearing_the_billing_contacts_with_every_current_id_named_sends_the_empty_list_and_confirms_it(server, mock_gorelo):
    arguments = {"client_id": 9101, "location_id": 9001, "billing_contact_ids": []}
    mock_gorelo.on("GET", LOC_9001, in_order(envelope(with_billing("[41, 42]")), envelope(with_billing("[]"))))
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    result = await call_tool(server, "update_client_location", {**arguments, "remove_billing_contact_ids": [42, 41]})
    assert mock_gorelo.calls("PATCH", LOC_9001)[0].json == {"BillingContactIds": []}
    assert result["BillingContactIds"] == "[]"
    assert result["note"] == "billing contact(s) 41, 42 are taken off this location, and so off the client's contracts"
    assert "warning" not in result


@pytest.mark.parametrize(
    "stored, expected",
    [
        ("", []),
        ("[]", []),
        ("  ", []),
        ("41", [41]),
        ("41,42", [41, 42]),
        ("[41, 42]", [41, 42]),
        ("[41,42]", [41, 42]),
        (" 41 , 42 ", [41, 42]),
        ("42,41,42", [42, 41]),
        ([41, 42], [41, 42]),
    ],
)
def test_the_stored_billing_contact_text_is_parsed_in_every_form_gorelo_may_answer(stored, expected):
    assert clients_module._billing_ids_of({"BillingContactIds": stored}, "GET x", "update_client_location") == expected


@pytest.mark.parametrize(
    "record",
    [{}, {"BillingContactIds": None}, {"BillingContactIds": "abc"}, {"BillingContactIds": "41,,42"}, {"BillingContactIds": "[41"},
     {"BillingContactIds": "41]"}, {"BillingContactIds": "0"}, {"BillingContactIds": "-3"}, {"BillingContactIds": "4.5"},
     {"BillingContactIds": 41}, {"BillingContactIds": [True]}, {"BillingContactIds": ["41"]}, {"BillingContactIds": {"a": 1}}],
)
async def test_a_billing_contact_text_that_cannot_be_read_stops_the_update_before_any_write(server, mock_gorelo, record):
    with pytest.raises(GoreloAPIError, match="could not read BillingContactIds of the location"):
        clients_module._billing_ids_of(record, "GET x", "update_client_location")
    mock_gorelo.on("GET", LOC_9001, envelope(location_record(**record)))
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    text = await call_tool_error(
        server, "update_client_location", {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [41]}
    )
    assert "BillingContactIds" in text and "nothing was changed" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


@pytest.mark.parametrize("stored", ["", "[]", "41,42", "[41, 42]"])
async def test_each_stored_form_works_end_to_end_with_the_same_list_and_with_a_dropped_one(server, mock_gorelo, stored):
    current = clients_module._billing_ids_of({"BillingContactIds": stored}, "GET x", "t")
    mock_gorelo.on("GET", LOC_9001, envelope(with_billing(stored)))
    mock_gorelo.on("PATCH", LOC_9001, envelope(with_billing(stored)))
    arguments = {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [7, *current]}
    await call_tool(server, "update_client_location", arguments)
    assert mock_gorelo.calls("PATCH", LOC_9001)[0].json == {"BillingContactIds": [7, *current]}
    mock_gorelo.reset()
    mock_gorelo.on("GET", LOC_9001, envelope(with_billing(stored)))
    mock_gorelo.on("PATCH", LOC_9001, envelope(with_billing(stored)))
    if current:
        text = await call_tool_error(server, "update_client_location", {**arguments, "billing_contact_ids": [7]})
        assert f"billing contact(s) {', '.join(map(str, current))} would be removed" in text
        assert mock_gorelo.calls("PATCH", LOC_9001) == []


@pytest.mark.parametrize(
    "extra, stored, fragment",
    [
        ({"billing_contact_ids": [41], "remove_billing_contact_ids": [99]}, "41,42", "remove_billing_contact_ids[0]: 99 is not a current billing contact"),
        ({"billing_contact_ids": [41, 42], "remove_billing_contact_ids": [42]}, "41,42", "remove_billing_contact_ids[0]: 42 is also in billing_contact_ids"),
        ({"billing_contact_ids": [41, 5], "remove_billing_contact_ids": [41, 42]}, "41,42", "remove_billing_contact_ids[0]: 41 is also in billing_contact_ids"),
    ],
)
async def test_remove_billing_contact_ids_must_name_current_contacts_the_list_leaves_out(server, mock_gorelo, extra, stored, fragment):
    mock_gorelo.on("GET", LOC_9001, envelope(with_billing(stored)))
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    text = await call_tool_error(server, "update_client_location", {"client_id": 9101, "location_id": 9001, **extra})
    assert fragment in text and "Nothing was changed" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


@pytest.mark.parametrize(
    "extra, fragment",
    [
        ({"remove_billing_contact_ids": [42]}, "remove_billing_contact_ids: only together with billing_contact_ids"),
        ({"billing_contact_ids": [41], "remove_billing_contact_ids": []}, "remove_billing_contact_ids: expected at least one id, got an empty list"),
        ({"billing_contact_ids": [41], "remove_billing_contact_ids": [0]}, "remove_billing_contact_ids"),
        ({"billing_contact_ids": [41], "remove_billing_contact_ids": [True]}, "remove_billing_contact_ids"),
        ({"billing_contact_ids": [41], "remove_billing_contact_ids": ["42"]}, "remove_billing_contact_ids"),
    ],
)
async def test_remove_billing_contact_ids_local_errors_send_nothing(server, mock_gorelo, extra, fragment):
    text = await call_tool_error(server, "update_client_location", {"client_id": 9101, "location_id": 9001, **extra})
    assert fragment in text and mock_gorelo.requests == []


async def test_an_error_of_the_read_before_the_write_is_gorelos_and_nothing_is_written(server, mock_gorelo):
    mock_gorelo.on("GET", LOC_9001, error_envelope(404, [("070202", "The requested resource was not found.")]))
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    text = await call_tool_error(
        server, "update_client_location", {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [41]}
    )
    assert "HTTP 404" in text and [r.method for r in mock_gorelo.requests] == ["GET"]


async def test_the_billing_result_warns_when_the_read_back_does_not_show_the_list_that_was_asked_for(server, mock_gorelo):
    mock_gorelo.on("GET", LOC_9001, in_order(envelope(with_billing("41,42")), envelope(with_billing("41,42"))))
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    result = await call_tool(
        server,
        "update_client_location",
        {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [41], "remove_billing_contact_ids": [42]},
    )
    assert "note" not in result  # the answer shows 42 still on the location
    assert "the read-back shows billing contacts 41, 42 but the call asked for 41" in result["warning"]


async def test_the_billing_result_says_so_when_the_read_back_fails_after_a_contact_was_taken_off(server, mock_gorelo):
    mock_gorelo.on("GET", LOC_9001, in_order(envelope(with_billing("41,42")), error_envelope(500, [("090500", "Internal error.")])))
    mock_gorelo.on("PATCH", LOC_9001, envelope(location_record()))
    result = await call_tool(
        server,
        "update_client_location",
        {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [41], "remove_billing_contact_ids": [42]},
    )
    assert result["Id"] == 9001 and "Do not repeat the write" in result["warning"]
    assert "asked to take billing contact(s) 42 off this location and off the client's contracts" in result["note"]


async def test_the_update_client_location_texts_say_where_the_current_list_comes_from(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client_location")
    properties = tool.inputSchema["properties"]
    assert "get_client_location" in properties["billing_contact_ids"]["description"]
    assert "remove_billing_contact_ids" in properties["billing_contact_ids"]["description"]
    assert "client's contracts" in properties["remove_billing_contact_ids"]["description"]
    assert properties["remove_billing_contact_ids"]["items"]["type"] == "integer"
    doc = flat(clients_module.update_client_location.__doc__)
    assert "a current contact left off is refused unless remove_billing_contact_ids names it" in doc


# ---- parameter texts ----


async def test_no_client_tool_parameter_text_points_to_clear_fields_where_the_tool_has_none(server):
    tools = {t.name: t for t in await list_tools(server)}
    domain = tools["update_client_domain"].inputSchema["properties"]
    assert "clear_fields" not in domain  # the parameter is reset_expiration_date
    for name, definition in domain.items():
        assert "clear_fields" not in definition["description"], name
    assert "reset_expiration_date" in domain["expiration_date"]["description"]
    assert "clear_fields" not in tools["create_client_domain"].inputSchema["properties"]["expiration_date"]["description"]


async def test_the_create_client_location_parameter_texts_end_in_one_period(server):
    tool = next(t for t in await list_tools(server) if t.name == "create_client_location")
    for name, definition in tool.inputSchema["properties"].items():
        text = definition["description"]
        assert ".." not in text and not text.endswith(".."), (name, text)
    assert tool.inputSchema["properties"]["postal_code"]["description"] == "Postal or ZIP code."


# ---- delete_client_location (gated) ----


async def test_the_gated_client_tools_do_not_exist_unless_deletes_are_enabled(server, server_factory, mock_gorelo):
    names = {t.name for t in await list_tools(server)}
    assert not names & set(GATED_TOOLS)
    for name, arguments in (
        ("delete_client_location", {"client_id": 9101, "location_id": 9001, "confirm": True}),
        ("delete_client_domain", {"client_id": 9101, "domain_id": 5, "confirm": True}),
    ):
        assert "unknown tool" in (await call_tool_error(server, name, arguments)).lower()
    assert mock_gorelo.requests == []
    enabled = {t.name for t in await list_tools(server_factory(toolsets={"core"}, destructive=True))}
    assert set(GATED_TOOLS) <= enabled
    only = {t.name for t in await list_tools(server_factory(toolsets={"core"}, destructive=True, destructive_tools=frozenset({"delete_client_domain"})))}
    assert "delete_client_domain" in only and "delete_client_location" not in only


@pytest.mark.parametrize("name", sorted(GATED_TOOLS))
def test_each_gated_tool_is_declared_destructive_core_and_not_forbidden(name, spec_index):
    ops, _params = GATED_TOOLS[name]
    spec = next(s for s in REGISTRY.specs if s.name == name)
    assert (spec.toolset, spec.kind, spec.ops) == ("core", "destructive", ops)
    assert all(op in spec_index.ops for op in spec.ops) and not set(spec.ops) & FORBIDDEN_OPS
    doc = flat(spec.fn.__doc__)
    assert "Side effects:" in doc and doc.endswith("Ask the user first; needs confirm=true.")


@pytest.mark.parametrize("name", sorted(GATED_TOOLS))
async def test_each_gated_tool_exposes_exactly_its_parameters_with_a_false_confirm_default(name, gated_server):
    _ops, params = GATED_TOOLS[name]
    tool = next(t for t in await list_tools(gated_server) if t.name == name)
    assert list(tool.inputSchema["properties"]) == params
    assert tool.inputSchema["properties"]["confirm"]["type"] == "boolean"
    assert tool.inputSchema["properties"]["confirm"]["default"] is False
    assert tool.inputSchema.get("required", []) == [p for p in params if p != "confirm"]
    assert all(p.get("description") for p in tool.inputSchema["properties"].values())
    assert tool.annotations.destructiveHint is True and tool.annotations.readOnlyHint is False


@pytest.mark.parametrize("arguments", [{}, {"confirm": False}])
async def test_delete_client_location_refuses_without_confirm_and_makes_no_http_call(gated_server, mock_gorelo, arguments):
    text = await call_tool_error(gated_server, "delete_client_location", {"client_id": 9101, "location_id": 9001, **arguments})
    assert text.startswith("confirm: refusing to delete location 9001 of client 9101 without confirm=true.")
    assert "marked inactive" in text and "default or default billing location" in text and "only location" in text
    assert "open tickets, assets, active contacts, contracts, products or bundles" in text
    assert "Nothing has been sent to Gorelo." in text
    assert "Call again with confirm=true if you really want to delete location 9001 of client 9101." in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", ["true", 1, "yes", None])
async def test_delete_client_location_refuses_a_confirm_that_is_not_a_json_boolean(gated_server, mock_gorelo, bad):
    await call_tool_error(gated_server, "delete_client_location", {"client_id": 9101, "location_id": 9001, "confirm": bad})
    assert mock_gorelo.requests == []


async def test_delete_client_location_with_confirm_sends_one_delete_and_returns_the_id(gated_server, mock_gorelo):
    mock_gorelo.on("DELETE", LOC_9001, envelope({"Id": 9001}))
    result = await call_tool(gated_server, "delete_client_location", {"client_id": 9101, "location_id": 9001, "confirm": True})
    assert result == {"Id": 9001}
    assert [(r.method, r.path, r.query) for r in mock_gorelo.requests] == [("DELETE", LOC_9001, {})]


async def test_delete_client_location_shows_gorelos_409_message_with_what_blocks_it(gated_server, mock_gorelo):
    message = "The location is the client's default location; 2 open tickets and 3 assets are still at it."
    mock_gorelo.on("DELETE", LOC_9001, error_envelope(409, [("070409", message)]))
    text = await call_tool_error(gated_server, "delete_client_location", {"client_id": 9101, "location_id": 9001, "confirm": True})
    assert text == trace(f"Gorelo rejected delete_client_location (HTTP 409, code 070409): {message}")
    assert len(mock_gorelo.requests) == 1


async def test_delete_client_location_maps_the_ids_and_a_404(gated_server, mock_gorelo):
    mock_gorelo.on("DELETE", LOC_9001, in_order(
        error_envelope(400, [("070101", "The id is not valid.", "locationId")]),
        error_envelope(404, [("070202", "The requested resource was not found.")]),
    ))
    text = await call_tool_error(gated_server, "delete_client_location", {"client_id": 9101, "location_id": 9001, "confirm": True})
    assert text == trace("Gorelo rejected delete_client_location (HTTP 400, code 070101): location_id: The id is not valid.")
    assert "HTTP 404" in await call_tool_error(gated_server, "delete_client_location", {"client_id": 9101, "location_id": 9001, "confirm": True})


@pytest.mark.parametrize("answer", [None, {}, True, []])
async def test_delete_client_location_with_no_record_in_the_answer_is_a_write_unconfirmed_error(gated_server, mock_gorelo, answer):
    mock_gorelo.on("DELETE", LOC_9001, envelope(answer))
    text = await call_tool_error(gated_server, "delete_client_location", {"client_id": 9101, "location_id": 9001, "confirm": True})
    assert "may have been applied" in text or "Verify" in text
    assert len(mock_gorelo.requests) == 1


async def test_delete_client_location_that_times_out_is_not_repeated(gated_server, mock_gorelo):
    mock_gorelo.on("DELETE", LOC_9001, httpx.ReadTimeout("slow"))
    text = await call_tool_error(gated_server, "delete_client_location", {"client_id": 9101, "location_id": 9001, "confirm": True})
    assert text.startswith("Gorelo did not confirm delete_client_location")
    assert len(mock_gorelo.requests) == 1


async def test_delete_client_location_refuses_bad_ids_before_any_http_even_with_confirm(gated_server, mock_gorelo):
    for arguments, param in (({"client_id": 0, "location_id": 1}, "client_id"), ({"client_id": 1, "location_id": 0}, "location_id")):
        assert param in await call_tool_error(gated_server, "delete_client_location", {**arguments, "confirm": True})
    assert mock_gorelo.requests == []


def test_delete_client_location_text_says_what_is_refused():
    doc = flat(clients_module.delete_client_location.__doc__)
    assert "default location, its default billing location or its only location" in doc
    assert "open tickets, assets, active contacts, contracts, products or bundles" in doc
    assert "Deleting an already deleted location succeeds" in doc and "marked inactive, not removed" in doc


# --------------------------------------------------------------------------
# Client web domains
# --------------------------------------------------------------------------

DOMAINS = "/v1/clients/9101/domains"
DOMAIN_5 = "/v1/clients/9101/domains/5"


def domain(domain_id=5, name="corp.example.com", **extra):
    record = {
        "Id": domain_id, "Name": name, "CreatedOn": "2026-10-30T00:00:00Z", "UpdatedOn": None,
        "ExpirationDate": "2027-01-31", "IsDateSetManually": False, "Status": {"Id": 1, "Name": "Active"},
    }
    record.update(extra)
    return record


async def test_create_client_domain_sends_name_and_date_then_returns_the_entry_of_the_clients_domains(server, mock_gorelo):
    mock_gorelo.on("POST", DOMAINS, envelope(domain(5)))
    mock_gorelo.on("GET", CLIENT_9101, envelope(client_record(9101, Domains=[domain(4, "old.example"), domain(5, IsDateSetManually=True)])))
    result = await call_tool(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com", "expiration_date": "2027-01-31"})
    post, get = mock_gorelo.requests
    assert (post.method, post.path, post.query) == ("POST", DOMAINS, {})
    assert post.json == {"Name": "corp.example.com", "ExpirationDate": "2027-01-31"}
    assert (get.method, get.path, get.query) == ("GET", CLIENT_9101, {})
    assert result == domain(5, IsDateSetManually=True)  # the entry of the read, not the POST answer


async def test_create_client_domain_without_a_date_sends_no_expirationdate(server, mock_gorelo):
    mock_gorelo.on("POST", DOMAINS, envelope(domain(5)))
    mock_gorelo.on("GET", CLIENT_9101, envelope(client_record(9101, Domains=[domain(5)])))
    await call_tool(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com"})
    assert mock_gorelo.calls("POST", DOMAINS)[0].json == {"Name": "corp.example.com"}


async def test_create_client_domain_answers_with_a_warning_when_the_read_fails_or_does_not_list_it(server, mock_gorelo):
    mock_gorelo.on("POST", DOMAINS, envelope(domain(5)))
    mock_gorelo.on("GET", CLIENT_9101, in_order(
        error_envelope(500, [("090500", "Internal error.")]),
        envelope(client_record(9101, Domains=[domain(4, "other.example")])),
        envelope(client_record(9101)),  # no Domains list that holds it
    ))
    result = await call_tool(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com"})
    assert result["Id"] == 5 and result["Name"] == "corp.example.com"
    assert "the write succeeded; re-reading it failed" in result["warning"] and "Do not repeat the write" in result["warning"]
    result = await call_tool(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com"})
    assert result["Id"] == 5 and "did not list domain 5" in result["warning"] and "get_client(9101)" in result["warning"]
    assert "warning" in await call_tool(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com"})


@pytest.mark.parametrize("answer", [None, {}, True, [], {"Name": "x"}])
async def test_create_client_domain_without_an_id_in_the_answer_is_a_write_unconfirmed_error(server, mock_gorelo, answer):
    mock_gorelo.on("POST", DOMAINS, envelope(answer))
    text = await call_tool_error(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com"})
    assert "may have been applied" in text or "Verify" in text
    assert [r.method for r in mock_gorelo.requests] == ["POST"]


@pytest.mark.parametrize(
    "extra, fragment",
    [
        ({"name": ""}, "name:"),
        ({"name": "  "}, "name:"),
        ({"expiration_date": "2027-13-01"}, "expiration_date: expected a calendar date as YYYY-MM-DD"),
        ({"expiration_date": "2027-02-30"}, "expiration_date: expected a calendar date as YYYY-MM-DD"),
        ({"expiration_date": "2027-01-31T00:00:00Z"}, "expiration_date: expected a calendar date as YYYY-MM-DD"),
        ({"expiration_date": "31/01/2027"}, "expiration_date: expected a calendar date as YYYY-MM-DD"),
        ({"expiration_date": ""}, "expiration_date"),
        ({"client_id": 0}, "client_id"),
    ],
)
async def test_create_client_domain_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, extra, fragment):
    text = await call_tool_error(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com", **extra})
    assert fragment in text and mock_gorelo.requests == []


async def test_create_client_domain_requires_client_id_and_name(server, mock_gorelo):
    assert "name" in await call_tool_error(server, "create_client_domain", {"client_id": 9101})
    assert "client_id" in await call_tool_error(server, "create_client_domain", {"name": "corp.example.com"})
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("property_name, param", [("Name", "name"), ("ExpirationDate", "expiration_date"), ("clientId", "client_id")])
async def test_create_client_domain_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("POST", DOMAINS, error_envelope(400, [("070101", "Value is not valid.", property_name)]))
    text = await call_tool_error(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com"})
    assert text == trace(f"Gorelo rejected create_client_domain (HTTP 400, code 070101): {param}: Value is not valid.")


async def test_create_client_domain_held_by_another_client_shows_the_400_on_name(server, mock_gorelo):
    mock_gorelo.on("POST", DOMAINS, error_envelope(400, [("070101", "The domain is already held by another client.", "Name")]))
    text = await call_tool_error(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com"})
    assert "name: The domain is already held by another client." in text
    assert [r.method for r in mock_gorelo.requests] == ["POST"]


async def test_create_client_domain_that_times_out_is_not_repeated(server, mock_gorelo):
    mock_gorelo.on("POST", DOMAINS, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "create_client_domain", {"client_id": 9101, "name": "corp.example.com"})
    assert text.startswith("Gorelo did not confirm create_client_domain") and len(mock_gorelo.requests) == 1


def test_the_domain_tools_text_carries_the_spec_rules():
    create = flat(clients_module.create_client_domain.__doc__)
    assert "Inbound email from the domain is matched to this client" in create
    assert "a domain belongs to ONE client only" in create and "a 400 on name" in create
    assert "Side effects:" in create
    update = flat(clients_module.update_client_domain.__doc__)
    assert "A sent expiry is kept as set by hand; reset_expiration_date returns it to the registry's date" in update
    delete = flat(clients_module.delete_client_domain.__doc__)
    assert "inbound email from it is no longer matched to the client" in delete and "already deleted domain succeeds" in delete


async def test_the_expiry_text_says_it_is_looked_up_when_not_given(server):
    tool = next(t for t in await list_tools(server) if t.name == "create_client_domain")
    assert "looks it up from the registry" in tool.inputSchema["properties"]["expiration_date"]["description"]


async def test_update_client_domain_sends_the_changed_fields_then_returns_the_entry_from_the_client(server, mock_gorelo):
    mock_gorelo.on("PATCH", DOMAIN_5, envelope(domain(5, "new.example")))
    mock_gorelo.on("GET", CLIENT_9101, envelope(client_record(9101, Domains=[domain(5, "new.example", IsDateSetManually=True)])))
    result = await call_tool(
        server, "update_client_domain",
        {"client_id": 9101, "domain_id": 5, "name": "new.example", "expiration_date": "2028-02-29"},
    )
    patch, get = mock_gorelo.requests
    assert (patch.method, patch.path, patch.query) == ("PATCH", DOMAIN_5, {})
    assert patch.json == {"Name": "new.example", "ExpirationDate": "2028-02-29"}
    assert (get.method, get.path) == ("GET", CLIENT_9101)
    assert result == domain(5, "new.example", IsDateSetManually=True)


async def test_update_client_domain_reset_expiration_date_sends_a_null_expiry(server, mock_gorelo):
    mock_gorelo.on("PATCH", DOMAIN_5, envelope(domain(5)))
    mock_gorelo.on("GET", CLIENT_9101, envelope(client_record(9101, Domains=[domain(5)])))
    await call_tool(server, "update_client_domain", {"client_id": 9101, "domain_id": 5, "reset_expiration_date": True})
    assert mock_gorelo.calls("PATCH", DOMAIN_5)[0].json == {"ExpirationDate": None}
    await call_tool(server, "update_client_domain", {"client_id": 9101, "domain_id": 5, "name": "x.example", "reset_expiration_date": True})
    assert mock_gorelo.calls("PATCH", DOMAIN_5)[1].json == {"Name": "x.example", "ExpirationDate": None}


async def test_update_client_domain_reset_false_is_the_same_as_not_given(server, mock_gorelo):
    mock_gorelo.on("PATCH", DOMAIN_5, envelope(domain(5)))
    mock_gorelo.on("GET", CLIENT_9101, envelope(client_record(9101, Domains=[domain(5)])))
    await call_tool(server, "update_client_domain", {"client_id": 9101, "domain_id": 5, "name": "x.example", "reset_expiration_date": False})
    assert mock_gorelo.calls("PATCH", DOMAIN_5)[0].json == {"Name": "x.example"}
    text = await call_tool_error(server, "update_client_domain", {"client_id": 9101, "domain_id": 5, "reset_expiration_date": False})
    assert text.startswith("nothing to update") and len(mock_gorelo.calls("PATCH", DOMAIN_5)) == 1


async def test_update_client_domain_has_no_clear_fields_because_only_the_expiry_clears(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_client_domain")
    assert "clear_fields" not in tool.inputSchema["properties"]
    assert "registry" in tool.inputSchema["properties"]["reset_expiration_date"]["description"]


@pytest.mark.parametrize(
    "extra, fragment",
    [
        ({}, "nothing to update: pass name, expiration_date or reset_expiration_date"),
        ({"name": " "}, "name:"),
        ({"expiration_date": "2027-1-1"}, "expiration_date: expected a calendar date"),
        ({"expiration_date": "2027-01-31", "reset_expiration_date": True}, "expiration_date: cannot be given a value together with reset_expiration_date"),
        ({"reset_expiration_date": "yes"}, "reset_expiration_date"),
        ({"reset_expiration_date": 1}, "reset_expiration_date"),
        ({"domain_id": 0}, "domain_id"),
        ({"domain_id": True}, "domain_id"),
    ],
)
async def test_update_client_domain_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, extra, fragment):
    text = await call_tool_error(server, "update_client_domain", {"client_id": 9101, "domain_id": 5, **extra})
    assert fragment in text and mock_gorelo.requests == []


@pytest.mark.parametrize("property_name, param", [("Name", "name"), ("ExpirationDate", "expiration_date"), ("domainId", "domain_id"), ("clientId", "client_id")])
async def test_update_client_domain_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("PATCH", DOMAIN_5, error_envelope(400, [("070101", "Value is not valid.", property_name)]))
    text = await call_tool_error(server, "update_client_domain", {"client_id": 9101, "domain_id": 5, "name": "x.example"})
    assert text == trace(f"Gorelo rejected update_client_domain (HTTP 400, code 070101): {param}: Value is not valid.")


async def test_update_client_domain_a_404_is_gorelos_and_nothing_is_read_back(server, mock_gorelo):
    mock_gorelo.on("PATCH", DOMAIN_5, error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(server, "update_client_domain", {"client_id": 9101, "domain_id": 5, "name": "x.example"})
    assert "HTTP 404" in text and [r.method for r in mock_gorelo.requests] == ["PATCH"]


async def test_update_client_domain_answers_with_a_warning_when_the_client_read_fails(server, mock_gorelo):
    mock_gorelo.on("PATCH", DOMAIN_5, envelope(domain(5, "x.example")))
    mock_gorelo.on("GET", CLIENT_9101, error_envelope(500, [("090500", "Internal error.")]))
    result = await call_tool(server, "update_client_domain", {"client_id": 9101, "domain_id": 5, "name": "x.example"})
    assert result["Name"] == "x.example" and "Do not repeat the write" in result["warning"]


async def test_update_client_domain_that_times_out_is_not_repeated(server, mock_gorelo):
    mock_gorelo.on("PATCH", DOMAIN_5, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_client_domain", {"client_id": 9101, "domain_id": 5, "name": "x.example"})
    assert text.startswith("Gorelo did not confirm update_client_domain") and [r.method for r in mock_gorelo.requests] == ["PATCH"]


@pytest.mark.parametrize("arguments", [{}, {"confirm": False}])
async def test_delete_client_domain_refuses_without_confirm_and_makes_no_http_call(gated_server, mock_gorelo, arguments):
    text = await call_tool_error(gated_server, "delete_client_domain", {"client_id": 9101, "domain_id": 5, **arguments})
    assert text.startswith("confirm: refusing to delete domain 5 of client 9101 without confirm=true.")
    assert "inbound email from it is no longer matched to the client" in text and "Nothing has been sent to Gorelo." in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", ["true", 1, None])
async def test_delete_client_domain_refuses_a_confirm_that_is_not_a_json_boolean(gated_server, mock_gorelo, bad):
    await call_tool_error(gated_server, "delete_client_domain", {"client_id": 9101, "domain_id": 5, "confirm": bad})
    assert mock_gorelo.requests == []


async def test_delete_client_domain_with_confirm_sends_one_delete_and_returns_the_id(gated_server, mock_gorelo):
    mock_gorelo.on("DELETE", DOMAIN_5, envelope({"Id": 5}))
    result = await call_tool(gated_server, "delete_client_domain", {"client_id": 9101, "domain_id": 5, "confirm": True})
    assert result == {"Id": 5}
    assert [(r.method, r.path, r.query) for r in mock_gorelo.requests] == [("DELETE", DOMAIN_5, {})]


async def test_delete_client_domain_maps_a_gorelo_error_and_refuses_a_non_record_answer(gated_server, mock_gorelo):
    mock_gorelo.on("DELETE", DOMAIN_5, in_order(
        error_envelope(400, [("070101", "The id is not valid.", "domainId")]),
        envelope(True),
    ))
    text = await call_tool_error(gated_server, "delete_client_domain", {"client_id": 9101, "domain_id": 5, "confirm": True})
    assert text == trace("Gorelo rejected delete_client_domain (HTTP 400, code 070101): domain_id: The id is not valid.")
    text = await call_tool_error(gated_server, "delete_client_domain", {"client_id": 9101, "domain_id": 5, "confirm": True})
    assert "may have been applied" in text or "Verify" in text


async def test_delete_client_domain_that_times_out_is_not_repeated(gated_server, mock_gorelo):
    mock_gorelo.on("DELETE", DOMAIN_5, httpx.ReadTimeout("slow"))
    text = await call_tool_error(gated_server, "delete_client_domain", {"client_id": 9101, "domain_id": 5, "confirm": True})
    assert text.startswith("Gorelo did not confirm delete_client_domain") and len(mock_gorelo.requests) == 1


async def test_delete_client_domain_refuses_bad_ids_before_any_http_even_with_confirm(gated_server, mock_gorelo):
    for arguments, param in (({"client_id": 0, "domain_id": 1}, "client_id"), ({"client_id": 1, "domain_id": 0}, "domain_id")):
        assert param in await call_tool_error(gated_server, "delete_client_domain", {**arguments, "confirm": True})
    assert mock_gorelo.requests == []


def test_no_client_tool_reaches_the_forbidden_client_or_contact_delete():
    for spec in REGISTRY.specs:
        if spec.fn.__module__ == "tools.clients":
            assert not set(spec.ops) & FORBIDDEN_OPS
            assert "DELETE /v1/clients/{clientId}" not in spec.ops

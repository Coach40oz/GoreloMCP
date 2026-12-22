"""tools/assets.py: agents (read, update_agent), policies, asset tags, asset types (read, create, rename, delete), custom assets (read,
hardware types, create, update)."""

import inspect
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from conftest import (
    TEST_TRACE_ID,
    call_tool,
    call_tool_error,
    envelope,
    error_envelope,
    in_order,
    list_tools,
    paged_envelope,
    paged_responder,
    pagination,
    uid,
)

import tools.assets as assets_module
from gorelo_client import FORBIDDEN_OPS
from tools._common import REGISTRY

pytestmark = pytest.mark.anyio

AGENTS = "/v1/assets/agents"
CUSTOM = "/v1/assets/custom"

FILTERS = ["query", "created_since", "created_before", "updated_since", "updated_before", "page_size", "cursor"]
# The per-agent reads of contract 05200951c89e: tool -> path suffix. list_agent_tags answers a list, the others one object.
AGENT_SUB_TOOLS = {
    "list_agent_apps": "/apps",
    "get_agent_hardware": "/hardware",
    "list_agent_patches": "/patches",
    "list_agent_available_updates": "/patches/available",
    "list_agent_tags": "/tags",
}
RAW_INDEX = json.loads((Path(__file__).resolve().parent.parent / "spec" / "spec_index.json").read_text(encoding="utf-8"))
TOOLS = {
    # name: (ops, parameters in order, required parameters)
    "list_agents": (["GET /v1/assets/agents"], ["status_ids", "client_ids", *FILTERS, "view"], []),
    "search_agents": (
        ["GET /v1/assets/agents"],
        ["client_ids", "status_ids", "query", "posture_failing", "offline_days", "os", "limit", "view"],
        [],
    ),
    "client_device_report": (
        ["GET /v1/assets/agents", "GET /v1/assets/agents/{agentAssetId}/patches/available"],
        ["client_id", "offline_days", "include_pending_updates"],
        ["client_id"],
    ),
    "get_agent": (["GET /v1/assets/agents/{agentAssetId}"], ["agent_id"], ["agent_id"]),
    **{
        name: ([f"GET /v1/assets/agents/{{agentAssetId}}{suffix}"], ["agent_id"], ["agent_id"])
        for name, suffix in AGENT_SUB_TOOLS.items()
        if name not in ("list_agent_apps", "list_agent_patches")
    },
    # contract 533e6ec8e09e: the two lists take Query, PageSize and Cursor (patches also ExcludeDefinitionUpdates)
    "list_agent_apps": (
        ["GET /v1/assets/agents/{agentAssetId}/apps"], ["agent_id", "query", "page_size", "cursor"], ["agent_id"]
    ),
    "list_agent_patches": (
        ["GET /v1/assets/agents/{agentAssetId}/patches"],
        ["agent_id", "query", "exclude_definition_updates", "page_size", "cursor"],
        ["agent_id"],
    ),
    "list_asset_types": (["GET /v1/assets/types"], [], []),
    "list_policies": (["GET /v1/assets/policies"], ["os", "page_size", "cursor"], []),
    "get_policy": (["GET /v1/assets/policies/{policyId}"], ["policy_id"], ["policy_id"]),
    "list_asset_tags": (["GET /v1/assets/tags"], [], []),
    "list_custom_assets": (["GET /v1/assets/custom"], ["client_ids", *FILTERS], []),
    "get_custom_asset": (["GET /v1/assets/custom/{customAssetId}"], ["custom_asset_id"], ["custom_asset_id"]),
}

WRITE_TOOLS = {
    "create_custom_asset": ["POST /v1/assets/custom", "GET /v1/assets/custom/{customAssetId}"],
    "update_custom_asset": ["PATCH /v1/assets/custom/{customAssetId}", "GET /v1/assets/custom/{customAssetId}"],
}
# The writes of contract 6c30770dffc0: tool -> (kind, ops, destructive_hint). delete_asset_type is the one gated tool.
NEW_WRITE_TOOLS = {
    "update_agent": ("write", ["PATCH /v1/assets/agents/{agentAssetId}", "GET /v1/assets/agents/{agentAssetId}"], True),
    "create_asset_type": ("write", ["POST /v1/assets/types", "GET /v1/assets/types"], False),
    "update_asset_type": ("write", ["PATCH /v1/assets/types/{assetTypeId}", "GET /v1/assets/types"], True),
    "delete_asset_type": ("destructive", ["DELETE /v1/assets/types/{assetTypeId}"], True),
}

# The device status scale of list_agents: the StatusIds text of the spec (pinned by test_the_device_status_scale_is_the_one_in_the_spec_text).
AGENT_SCALE = "1 Unreachable, 2 Online, 3 Offline, 4 Pending Delete, 6 Pending client inactive"

ALL_DATES = {
    "created_since": "2026-01-01T00:00:00Z",
    "created_before": "2026-02-01T09:00:00-05:00",
    "updated_since": "2026-03-01T00:00:00+00:00",
    "updated_before": "2026-04-01T12:30:15.250000Z",
}
ALL_DATES_SENT = {
    "CreatedSince": "2026-01-01T00:00:00Z",
    "CreatedBefore": "2026-02-01T14:00:00Z",
    "UpdatedSince": "2026-03-01T00:00:00Z",
    "UpdatedBefore": "2026-04-01T12:30:15.250000Z",
}
ALL_DATES_SHOWN = {
    "created_since": "2026-01-01T00:00:00Z",
    "created_before": "2026-02-01T14:00:00Z",
    "updated_since": "2026-03-01T00:00:00Z",
    "updated_before": "2026-04-01T12:30:15.250000Z",
}


@pytest.fixture
def server(server_factory):
    return server_factory(toolsets={"core"})


def agent_record(n=1, **extra):
    record = {
        "Id": uid(n),
        "Name": f"HOST-{n:02d}",
        "DisplayName": f"Host {n}",
        "Status": {"Id": 2, "Name": "Online"},
        "ClientId": 9101,
        "LocationId": 9001,
        "CreatedOn": "2026-01-01T00:00:00Z",
        "UpdatedOn": None,
        "WarrantyStartDate": "2025-01-01T00:00:00Z",
        "WarrantyEndDate": "2028-01-01T00:00:00Z",
        "Os": "Windows 11 Pro",
        "SerialNo": "SN123",
        "SecurityPosture": {"Score": 80},
    }
    record.update(extra)
    return record


def custom_record(n=1, **extra):
    record = {
        "Id": uid(n),
        "Name": f"Switch {n}",
        "ClientId": 9101,
        "LocationId": None,
        "HardwareType": "Network",
        "Description": "Core switch",
        "IpAddress": "10.0.0.2",
        "SerialNumber": None,
        "Banner": "",
        "WarrantyEndDate": None,
        "CreatedOn": "2026-08-21T00:00:00Z",
        "UpdatedOn": None,
    }
    record.update(extra)
    return record


def trace(text):
    return f"{text} [trace {TEST_TRACE_ID}]"


def flat(text):
    return " ".join(text.split())


# --------------------------------------------------------------------------
# Declarations
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_each_tool_is_declared_as_a_core_read_tool(name, spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == name)
    assert (spec.toolset, spec.kind, spec.ops, spec.destructive_hint) == ("core", "read", TOOLS[name][0], False)
    assert all(op in spec_index.ops for op in spec.ops) and not set(spec.ops) & FORBIDDEN_OPS


@pytest.mark.parametrize("name", sorted(TOOLS))
async def test_each_tool_exposes_exactly_the_documented_parameters(name, server):
    _ops, params, required = TOOLS[name]
    tool = next(t for t in await list_tools(server) if t.name == name)
    assert list(tool.inputSchema["properties"]) == params
    assert tool.inputSchema.get("required", []) == required
    assert all(p.get("description") for p in tool.inputSchema["properties"].values())
    assert (tool.annotations.readOnlyHint, tool.annotations.destructiveHint) == (True, False)


@pytest.mark.parametrize("name, default", [("list_agents", 100), ("list_custom_assets", 100)])
async def test_the_page_size_default_is_declared_in_the_schema(server, name, default):
    tool = next(t for t in await list_tools(server) if t.name == name)
    assert tool.inputSchema["properties"]["page_size"]["default"] == default


@pytest.mark.parametrize("name", ["list_agents", "list_custom_assets"])
def test_every_query_name_of_a_list_tool_is_a_query_param_of_its_op(name, spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == name)
    op = spec_index.op(spec.ops[0])
    assert {path.lower() for path in spec.field_map.values()} == {q.lower() for q in op.query_params}


def test_the_field_map_of_get_agent_names_the_path_placeholder(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "get_agent")
    assert spec.field_map == {"agent_id": "agentAssetId"}
    assert set(spec.field_map.values()) == set(spec_index.op("GET /v1/assets/agents/{agentAssetId}").path_placeholders)


def test_the_field_map_of_get_custom_asset_names_the_path_placeholder(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "get_custom_asset")
    assert spec.field_map == {"custom_asset_id": "customAssetId"}
    assert set(spec.field_map.values()) == set(spec_index.op("GET /v1/assets/custom/{customAssetId}").path_placeholders)


def test_the_single_agent_is_the_list_row_fields_plus_custom_properties_in_the_spec(spec_index):
    """The module text says the single record (AgentAssetResponse) is a list row (AgentAssetListItemResponse) plus CustomProperties,
    which the list deliberately leaves out. The two had exactly the same fields until contract 1b1c0cec0e9a (2026-10-14).
    IsHidden joined CustomPropertyValue on 2026-10-17."""
    assert spec_index.op("GET /v1/assets/agents").response["data"] == "[AgentAssetListItemResponse]"
    assert spec_index.op("GET /v1/assets/agents/{agentAssetId}").response["data"] == "AgentAssetResponse"
    row, record = spec_index.schema("AgentAssetListItemResponse")["fields"], spec_index.schema("AgentAssetResponse")["fields"]
    assert row != record and set(record) - set(row) == {"CustomProperties"} and set(row) < set(record)
    assert {name: entry for name, entry in record.items() if name != "CustomProperties"} == row  # nothing else differs
    assert {"LocationId", "WarrantyStartDate", "WarrantyEndDate"} <= set(row) and "ClientLocationId" not in row
    custom = record["CustomProperties"]
    assert (custom["type"], custom["items"]["ref"], custom["nullable"]) == ("array", "CustomPropertyValue", False)
    assert set(spec_index.schema("CustomPropertyValue")["fields"]) == {"Id", "Variable", "Name", "Type", "Value", "IsSet", "IsHidden"}
    hidden = spec_index.schema("CustomPropertyValue")["fields"]["IsHidden"]
    assert (hidden["type"], hidden["nullable"]) == ("boolean", False)
    # since contract 6c30770dffc0 a device has a PATCH, but its body (UpdateAgentCommand) has no CustomProperties, so nothing in
    # this module can write a custom property of one
    assert {op.method for op in spec_index.ops.values() if op.path == "/v1/assets/agents/{agentAssetId}"} == {"GET", "DELETE", "PATCH"}
    assert set(spec_index.op("PATCH /v1/assets/agents/{agentAssetId}").body["fields"]) == {
        "Description", "HardwareTypeId", "ContactId", "WarrantyStartDate", "WarrantyEndDate"
    }
    doc = flat(assets_module.__doc__)
    assert "DeviceListItemResponse" in doc and "DeviceResponse" in doc and "the same fields" not in doc
    assert "the list row's fields plus CustomProperties" in doc and "which the list deliberately leaves out" in doc
    assert "nothing writes them: update_agent" in doc and "Gorelo has no operation that updates a device" not in doc
    assert "IsHidden" in doc and "Value is then always null" in doc


LATEST_SPEC = Path(__file__).resolve().parent.parent / "backups" / "swagger-latest.json"


@pytest.mark.skipif(not LATEST_SPEC.exists(), reason="backups/swagger-latest.json is missing")
def test_the_deleted_and_inactivated_device_promise_is_the_one_in_the_spec_text():
    """spec/spec_index.json keeps no description text: what list_agents promises about devices that are never listed is
    pinned to the StatusIds text of the full OpenAPI snapshot (unlike the client list, the agent list still excludes them
    whatever StatusIds says, in contract e15cb5a18ec2)."""
    parameters = json.loads(LATEST_SPEC.read_text(encoding="utf-8"))["paths"]["/v1/assets/agents"]["get"]["parameters"]
    text = " ".join(next(p for p in parameters if p["name"] == "StatusIds")["description"].split())
    assert "Deleted and client-inactivated devices are excluded either way" in text
    assert "Deleted and client-inactivated devices are never listed" in flat(assets_module.list_agents.__doc__)


def test_no_tool_can_delete_an_asset_and_the_only_agent_write_is_update_agent():
    for spec in REGISTRY.specs:
        assert "DELETE /v1/assets/agents/{agentAssetId}" not in spec.ops
        if any(op.startswith("GET /v1/assets/agents") or op.startswith("PATCH /v1/assets/agents") for op in spec.ops):
            assert spec.kind == ("write" if spec.name == "update_agent" else "read")
            assert all(op.startswith("GET ") for op in spec.ops) or spec.name == "update_agent"
    mine = [s for s in REGISTRY.specs if any("/v1/assets/" in op for op in s.ops)]
    assert {s.name for s in mine} == set(TOOLS) | set(WRITE_TOOLS) | set(NEW_WRITE_TOOLS) | {"list_custom_asset_hardware_types"}
    # the one DELETE is the asset TYPE (gated), never an agent or a custom asset
    assert [op for s in mine for op in s.ops if op.startswith("DELETE ")] == ["DELETE /v1/assets/types/{assetTypeId}"]
    assert "DELETE /v1/assets/agents/{agentAssetId}" in FORBIDDEN_OPS and "DELETE /v1/assets/custom/{customAssetId}" in FORBIDDEN_OPS


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_docstrings_follow_the_template(name):
    doc = next(s for s in REGISTRY.specs if s.name == name).fn.__doc__
    if name in TEMPLATE_READS:  # the 1.5.0 reads state their ids and that they change nothing
        assert "Resolve ids first:" in doc and "Side effects: None (read-only)." in doc
    else:
        assert "Side effects:" not in doc  # read only: nothing to state
    assert ("Paging:" in doc) == (name in ("list_agents", "list_custom_assets", "list_policies"))


TEMPLATE_READS = {"list_policies", "get_policy", "list_asset_tags"}


def test_the_template_reads_of_the_policies_name_the_tool_that_resolves_their_id():
    assert "policy_id -> list_policies" in assets_module.get_policy.__doc__


@pytest.mark.parametrize(
    "name, param, resolver",
    [
        ("list_agents", "client_ids", "list_clients"),
        ("search_agents", "client_ids", "list_clients"),
        ("list_custom_assets", "client_ids", "list_clients"),
        ("get_agent", "agent_id", "list_agents"),
        *[(name, "agent_id", "list_agents") for name in AGENT_SUB_TOOLS],
        ("get_custom_asset", "custom_asset_id", "list_custom_assets"),
    ],
)
async def test_each_id_description_names_the_tool_that_resolves_it(server, name, param, resolver):
    tool = next(t for t in await list_tools(server) if t.name == name)
    assert resolver in tool.inputSchema["properties"][param]["description"]


def test_the_agent_list_docstring_names_the_renamed_fields():
    text = flat(assets_module.list_agents.__doc__)
    assert "LocationId" in text and "WarrantyStartDate" in text and "WarrantyEndDate" in text
    for fragment in ("SerialNumber", "Type ({Id, Name})", "ContactId", "Banner", "SerialNo and HardwareType are deprecated"):
        assert fragment in text, fragment
    single = flat(assets_module.get_agent.__doc__)
    assert "SerialNumber" in single and "Banner" in single and "SerialNo and HardwareType are deprecated" in single


def test_the_agent_docstrings_send_the_model_from_the_list_to_the_single_record_for_custom_fields():
    # the list rows leave CustomProperties out and get_agent has it (contract 1b1c0cec0e9a); each pointer is a few words, because
    # the default tools/list is at its byte budget (tests/test_integration.py)
    assert "Rows omit custom fields: get_agent has them." in flat(assets_module.list_agents.__doc__)
    assert "returns Gorelo's full device record, including CustomProperties (a field with IsHidden true has a null Value; IsSet still says whether one is saved)." in flat(assets_module.get_agent.__doc__)


def test_the_asset_docstrings_say_this_server_cannot_delete():
    assert "cannot delete or uninstall agents" in flat(assets_module.list_agents.__doc__)
    assert "cannot delete custom assets" in flat(assets_module.list_custom_assets.__doc__)


def test_the_custom_asset_writes_say_the_app_does_not_show_make_and_model():
    create = flat(assets_module.create_custom_asset.__doc__)
    assert "The Gorelo app does not show manufacturer, model and warranty_start_date: put make and model in name or description too." in create


async def test_update_custom_asset_model_text_says_the_app_does_not_show_make_and_model(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_custom_asset")
    text = tool.inputSchema["properties"]["model"]["description"]
    assert "The Gorelo app does not show manufacturer and model: keep them in name or description too." in text


def test_the_custom_asset_docstring_says_there_is_no_status_filter():
    assert "No status filter" in flat(assets_module.list_custom_assets.__doc__)


# --------------------------------------------------------------------------
# list_agents
# --------------------------------------------------------------------------


async def test_list_agents_with_no_filters_sends_only_the_default_page_size_of_100(server, mock_gorelo):
    rows = [agent_record(1), agent_record(2)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows, total_count=120))
    result = await call_tool(server, "list_agents")
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", AGENTS, {"PageSize": "100"}, b"")
    assert result == {
        "items": rows, "count": 2, "total_count": 120, "has_more": False, "next_cursor": None,
        "page_size": 100, "filters": {},
    }


async def test_list_agents_passes_the_renamed_fields_through_untouched(server, mock_gorelo):
    row = agent_record(1)
    assert "LocationId" in row and "WarrantyStartDate" in row and "WarrantyEndDate" in row
    mock_gorelo.on("GET", AGENTS, paged_envelope([row], total_count=1))
    result = await call_tool(server, "list_agents")
    assert result["items"] == [row]
    assert "ClientLocationId" not in result["items"][0] and "WarrantyExpiryDate" not in result["items"][0]


async def test_list_agents_sends_every_filter_under_its_spec_name(server, mock_gorelo):
    mock_gorelo.on("GET", AGENTS, paged_envelope([agent_record()], next_cursor="c2", total_count=120))
    result = await call_tool(
        server,
        "list_agents",
        {"status_ids": [1, 2], "client_ids": [9101, 9102], "query": "HOST", **ALL_DATES, "page_size": 40, "cursor": "c1"},
    )
    assert mock_gorelo.last.query == {
        "StatusIds": "1,2",
        "ClientIds": "9101,9102",
        "Query": "HOST",
        **ALL_DATES_SENT,
        "PageSize": "40",
        "Cursor": "c1",
    }
    assert result["has_more"] is True and result["next_cursor"] == "c2" and result["page_size"] == 40
    assert result["filters"] == {"status_ids": [1, 2], "client_ids": [9101, 9102], "query": "HOST", **ALL_DATES_SHOWN}


async def test_list_agents_follows_the_cursor_with_the_same_filters(server, mock_gorelo):
    mock_gorelo.on("GET", AGENTS, paged_responder([[agent_record(1)], [agent_record(2)]], total_count=2))
    first = await call_tool(server, "list_agents", {"client_ids": [9101], "page_size": 1})
    second = await call_tool(server, "list_agents", {"client_ids": [9101], "page_size": 1, "cursor": first["next_cursor"]})
    assert first["has_more"] is True and second["has_more"] is False and second["items"] == [agent_record(2)]
    assert [r.query for r in mock_gorelo.requests] == [
        {"ClientIds": "9101", "PageSize": "1"},
        {"ClientIds": "9101", "PageSize": "1", "Cursor": "c1"},
    ]


@pytest.mark.parametrize("asked, sent", [(500, 200), (201, 200), (0, 1), (-1, 1), (100, 100)])
async def test_list_agents_clamps_page_size_and_reports_the_size_used(server, mock_gorelo, asked, sent):
    mock_gorelo.on("GET", AGENTS, paged_envelope([agent_record()]))
    result = await call_tool(server, "list_agents", {"page_size": asked})
    assert mock_gorelo.last.query["PageSize"] == str(sent) and result["page_size"] == sent


async def test_list_agents_reports_an_empty_page_as_an_empty_page(server, mock_gorelo):
    mock_gorelo.on("GET", AGENTS, envelope([], pagination(None, 0, has_more=False)))
    result = await call_tool(server, "list_agents", {"query": "nothing"})
    assert result["items"] == [] and result["count"] == 0 and result["total_count"] == 0
    assert result["filters"] == {"query": "nothing"}


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"status_ids": []}, "status_ids: expected at least one id, got an empty list"),
        ({"status_ids": [2, 0]}, f"status_ids[1]: expected {AGENT_SCALE}, got 0"),
        ({"client_ids": []}, "client_ids: expected at least one id, got an empty list"),
        ({"client_ids": [9101, 0]}, "client_ids[1]: expected a positive whole number such as 123, got zero or a negative number"),
        ({"client_ids": [-5]}, "client_ids[0]: expected a positive whole number such as 123, got zero or a negative number"),
        ({"query": " "}, "query: must not be empty or whitespace only"),
        ({"created_since": "2026-01-01T00:00:00"}, "created_since: '2026-01-01T00:00:00' has no UTC offset"),
        ({"created_before": "soon"}, "created_before: 'soon' is not an ISO 8601 datetime"),
        ({"updated_since": ""}, "updated_since: expected an ISO 8601 datetime with a UTC offset"),
        ({"updated_before": "2026-04-01"}, "updated_before: '2026-04-01' has no UTC offset"),
        ({"cursor": ""}, "cursor: must not be empty or whitespace only"),
    ],
)
async def test_list_agents_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, arguments, fragment):
    assert fragment in await call_tool_error(server, "list_agents", arguments)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("status", [1, 2, 3, 4, 6])
async def test_every_device_status_of_the_scale_is_sent(server, mock_gorelo, status):
    mock_gorelo.on("GET", AGENTS, paged_envelope([agent_record()]))
    result = await call_tool(server, "list_agents", {"status_ids": [status]})
    assert mock_gorelo.last.query == {"StatusIds": str(status), "PageSize": "100"}
    assert result["filters"] == {"status_ids": [status]}


async def test_the_whole_device_scale_goes_in_one_filter_in_the_order_given(server, mock_gorelo):
    mock_gorelo.on("GET", AGENTS, paged_envelope([]))
    result = await call_tool(server, "list_agents", {"status_ids": [6, 1, 2, 3, 4]})
    assert mock_gorelo.last.query == {"StatusIds": "6,1,2,3,4", "PageSize": "100"}
    assert result["filters"] == {"status_ids": [6, 1, 2, 3, 4]}


@pytest.mark.parametrize("bad", [0, -1, -7, 5, 7, 99, 100000])
async def test_a_device_status_outside_the_scale_is_refused_with_the_scale_and_sends_nothing(server, mock_gorelo, bad):
    text = await call_tool_error(server, "list_agents", {"status_ids": [2, bad]})
    assert text == f"status_ids[1]: expected {AGENT_SCALE}, got {bad}"
    assert mock_gorelo.requests == []


async def test_a_device_status_above_int64_keeps_the_id_message(server, mock_gorelo):
    text = await call_tool_error(server, "list_agents", {"status_ids": [2**63]})
    assert text.startswith("status_ids[0]: expected a positive whole number such as 123, got a number above ")
    assert mock_gorelo.requests == []


async def test_up_to_100_device_status_ids_are_sent_and_101_are_refused(server, mock_gorelo):
    mock_gorelo.on("GET", AGENTS, paged_envelope([]))
    await call_tool(server, "list_agents", {"status_ids": [2] * 100})
    assert mock_gorelo.last.query["StatusIds"] == ",".join(["2"] * 100)
    mock_gorelo.reset()
    text = await call_tool_error(server, "list_agents", {"status_ids": [2] * 101})
    assert text == "status_ids: at most 100 ids, got 101"
    assert mock_gorelo.requests == []


async def test_the_status_ids_text_the_model_reads_is_built_from_the_table_the_check_uses(server):
    assert assets_module.AGENT_STATUS_SCALE == AGENT_SCALE and assets_module.AGENT_STATUS_IDS_MAX == 100
    tool = next(t for t in await list_tools(server) if t.name == "list_agents")
    text = tool.inputSchema["properties"]["status_ids"]["description"]
    assert AGENT_SCALE in text and "Up to 100 ids" in text and "any other id is refused" in text


@pytest.mark.skipif(not LATEST_SPEC.exists(), reason="backups/swagger-latest.json is missing")
def test_the_device_status_scale_is_the_one_in_the_spec_text():
    parameters = json.loads(LATEST_SPEC.read_text(encoding="utf-8"))["paths"]["/v1/assets/agents"]["get"]["parameters"]
    text = flat(next(p for p in parameters if p["name"] == "StatusIds")["description"])
    found = re.search(r"to include: (.*?)\. Up to (\d+) ids; any other value is a 400", text)
    assert found, text
    scale = {int(n): label for n, label in re.findall(r"(\d+) ([A-Za-z ]+?)(?:, |$)", found.group(1))}
    # contract 05200951c89e renamed two labels in the text (2 Active -> Online, 3 Inactive -> Offline); the ids are the same.
    assert scale == assets_module.AGENT_STATUS_LABELS and int(found.group(2)) == assets_module.AGENT_STATUS_IDS_MAX


@pytest.mark.parametrize(
    "property_name, param",
    [
        ("StatusIds", "status_ids"),
        ("ClientIds", "client_ids"),
        ("Query", "query"),
        ("CreatedSince", "created_since"),
        ("UpdatedBefore", "updated_before"),
        ("PageSize", "page_size"),
        ("Cursor", "cursor"),
    ],
)
async def test_list_agents_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("GET", AGENTS, error_envelope(400, [("070101", "Rejected value.", property_name)]))
    text = await call_tool_error(server, "list_agents", {})
    assert text == trace(f"Gorelo rejected list_agents (HTTP 400, code 070101): {param}: Rejected value.")


async def test_list_agents_refuses_the_legacy_lowercase_body_instead_of_returning_zero_rows(server, mock_gorelo):
    mock_gorelo.on("GET", AGENTS, {"data": [{"id": "x"}], "nextCursor": None, "hasMore": False})
    text = await call_tool_error(server, "list_agents", {})
    assert text.startswith("Gorelo returned an unexpected response for list_agents")


# --------------------------------------------------------------------------
# list_agents: view
# --------------------------------------------------------------------------

SUMMARY_FIELDS = [
    "Id", "Name", "DisplayName", "Description", "ClientId", "Status", "Os", "OsName", "OsVersion", "LastLoggedOnUser",
    "LastBootUpTime", "LastDisconnectDateTime", "SerialNumber", "SecurityPosture",
]


def posture_item(passing=True, item_id=1, name="Up To Date"):
    return {"Id": item_id, "Name": name, "Passing": passing}


def posture(**items):
    """A SecurityPosture where every item passes unless `items` (antivirus=..., firewall=..., patches=..., apps=...) replaces it."""
    base = {"Antivirus": posture_item(), "Firewall": posture_item(item_id=4, name="Enabled"), "Patches": posture_item(), "Apps": posture_item()}
    base.update({key.capitalize(): value for key, value in items.items()})
    return base


def full_row(n=1, **extra):
    """A list row with every field of AgentAssetListItemResponse that matters here (shapes measured live on 2026-11-09)."""
    row = agent_record(
        n,
        Description="Front desk",
        Os="Windows",
        OsName="Microsoft Windows 11 Pro",
        OsType="Windows Workstation",
        OsVersion="10.0.26100",
        LastLoggedOnUser="jo",
        LastBootUpTime="2026-11-01T07:00:00Z",
        LastDisconnectDateTime=None,
        SerialNumber="SN-1",
        SecurityPosture=posture(),
        Cpu="i7",
        PublicIPAddress="203.0.113.5",
    )
    row.update(extra)
    return row


def test_the_agent_summary_fields_are_pinned_and_are_fields_of_the_spec_model(spec_index):
    assert list(assets_module.AGENT_SUMMARY_FIELDS) == SUMMARY_FIELDS
    assert set(SUMMARY_FIELDS) <= set(spec_index.schema("AgentAssetListItemResponse")["fields"])
    assert {"Antivirus", "Firewall", "Patches", "Apps"} == set(spec_index.schema("SecurityPostureModel")["fields"])
    assert set(spec_index.schema("SecurityPostureStatusModel")["fields"]) >= {"Id", "Name", "Passing"}


def test_the_agent_list_docstring_names_the_posture_and_the_times_and_points_to_search_agents():
    text = flat(assets_module.list_agents.__doc__)
    for fragment in (
        "SecurityPosture ({Antivirus, Firewall, Patches, Apps}, each {Id, Name, Passing})",
        "LastDisconnectDateTime",
        "LastBootUpTime",
        "LastLoggedOnUser",
        "use search_agents",
    ):
        assert fragment in text, fragment
    assert len(text) <= 900


@pytest.mark.parametrize("name, default", [("list_agents", "full"), ("search_agents", "summary")])
async def test_the_view_parameter_is_full_or_summary_in_that_order(server, name, default):
    tool = next(t for t in await list_tools(server) if t.name == name)
    view = tool.inputSchema["properties"]["view"]
    assert view["enum"] == ["full", "summary"] and view["default"] == default
    assert view["description"] and len(view["description"]) <= 220


async def test_list_agents_summary_keeps_the_named_fields_in_order(server, mock_gorelo):
    rows = [full_row(1), full_row(2)]
    del rows[1]["Description"]  # a missing field is left out, never invented
    rows[1]["LastDisconnectDateTime"] = "2026-11-06T14:08:33.207Z"
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows, total_count=2))
    result = await call_tool(server, "list_agents", {"view": "summary", "client_ids": [9101]})
    assert mock_gorelo.last.query == {"ClientIds": "9101", "PageSize": "100"}  # view is not a Gorelo parameter
    assert [list(item) for item in result["items"]] == [SUMMARY_FIELDS, [n for n in SUMMARY_FIELDS if n != "Description"]]
    assert result["items"][0] == {name: rows[0][name] for name in SUMMARY_FIELDS}  # a null stays null
    assert result["items"][0]["LastDisconnectDateTime"] is None
    for dropped in ("Cpu", "PublicIPAddress", "OsType", "LocationId", "WarrantyEndDate", "CreatedOn", "SerialNo"):
        assert all(dropped not in item for item in result["items"])
    assert result["filters"] == {"client_ids": [9101], "view": "summary"}
    assert (result["count"], result["total_count"], result["has_more"], result["page_size"]) == (2, 2, False, 100)


@pytest.mark.parametrize("arguments", [{}, {"view": "full"}])
async def test_list_agents_full_view_is_unchanged_and_keeps_view_out_of_filters(server, mock_gorelo, arguments):
    rows = [full_row(1)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "list_agents", arguments)
    assert result["items"] == rows and result["filters"] == {}


@pytest.mark.parametrize("bad", ["brief", "", "SUMMARY", 1])
async def test_list_agents_refuses_a_view_that_is_not_full_or_summary(server, mock_gorelo, bad):
    await call_tool_error(server, "list_agents", {"view": bad})
    assert mock_gorelo.requests == []


async def test_list_agents_summary_of_a_row_that_is_not_an_object_is_a_shape_error(server, mock_gorelo):
    mock_gorelo.on("GET", AGENTS, paged_envelope([full_row(1), "oops"]))
    text = await call_tool_error(server, "list_agents", {"view": "summary"})
    assert "list_agents" in text and "oops" not in text


# --------------------------------------------------------------------------
# search_agents
# --------------------------------------------------------------------------

NOW = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)
ISO = "%Y-%m-%dT%H:%M:%SZ"


@pytest.fixture
def clock(monkeypatch):
    """The module clock of search_agents, fixed at NOW; `calls` counts how often it was read."""
    calls = []

    def fake_now():
        calls.append(1)
        return NOW

    monkeypatch.setattr(assets_module, "_now", fake_now)
    return calls


def ago(**delta):
    return (NOW - timedelta(**delta)).strftime(ISO)


def offline_row(n=1, disconnect=None, status=(3, "Offline"), **extra):
    return full_row(n, Status={"Id": status[0], "Name": status[1]}, LastDisconnectDateTime=disconnect, **extra)


def ids_of(result):
    return [item["Id"] for item in result["items"]]


def test_the_real_clock_is_an_aware_utc_time():
    moment = assets_module._now()
    assert moment.tzinfo is not None and moment.utcoffset() == timedelta(0)
    assert abs(moment - datetime.now(timezone.utc)) < timedelta(seconds=5)


def test_search_agents_is_a_core_read_tool_that_declares_only_the_agent_list():
    spec = next(s for s in REGISTRY.specs if s.name == "search_agents")
    assert (spec.toolset, spec.kind, spec.ops) == ("core", "read", ["GET /v1/assets/agents"])
    assert spec.field_map == {"client_ids": "ClientIds", "status_ids": "StatusIds", "query": "Query"}


async def test_search_agents_texts_stay_within_the_caps(server):
    tool = next(t for t in await list_tools(server) if t.name == "search_agents")
    assert len(tool.description) <= 900
    assert all(0 < len(p["description"]) <= 220 for p in tool.inputSchema["properties"].values())
    text = flat(tool.description)
    for fragment in ("macOS agents report N/A (passing)", "one Gorelo request per 200 devices", "use list_agents", "AND"):
        assert fragment in text, fragment
    # what the counts mean, the returned note, and what to do when the scan saw the set change
    for fragment in (
        "total_count is Gorelo's count for client_ids, status_ids and query, not the matches",
        "matched counts the rows meeting the row conditions",
        "count_mismatch, note, filters",
        "count_mismatch true: agents changed during the scan, matches may be missing, repeat",
    ):
        assert fragment in text, fragment
    assert "Paging:" not in text and "Side effects:" not in text
    properties = tool.inputSchema["properties"]
    assert properties["posture_failing"]["items"]["enum"] == ["antivirus", "firewall", "patches", "apps"]
    assert (properties["limit"]["default"], properties["offline_days"]["type"]) == (100, "integer")


async def test_search_agents_sends_the_server_filters_and_reads_pages_of_200(server, mock_gorelo, clock):
    mock_gorelo.on("GET", AGENTS, paged_envelope([full_row(1)]))
    result = await call_tool(
        server, "search_agents", {"client_ids": [9101, 9102], "status_ids": [1, 3], "query": "HOST", "os": "windows"}
    )
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("GET", AGENTS)]
    assert mock_gorelo.last.query == {"ClientIds": "9101,9102", "StatusIds": "1,3", "Query": "HOST", "PageSize": "200"}
    assert result["filters"] == {
        "client_ids": [9101, 9102], "status_ids": [1, 3], "query": "HOST", "os": "windows", "limit": 100,
    }  # view is the default (summary), so it is not echoed


async def test_search_agents_follows_every_page_and_reports_the_scan(server, mock_gorelo, clock):
    pages = [[full_row(1), full_row(2, Os="MacOS", OsName="macOS", OsType="MacOS Workstation")], [full_row(3)]]
    mock_gorelo.on("GET", AGENTS, paged_responder(pages, total_count=3))
    result = await call_tool(server, "search_agents", {"os": "windows"})
    assert [r.query for r in mock_gorelo.requests] == [{"PageSize": "200"}, {"PageSize": "200", "Cursor": "c1"}]
    assert ids_of(result) == [uid(1), uid(3)]  # Gorelo's order
    assert (result["matched"], result["scanned"], result["count"], result["total_count"]) == (2, 3, 2, 3)
    assert (result["truncated"], result["complete_scan"], result["count_mismatch"]) == (False, True, False)
    assert "note" not in result


async def test_search_agents_puts_items_last_after_the_scan_flags_and_the_note(server, mock_gorelo, clock):
    mock_gorelo.on("GET", AGENTS, paged_envelope([full_row(1), full_row(2), full_row(3)]))
    result = await call_tool(server, "search_agents", {"os": "windows", "limit": 1})
    assert "note" in result and result["truncated"] is True
    keys = list(result)
    assert keys[-1] == "items" and len(result["items"]) == 1
    assert {"truncated", "matched", "scanned", "note"} <= set(keys[:-1])


@pytest.mark.parametrize("item", ["antivirus", "firewall", "patches", "apps"])
async def test_each_posture_item_matches_when_it_alone_is_failing(server, mock_gorelo, clock, item):
    failing = posture(**{item: posture_item(False, 3, "Out of Date")})
    rows = [full_row(1), full_row(2, SecurityPosture=failing)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"posture_failing": [item]})
    assert ids_of(result) == [uid(2)] and result["matched"] == 1
    # the other three items do not match this row
    others = [name for name in ("antivirus", "firewall", "patches", "apps") if name != item]
    result = await call_tool(server, "search_agents", {"posture_failing": others})
    assert result["items"] == [] and result["matched"] == 0 and "note" not in result
    assert result["filters"]["posture_failing"] == others


async def test_posture_failing_matches_when_any_named_item_fails(server, mock_gorelo, clock):
    rows = [
        full_row(1, SecurityPosture=posture(patches=posture_item(False, 3, "Out of Date"))),
        full_row(2, SecurityPosture=posture(apps=posture_item(False, 6, "Missing"))),
        full_row(3, SecurityPosture=posture(firewall=posture_item(False, 6, "Missing"))),
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"posture_failing": ["patches", "apps"]})
    assert ids_of(result) == [uid(1), uid(2)]


async def test_a_macos_agent_with_every_posture_item_n_a_never_matches(server, mock_gorelo, clock):
    na = posture_item(True, 8, "N/A")
    mac = full_row(1, Os="MacOS", OsName="macOS", SecurityPosture=posture(antivirus=na, firewall=na, patches=na, apps=na))
    mock_gorelo.on("GET", AGENTS, paged_envelope([mac]))
    result = await call_tool(server, "search_agents", {"posture_failing": ["antivirus", "firewall", "patches", "apps"]})
    assert result["items"] == [] and result["matched"] == 0 and result["scanned"] == 1 and "note" not in result


async def test_a_posture_item_that_is_missing_or_not_a_boolean_does_not_match_and_is_counted(server, mock_gorelo, clock):
    rows = [
        full_row(1, SecurityPosture={"Firewall": posture_item(), "Patches": posture_item(), "Apps": posture_item()}),  # Antivirus missing
        full_row(2, SecurityPosture=posture(antivirus={"Id": 6, "Name": "Missing", "Passing": "false"})),  # text, not a bool
        full_row(3, SecurityPosture=posture(antivirus={"Id": 6, "Name": "Missing", "Passing": None})),
        full_row(4, SecurityPosture=posture(antivirus={"Id": 6, "Name": "Missing"})),  # no Passing
        full_row(5, SecurityPosture=posture(antivirus="Missing")),  # the item is not an object
        full_row(6, SecurityPosture=None),
        full_row(7, SecurityPosture="n/a"),
        {k: v for k, v in full_row(8).items() if k != "SecurityPosture"},
        full_row(9, SecurityPosture=posture(antivirus=posture_item(False, 6, "Missing"))),  # the one real match
        full_row(10),  # readable and passing: not counted
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"posture_failing": ["antivirus"]})
    assert ids_of(result) == [uid(9)] and result["matched"] == 1 and result["scanned"] == 10
    assert result["note"] == (
        "8 agents have a named SecurityPosture item that is missing or has no true/false Passing; they are not counted as failing"
    )


async def test_an_unreadable_item_does_not_count_when_another_named_item_already_fails(server, mock_gorelo, clock):
    row = full_row(1, SecurityPosture=posture(antivirus=posture_item(False, 6, "Missing"), firewall=None))
    mock_gorelo.on("GET", AGENTS, paged_envelope([row]))
    result = await call_tool(server, "search_agents", {"posture_failing": ["antivirus", "firewall"]})
    assert ids_of(result) == [uid(1)] and "note" not in result


async def test_an_unreadable_item_that_is_not_named_is_not_counted(server, mock_gorelo, clock):
    row = full_row(1, SecurityPosture=posture(apps=None))
    mock_gorelo.on("GET", AGENTS, paged_envelope([row]))
    result = await call_tool(server, "search_agents", {"posture_failing": ["antivirus"]})
    assert result["items"] == [] and "note" not in result


async def test_offline_days_boundary_is_exactly_n_whole_days_of_24_hours(server, mock_gorelo, clock):
    rows = [
        offline_row(1, ago(days=7)),  # exactly 7 days: matches
        offline_row(2, ago(days=7, seconds=-1)),  # one second short of 7 days: no
        offline_row(3, ago(days=7, seconds=1)),  # one second over: yes
        offline_row(4, ago(days=30)),
        offline_row(5, ago(hours=1)),
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"offline_days": 7})
    assert ids_of(result) == [uid(1), uid(3), uid(4)] and result["matched"] == 3
    assert len(clock) == 1  # one reading of the clock per call
    one = await call_tool(server, "search_agents", {"offline_days": 1})
    assert ids_of(one) == [uid(1), uid(2), uid(3), uid(4)]


async def test_offline_days_never_matches_an_online_agent_whatever_its_disconnect_time(server, mock_gorelo, clock):
    rows = [
        offline_row(1, ago(days=90), status=(2, "Online")),
        offline_row(2, None, status=(2, "Online")),
        offline_row(3, "garbage", status=(2, "Online")),
        offline_row(4, ago(days=90), status=(3, "Offline")),
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"offline_days": 1})
    assert ids_of(result) == [uid(4)] and "note" not in result  # an Online row is no doubt, so it is not counted


@pytest.mark.parametrize("status", [(1, "Unreachable"), (3, "Offline"), (4, "Pending Delete"), (6, "Pending client inactive")])
async def test_every_status_but_online_can_match_offline_days(server, mock_gorelo, clock, status):
    mock_gorelo.on("GET", AGENTS, paged_envelope([offline_row(1, ago(days=3), status=status)]))
    result = await call_tool(server, "search_agents", {"offline_days": 2})
    assert ids_of(result) == [uid(1)]


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-11-06T14:08:33.207Z",  # three fraction digits
        "2026-11-06T14:08:33.20Z",  # two
        "2026-11-06T14:08:33Z",  # none
        "2026-11-06T16:08:33.207+02:00",  # another offset, converted
    ],
)
async def test_the_disconnect_formats_gorelo_sends_are_read_as_utc(server, mock_gorelo, clock, stamp):
    mock_gorelo.on("GET", AGENTS, paged_envelope([offline_row(1, stamp)]))
    assert ids_of(await call_tool(server, "search_agents", {"offline_days": 2})) == [uid(1)]  # 2 days 21 hours old
    assert await call_tool(server, "search_agents", {"offline_days": 3}) is not None
    assert ids_of(await call_tool(server, "search_agents", {"offline_days": 3})) == []


async def test_a_not_online_agent_without_a_usable_disconnect_time_never_matches_and_is_counted(server, mock_gorelo, clock):
    rows = [
        offline_row(1, None),
        offline_row(2, "2026-10-01T00:00:00"),  # no UTC offset: nothing is guessed
        offline_row(3, "last tuesday"),
        offline_row(4, 12345),
        offline_row(5, ""),
        offline_row(6, ago(days=40)),  # the real match
        offline_row(7, ago(days=40), status=(2, "Online")),  # Online: no doubt, not counted
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"offline_days": 10})
    assert ids_of(result) == [uid(6)] and result["matched"] == 1
    assert result["note"] == (
        "5 agents have no known Status Id or, when not Online, no LastDisconnectDateTime with a UTC offset; "
        "they never match offline_days"
    )


async def test_an_agent_without_a_readable_status_never_matches_offline_days_and_is_counted(server, mock_gorelo, clock):
    rows = [
        full_row(1, Status=None, LastDisconnectDateTime=ago(days=50)),
        full_row(2, Status={"Id": "3", "Name": "Offline"}, LastDisconnectDateTime=ago(days=50)),
        full_row(3, Status={"Id": True}, LastDisconnectDateTime=ago(days=50)),
        {k: v for k, v in offline_row(4, ago(days=50)).items() if k != "Status"},
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"offline_days": 1})
    assert result["items"] == [] and result["note"].startswith("4 agents have no known Status Id")


@pytest.mark.parametrize("status_id", [0, 5, 7, 99, -1])
async def test_a_status_id_off_the_scale_is_unreadable_for_offline_days_and_counted(server, mock_gorelo, clock, status_id):
    rows = [
        offline_row(1, ago(days=50), status=(status_id, "Something new")),  # not Online, but not known either: no match
        offline_row(2, ago(days=50), status=(3, "Offline")),  # the real match
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"offline_days": 1})
    assert ids_of(result) == [uid(2)] and result["matched"] == 1
    assert result["note"] == (
        "1 agents have no known Status Id or, when not Online, no LastDisconnectDateTime with a UTC offset; "
        "they never match offline_days"
    )


async def test_a_status_id_off_the_scale_is_not_counted_when_another_condition_rules_the_row_out(server, mock_gorelo, clock):
    rows = [offline_row(1, ago(days=50), status=(9, "Something new"), Os="MacOS", OsName="macOS", OsType="MacOS Workstation")]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"offline_days": 1, "os": "windows"})
    assert result["items"] == [] and "note" not in result


def test_every_status_id_of_the_scale_is_known_to_the_offline_test():
    cutoff = NOW
    for status_id in assets_module.AGENT_STATUS_LABELS:
        verdict = assets_module._row_offline({"Status": {"Id": status_id}, "LastDisconnectDateTime": "2020-01-01T00:00:00Z"}, cutoff)
        assert verdict is (status_id != 2), status_id


async def test_a_disconnect_time_in_the_future_does_not_match(server, mock_gorelo, clock):
    mock_gorelo.on("GET", AGENTS, paged_envelope([offline_row(1, (NOW + timedelta(days=2)).strftime(ISO))]))
    result = await call_tool(server, "search_agents", {"offline_days": 1})
    assert result["items"] == [] and "note" not in result


@pytest.mark.parametrize(
    "text, key",
    [("windows", "Os"), ("MACOS", "Os"), ("pro", "OsName"), ("11 PRO", "OsName"), ("workstation", "OsType"), ("Server", "OsType")],
)
async def test_os_is_a_case_insensitive_substring_of_os_osname_or_ostype(server, mock_gorelo, clock, text, key):
    rows = [
        full_row(1, Os="Windows", OsName="Microsoft Windows 11 Pro", OsType="Windows Workstation"),
        full_row(2, Os="MacOS", OsName="macOS", OsType="MacOS Workstation"),
        full_row(3, Os="Windows", OsName="Microsoft Windows Server 2022", OsType="Windows Server"),
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"os": f"  {text} "})
    expected = [row["Id"] for row in rows if text.casefold() in row[key].casefold()]
    assert expected and ids_of(result) == expected
    assert result["filters"]["os"] == text  # shown trimmed, with the case the caller used


async def test_os_matches_on_any_of_the_three_fields_that_hold_text(server, mock_gorelo, clock):
    rows = [{k: v for k, v in full_row(2).items() if k != "Os"}]  # still has OsName and OsType
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"os": "windows"})
    assert ids_of(result) == [uid(2)] and "note" not in result


async def test_a_row_with_no_text_in_os_osname_and_ostype_is_unreadable_for_os_and_counted(server, mock_gorelo, clock):
    rows = [
        full_row(1, Os=None, OsName=5, OsType=["Windows"]),  # none of the three is text
        {k: v for k, v in full_row(2).items() if k not in ("Os", "OsName", "OsType")},  # none is present
        full_row(3, Os=None, OsName=None, OsType=None),
        full_row(4),  # the real match
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"os": "windows"})
    assert ids_of(result) == [uid(4)] and result["matched"] == 1
    assert result["note"] == "3 agents have no text in Os, OsName and OsType; they never match os"


async def test_an_empty_string_is_readable_for_os_and_does_not_match(server, mock_gorelo, clock):
    rows = [full_row(1, Os="", OsName="", OsType=""), full_row(2, Os=None, OsName="", OsType=None)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"os": "windows"})
    assert result["items"] == [] and "note" not in result


async def test_a_text_in_one_field_that_does_not_match_is_not_unreadable_even_when_the_others_are_missing(server, mock_gorelo, clock):
    rows = [full_row(1, Os="MacOS", OsName=None, OsType=None)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"os": "windows"})
    assert result["items"] == [] and "note" not in result


async def test_an_unreadable_os_is_counted_only_when_no_other_condition_rules_the_row_out(server, mock_gorelo, clock):
    rows = [
        offline_row(1, ago(days=20), Os=None, OsName=None, OsType=None),  # os unreadable, offline holds: counted
        offline_row(2, ago(days=2), Os=None, OsName=None, OsType=None),  # not offline long enough: no doubt
        offline_row(3, None, Os=None, OsName=None, OsType=None),  # os and offline both unreadable: counted in both
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"os": "windows", "offline_days": 14})
    assert result["items"] == [] and result["matched"] == 0
    assert result["note"] == (
        "1 agents have no known Status Id or, when not Online, no LastDisconnectDateTime with a UTC offset; "
        "they never match offline_days; 2 agents have no text in Os, OsName and OsType; they never match os"
    )


async def test_all_conditions_must_hold_together(server, mock_gorelo, clock):
    bad = posture(patches=posture_item(False, 3, "Out of Date"))
    rows = [
        offline_row(1, ago(days=20), SecurityPosture=bad),  # all three
        offline_row(2, ago(days=20), SecurityPosture=bad, Os="MacOS", OsName="macOS", OsType="MacOS Workstation"),  # not Windows
        offline_row(3, ago(days=2), SecurityPosture=bad),  # not offline long enough
        offline_row(4, ago(days=20)),  # posture passes
        offline_row(5, ago(days=20), status=(2, "Online"), SecurityPosture=bad),  # online
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(
        server, "search_agents", {"posture_failing": ["patches"], "offline_days": 14, "os": "windows"}
    )
    assert ids_of(result) == [uid(1)] and result["matched"] == 1 and result["scanned"] == 5
    assert result["filters"] == {"posture_failing": ["patches"], "offline_days": 14, "os": "windows", "limit": 100}


async def test_an_unreadable_row_is_counted_only_when_no_other_condition_rules_it_out(server, mock_gorelo, clock):
    bad = posture(patches=posture_item(False, 3, "Out of Date"))
    rows = [
        offline_row(1, None, SecurityPosture=bad),  # offline unreadable, os and posture hold: counted
        offline_row(2, None, SecurityPosture=bad, Os="MacOS", OsName="macOS", OsType="MacOS Workstation"),  # not Windows: no doubt
        offline_row(3, None),  # posture passes: no doubt
        offline_row(4, ago(days=20), SecurityPosture=posture(patches=None)),  # posture unreadable, others hold: counted
        offline_row(5, None, SecurityPosture=posture(patches=None)),  # both unreadable: counted in both
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(
        server, "search_agents", {"posture_failing": ["patches"], "offline_days": 14, "os": "windows"}
    )
    assert result["items"] == [] and result["matched"] == 0
    assert result["note"] == (
        "2 agents have a named SecurityPosture item that is missing or has no true/false Passing; they are not counted as failing; "
        "2 agents have no known Status Id or, when not Online, no LastDisconnectDateTime with a UTC offset; "
        "they never match offline_days"
    )


async def test_limit_cuts_the_rows_and_says_matched_was_more(server, mock_gorelo, clock):
    rows = [offline_row(n, ago(days=10 + n)) for n in range(1, 6)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"offline_days": 5, "limit": 2})
    assert ids_of(result) == [uid(1), uid(2)]  # Gorelo's order, not sorted by age
    assert (result["count"], result["matched"], result["scanned"], result["truncated"]) == (2, 5, 5, True)
    assert result["complete_scan"] is True and result["filters"]["limit"] == 2
    assert result["note"] == "5 agents matched and 2 are returned: raise limit (max 500) or narrow the filters"


async def test_a_limit_equal_to_the_matches_is_not_truncated(server, mock_gorelo, clock):
    rows = [offline_row(n, ago(days=10)) for n in (1, 2)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"offline_days": 5, "limit": 2})
    assert result["count"] == 2 and result["truncated"] is False and "note" not in result


async def test_the_scan_stops_at_2000_agents_and_says_so(server, mock_gorelo, clock):
    def page(start):
        return [{"Id": uid(start + i), "Os": "Windows", "Status": {"Id": 2}} for i in range(200)]

    pages = [page(1 + 200 * index) for index in range(11)]
    mock_gorelo.on("GET", AGENTS, paged_responder(pages, total_count=2200))
    result = await call_tool(server, "search_agents", {"os": "windows", "limit": 5})
    assert len(mock_gorelo.requests) == 10  # 200 rows per request, no early stop, the cap ends the scan
    assert (result["scanned"], result["matched"], result["count"]) == (2000, 2000, 5)
    assert (result["truncated"], result["complete_scan"], result["total_count"]) == (True, False, 2200)
    assert "2000 agents matched and 5 are returned" in result["note"]
    assert "the scan stopped after 2000 agents (cap 2000) of 2200, so matched counts only those" in result["note"]


async def test_a_scan_that_ends_exactly_at_2000_agents_is_complete(server, mock_gorelo, clock):
    pages = [[{"Id": uid(1 + 200 * index + i), "Os": "Linux"} for i in range(200)] for index in range(10)]
    pages[9][199]["Os"] = "Windows"
    mock_gorelo.on("GET", AGENTS, paged_responder(pages, total_count=2000))
    result = await call_tool(server, "search_agents", {"os": "windows", "limit": 500})
    assert len(mock_gorelo.requests) == 10 and result["matched"] == 1
    assert (result["scanned"], result["complete_scan"], result["truncated"]) == (2000, True, False)
    assert "stopped" not in result.get("note", "")


async def test_a_total_that_differs_from_the_rows_read_is_reported(server, mock_gorelo, clock):
    mock_gorelo.on("GET", AGENTS, paged_envelope([full_row(1)], total_count=3))
    result = await call_tool(server, "search_agents", {"os": "windows"})
    assert result["count_mismatch"] is True
    assert result["note"] == "Gorelo reported 3 agents but 1 rows were read (agents changed during the scan): repeat the search"
    assert "matches" not in result["note"]  # Gorelo's number counts agents of the server filters, not matches


async def test_a_total_below_the_rows_read_is_reported_too(server, mock_gorelo, clock):
    rows = [full_row(n) for n in (1, 2, 3)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows, total_count=1))
    result = await call_tool(server, "search_agents", {"os": "windows"})
    assert (result["count_mismatch"], result["total_count"], result["scanned"], result["matched"]) == (True, 1, 3, 3)
    assert result["complete_scan"] is True and result["truncated"] is False
    assert result["note"] == "Gorelo reported 1 agents but 3 rows were read (agents changed during the scan): repeat the search"


async def test_total_count_is_gorelos_count_for_the_server_filters_and_matched_counts_the_row_conditions(server, mock_gorelo, clock):
    rows = [full_row(1), full_row(2, Os="MacOS", OsName="macOS", OsType="MacOS Workstation")]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "search_agents", {"os": "windows"})
    assert (result["total_count"], result["scanned"], result["matched"], result["count"]) == (2, 2, 1, 1)


async def test_the_summary_view_is_the_default_and_the_full_view_returns_the_rows_unchanged(server, mock_gorelo, clock):
    rows = [full_row(1, Description="Front desk")]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    summary = await call_tool(server, "search_agents", {"os": "windows"})
    assert [list(item) for item in summary["items"]] == [[n for n in SUMMARY_FIELDS if n in rows[0]]]
    assert summary["items"][0]["SecurityPosture"] == rows[0]["SecurityPosture"]
    assert "Cpu" not in summary["items"][0] and "view" not in summary["filters"]  # the default is not echoed
    explicit = await call_tool(server, "search_agents", {"os": "windows", "view": "summary"})
    assert explicit == summary
    full = await call_tool(server, "search_agents", {"os": "windows", "view": "full"})
    assert full["items"] == rows and full["filters"]["view"] == "full"  # shown only when it is not the default


async def test_matches_are_counted_on_whole_rows_whatever_the_view(server, mock_gorelo, clock):
    rows = [offline_row(n, ago(days=9)) for n in (1, 2, 3)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    for view in ("summary", "full"):
        result = await call_tool(server, "search_agents", {"offline_days": 9, "view": view, "limit": 2})
        assert (result["matched"], result["count"]) == (3, 2)


async def test_search_agents_with_no_match_is_an_empty_answer_with_its_scan(server, mock_gorelo, clock):
    mock_gorelo.on("GET", AGENTS, paged_envelope([full_row(1), full_row(2)]))
    result = await call_tool(server, "search_agents", {"posture_failing": ["apps"]})
    assert result["items"] == [] and (result["count"], result["matched"], result["scanned"]) == (0, 0, 2)
    assert result["truncated"] is False and result["complete_scan"] is True


async def test_search_agents_refuses_only_when_nothing_narrows_the_scan(server, mock_gorelo, clock):
    for arguments in ({}, {"status_ids": [2], "limit": 5, "view": "full"}):
        text = await call_tool_error(server, "search_agents", arguments)
        assert text == (
            "nothing narrows the search: give a row condition (posture_failing, offline_days or os), or client_ids or "
            "query to list one client's or one name's devices; for a plain page of devices use list_agents"
        )
    assert mock_gorelo.requests == [] and clock == []


async def test_search_agents_with_only_client_ids_returns_every_device_of_the_client_in_the_summary_view(
    server, mock_gorelo, clock
):
    pages = [[full_row(1), offline_row(2, ago(days=30))], [full_row(3, Os="MacOS")]]
    mock_gorelo.on("GET", AGENTS, paged_responder(pages, total_count=3))
    result = await call_tool(server, "search_agents", {"client_ids": [9101]})
    assert [r.query for r in mock_gorelo.requests] == [
        {"ClientIds": "9101", "PageSize": "200"}, {"ClientIds": "9101", "PageSize": "200", "Cursor": "c1"}
    ]
    assert ids_of(result) == [uid(1), uid(2), uid(3)]
    assert (result["matched"], result["scanned"], result["count"], result["total_count"]) == (3, 3, 3, 3)
    assert (result["truncated"], result["complete_scan"]) == (False, True) and "note" not in result
    assert "Cpu" not in result["items"][0] and "SecurityPosture" in result["items"][0]  # the summary view
    assert result["filters"] == {"client_ids": [9101], "limit": 100}


async def test_search_agents_with_only_query_returns_every_matching_device_and_still_honours_limit(
    server, mock_gorelo, clock
):
    mock_gorelo.on("GET", AGENTS, paged_envelope([full_row(1), full_row(2), full_row(3)]))
    result = await call_tool(server, "search_agents", {"query": "HOST", "limit": 2})
    assert mock_gorelo.last.query == {"Query": "HOST", "PageSize": "200"}
    assert ids_of(result) == [uid(1), uid(2)]
    assert (result["matched"], result["count"], result["truncated"]) == (3, 2, True)
    assert "3 agents matched and 2 are returned" in result["note"]
    assert clock == []  # no offline_days, so the clock is never read


async def test_search_agents_with_an_empty_client_ids_list_is_still_refused_by_name(server, mock_gorelo, clock):
    assert "client_ids: expected at least one id, got an empty list" in await call_tool_error(
        server, "search_agents", {"client_ids": []}
    )
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"posture_failing": []}, "posture_failing: expected a non-empty list of antivirus, firewall, patches, apps"),
        ({"posture_failing": ["antivirus", "antivirus"]}, "posture_failing: each item may be named once; remove the duplicate"),
        ({"posture_failing": ["firewall", "disk"]}, "posture_failing"),
        ({"posture_failing": ["Antivirus"]}, "posture_failing"),
        ({"posture_failing": "antivirus"}, "posture_failing"),
        ({"offline_days": 0, "os": "x"}, "offline_days: must be a whole number from 1 to 3650"),
        ({"offline_days": -3, "os": "x"}, "offline_days: must be a whole number from 1 to 3650"),
        ({"offline_days": 3651, "os": "x"}, "offline_days: must be a whole number from 1 to 3650"),
        ({"offline_days": True}, "offline_days"),
        ({"offline_days": "7"}, "offline_days"),
        ({"offline_days": 7.5}, "offline_days"),
        ({"os": "  "}, "os: must not be empty or whitespace only"),
        ({"os": ""}, "os: must not be empty or whitespace only"),
        ({"os": "x", "limit": 0}, "limit: must be a whole number from 1 to 500"),
        ({"os": "x", "limit": 501}, "limit: must be a whole number from 1 to 500"),
        ({"os": "x", "limit": True}, "limit"),
        ({"os": "x", "limit": "5"}, "limit"),
        ({"os": "x", "client_ids": []}, "client_ids: expected at least one id, got an empty list"),
        ({"os": "x", "client_ids": [True]}, "client_ids"),
        ({"os": "x", "status_ids": [2, 5]}, f"status_ids[1]: expected {AGENT_SCALE}, got 5"),
        ({"os": "x", "status_ids": [2] * 101}, "status_ids: at most 100 ids, got 101"),
        ({"os": "x", "query": " "}, "query: must not be empty or whitespace only"),
        ({"os": "x", "view": "brief"}, "view"),
    ],
)
async def test_search_agents_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, clock, arguments, fragment):
    assert fragment in await call_tool_error(server, "search_agents", arguments)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("property_name, param", [("StatusIds", "status_ids"), ("ClientIds", "client_ids"), ("Query", "query")])
async def test_search_agents_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, clock, property_name, param):
    mock_gorelo.on("GET", AGENTS, error_envelope(400, [("070101", "Rejected value.", property_name)]))
    text = await call_tool_error(server, "search_agents", {"os": "windows"})
    assert text == trace(f"Gorelo rejected search_agents (HTTP 400, code 070101): {param}: Rejected value.")


async def test_search_agents_refuses_a_row_that_is_not_an_object(server, mock_gorelo, clock):
    mock_gorelo.on("GET", AGENTS, paged_envelope([full_row(1), "oops"]))
    text = await call_tool_error(server, "search_agents", {"os": "windows"})
    assert "search_agents" in text and "row 1" in text and "oops" not in text


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# get_agent
# --------------------------------------------------------------------------


async def test_get_agent_reads_one_agent_and_returns_the_record_unchanged(server, mock_gorelo):
    record = agent_record(7)
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(7)}", envelope(record))
    result = await call_tool(server, "get_agent", {"agent_id": uid(7)})
    assert result == record
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", f"/v1/assets/agents/{uid(7)}", {}, b"")
    assert len(mock_gorelo.requests) == 1


# The shape is CustomPropertyValue (contract 1b1c0cec0e9a); the values are invented, because the field types Gorelo uses
# (Type is {Id, Name}) and the formats of their values are not pinned here. Value is the effective value (the saved one, else the
# field's default, else null) and is always text; IsSet says whether a value is saved on the device.
# IsHidden (contract a7954b24844b): Value is always null when it is true; IsSet is still reported.
CUSTOM_PROPERTIES = [
    {"Id": 41, "Variable": "warranty_vendor", "Name": "Warranty vendor", "Type": {"Id": 1, "Name": "Text"}, "Value": "Dell", "IsSet": True, "IsHidden": False},
    {"Id": 42, "Variable": "asset_tag", "Name": "Asset tag", "Type": {"Id": 1, "Name": "Text"}, "Value": None, "IsSet": False, "IsHidden": False},
    {"Id": 43, "Variable": "seats", "Name": "Seats", "Type": {"Id": 2, "Name": "Number"}, "Value": "5", "IsSet": False, "IsHidden": False},
    {"Id": 44, "Variable": "licence_key", "Name": "Licence key", "Type": {"Id": 1, "Name": "Text"}, "Value": None, "IsSet": True, "IsHidden": True},
]


async def test_get_agent_passes_custom_properties_through_unchanged(server, mock_gorelo):
    """The single record carries every device custom field. The tool neither reads nor reshapes them: the order, the Type
    object, a null Value and a default shown with IsSet false all come back as Gorelo sent them."""
    record = agent_record(7, CustomProperties=CUSTOM_PROPERTIES)
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(7)}", envelope(record))
    result = await call_tool(server, "get_agent", {"agent_id": uid(7)})
    assert result == record
    assert result["CustomProperties"] == CUSTOM_PROPERTIES
    assert [entry["Id"] for entry in result["CustomProperties"]] == [41, 42, 43, 44]
    assert [entry["Value"] for entry in result["CustomProperties"]] == ["Dell", None, "5", None]
    assert [entry["IsSet"] for entry in result["CustomProperties"]] == [True, False, False, True]
    assert [entry["IsHidden"] for entry in result["CustomProperties"]] == [False, False, False, True]
    assert len(mock_gorelo.requests) == 1  # one GET: the custom fields are part of the single record


async def test_get_agent_does_not_hide_or_reshape_a_hidden_field(server, mock_gorelo):
    """A hidden field (IsHidden true) has a null Value whatever is saved, and IsSet is still reported: the entry comes back as sent."""
    hidden = {
        "Id": 44, "Variable": "licence_key", "Name": "Licence key", "Type": {"Id": 1, "Name": "Text"},
        "Value": None, "IsSet": True, "IsHidden": True,
    }
    record = agent_record(7, CustomProperties=[hidden])
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(7)}", envelope(record))
    result = await call_tool(server, "get_agent", {"agent_id": uid(7)})
    assert result == record
    assert result["CustomProperties"] == [hidden] and result["CustomProperties"][0]["IsSet"] is True


async def test_get_agent_keeps_an_empty_custom_properties_list(server, mock_gorelo):
    # "Empty only when no custom fields are defined": that is an answer, not a reason to drop the key or to refuse the record
    record = agent_record(7, CustomProperties=[])
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(7)}", envelope(record))
    result = await call_tool(server, "get_agent", {"agent_id": uid(7)})
    assert result == record and result["CustomProperties"] == []


async def test_list_agents_rows_have_no_custom_properties_and_the_tool_fetches_none(server, mock_gorelo):
    rows = [agent_record(1), agent_record(2)]
    assert all("CustomProperties" not in row for row in rows)  # the list shape leaves them out
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows, total_count=2))
    result = await call_tool(server, "list_agents")
    assert result["items"] == rows and all("CustomProperties" not in row for row in result["items"])
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("GET", AGENTS)]  # no get_agent call per row


@pytest.mark.parametrize(
    "given",
    [uid(7).upper(), uid(7).replace("-", ""), uid(7).upper().replace("-", "")],
)
async def test_get_agent_accepts_any_case_and_form_of_the_uuid_and_sends_it_canonically(server, mock_gorelo, given):
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(7)}", envelope(agent_record(7)))
    await call_tool(server, "get_agent", {"agent_id": given})
    assert mock_gorelo.last.path == f"/v1/assets/agents/{uid(7)}"


@pytest.mark.parametrize(
    "bad",
    [
        " ",
        "abc",
        "123",
        "00000001-aaaa-4bbb-8ccc-00000000000z",
        "00000001-aaaa-4bbb-8ccc",
        "..%2F..%2Fassets%2Fagents",
        "../agents",
        f"{uid(7)}/extra",
        f"{uid(7)}?x=1",
        f"  {uid(7)}  ",  # nothing is trimmed or guessed
        f"{uid(7)}\n",
        "{" + uid(7) + "}",
        "urn:uuid:" + uid(7),
    ],
)
async def test_get_agent_rejects_anything_that_is_not_a_uuid_naming_agent_id_and_sends_nothing(server, mock_gorelo, bad):
    text = await call_tool_error(server, "get_agent", {"agent_id": bad})
    assert text == "agent_id: expected a GUID such as 3f2b8c1e-0d4a-4b7e-9a51-2c6d8e9f0a1b, got text that is not a GUID"
    assert mock_gorelo.requests == []


async def test_get_agent_rejects_an_empty_string_without_echoing_it(server, mock_gorelo):
    text = await call_tool_error(server, "get_agent", {"agent_id": ""})
    assert text == "agent_id: expected a GUID such as 3f2b8c1e-0d4a-4b7e-9a51-2c6d8e9f0a1b, got an empty string"
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", [7, 7.5, True, None, ["x"]])
async def test_get_agent_rejects_a_value_that_is_not_text_before_any_http_call(server, mock_gorelo, bad):
    text = await call_tool_error(server, "get_agent", {"agent_id": bad})
    assert "agent_id" in text
    assert mock_gorelo.requests == []


async def test_get_agent_maps_a_missing_agent_to_a_tool_error(server, mock_gorelo):
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(9)}", error_envelope(404, [("070404", "Device not found.")]))
    text = await call_tool_error(server, "get_agent", {"agent_id": uid(9)})
    assert text == trace("Gorelo rejected get_agent (HTTP 404, code 070404): Device not found.")


@pytest.mark.parametrize("property_name", ["agentAssetId", "AgentAssetId"])
async def test_get_agent_maps_a_gorelo_error_about_the_id_to_agent_id(server, mock_gorelo, property_name):
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(9)}", error_envelope(400, [("070101", "The id is not valid.", property_name)]))
    text = await call_tool_error(server, "get_agent", {"agent_id": uid(9)})
    assert text == trace("Gorelo rejected get_agent (HTTP 400, code 070101): agent_id: The id is not valid.")


# What the model reads when Gorelo answers success with no record for an agent id (the text is pinned word for word).
NO_AGENT = (
    "agent_id: Gorelo has no agent with this id (unknown or deleted). For an unknown agent id Gorelo answers success with no "
    "record, unlike other records, which answer 404. Find agents with list_agents; read a custom asset with get_custom_asset."
)
# Measured live on 2026-10-24: an agent id Gorelo does not know answers HTTP 200, IsSuccess true and Data null (the first body).
# The second body has no Data key at all: get_one never told the two apart (the shape error it raised cannot say which one
# Gorelo wrote), so get_agent does not either, and both are the unknown agent.
NO_RECORD_BODIES = [
    pytest.param(envelope(None), id="data-null"),
    pytest.param({"StatusCode": 200, "IsSuccess": True, "Notifications": []}, id="data-missing"),
]


@pytest.mark.parametrize("body", NO_RECORD_BODIES)
async def test_get_agent_says_gorelo_has_no_such_agent_when_it_answers_success_with_no_record(server, mock_gorelo, body):
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(9)}", body)
    text = await call_tool_error(server, "get_agent", {"agent_id": uid(9)})
    assert text == NO_AGENT == assets_module.NO_AGENT_TEXT
    # it names the parameter, says what the answer means and sends the model on: list_agents for agents, get_custom_asset for custom assets
    assert text.startswith("agent_id: Gorelo has no agent with this id (unknown or deleted)")
    assert "Gorelo answers success with no record, unlike other records" in text
    assert "Find agents with list_agents" in text and "read a custom asset with get_custom_asset" in text
    # a plain refusal of a read: not the shape error it used to be, and no word about a write that may have been applied
    for old in ("unexpected response", "refusing to guess", "Data is null", "verify", "may or may not", "Gorelo returned", "Gorelo rejected"):
        assert old not in text, old
    assert [(r.method, r.path, r.query, r.content) for r in mock_gorelo.requests] == [("GET", f"/v1/assets/agents/{uid(9)}", {}, b"")]


def test_the_no_agent_text_names_only_tools_and_parameters_that_exist():
    tools_by_name = {s.name: s for s in REGISTRY.specs}
    names = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", NO_AGENT))
    assert names == {"agent_id", "list_agents", "get_custom_asset"}
    assert "agent_id" in inspect.signature(tools_by_name["get_agent"].fn).parameters  # the parameter the text names
    assert names - {"agent_id"} <= set(tools_by_name) and tools_by_name["get_custom_asset"].kind == "read"
    assert chr(0x2014) not in NO_AGENT and chr(0x2013) not in NO_AGENT


async def test_get_agent_still_returns_a_record_next_to_an_unknown_id(server, mock_gorelo):
    record = agent_record(7, CustomProperties=CUSTOM_PROPERTIES)
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(7)}", envelope(record))
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(9)}", envelope(None))
    assert await call_tool(server, "get_agent", {"agent_id": uid(7)}) == record
    assert await call_tool_error(server, "get_agent", {"agent_id": uid(9)}) == NO_AGENT
    assert await call_tool(server, "get_agent", {"agent_id": uid(7)}) == record
    assert [r.path for r in mock_gorelo.requests] == [f"/v1/assets/agents/{uid(n)}" for n in (7, 9, 7)]


async def test_get_agent_maps_gorelos_404_for_an_unknown_id_as_before(server, mock_gorelo):
    # every other single-record GET, and the agent sub-resources (apps, hardware, tags), answer this (measured live on 2026-10-24)
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(9)}", error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(server, "get_agent", {"agent_id": uid(9)})
    assert text == trace("Gorelo rejected get_agent (HTTP 404, code 070202): The requested resource was not found.")
    assert text != NO_AGENT and len(mock_gorelo.requests) == 1


async def test_get_agent_does_not_mistake_a_failure_envelope_for_an_unknown_agent(server, mock_gorelo):
    # a failure envelope has Data null too: only a SUCCESS with no record is the unknown agent
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(9)}", error_envelope(200, [("070500", "Something broke.")]))
    text = await call_tool_error(server, "get_agent", {"agent_id": uid(9)})
    assert text == trace("Gorelo rejected get_agent (HTTP 200, code 070500): Something broke.")
    assert len(mock_gorelo.requests) == 1


@pytest.mark.parametrize(
    "response, expected",
    [
        pytest.param(
            error_envelope(500, [("070500", "Boom.")]),
            trace("Gorelo rejected get_agent (HTTP 500, code 070500): Boom."),
            id="http-500",
        ),
        pytest.param(
            error_envelope(403, [("080203", "API key does not have 'Assets' scope")]),
            trace("Gorelo rejected get_agent (HTTP 403, code 080203): the API key does not have the 'Assets' scope. Grant it on the API key in Gorelo, then retry"),
            id="missing-scope",
        ),
        pytest.param(
            httpx.ReadTimeout("slow"),
            "Gorelo did not answer get_agent (the request timed out). This was a read, so retrying is safe.",
            id="timeout",
        ),
    ],
)
async def test_get_agent_keeps_every_other_failure_as_it_was(server, mock_gorelo, response, expected):
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(9)}", response)
    text = await call_tool_error(server, "get_agent", {"agent_id": uid(9)})
    assert text == expected and len(mock_gorelo.requests) == 1


async def test_get_agent_keeps_the_shape_error_for_an_answer_that_is_no_envelope(server, mock_gorelo):
    page = httpx.Response(200, text="<html>gateway</html>", headers={"content-type": "text/html"})
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(9)}", page)
    text = await call_tool_error(server, "get_agent", {"agent_id": uid(9)})
    assert text.startswith("Gorelo returned an unexpected response for get_agent: GET /v1/assets/agents/{agentAssetId}: unexpected response shape; refusing to guess")
    assert "text/html" in text and text != NO_AGENT


@pytest.mark.parametrize("data, found", [({}, "an empty object"), ([agent_record(7)], "a list of 1 item"), ("x", "a string")])
async def test_get_agent_refuses_a_record_that_is_not_an_object(server, mock_gorelo, data, found):
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(7)}", envelope(data))
    text = await call_tool_error(server, "get_agent", {"agent_id": uid(7)})
    assert text.startswith("Gorelo returned an unexpected response for get_agent: GET /v1/assets/agents/{agentAssetId}: expected Data to be a non-empty object")
    assert f"but got {found}" in text and "refusing to guess" in text


@pytest.mark.parametrize(
    "data, found",
    [
        ([], "an empty list"),
        ([agent_record(7), agent_record(8)], "a list of 2 items"),
        ("", "an empty string"),
        (0, "a number"),
        (7, "a number"),
        (False, "a boolean"),
        (True, "a boolean"),
    ],
)
async def test_get_agent_takes_only_a_null_data_for_an_unknown_agent_not_other_empty_looking_data(server, mock_gorelo, data, found):
    # falsy is not null: an empty list, an empty string, 0 and false are shapes Gorelo does not promise, and stay the shape error
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(7)}", envelope(data))
    text = await call_tool_error(server, "get_agent", {"agent_id": uid(7)})
    assert text.startswith("Gorelo returned an unexpected response for get_agent: GET /v1/assets/agents/{agentAssetId}: expected Data to be a non-empty object")
    assert f"but got {found}" in text and "refusing to guess" in text and text != NO_AGENT
    assert "verify" not in text.lower()  # a read: nothing may have been applied


def test_the_single_agent_get_is_a_plain_unpaged_json_get_so_request_can_stand_in_for_get_one(spec_index):
    # get_agent sends it with GoreloClient.request, which skips the method, paging and download checks of get_one
    op = spec_index.op("GET /v1/assets/agents/{agentAssetId}")
    assert (op.method, op.paged, op.is_binary) == ("GET", False, False)
    assert op.path_placeholders == ("agentAssetId",) and not op.query_params and not op.body


def test_the_module_text_records_the_unknown_agent_answer_and_the_error_that_replaced_the_shape_error():
    doc = flat(assets_module.__doc__)
    assert "An unknown agent id (measured live with read-only GETs on 2026-10-24)" in doc
    assert "answers HTTP 200 with IsSuccess true and Data null" in doc
    assert 'every other single-record GET answers 404 ("The requested resource was not found."), the agent sub-resources apps, hardware and tags included' in doc
    assert "(for an id taken from elsewhere or mistyped)" in doc
    assert "in production" not in doc
    assert "turns a Data that is null or missing, the very condition under which get_one raised that error, into a plain refusal" in doc
    assert "names agent_id" in doc and "points to list_agents and get_custom_asset" in doc
    assert "The other per-agent reads keep get_one" in doc


async def test_get_agent_never_sends_a_delete_even_for_a_well_formed_id(server, mock_gorelo):
    mock_gorelo.on("GET", f"/v1/assets/agents/{uid(7)}", envelope(agent_record(7)))
    await call_tool(server, "get_agent", {"agent_id": uid(7)})
    assert {r.method for r in mock_gorelo.requests} == {"GET"}


# --------------------------------------------------------------------------
# list_custom_assets
# --------------------------------------------------------------------------


async def test_list_custom_assets_with_no_filters_sends_only_the_default_page_size(server, mock_gorelo):
    rows = [custom_record(1), custom_record(2)]
    mock_gorelo.on("GET", CUSTOM, paged_envelope(rows, total_count=2))
    result = await call_tool(server, "list_custom_assets")
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", CUSTOM, {"PageSize": "100"}, b"")
    assert result == {
        "items": rows, "count": 2, "total_count": 2, "has_more": False, "next_cursor": None,
        "page_size": 100, "filters": {},
    }


async def test_list_custom_assets_sends_every_filter_under_its_spec_name_and_no_status_ids(server, mock_gorelo):
    mock_gorelo.on("GET", CUSTOM, paged_envelope([custom_record()], next_cursor="c2", total_count=60))
    result = await call_tool(
        server, "list_custom_assets",
        {"client_ids": [9101], "query": "switch", **ALL_DATES, "page_size": 10, "cursor": "c1"},
    )
    assert mock_gorelo.last.query == {
        "ClientIds": "9101", "Query": "switch", **ALL_DATES_SENT, "PageSize": "10", "Cursor": "c1",
    }
    assert "StatusIds" not in mock_gorelo.last.query
    assert result["filters"] == {"client_ids": [9101], "query": "switch", **ALL_DATES_SHOWN}
    assert result["page_size"] == 10 and result["next_cursor"] == "c2"


async def test_list_custom_assets_has_no_status_filter_so_one_is_refused_before_any_http_call(server, mock_gorelo):
    text = await call_tool_error(server, "list_custom_assets", {"status_ids": [1]})
    assert "status_ids" in text
    assert mock_gorelo.requests == []


async def test_an_empty_custom_asset_list_is_an_empty_page_not_an_error(server, mock_gorelo):
    # with no custom assets Gorelo answers an empty page
    mock_gorelo.on("GET", CUSTOM, envelope([], pagination(None, 0, has_more=False)))
    result = await call_tool(server, "list_custom_assets")
    assert result["items"] == [] and result["count"] == 0 and result["total_count"] == 0
    assert result["has_more"] is False and result["next_cursor"] is None


async def test_list_custom_assets_follows_the_cursor_with_the_same_filters(server, mock_gorelo):
    mock_gorelo.on("GET", CUSTOM, paged_responder([[custom_record(1)], [custom_record(2)]], total_count=2))
    first = await call_tool(server, "list_custom_assets", {"query": "sw", "page_size": 1})
    second = await call_tool(server, "list_custom_assets", {"query": "sw", "page_size": 1, "cursor": first["next_cursor"]})
    assert first["has_more"] is True and second["items"] == [custom_record(2)]
    assert [r.query for r in mock_gorelo.requests] == [
        {"Query": "sw", "PageSize": "1"},
        {"Query": "sw", "PageSize": "1", "Cursor": "c1"},
    ]


@pytest.mark.parametrize("asked, sent", [(500, 200), (0, 1), (-3, 1), (7, 7)])
async def test_list_custom_assets_clamps_page_size_and_reports_the_size_used(server, mock_gorelo, asked, sent):
    mock_gorelo.on("GET", CUSTOM, paged_envelope([custom_record()]))
    result = await call_tool(server, "list_custom_assets", {"page_size": asked})
    assert mock_gorelo.last.query["PageSize"] == str(sent) and result["page_size"] == sent


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"client_ids": []}, "client_ids: expected at least one id, got an empty list"),
        ({"client_ids": [0]}, "client_ids[0]: expected a positive whole number such as 123, got zero or a negative number"),
        ({"query": ""}, "query: must not be empty or whitespace only"),
        ({"created_since": "2026-01-01T00:00:00"}, "created_since: '2026-01-01T00:00:00' has no UTC offset"),
        ({"updated_before": "next week"}, "updated_before: 'next week' is not an ISO 8601 datetime"),
        ({"cursor": "  "}, "cursor: must not be empty or whitespace only"),
    ],
)
async def test_list_custom_assets_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, arguments, fragment):
    assert fragment in await call_tool_error(server, "list_custom_assets", arguments)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "property_name, param",
    [
        ("ClientIds", "client_ids"),
        ("Query", "query"),
        ("CreatedBefore", "created_before"),
        ("UpdatedSince", "updated_since"),
        ("PageSize", "page_size"),
    ],
)
async def test_list_custom_assets_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("GET", CUSTOM, error_envelope(400, [("070101", "Rejected value.", property_name)]))
    text = await call_tool_error(server, "list_custom_assets", {})
    assert text == trace(f"Gorelo rejected list_custom_assets (HTTP 400, code 070101): {param}: Rejected value.")


async def test_list_custom_assets_refuses_the_legacy_lowercase_body_instead_of_returning_zero_rows(server, mock_gorelo):
    mock_gorelo.on("GET", CUSTOM, {"data": [], "nextCursor": None, "hasMore": False})
    text = await call_tool_error(server, "list_custom_assets", {})
    assert text.startswith("Gorelo returned an unexpected response for list_custom_assets")


# --------------------------------------------------------------------------
# get_custom_asset
# --------------------------------------------------------------------------

GET_ASSET_PATH = f"{CUSTOM}/{uid(7)}"


async def test_get_custom_asset_reads_one_asset_and_returns_the_record_unchanged(server, mock_gorelo):
    record = custom_record(7, ContactId=7962, HardwareTypeId=118)
    mock_gorelo.on("GET", GET_ASSET_PATH, envelope(record))
    result = await call_tool(server, "get_custom_asset", {"custom_asset_id": uid(7)})
    assert result == record
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", GET_ASSET_PATH, {}, b"")
    assert len(mock_gorelo.requests) == 1


async def test_get_custom_asset_keeps_the_null_fields_as_gorelo_sent_them(server, mock_gorelo):
    # a null Description, SerialNumber, IpAddress or ContactId is an answer, not a reason to refuse or to drop the key
    record = custom_record(
        7, Description=None, SerialNumber=None, IpAddress=None, ContactId=None, WarrantyEndDate=None, HardwareType=None,
    )
    mock_gorelo.on("GET", GET_ASSET_PATH, envelope(record))
    result = await call_tool(server, "get_custom_asset", {"custom_asset_id": uid(7)})
    assert result == record
    assert all(result[key] is None for key in ("Description", "SerialNumber", "IpAddress", "ContactId"))


@pytest.mark.parametrize("given", [uid(7).upper(), uid(7).replace("-", ""), uid(7).upper().replace("-", "")])
async def test_get_custom_asset_accepts_any_case_and_form_of_the_uuid_and_sends_it_canonically(server, mock_gorelo, given):
    mock_gorelo.on("GET", GET_ASSET_PATH, envelope(custom_record(7)))
    await call_tool(server, "get_custom_asset", {"custom_asset_id": given})
    assert mock_gorelo.last.path == GET_ASSET_PATH


@pytest.mark.parametrize(
    "bad",
    [
        " ",
        "abc",
        "123",
        "00000001-aaaa-4bbb-8ccc-00000000000z",
        "00000001-aaaa-4bbb-8ccc",
        "..%2F..%2Fassets%2Fcustom",
        "../custom",
        f"{uid(7)}/extra",
        f"{uid(7)}?x=1",
        f"  {uid(7)}  ",  # nothing is trimmed or guessed
        f"{uid(7)}\n",
        "{" + uid(7) + "}",
        "urn:uuid:" + uid(7),
    ],
)
async def test_get_custom_asset_rejects_anything_that_is_not_a_uuid_naming_custom_asset_id_and_sends_nothing(server, mock_gorelo, bad):
    text = await call_tool_error(server, "get_custom_asset", {"custom_asset_id": bad})
    assert text == "custom_asset_id: expected a GUID such as 3f2b8c1e-0d4a-4b7e-9a51-2c6d8e9f0a1b, got text that is not a GUID"
    assert mock_gorelo.requests == []


async def test_get_custom_asset_rejects_an_empty_string_without_echoing_it(server, mock_gorelo):
    text = await call_tool_error(server, "get_custom_asset", {"custom_asset_id": ""})
    assert text == "custom_asset_id: expected a GUID such as 3f2b8c1e-0d4a-4b7e-9a51-2c6d8e9f0a1b, got an empty string"
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", [7, 7.5, True, None, ["x"]])
async def test_get_custom_asset_rejects_a_value_that_is_not_text_before_any_http_call(server, mock_gorelo, bad):
    text = await call_tool_error(server, "get_custom_asset", {"custom_asset_id": bad})
    assert "custom_asset_id" in text
    assert mock_gorelo.requests == []


async def test_get_custom_asset_maps_a_missing_asset_to_a_tool_error(server, mock_gorelo):
    mock_gorelo.on("GET", f"{CUSTOM}/{uid(9)}", error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(server, "get_custom_asset", {"custom_asset_id": uid(9)})
    assert text == trace("Gorelo rejected get_custom_asset (HTTP 404, code 070202): The requested resource was not found.")


@pytest.mark.parametrize("property_name", ["customAssetId", "CustomAssetId"])
async def test_get_custom_asset_maps_a_gorelo_error_about_the_id_to_custom_asset_id(server, mock_gorelo, property_name):
    mock_gorelo.on("GET", f"{CUSTOM}/{uid(9)}", error_envelope(400, [("070101", "The id is not valid.", property_name)]))
    text = await call_tool_error(server, "get_custom_asset", {"custom_asset_id": uid(9)})
    assert text == trace("Gorelo rejected get_custom_asset (HTTP 400, code 070101): custom_asset_id: The id is not valid.")


async def test_get_custom_asset_refuses_a_success_without_data(server, mock_gorelo):
    mock_gorelo.on("GET", GET_ASSET_PATH, envelope(None))
    assert "Data is null" in await call_tool_error(server, "get_custom_asset", {"custom_asset_id": uid(7)})


@pytest.mark.parametrize("data, found", [({}, "an empty object"), ([custom_record(7)], "a list of 1 item"), ("x", "a string")])
async def test_get_custom_asset_refuses_a_record_that_is_not_an_object(server, mock_gorelo, data, found):
    mock_gorelo.on("GET", GET_ASSET_PATH, envelope(data))
    text = await call_tool_error(server, "get_custom_asset", {"custom_asset_id": uid(7)})
    assert text.startswith(
        "Gorelo returned an unexpected response for get_custom_asset: GET /v1/assets/custom/{customAssetId}: "
        "expected Data to be a non-empty object"
    )
    assert f"but got {found}" in text and "refusing to guess" in text


async def test_get_custom_asset_never_sends_a_delete_even_for_a_well_formed_id(server, mock_gorelo):
    mock_gorelo.on("GET", GET_ASSET_PATH, envelope(custom_record(7)))
    await call_tool(server, "get_custom_asset", {"custom_asset_id": uid(7)})
    assert {r.method for r in mock_gorelo.requests} == {"GET"}


def test_the_get_custom_asset_text_points_at_the_move_and_the_nulls():
    text = flat(assets_module.get_custom_asset.__doc__)
    assert "Description, SerialNumber, LocalIPAddress and ContactId are null" in text
    assert "update_custom_asset" in text


def test_the_custom_asset_list_docstring_points_at_get_custom_asset():
    text = flat(assets_module.list_custom_assets.__doc__)
    assert "get_custom_asset reads one by UUID" in text
    assert "There is no way to read one custom asset" not in text


@pytest.mark.skipif(not LATEST_SPEC.exists(), reason="backups/swagger-latest.json is missing")
def test_the_single_custom_asset_get_is_the_one_the_spec_text_describes():
    get = json.loads(LATEST_SPEC.read_text(encoding="utf-8"))["paths"]["/v1/assets/custom/{customAssetId}"]["get"]
    assert "Returns the same fields as an item of `GET /v1/assets/custom`." in flat(get["description"])
    assert "404" in get["responses"]


def test_the_single_custom_asset_get_answers_one_unpaged_custom_asset_row(spec_index):
    op = spec_index.op("GET /v1/assets/custom/{customAssetId}")
    assert op.response["data"] == "CustomAssetResponse" and op.paged is False
    assert set(op.path_placeholders) == {"customAssetId"}


# --------------------------------------------------------------------------
# Strict ids: JSON true, "5" and 5.0 are refused before the tool runs
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, param",
    [
        ("list_agents", "status_ids"), ("list_agents", "client_ids"), ("list_custom_assets", "client_ids"),
        ("search_agents", "status_ids"), ("search_agents", "client_ids"),
    ],
)
@pytest.mark.parametrize("bad", [[True], ["5"], [5.0], [1, True], [None], "5", 5])
async def test_the_id_lists_are_strict_item_by_item(server, mock_gorelo, name, param, bad):
    text = await call_tool_error(server, name, {param: bad})
    assert param in text and ("valid integer" in text or "valid list" in text)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("name", ["list_agents", "list_custom_assets"])
async def test_an_id_above_the_largest_gorelo_id_is_refused_naming_the_item(server, mock_gorelo, name):
    text = await call_tool_error(server, name, {"client_ids": [1, 2**63]})
    assert text.startswith("client_ids[1]: expected a positive whole number such as 123, got a number above ")
    assert mock_gorelo.requests == []


async def test_an_explicit_null_for_every_optional_parameter_is_still_accepted(server, mock_gorelo):
    # the schema no longer advertises null for optional parameters, but validation still accepts it
    mock_gorelo.on("GET", AGENTS, paged_envelope([agent_record()]))
    mock_gorelo.on("GET", CUSTOM, paged_envelope([custom_record()]))
    nulls = {name: None for name in FILTERS if name not in ("page_size",)}
    await call_tool(server, "list_agents", {"status_ids": None, "client_ids": None, **nulls})
    assert mock_gorelo.last.query == {"PageSize": "100"}
    await call_tool(server, "list_custom_assets", {"client_ids": None, **nulls})
    assert mock_gorelo.last.query == {"PageSize": "100"}


async def test_the_optional_parameters_default_to_null_without_advertising_a_null_branch(server):
    # The server compacts every advertised schema (server.compact_input_schema, see test_schema_compaction.py): an
    # optional parameter shows only its real type and description, with no null branch and no "default": null.
    # It is optional because it is not in "required"; the declared type is a plain `X | None`, so null is accepted.
    listed = {t.name: t for t in await list_tools(server)}
    tools = {name: tool.inputSchema["properties"] for name, tool in listed.items()}
    for name in ("list_agents", "list_custom_assets"):
        assert all("anyOf" not in p for p in tools[name].values()), name
        assert [p for p, definition in tools[name].items() if "default" in definition] == (
            ["page_size", "view"] if name == "list_agents" else ["page_size"]
        ), name
        assert not listed[name].inputSchema.get("required"), name
        assert tools[name]["client_ids"]["type"] == "array" and tools[name]["client_ids"]["items"] == {"type": "integer"}
        assert tools[name]["query"]["type"] == "string"
    assert tools["get_agent"]["agent_id"]["type"] == "string"


# --------------------------------------------------------------------------
# list_custom_assets: the new fields
# --------------------------------------------------------------------------


def test_the_custom_asset_list_docstring_names_the_new_fields_and_the_write_tools():
    text = flat(assets_module.list_custom_assets.__doc__)
    for fragment in (
        "ContactId", "DisplayName", "Type ({Id, Name}", "LocalIPAddress", "Manufacturer", "Model", "WarrantyStartDate",
        "WarrantyEndDate", "calendar dates", "HardwareType, HardwareTypeId and IpAddress are deprecated",
        "create_custom_asset", "update_custom_asset",
    ):
        assert fragment in text
    assert "cannot delete custom assets" in text


def test_the_spec_gives_the_custom_asset_row_the_new_fields(spec_index):
    fields = spec_index.schema("CustomAssetResponse")["fields"]
    assert {"ContactId", "HardwareTypeId", "HardwareType", "WarrantyEndDate", "WarrantyStartDate", "LocalIPAddress", "Manufacturer", "Model", "Type", "DisplayName"} <= set(fields)
    assert fields["WarrantyEndDate"]["format"] == "date"
    assert fields["Description"]["nullable"] is True


# --------------------------------------------------------------------------
# list_custom_asset_hardware_types
# --------------------------------------------------------------------------

HW_TYPES = CUSTOM + "/hardware-types"


def hw_rows(n=3):
    return [{"Id": 100 + i, "Name": f"Type {i}", "CreatedOn": "2026-01-01T00:00:00Z", "UpdatedOn": None} for i in range(n)]


def test_the_hardware_type_tool_is_a_core_read_tool_with_no_parameters(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "list_custom_asset_hardware_types")
    assert (spec.toolset, spec.kind, spec.ops, spec.destructive_hint) == ("core", "read", ["GET /v1/assets/custom/hardware-types"], False)
    assert spec.ops[0] in spec_index.ops and spec_index.op(spec.ops[0]).paged is False
    doc = flat(spec.fn.__doc__)
    assert "hardware_type_id" in doc and "Side effects: None (read-only)" in doc
    assert "DEPRECATED by Gorelo: use list_asset_types" in doc and RAW_INDEX["ops"][spec.ops[0]].get("deprecated") is True


async def test_the_hardware_type_tool_exposes_no_parameters(server):
    tool = next(t for t in await list_tools(server) if t.name == "list_custom_asset_hardware_types")
    assert tool.inputSchema["properties"] == {}
    assert (tool.annotations.readOnlyHint, tool.annotations.destructiveHint) == (True, False)


async def test_list_custom_asset_hardware_types_returns_an_unpaged_list(server, mock_gorelo):
    rows = hw_rows(12)
    mock_gorelo.on("GET", HW_TYPES, envelope(rows))
    result = await call_tool(server, "list_custom_asset_hardware_types")
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", HW_TYPES, {}, b"")
    assert result == {"items": rows, "count": 12}


async def test_list_custom_asset_hardware_types_refuses_a_non_list_answer(server, mock_gorelo):
    mock_gorelo.on("GET", HW_TYPES, envelope({"Id": 1}))
    text = await call_tool_error(server, "list_custom_asset_hardware_types")
    assert text.startswith("Gorelo returned an unexpected response for list_custom_asset_hardware_types")


async def test_list_custom_asset_hardware_types_maps_a_gorelo_error(server, mock_gorelo):
    mock_gorelo.on("GET", HW_TYPES, error_envelope(500, [("070500", "Boom.")]))
    text = await call_tool_error(server, "list_custom_asset_hardware_types")
    assert "list_custom_asset_hardware_types" in text and "Boom." in text


# --------------------------------------------------------------------------
# create_custom_asset and update_custom_asset: declarations
# --------------------------------------------------------------------------

CREATE_PARAMS = [
    "name", "client_id", "location_id", "hardware_type_id", "description", "contact_id", "warranty_start_date",
    "warranty_end_date", "local_ip_address", "ip_address", "manufacturer", "model", "serial_number",
]
UPDATE_PARAMS = [
    "custom_asset_id", "client_id", "name", "location_id", "hardware_type_id", "description", "contact_id",
    "warranty_start_date", "warranty_end_date", "local_ip_address", "ip_address", "manufacturer", "model", "serial_number",
    "clear_fields",
]
CLEARABLE = [
    "description", "contact_id", "warranty_start_date", "warranty_end_date", "local_ip_address", "ip_address", "manufacturer",
    "model", "serial_number",
]
ASSET = uid(5)
ASSET_UP = ASSET.upper()
PATCH_PATH = f"{CUSTOM}/{ASSET}"
CREATE_MIN = {"name": "Reception printer", "client_id": 9101, "location_id": 4410, "hardware_type_id": 118}
CREATE_ALL = {
    **CREATE_MIN, "description": "HP LaserJet", "contact_id": 7962, "warranty_start_date": "2024-03-31",
    "warranty_end_date": "2027-03-31", "local_ip_address": "10.0.0.20", "manufacturer": "HP", "model": "M404dn",
    "serial_number": "CNB1K23456",
}
CREATE_ALL_BODY = {
    "Name": "Reception printer", "ClientId": 9101, "LocationId": 4410, "HardwareTypeId": 118,
    "Description": "HP LaserJet", "ContactId": 7962, "WarrantyStartDate": "2024-03-31", "WarrantyEndDate": "2027-03-31",
    "LocalIPAddress": "10.0.0.20", "Manufacturer": "HP", "Model": "M404dn", "SerialNumber": "CNB1K23456",
}


def test_the_write_tools_are_declared_as_core_writes(spec_index):
    for name, ops in WRITE_TOOLS.items():
        spec = next(s for s in REGISTRY.specs if s.name == name)
        assert (spec.toolset, spec.kind, spec.ops) == ("core", "write", ops)
        assert spec.destructive_hint is (name == "update_custom_asset")
        assert all(op in spec_index.ops for op in spec.ops) and not set(spec.ops) & FORBIDDEN_OPS


def test_the_body_field_maps_match_the_spec_commands(spec_index):
    create = next(s for s in REGISTRY.specs if s.name == "create_custom_asset")
    update = next(s for s in REGISTRY.specs if s.name == "update_custom_asset")
    assert set(create.field_map.values()) == set(spec_index.op("POST /v1/assets/custom").body["fields"])
    body_fields = set(spec_index.op("PATCH /v1/assets/custom/{customAssetId}").body["fields"])
    assert set(update.field_map.values()) - {"customAssetId"} == body_fields
    assert "customAssetId" in spec_index.op("PATCH /v1/assets/custom/{customAssetId}").path_placeholders


async def test_create_and_update_expose_exactly_the_documented_parameters(server):
    tools = {t.name: t for t in await list_tools(server)}
    create, update = tools["create_custom_asset"], tools["update_custom_asset"]
    assert list(create.inputSchema["properties"]) == CREATE_PARAMS
    assert create.inputSchema["required"] == ["name", "client_id", "location_id", "hardware_type_id"]
    assert list(update.inputSchema["properties"]) == UPDATE_PARAMS
    assert update.inputSchema["required"] == ["custom_asset_id"]
    props = update.inputSchema["properties"]
    assert "MOVE" in props["client_id"]["description"] and "location_id" in props["client_id"]["description"]
    assert "new client" in props["location_id"]["description"]
    assert "(of the new client when moving)" in props["contact_id"]["description"]
    for tool in (create, update):
        assert all(p.get("description") for p in tool.inputSchema["properties"].values())
        assert tool.annotations.readOnlyHint is False
    assert (create.annotations.destructiveHint, update.annotations.destructiveHint) == (False, True)
    clear_items = update.inputSchema["properties"]["clear_fields"]
    assert clear_items["items"]["enum"] == CLEARABLE


def test_the_write_docstrings_say_what_the_user_needs_to_know():
    create = flat(assets_module.create_custom_asset.__doc__)
    assert "timeline" in create and "cannot delete custom assets" in create and "Gorelo app" in create
    assert "list_asset_types" in create
    assert "read back by id" in create and "get_custom_asset" in create
    update = flat(assets_module.update_custom_asset.__doc__)
    for fragment in ("or move it to another client", "same Id", "not a copy", "clear_fields contact_id", "get_custom_asset",
                     "related items", "assigning one adds it there", "replacing or clearing it removes the previous one",
                     "not cleared", "cannot delete custom assets"):
        assert fragment in update, fragment
    assert "client cannot be changed" not in update.lower()
    for name in WRITE_TOOLS:
        assert "Side effects:" in flat(getattr(assets_module, name).__doc__)


# --------------------------------------------------------------------------
# create_custom_asset
# --------------------------------------------------------------------------


def row_for(asset_id, **extra):
    return custom_record(
        5, **{"Id": asset_id, "ClientId": 9101, "LocationId": 4410, "HardwareTypeId": 118, "ContactId": None, **extra}
    )


# The single GET of one custom asset: the same path as the PATCH of update_custom_asset.
GET_ROW = PATCH_PATH
OTHER_ASSET = uid(6)
# Read-backs that are no usable record of the asset written: an empty object, another asset, a record without an Id.
UNUSABLE_READ_BACKS = [
    (envelope({}), "an empty object"),
    (envelope(row_for(OTHER_ASSET)), f"the record of asset {OTHER_ASSET}"),
    (envelope({"Name": "Switch 6"}), "a record without an Id"),
]


def unusable_read_back(found, written=ASSET):
    """What a write returns when its read-back answers no usable record of the asset: {Id, warning}."""
    return {
        "Id": written,
        "warning": (
            f"the write succeeded; re-reading it returned no usable record of this asset ({found}). "
            "Do not repeat the write; check with get_custom_asset."
        ),
    }


async def test_create_sends_the_pascal_case_body_then_reads_the_row_back_by_id(server, mock_gorelo):
    row = row_for(ASSET)
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", GET_ROW, envelope(row))
    result = await call_tool(server, "create_custom_asset", CREATE_ALL)
    post, get = mock_gorelo.requests
    assert (post.method, post.path, post.query, post.json) == ("POST", CUSTOM, {}, CREATE_ALL_BODY)
    assert (get.method, get.path, get.query, get.content) == ("GET", GET_ROW, {}, b"")
    assert len(mock_gorelo.requests) == 2
    assert result == row


async def test_create_with_only_the_required_fields_omits_every_optional_key(server, mock_gorelo):
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", GET_ROW, envelope(row_for(ASSET)))
    await call_tool(server, "create_custom_asset", CREATE_MIN)
    assert mock_gorelo.requests[0].json == {
        "Name": "Reception printer", "ClientId": 9101, "LocationId": 4410, "HardwareTypeId": 118
    }


async def test_create_reads_back_with_the_canonical_path_when_the_answer_id_is_upper_case(server, mock_gorelo):
    row = row_for(ASSET)
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET_UP}))
    mock_gorelo.on("GET", GET_ROW, envelope(row))
    assert await call_tool(server, "create_custom_asset", CREATE_MIN) == row
    assert mock_gorelo.last.path == GET_ROW


async def test_create_returns_a_warning_not_an_error_when_the_read_back_fails(server, mock_gorelo):
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", GET_ROW, error_envelope(500, [("070500", "Boom.")]))
    result = await call_tool(server, "create_custom_asset", CREATE_MIN)
    assert set(result) == {"Id", "warning"} and result["Id"] == ASSET
    warning = result["warning"]
    assert "the write succeeded" in warning and "re-reading it failed" in warning and "HTTP 500" in warning
    assert "Do not repeat the write" in warning and "GET /v1/assets/custom/{customAssetId}" in warning


async def test_create_returns_a_warning_when_the_read_back_is_a_404(server, mock_gorelo):
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", GET_ROW, error_envelope(404, [("070202", "The requested resource was not found.")]))
    result = await call_tool(server, "create_custom_asset", CREATE_MIN)
    assert set(result) == {"Id", "warning"} and result["Id"] == ASSET
    assert "HTTP 404" in result["warning"] and "Do not repeat the write" in result["warning"]


@pytest.mark.parametrize("answer", [envelope(None), envelope([row_for(ASSET)])])
async def test_create_returns_a_warning_when_the_read_back_answers_something_odd(server, mock_gorelo, answer):
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", GET_ROW, answer)
    result = await call_tool(server, "create_custom_asset", CREATE_MIN)
    assert set(result) == {"Id", "warning"}


@pytest.mark.parametrize("answer, found", UNUSABLE_READ_BACKS)
async def test_create_returns_a_warning_when_the_read_back_is_not_a_usable_record_of_the_asset(server, mock_gorelo, answer, found):
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", GET_ROW, answer)
    assert await call_tool(server, "create_custom_asset", CREATE_MIN) == unusable_read_back(found)
    assert [r.method for r in mock_gorelo.requests] == ["POST", "GET"]


async def test_create_keeps_a_read_back_whose_id_differs_from_the_written_one_only_in_case(server, mock_gorelo):
    row = row_for(ASSET)
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET_UP}))
    mock_gorelo.on("GET", GET_ROW, envelope(row))
    assert await call_tool(server, "create_custom_asset", CREATE_MIN) == row


async def test_create_returns_a_warning_when_the_answer_id_is_not_a_uuid(server, mock_gorelo):
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": 7}))
    result = await call_tool(server, "create_custom_asset", CREATE_MIN)
    assert set(result) == {"Id", "warning"} and result["Id"] == 7
    assert "the write succeeded" in result["warning"]
    assert mock_gorelo.calls("GET") == []  # the path check refuses the id before any HTTP call


def test_create_declares_no_list_scan():
    create = next(s for s in REGISTRY.specs if s.name == "create_custom_asset")
    assert create.ops == ["POST /v1/assets/custom", "GET /v1/assets/custom/{customAssetId}"]


async def test_create_without_an_id_in_the_answer_is_an_unconfirmed_write_and_reads_nothing(server, mock_gorelo):
    mock_gorelo.on("POST", CUSTOM, envelope({}))
    text = await call_tool_error(server, "create_custom_asset", CREATE_MIN)
    assert "create_custom_asset" in text and "Id" in text
    assert len(mock_gorelo.requests) == 1


@pytest.mark.parametrize(
    "property_name, param",
    [
        ("Name", "name"), ("ClientId", "client_id"), ("LocationId", "location_id"),
        ("HardwareTypeId", "hardware_type_id"), ("Description", "description"), ("ContactId", "contact_id"),
        ("WarrantyEndDate", "warranty_end_date"), ("IpAddress", "ip_address"), ("SerialNumber", "serial_number"),
        ("WarrantyStartDate", "warranty_start_date"), ("LocalIPAddress", "local_ip_address"),
        ("Manufacturer", "manufacturer"), ("Model", "model"),
    ],
)
async def test_create_maps_a_gorelo_400_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("POST", CUSTOM, error_envelope(400, [("070101", "Rejected value.", property_name)]))
    text = await call_tool_error(server, "create_custom_asset", CREATE_ALL)
    assert text == trace(f"Gorelo rejected create_custom_asset (HTTP 400, code 070101): {param}: Rejected value.")
    assert len(mock_gorelo.requests) == 1  # no read-back after a failed write


@pytest.mark.parametrize(
    "extra, fragment",
    [
        ({"name": ""}, "name: must not be empty"),
        ({"name": "   "}, "name: must not be empty"),
        ({"name": "x" * 301}, "name: at most 300 characters"),
        ({"description": "x" * 1001}, "description: at most 1000 characters"),
        ({"description": " "}, "description: must not be empty"),
        ({"serial_number": "x" * 251}, "serial_number: at most 250 characters"),
        ({"serial_number": ""}, "serial_number: must not be empty"),
        ({"warranty_end_date": "2027-02-30"}, "warranty_end_date: 2027-02-30 is not a real calendar date"),
        ({"warranty_end_date": "31/03/2027"}, "warranty_end_date: expected a calendar date written YYYY-MM-DD"),
        ({"warranty_end_date": "2027-03-31T00:00:00Z"}, "warranty_end_date: expected a calendar date"),
        ({"warranty_end_date": "20270331"}, "warranty_end_date: expected a calendar date"),
        ({"warranty_end_date": "2027-03-31+02:00"}, "warranty_end_date: expected a calendar date"),
        ({"warranty_end_date": "2027-03-31 10:00"}, "warranty_end_date: expected a calendar date"),
        ({"ip_address": "::1"}, "ip_address: expected an IPv4 address"),
        ({"ip_address": "2001:db8::1"}, "IPv6 is not accepted"),
        ({"ip_address": "300.1.1.1"}, "ip_address: expected an IPv4 address"),
        ({"ip_address": "192.168.1"}, "ip_address: expected an IPv4 address"),
        ({"ip_address": ""}, "ip_address: expected an IPv4 address"),
        ({"client_id": 0}, "client_id"),
        ({"location_id": -1}, "location_id"),
        ({"contact_id": 0}, "contact_id"),
        ({"client_id": True}, "client_id"),
        ({"client_id": "9101"}, "client_id"),
        ({"hardware_type_id": 1.5}, "hardware_type_id"),
    ],
)
async def test_create_refuses_bad_values_before_any_http_call(server, mock_gorelo, extra, fragment):
    text = await call_tool_error(server, "create_custom_asset", {**CREATE_MIN, **extra})
    assert fragment in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("missing", ["name", "client_id", "location_id", "hardware_type_id"])
async def test_create_requires_the_four_ids_and_the_name(server, mock_gorelo, missing):
    arguments = {k: v for k, v in CREATE_MIN.items() if k != missing}
    text = await call_tool_error(server, "create_custom_asset", arguments)
    assert missing in text
    assert mock_gorelo.requests == []


async def test_create_accepts_the_boundary_lengths_and_a_leap_day(server, mock_gorelo):
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", GET_ROW, envelope(row_for(ASSET)))
    await call_tool(
        server, "create_custom_asset",
        {**CREATE_MIN, "name": "n" * 300, "description": "d" * 1000, "serial_number": "s" * 250, "warranty_end_date": "2028-02-29"},
    )
    body = mock_gorelo.requests[0].json
    assert (len(body["Name"]), len(body["Description"]), len(body["SerialNumber"]), body["WarrantyEndDate"]) == (300, 1000, 250, "2028-02-29")


# --------------------------------------------------------------------------
# update_custom_asset
# --------------------------------------------------------------------------


def update_args(**extra):
    return {"custom_asset_id": ASSET, **extra}


SECOND = 9102
SECOND_LOCATION = 4420


def moving(**extra):
    """A call that moves the asset from client 9101 (what row_for holds) to client 9102."""
    return update_args(client_id=SECOND, location_id=SECOND_LOCATION, **extra)


def after_move(**extra):
    return row_for(ASSET, ClientId=SECOND, LocationId=SECOND_LOCATION, **extra)


async def test_update_without_client_id_sends_only_the_changed_fields_then_reads_the_row_back(server, mock_gorelo):
    row = row_for(ASSET, Name="New name")
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, envelope(row))
    result = await call_tool(server, "update_custom_asset", update_args(name="New name"))
    patch, get = mock_gorelo.requests
    assert (patch.method, patch.path, patch.query, patch.json) == ("PATCH", PATCH_PATH, {}, {"Name": "New name"})
    assert (get.method, get.path, get.query) == ("GET", PATCH_PATH, {})
    assert result == row


async def test_update_sends_every_field_under_its_pascal_case_name(server, mock_gorelo):
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    await call_tool(server, "update_custom_asset", update_args(**{k: v for k, v in CREATE_ALL.items() if k != "client_id"}))
    assert mock_gorelo.requests[0].json == {k: v for k, v in CREATE_ALL_BODY.items() if k != "ClientId"}
    assert len(mock_gorelo.requests) == 2


async def test_update_clear_fields_are_sent_as_json_null(server, mock_gorelo):
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    await call_tool(server, "update_custom_asset", update_args(clear_fields=CLEARABLE))
    assert mock_gorelo.requests[0].json == {
        "Description": None, "ContactId": None, "WarrantyStartDate": None, "WarrantyEndDate": None, "LocalIPAddress": None,
        "IpAddress": None, "Manufacturer": None, "Model": None, "SerialNumber": None,
    }
    assert b'"Description":null' in mock_gorelo.requests[0].content.replace(b" ", b"")


async def test_update_can_set_one_field_and_clear_another_in_one_call(server, mock_gorelo):
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    await call_tool(server, "update_custom_asset", update_args(name="N", clear_fields=["ip_address", "ip_address"]))
    assert mock_gorelo.requests[0].json == {"Name": "N", "IpAddress": None}


async def test_update_normalizes_an_uppercase_asset_id_and_matches_the_row(server, mock_gorelo):
    row = row_for(ASSET)
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, envelope(row))
    assert await call_tool(server, "update_custom_asset", update_args(custom_asset_id=ASSET_UP, serial_number="S")) == row
    assert [r.path for r in mock_gorelo.requests] == [PATCH_PATH, PATCH_PATH]


async def test_update_read_back_not_found_returns_a_warning(server, mock_gorelo):
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, error_envelope(404, [("070202", "The requested resource was not found.")]))
    result = await call_tool(server, "update_custom_asset", update_args(name="N"))
    assert set(result) == {"Id", "warning"} and result["Id"] == ASSET
    assert "HTTP 404" in result["warning"] and "Do not repeat the write" in result["warning"]


async def test_update_read_back_failure_returns_a_warning_not_an_error(server, mock_gorelo):
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, error_envelope(500, [("070500", "Boom.")]))
    result = await call_tool(server, "update_custom_asset", update_args(name="N"))
    assert set(result) == {"Id", "warning"} and "HTTP 500" in result["warning"]


@pytest.mark.parametrize("answer, found", UNUSABLE_READ_BACKS)
async def test_update_returns_a_warning_when_the_read_back_is_not_a_usable_record_of_the_asset(server, mock_gorelo, answer, found):
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, answer)
    assert await call_tool(server, "update_custom_asset", update_args(name="N")) == unusable_read_back(found)
    assert [r.method for r in mock_gorelo.requests] == ["PATCH", "GET"]


async def test_update_without_an_id_in_the_answer_is_an_unconfirmed_write(server, mock_gorelo):
    mock_gorelo.on("PATCH", PATCH_PATH, envelope(None))
    text = await call_tool_error(server, "update_custom_asset", update_args(name="N"))
    assert "update_custom_asset" in text
    assert len(mock_gorelo.requests) == 1


@pytest.mark.parametrize("move, sent", [(False, ["PATCH"]), (True, ["GET", "PATCH"])])
async def test_a_patch_that_answers_another_id_is_an_unconfirmed_write_naming_both_ids_and_reads_nothing_back(
    server, mock_gorelo, move, sent
):
    if move:
        mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": OTHER_ASSET}))
    text = await call_tool_error(server, "update_custom_asset", moving() if move else update_args(name="N"))
    assert text == (
        "Gorelo returned an unexpected response for update_custom_asset: PATCH /v1/assets/custom/{customAssetId}: "
        f"Gorelo reported success for custom asset {ASSET} but answered with Id {OTHER_ASSET}; check both with "
        "get_custom_asset. The change may or may not have been applied. Verify with a read before retrying."
    )
    assert text.count("may or may not have been applied") == 1 and text.lower().count("verify") == 1  # said once, not twice
    assert [r.method for r in mock_gorelo.requests] == sent


async def test_a_patch_that_answers_the_same_id_in_upper_case_is_the_same_asset(server, mock_gorelo):
    row = row_for(ASSET)
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET_UP}))
    mock_gorelo.on("GET", PATCH_PATH, envelope(row))
    assert await call_tool(server, "update_custom_asset", update_args(name="N")) == row


@pytest.mark.parametrize(
    "property_name, param",
    [
        ("Name", "name"), ("ClientId", "client_id"), ("LocationId", "location_id"),
        ("HardwareTypeId", "hardware_type_id"), ("Description", "description"), ("ContactId", "contact_id"),
        ("WarrantyEndDate", "warranty_end_date"), ("IpAddress", "ip_address"), ("SerialNumber", "serial_number"),
        ("WarrantyStartDate", "warranty_start_date"), ("LocalIPAddress", "local_ip_address"),
        ("Manufacturer", "manufacturer"), ("Model", "model"),
        ("customAssetId", "custom_asset_id"),
    ],
)
async def test_update_maps_a_gorelo_400_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("PATCH", PATCH_PATH, error_envelope(400, [("070101", "Rejected value.", property_name)]))
    text = await call_tool_error(server, "update_custom_asset", update_args(name="N"))
    assert text == trace(f"Gorelo rejected update_custom_asset (HTTP 400, code 070101): {param}: Rejected value.")
    assert len(mock_gorelo.requests) == 1


async def test_update_maps_a_404_without_reading_back(server, mock_gorelo):
    mock_gorelo.on("PATCH", PATCH_PATH, error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(server, "update_custom_asset", update_args(name="N"))
    assert "update_custom_asset" in text and "HTTP 404" in text
    assert len(mock_gorelo.requests) == 1


@pytest.mark.parametrize(
    "property_name, param",
    [("ClientId", "client_id"), ("LocationId", "location_id"), ("ContactId", "contact_id")],
)
async def test_update_maps_a_gorelo_400_on_a_move_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    mock_gorelo.on("PATCH", PATCH_PATH, error_envelope(400, [("070101", "Rejected value.", property_name)]))
    text = await call_tool_error(server, "update_custom_asset", moving())
    assert text == trace(f"Gorelo rejected update_custom_asset (HTTP 400, code 070101): {param}: Rejected value.")
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"custom_asset_id": "abc", "name": "N"}, "custom_asset_id"),
        ({"custom_asset_id": 5, "name": "N"}, "custom_asset_id"),
        ({"client_id": 0, "name": "N"}, "client_id"),
        ({"client_id": "9101", "name": "N"}, "client_id"),
        ({"name": " "}, "name: must not be empty"),
        ({"name": "x" * 301}, "name: at most 300 characters"),
        ({"description": "x" * 1001}, "description: at most 1000"),
        ({"description": ""}, "description: must not be empty"),
        ({"serial_number": "x" * 251}, "serial_number: at most 250"),
        ({"warranty_end_date": "2027-13-01"}, "warranty_end_date"),
        ({"warranty_end_date": "tomorrow"}, "warranty_end_date: expected a calendar date"),
        ({"ip_address": "fe80::1"}, "ip_address: expected an IPv4 address"),
        ({"ip_address": "1.2.3.256"}, "ip_address: expected an IPv4 address"),
        ({"location_id": 0}, "location_id"),
        ({"hardware_type_id": False}, "hardware_type_id"),
        ({"contact_id": 0}, "contact_id"),
        ({"clear_fields": []}, "clear_fields: must not be an empty list"),
        ({"clear_fields": ["name"]}, "clear_fields"),
        ({"clear_fields": ["location_id"]}, "clear_fields"),
        ({"clear_fields": ["hardware_type_id"]}, "clear_fields"),
        ({"clear_fields": ["client_id"]}, "clear_fields"),
        ({"clear_fields": "description"}, "clear_fields"),
        ({"clear_fields": [3]}, "clear_fields"),
        ({"warranty_end_date": "2027-03-31T00:00:00Z"}, "warranty_end_date: expected a calendar date"),
        ({"warranty_end_date": "2027-03-31+02:00"}, "warranty_end_date: expected a calendar date"),
        ({"client_id": True}, "client_id"),
        ({"client_id": -1, "location_id": 4410}, "client_id"),
    ],
)
async def test_update_refuses_bad_input_before_any_http_call(server, mock_gorelo, arguments, fragment):
    text = await call_tool_error(server, "update_custom_asset", update_args(**arguments))
    assert fragment in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("field, value", [
    ("description", "text"), ("contact_id", 7962), ("warranty_end_date", "2027-03-31"),
    ("ip_address", "10.0.0.1"), ("serial_number", "SN"), ("warranty_start_date", "2024-03-31"),
    ("local_ip_address", "10.0.0.1"), ("manufacturer", "HP"), ("model", "M404"),
])
async def test_update_refuses_a_value_together_with_a_clear_of_the_same_field(server, mock_gorelo, field, value):
    text = await call_tool_error(server, "update_custom_asset", update_args(**{field: value}, clear_fields=[field]))
    assert field in text and "cannot be given a value and listed in clear_fields" in text
    assert mock_gorelo.requests == []


async def test_update_with_client_id_alone_sends_nothing(server, mock_gorelo):
    for client_id in (9101, SECOND):
        text = await call_tool_error(server, "update_custom_asset", update_args(client_id=client_id))
        assert "nothing to change" in text and "client_id alone changes nothing" in text and "location_id" in text
    assert mock_gorelo.requests == []


async def test_update_with_nothing_at_all_sends_nothing(server, mock_gorelo):
    text = await call_tool_error(server, "update_custom_asset", update_args())
    assert "nothing to change" in text and "client_id alone changes nothing" in text and "location_id" in text
    assert mock_gorelo.requests == []


async def test_update_requires_only_the_asset_id(server, mock_gorelo):
    text = await call_tool_error(server, "update_custom_asset", {"name": "N"})
    assert "custom_asset_id" in text
    assert mock_gorelo.requests == []


async def test_update_naming_the_current_client_moves_nothing_and_still_sends_client_id(server, mock_gorelo):
    after = row_for(ASSET, Name="New name")
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(row_for(ASSET)), envelope(after)))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    result = await call_tool(server, "update_custom_asset", update_args(client_id=9101, name="New name"))
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("GET", PATCH_PATH), ("PATCH", PATCH_PATH), ("GET", PATCH_PATH)]
    assert mock_gorelo.requests[1].json == {"ClientId": 9101, "Name": "New name"}
    assert result == after


async def test_update_naming_the_current_client_needs_no_location_or_contact_even_when_the_asset_has_a_contact(server, mock_gorelo):
    before = row_for(ASSET, ContactId=7962)
    after = row_for(ASSET, ContactId=7962, Name="N")
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(before), envelope(after)))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    result = await call_tool(server, "update_custom_asset", update_args(client_id=9101, name="N"))
    assert mock_gorelo.requests[1].json == {"ClientId": 9101, "Name": "N"}
    assert result == after


async def test_update_moves_the_asset_to_another_client_after_reading_it(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(row_for(ASSET)), envelope(after_move())))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    result = await call_tool(server, "update_custom_asset", moving())
    pre, patch, back = mock_gorelo.requests
    for get in (pre, back):
        assert (get.method, get.path, get.query, get.content) == ("GET", PATCH_PATH, {}, b"")
    assert patch.json == {"ClientId": SECOND, "LocationId": SECOND_LOCATION}
    assert result == after_move()


@pytest.mark.parametrize("extra, expected", [({"contact_id": 7970}, 7970), ({"clear_fields": ["contact_id"]}, None)])
async def test_update_moves_an_asset_that_holds_a_contact_when_a_contact_is_given_or_cleared(server, mock_gorelo, extra, expected):
    held = row_for(ASSET, ContactId=7962)
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(held), envelope(after_move(ContactId=expected))))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    result = await call_tool(server, "update_custom_asset", moving(**extra))
    assert mock_gorelo.requests[1].json == {"ClientId": SECOND, "LocationId": SECOND_LOCATION, "ContactId": expected}
    assert result == after_move(ContactId=expected)


async def test_update_moves_an_asset_that_has_no_client(server, mock_gorelo):
    before = row_for(ASSET, ClientId=None, LocationId=None)
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(before), envelope(after_move())))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    result = await call_tool(server, "update_custom_asset", moving())
    assert mock_gorelo.requests[1].json == {"ClientId": SECOND, "LocationId": SECOND_LOCATION}
    assert result == after_move()


async def test_update_can_change_other_fields_in_the_same_call_as_a_move(server, mock_gorelo):
    after = after_move(Name="Moved printer", SerialNumber="S1")
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(row_for(ASSET)), envelope(after)))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    await call_tool(server, "update_custom_asset", moving(name="Moved printer", serial_number="S1"))
    assert mock_gorelo.requests[1].json == {
        "ClientId": SECOND, "LocationId": SECOND_LOCATION, "Name": "Moved printer", "SerialNumber": "S1",
    }


async def test_update_refuses_a_move_without_location_id(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    text = await call_tool_error(server, "update_custom_asset", update_args(client_id=SECOND, name="N"))
    assert text == (
        "location_id: required when client_id moves the asset (it is at client 9101 now); "
        "give a location of client 9102 (list_client_locations). Nothing was changed."
    )
    assert [r.method for r in mock_gorelo.requests] == ["GET"]
    assert mock_gorelo.calls("PATCH") == []


async def test_update_refuses_a_move_of_an_asset_with_no_client_without_location_id(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET, ClientId=None)))
    text = await call_tool_error(server, "update_custom_asset", update_args(client_id=SECOND, name="N"))
    assert "location_id: required when client_id moves the asset (it has no client now)" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]
    assert mock_gorelo.calls("PATCH") == []


# The refusal of a move that leaves the asset's contact unsaid (_is_move), for contact 7962 and the new client 9102.
MOVE_CONTACT_REFUSAL = (
    "contact_id: the asset holds contact 7962; when client_id moves it, give contact_id (a contact of client 9102, "
    "which may be 7962 if it already belongs to that client) or put contact_id in clear_fields to unassign it. "
    "Nothing was changed."
)


async def test_update_refuses_a_move_that_leaves_the_contact_unsaid(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET, ContactId=7962)))
    text = await call_tool_error(server, "update_custom_asset", moving())
    assert text == MOVE_CONTACT_REFUSAL
    assert [r.method for r in mock_gorelo.requests] == ["GET"]
    assert mock_gorelo.calls("PATCH") == []


async def test_update_refuses_a_move_of_an_asset_with_no_client_that_holds_a_contact_with_the_same_text(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET, ClientId=None, LocationId=None, ContactId=7962)))
    text = await call_tool_error(server, "update_custom_asset", moving())
    assert text == MOVE_CONTACT_REFUSAL
    assert [r.method for r in mock_gorelo.requests] == ["GET"]
    assert mock_gorelo.calls("PATCH") == []


@pytest.mark.parametrize(
    "held",
    [row_for(ASSET, ClientId="x"), row_for(ASSET, ClientId=True), row_for(ASSET, ClientId=0), row_for(ASSET, ContactId="y")],
)
async def test_update_refuses_a_pre_read_it_cannot_use(server, mock_gorelo, held):
    mock_gorelo.on("GET", PATCH_PATH, envelope(held))
    text = await call_tool_error(server, "update_custom_asset", moving())
    assert text.startswith("custom_asset_id: GET /v1/assets/custom/{customAssetId} returned a ")
    assert text.endswith("refusing to guess whether client_id moves the asset. Nothing was changed.")
    assert [r.method for r in mock_gorelo.requests] == ["GET"]
    assert mock_gorelo.calls("PATCH") == []


async def test_update_stops_before_the_patch_when_the_pre_read_is_not_found(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(server, "update_custom_asset", moving())
    assert text == trace("Gorelo rejected update_custom_asset (HTTP 404, code 070202): The requested resource was not found.")
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


@pytest.mark.parametrize("answer, fragment", [(error_envelope(500, [("070500", "Boom.")]), "Boom."), (envelope(None), "Data is null")])
async def test_update_stops_before_the_patch_when_the_pre_read_fails(server, mock_gorelo, answer, fragment):
    mock_gorelo.on("GET", PATCH_PATH, answer)
    text = await call_tool_error(server, "update_custom_asset", moving())
    assert "update_custom_asset" in text and fragment in text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]
    assert mock_gorelo.calls("PATCH") == []


async def test_update_raises_a_write_unconfirmed_error_when_the_asset_reads_back_at_the_old_client(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(row_for(ASSET)), envelope(row_for(ASSET))))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    text = await call_tool_error(server, "update_custom_asset", moving())
    assert text.startswith(
        "Gorelo returned an unexpected response for update_custom_asset: PATCH /v1/assets/custom/{customAssetId}: "
        "Gorelo reported success but the asset reads back at client 9101, not at client 9102;"
    )
    assert "verify it with a read before repeating it" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


async def test_update_raises_the_same_error_when_the_asset_reads_back_with_no_client(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(row_for(ASSET)), envelope(row_for(ASSET, ClientId=None))))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    text = await call_tool_error(server, "update_custom_asset", moving())
    assert "reads back at no client" in text and "verify it with a read before repeating it" in text


async def test_update_returns_a_warning_when_the_read_back_of_a_move_fails(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(row_for(ASSET)), error_envelope(500, [("070500", "Boom.")])))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    result = await call_tool(server, "update_custom_asset", moving())
    assert set(result) == {"Id", "warning"} and result["Id"] == ASSET


@pytest.mark.parametrize("answer, found", UNUSABLE_READ_BACKS)
async def test_a_move_whose_read_back_is_not_a_usable_record_of_the_asset_returns_a_warning_and_does_not_raise(
    server, mock_gorelo, answer, found
):
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(row_for(ASSET)), answer))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    assert await call_tool(server, "update_custom_asset", moving()) == unusable_read_back(found)
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]


@pytest.mark.parametrize(
    "failure, text",
    [
        (
            httpx.ReadTimeout("slow"),
            "Gorelo did not confirm update_custom_asset (the request timed out). The change may or may not have been "
            "applied. Verify with a read before retrying.",
        ),
        (
            httpx.ReadError("reset"),
            "Gorelo did not confirm update_custom_asset (the connection failed). The change may or may not have been "
            "applied. Verify with a read before retrying.",
        ),
        (
            httpx.Response(502, text="<html>Bad Gateway</html>"),
            "Gorelo returned an unexpected response for update_custom_asset: PATCH /v1/assets/custom/{customAssetId}: "
            "unexpected response shape; refusing to guess (HTTP 502, a body that is not JSON, content-type text/plain, "
            "24 bytes). The change may or may not have been applied. Verify with a read before retrying.",
        ),
    ],
    ids=["read-timeout", "connection-error", "502-gateway-page"],
)
async def test_a_move_whose_patch_times_out_loses_the_connection_or_answers_502_is_unconfirmed_and_not_repeated(
    server, mock_gorelo, failure, text
):
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    mock_gorelo.on("PATCH", PATCH_PATH, failure)
    assert await call_tool_error(server, "update_custom_asset", moving()) == text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_update_checks_the_new_client_only_for_a_move(server, mock_gorelo):
    mock_gorelo.on("GET", PATCH_PATH, in_order(envelope(row_for(ASSET)), envelope(row_for(ASSET, ClientId=9999))))
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    result = await call_tool(server, "update_custom_asset", update_args(client_id=9101, name="N"))
    assert result == row_for(ASSET, ClientId=9999)


def test_update_declares_the_single_get_and_no_list():
    spec = next(s for s in REGISTRY.specs if s.name == "update_custom_asset")
    assert spec.ops == ["PATCH /v1/assets/custom/{customAssetId}", "GET /v1/assets/custom/{customAssetId}"]
    assert spec.destructive_hint is True and spec.kind == "write"


def test_the_patch_takes_a_nullable_client_id_in_the_spec_index(spec_index):
    assert spec_index.op("PATCH /v1/assets/custom/{customAssetId}").body["fields"]["ClientId"]["nullable"] is True


@pytest.mark.skipif(not LATEST_SPEC.exists(), reason="backups/swagger-latest.json is missing")
def test_the_move_rules_the_update_tool_states_are_in_the_spec_text():
    raw = json.loads(LATEST_SPEC.read_text(encoding="utf-8"))
    patch = flat(raw["paths"]["/v1/assets/custom/{customAssetId}"]["patch"]["description"])
    assert "A new `ClientId` moves the asset to that client." in patch
    assert "send a `LocationId` of the new client, and a `ContactId` of it or null" in patch
    assert "assigning a contact adds it there, and replacing or clearing it removes the previous one" in patch
    schemas = raw["components"]["schemas"]
    client = flat(schemas["UpdateCustomAssetCommand"]["properties"]["ClientId"]["description"])
    assert "must be an active client" in client and "A different client moves the asset" in client
    for command in ("CreateCustomAssetCommand", "UpdateCustomAssetCommand"):
        assert "A value with a time or a time zone is rejected" in flat(schemas[command]["properties"]["WarrantyEndDate"]["description"])


# --------------------------------------------------------------------------
# contract 05200951c89e: the per-agent reads and list_asset_types
# --------------------------------------------------------------------------

SUB_BODIES = {
    "list_agent_apps": {"LastScannedOn": "2026-10-20T08:00:00Z", "Items": [{"Name": "7-Zip", "Version": "23.01"}]},
    "get_agent_hardware": {
        "LastScannedOn": "2026-10-20T08:00:00Z", "HardwareType": "Laptop", "TotalMemoryBytes": 17179869184,
        "Processors": [{"Name": "Intel i7"}], "Disks": [{"Name": "C:", "Partitions": [{"Name": "C:"}]}],
    },
    "list_agent_patches": {"LastScannedOn": "2026-10-20T08:00:00Z", "Items": [{"Title": "KB5031356"}]},
    "list_agent_available_updates": {
        "LastScannedOn": "2026-10-20T08:00:00Z", "WindowsUpdateStatus": {"Id": 1, "Name": "Up to date"}, "Items": [],
    },
}
OBJECT_SUB_TOOLS = sorted(SUB_BODIES)


def sub_path(name, n=7):
    return f"{AGENTS}/{uid(n)}{AGENT_SUB_TOOLS[name]}"


def test_the_new_agent_reads_are_envelopes_in_the_spec_and_say_what_the_brief_says(spec_index):
    for name, suffix in AGENT_SUB_TOOLS.items():
        op = spec_index.op(f"GET /v1/assets/agents/{{agentAssetId}}{suffix}")
        assert set(op.path_placeholders) == {"agentAssetId"}
        if name in ("list_agent_apps", "list_agent_patches"):  # paged since contract 533e6ec8e09e
            assert op.paged is True
        else:
            assert op.paged is False and not op.query_params
    spec = next(s for s in REGISTRY.specs if s.name == "list_agent_tags")
    assert spec.field_map == {"agent_id": "agentAssetId"}
    assert "macOS" in flat(assets_module.list_agent_available_updates.__doc__)
    assert "Sizes are in bytes" in flat(assets_module.get_agent_hardware.__doc__)
    assert "list_agent_available_updates" in flat(assets_module.list_agent_patches.__doc__)
    for name in (*AGENT_SUB_TOOLS, "list_asset_types"):
        limit = 700 if name in ("list_agent_apps", "list_agent_patches") else 400  # the two paged lists explain their paging
        assert len(next(s for s in REGISTRY.specs if s.name == name).fn.__doc__) < limit, name


@pytest.mark.parametrize("name", OBJECT_SUB_TOOLS)
async def test_the_agent_object_reads_return_the_record_as_gorelo_sent_it(server, mock_gorelo, name):
    body = SUB_BODIES[name]
    mock_gorelo.on("GET", sub_path(name), envelope(body))
    result = await call_tool(server, name, {"agent_id": uid(7)})
    assert result == body
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", sub_path(name), {}, b"")
    assert len(mock_gorelo.requests) == 1


@pytest.mark.parametrize("name", OBJECT_SUB_TOOLS)
async def test_the_agent_object_reads_pass_an_agent_that_never_reported_through(server, mock_gorelo, name):
    body = {"LastScannedOn": None, "Items": []}
    mock_gorelo.on("GET", sub_path(name), envelope(body))
    assert await call_tool(server, name, {"agent_id": uid(7)}) == body


async def test_list_agent_tags_returns_the_envelope_list_as_items_and_count(server, mock_gorelo):
    rows = [{"Id": 3, "Name": "Servers", "Type": {"Id": 1, "Name": "Manual"}, "Conditions": {}}, {"Id": 4, "Name": "VIP"}]
    mock_gorelo.on("GET", sub_path("list_agent_tags"), envelope(rows))
    result = await call_tool(server, "list_agent_tags", {"agent_id": uid(7)})
    assert result == {"items": rows, "count": 2}
    assert mock_gorelo.last.query == {} and len(mock_gorelo.requests) == 1


async def test_list_agent_tags_reports_an_agent_without_tags_as_an_empty_list(server, mock_gorelo):
    mock_gorelo.on("GET", sub_path("list_agent_tags"), envelope([]))
    assert await call_tool(server, "list_agent_tags", {"agent_id": uid(7)}) == {"items": [], "count": 0}


@pytest.mark.parametrize("name", sorted(AGENT_SUB_TOOLS))
@pytest.mark.parametrize("given", [uid(7).upper(), uid(7).replace("-", "")])
async def test_the_agent_reads_send_the_uuid_canonically(server, mock_gorelo, name, given):
    mock_gorelo.on("GET", sub_path(name), envelope([] if name == "list_agent_tags" else SUB_BODIES.get(name, {})))
    await call_tool(server, name, {"agent_id": given})
    assert mock_gorelo.last.path == sub_path(name)


@pytest.mark.parametrize("name", sorted(AGENT_SUB_TOOLS))
@pytest.mark.parametrize("bad", ["", "abc", f"{uid(7)}/extra", "../agents", 7, True, None])
async def test_the_agent_reads_reject_a_bad_agent_id_naming_agent_id_and_send_nothing(server, mock_gorelo, name, bad):
    text = await call_tool_error(server, name, {"agent_id": bad})
    assert "agent_id" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("name", sorted(AGENT_SUB_TOOLS))
async def test_the_agent_reads_name_agent_id_when_gorelo_rejects_the_path_id(server, mock_gorelo, name):
    mock_gorelo.on("GET", sub_path(name), error_envelope(400, [("070101", "The id is not valid.", "agentAssetId")]))
    text = await call_tool_error(server, name, {"agent_id": uid(7)})
    assert text == trace(f"Gorelo rejected {name} (HTTP 400, code 070101): agent_id: The id is not valid.")


@pytest.mark.parametrize("name", sorted(AGENT_SUB_TOOLS))
async def test_the_agent_reads_map_a_missing_agent_to_a_tool_error(server, mock_gorelo, name):
    mock_gorelo.on("GET", sub_path(name), error_envelope(404, [("070404", "Agent not found.")]))
    text = await call_tool_error(server, name, {"agent_id": uid(7)})
    assert text == trace(f"Gorelo rejected {name} (HTTP 404, code 070404): Agent not found.")


async def test_list_agent_available_updates_shows_gorelos_400_for_a_macos_agent(server, mock_gorelo):
    mock_gorelo.on(
        "GET", sub_path("list_agent_available_updates"),
        error_envelope(400, [("070101", "Windows updates are not available for this device.", "DeviceId")]),
    )
    text = await call_tool_error(server, "list_agent_available_updates", {"agent_id": uid(7)})
    assert "HTTP 400" in text and "Windows updates are not available for this device." in text
    assert len(mock_gorelo.requests) == 1


async def test_the_available_updates_text_says_a_deviceid_error_means_agent_id(server):
    tool = next(t for t in await list_tools(server) if t.name == "list_agent_available_updates")
    assert "DeviceId, which means agent_id" in tool.description


@pytest.mark.parametrize("name", OBJECT_SUB_TOOLS)
@pytest.mark.parametrize("data, found", [(None, "Data is null"), ({}, "an empty object"), ([{"Name": "x"}], "a list of 1 item"), ("x", "a string")])
async def test_the_agent_object_reads_refuse_an_answer_that_is_not_an_object(server, mock_gorelo, name, data, found):
    mock_gorelo.on("GET", sub_path(name), envelope(data))
    text = await call_tool_error(server, name, {"agent_id": uid(7)})
    assert text.startswith(f"Gorelo returned an unexpected response for {name}") or found in text
    assert found in text


@pytest.mark.parametrize("data", [{"Id": 1}, "x", None])
async def test_list_agent_tags_refuses_an_answer_that_is_not_a_list(server, mock_gorelo, data):
    mock_gorelo.on("GET", sub_path("list_agent_tags"), envelope(data))
    text = await call_tool_error(server, "list_agent_tags", {"agent_id": uid(7)})
    assert text.startswith("Gorelo returned an unexpected response for list_agent_tags")


TYPES_PATH = "/v1/assets/types"


def test_list_asset_types_is_a_core_read_tool_with_no_parameters_and_the_hardware_type_tool_points_to_it(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "list_asset_types")
    assert (spec.toolset, spec.kind, spec.ops, spec.destructive_hint) == ("core", "read", ["GET /v1/assets/types"], False)
    assert spec_index.op(spec.ops[0]).paged is False
    doc = flat(spec.fn.__doc__)
    assert "Type.Id" in doc and "hardware_type_id" in doc


async def test_list_asset_types_returns_an_unpaged_list(server, mock_gorelo):
    rows = [{"Id": 1, "Name": "Desktop"}, {"Id": 2, "Name": "Laptop"}]
    mock_gorelo.on("GET", TYPES_PATH, envelope(rows))
    result = await call_tool(server, "list_asset_types")
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", TYPES_PATH, {}, b"")
    assert result == {"items": rows, "count": 2}


async def test_list_asset_types_refuses_a_non_list_answer(server, mock_gorelo):
    mock_gorelo.on("GET", TYPES_PATH, envelope({"Id": 1}))
    text = await call_tool_error(server, "list_asset_types")
    assert text.startswith("Gorelo returned an unexpected response for list_asset_types")


async def test_list_asset_types_maps_a_gorelo_error(server, mock_gorelo):
    mock_gorelo.on("GET", TYPES_PATH, error_envelope(500, [("070500", "Boom.")]))
    text = await call_tool_error(server, "list_asset_types")
    assert "list_asset_types" in text and "Boom." in text


# --------------------------------------------------------------------------
# contract 05200951c89e: the new custom asset fields
# --------------------------------------------------------------------------

NEW_FIELDS = {
    "warranty_start_date": ("WarrantyStartDate", "2024-03-31"),
    "local_ip_address": ("LocalIPAddress", "10.0.0.20"),
    "manufacturer": ("Manufacturer", "Ubiquiti"),
    "model": ("Model", "UniFi Dream Machine Pro"),
}


@pytest.mark.parametrize("param", sorted(NEW_FIELDS))
async def test_create_sends_each_new_field_under_its_spec_name(server, mock_gorelo, param):
    gorelo_name, value = NEW_FIELDS[param]
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", GET_ROW, envelope(row_for(ASSET)))
    await call_tool(server, "create_custom_asset", {**CREATE_MIN, param: value})
    assert mock_gorelo.requests[0].json == {
        "Name": "Reception printer", "ClientId": 9101, "LocationId": 4410, "HardwareTypeId": 118, gorelo_name: value
    }


@pytest.mark.parametrize("param", sorted(NEW_FIELDS))
async def test_update_sends_each_new_field_alone_and_clears_it_with_null(server, mock_gorelo, param):
    gorelo_name, value = NEW_FIELDS[param]
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    await call_tool(server, "update_custom_asset", update_args(**{param: value}))
    await call_tool(server, "update_custom_asset", update_args(clear_fields=[param]))
    sent = [r.json for r in mock_gorelo.requests if r.method == "PATCH"]
    assert sent == [{gorelo_name: value}, {gorelo_name: None}]


async def test_update_refuses_a_new_field_together_with_its_clear(server, mock_gorelo):
    for param, (_gorelo_name, value) in NEW_FIELDS.items():
        text = await call_tool_error(server, "update_custom_asset", update_args(**{param: value}, clear_fields=[param]))
        assert f"{param}: cannot be given a value and listed in clear_fields" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("given, other", [("local_ip_address", "ip_address"), ("ip_address", "local_ip_address")])
async def test_update_refuses_an_address_value_together_with_a_clear_of_its_twin(server, mock_gorelo, given, other):
    text = await call_tool_error(server, "update_custom_asset", update_args(**{given: "10.0.0.9"}, clear_fields=[other]))
    assert f"{given} with {other} in clear_fields" in text and "400" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("fields", [["ip_address", "local_ip_address"], ["local_ip_address"], ["ip_address"]])
async def test_update_clearing_the_addresses_without_a_value_is_sent(server, mock_gorelo, fields):
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    await call_tool(server, "update_custom_asset", update_args(clear_fields=fields))
    sent = next(r.json for r in mock_gorelo.requests if r.method == "PATCH")
    assert sent == {assets_module.CUSTOM_BODY_MAP[f]: None for f in fields}


async def test_a_new_field_alone_is_enough_for_an_update(server, mock_gorelo):
    mock_gorelo.on("PATCH", PATCH_PATH, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", PATCH_PATH, envelope(row_for(ASSET)))
    await call_tool(server, "update_custom_asset", update_args(model="X1"))
    assert mock_gorelo.requests[0].json == {"Model": "X1"}


@pytest.mark.parametrize("tool, base", [("create_custom_asset", CREATE_MIN), ("update_custom_asset", update_args())])
async def test_both_ip_parameters_are_refused_locally_naming_both(server, mock_gorelo, tool, base):
    text = await call_tool_error(server, tool, {**base, "ip_address": "10.0.0.1", "local_ip_address": "10.0.0.1"})
    assert "ip_address" in text and "local_ip_address" in text and "give only one" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("tool, base", [("create_custom_asset", CREATE_MIN), ("update_custom_asset", update_args())])
@pytest.mark.parametrize(
    "extra, fragment",
    [
        ({"warranty_start_date": "2027-02-30"}, "warranty_start_date: 2027-02-30 is not a real calendar date"),
        ({"warranty_start_date": "31/03/2027"}, "warranty_start_date: expected a calendar date written YYYY-MM-DD"),
        ({"warranty_start_date": "2027-03-31T00:00:00Z"}, "warranty_start_date: expected a calendar date"),
        ({"warranty_start_date": "20270331"}, "warranty_start_date: expected a calendar date"),
        ({"warranty_start_date": ""}, "warranty_start_date: expected a calendar date"),
        ({"local_ip_address": "::1"}, "local_ip_address: expected an IPv4 address"),
        ({"local_ip_address": "300.1.1.1"}, "local_ip_address: expected an IPv4 address"),
        ({"local_ip_address": ""}, "local_ip_address: expected an IPv4 address"),
        ({"manufacturer": " "}, "manufacturer: must not be empty"),
        ({"manufacturer": "m" * 301}, "manufacturer: at most 300 characters"),
        ({"model": ""}, "model: must not be empty"),
        ({"model": "m" * 301}, "model: at most 300 characters"),
        ({"model": 5}, "model"),
    ],
)
async def test_the_new_fields_are_validated_before_any_http_call(server, mock_gorelo, tool, base, extra, fragment):
    text = await call_tool_error(server, tool, {**base, **extra})
    assert fragment in text
    assert mock_gorelo.requests == []


async def test_the_new_fields_accept_their_boundary_values(server, mock_gorelo):
    mock_gorelo.on("POST", CUSTOM, envelope({"Id": ASSET}))
    mock_gorelo.on("GET", GET_ROW, envelope(row_for(ASSET)))
    await call_tool(
        server, "create_custom_asset",
        {**CREATE_MIN, "manufacturer": "m" * 300, "model": "x" * 300, "warranty_start_date": "2028-02-29"},
    )
    body = mock_gorelo.requests[0].json
    assert (len(body["Manufacturer"]), len(body["Model"]), body["WarrantyStartDate"]) == (300, 300, "2028-02-29")


def test_the_ip_address_text_says_deprecated_and_the_new_fields_are_in_the_spec(spec_index):
    tools = {s.name: s for s in REGISTRY.specs}
    for name in ("create_custom_asset", "update_custom_asset"):
        assert "Deprecated, use local_ip_address" in next(
            p for p in tools[name].fn.__annotations__["ip_address"].__metadata__ if hasattr(p, "description")
        ).description
    for op in ("POST /v1/assets/custom", "PATCH /v1/assets/custom/{customAssetId}"):
        fields = spec_index.op(op).body["fields"]
        assert fields["IpAddress"]["deprecated"] is True
        assert {"LocalIPAddress", "Manufacturer", "Model", "WarrantyStartDate"} <= set(fields)


def test_the_nothing_to_change_text_names_the_new_fields():
    for fragment in ("warranty_start_date", "local_ip_address", "manufacturer", "model"):
        assert fragment in assets_module.NOTHING_TO_CHANGE


def test_the_device_status_labels_are_online_and_offline_with_unchanged_ids():
    assert assets_module.AGENT_STATUS_LABELS == {
        1: "Unreachable", 2: "Online", 3: "Offline", 4: "Pending Delete", 6: "Pending client inactive"
    }


def test_the_new_asset_modules_text_has_no_dashes():
    source = Path(assets_module.__file__).read_text(encoding="utf-8")
    assert chr(0x2014) not in source and chr(0x2013) not in source


# ==========================================================================
# Contract 6c30770dffc0: policies, asset tags, asset types (create, rename, delete) and update_agent
# ==========================================================================

POLICIES = "/v1/assets/policies"
ASSET_TAGS = "/v1/assets/tags"
TYPES = "/v1/assets/types"


def policy_record(n=1, **extra):
    record = {
        "Id": 100 + n,
        "Name": f"Policy {n}",
        "Os": "Windows",
        "Priority": 3,
        "Status": {"Id": 1, "Name": "Active"},
        "DistributedOn": None,
        "Checks": [{"Id": 1, "CheckId": 9, "IsEnabled": True}],
        "Scripts": [{"Id": 2, "ScriptId": uid(7), "IsEnabled": False}],
        "Plugins": [{"Id": 3, "PluginId": 4, "IsEnabled": True}],
        "Tags": {"AllOfTagIds": [6118], "AnyOfTagIds": [], "ExcludedTagIds": []},
        "CreatedOn": "2026-01-01T00:00:00Z",
        "UpdatedOn": "2026-01-02T00:00:00Z",
    }
    record.update(extra)
    return record


def tag_record(n=1, **extra):
    record = {
        "Id": 6100 + n,
        "Name": f"Tag {n}",
        "Type": {"Id": 2, "Name": "Custom"},
        "Conditions": {},
        "Description": None,
        "CreatedOn": "2026-01-01T00:00:00Z",
        "UpdatedOn": None,
    }
    record.update(extra)
    return record


# -- fixtures follow the spec ------------------------------------------------------------------------------------------


def test_the_policy_and_tag_fixtures_have_the_fields_of_the_spec(spec_index):
    assert spec_index.op("GET /v1/assets/policies").response["data"] == "[PolicyModel]"
    assert spec_index.op("GET /v1/assets/policies/{policyId}").response["data"] == "PolicyModel"
    assert spec_index.op("GET /v1/assets/tags").response["data"] == "[AssetTagModel]"
    assert set(policy_record()) == set(spec_index.schema("PolicyModel")["fields"])
    assert set(tag_record()) == set(spec_index.schema("AssetTagModel")["fields"])
    assert set(policy_record()["Tags"]) == set(spec_index.schema("PolicyTagsModel")["fields"])


# -- list_policies ------------------------------------------------------------------------------------------------------


def test_list_policies_query_names_are_the_ones_of_the_op(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "list_policies")
    assert spec.field_map == {"os": "Os", "page_size": "PageSize", "cursor": "Cursor"}
    assert {name.lower() for name in spec.field_map.values()} == {q.lower() for q in spec_index.op("GET /v1/assets/policies").query_params}
    assert spec_index.op("GET /v1/assets/policies").paged


async def test_list_policies_with_no_filter_sends_only_the_default_page_size(server, mock_gorelo):
    rows = [policy_record(1), policy_record(2)]
    mock_gorelo.on("GET", POLICIES, paged_envelope(rows, total_count=2))
    result = await call_tool(server, "list_policies")
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", POLICIES, {"PageSize": "50"}, b"")
    assert result == {"items": rows, "count": 2, "total_count": 2, "has_more": False, "next_cursor": None, "page_size": 50, "filters": {}}


@pytest.mark.parametrize("os_name", ["Windows", "MacOS", "Linux"])
async def test_list_policies_sends_the_os_filter_and_echoes_it(server, mock_gorelo, os_name):
    mock_gorelo.on("GET", POLICIES, paged_envelope([policy_record(1, Os=os_name)], next_cursor="c2", total_count=9))
    result = await call_tool(server, "list_policies", {"os": os_name, "page_size": 1, "cursor": "c1"})
    assert mock_gorelo.last.query == {"Os": os_name, "PageSize": "1", "Cursor": "c1"}
    assert result["filters"] == {"os": os_name} and result["has_more"] is True and result["next_cursor"] == "c2"


async def test_list_policies_follows_the_cursor_with_the_same_os(server, mock_gorelo):
    mock_gorelo.on("GET", POLICIES, paged_responder([[policy_record(1)], [policy_record(2)]], total_count=2))
    first = await call_tool(server, "list_policies", {"os": "Linux", "page_size": 1})
    second = await call_tool(server, "list_policies", {"os": "Linux", "page_size": 1, "cursor": first["next_cursor"]})
    assert second["has_more"] is False and second["items"] == [policy_record(2)]
    assert [r.query for r in mock_gorelo.requests] == [
        {"Os": "Linux", "PageSize": "1"}, {"Os": "Linux", "PageSize": "1", "Cursor": "c1"}
    ]


@pytest.mark.parametrize("asked, sent", [(500, 200), (0, 1), (200, 200)])
async def test_list_policies_clamps_page_size(server, mock_gorelo, asked, sent):
    mock_gorelo.on("GET", POLICIES, paged_envelope([policy_record()]))
    result = await call_tool(server, "list_policies", {"page_size": asked})
    assert mock_gorelo.last.query["PageSize"] == str(sent) and result["page_size"] == sent


async def test_list_policies_os_is_an_enum_in_the_schema(server):
    tool = next(t for t in await list_tools(server) if t.name == "list_policies")
    schema = tool.inputSchema["properties"]["os"]
    assert schema.get("enum") == ["Windows", "MacOS", "Linux"] or [v["enum"] for v in schema["anyOf"] if "enum" in v] == [["Windows", "MacOS", "Linux"]]
    assert "continues the os it was issued for" in schema["description"]


@pytest.mark.parametrize("arguments, param", [({"os": "BSD"}, "os"), ({"os": "windows"}, "os"), ({"os": 5}, "os"), ({"cursor": " "}, "cursor"), ({"page_size": "many"}, "page_size")])
async def test_list_policies_refuses_bad_input_before_any_request(server, mock_gorelo, arguments, param):
    text = await call_tool_error(server, "list_policies", arguments)
    assert param in text
    assert mock_gorelo.requests == []


async def test_list_policies_maps_a_gorelo_400_on_os_to_the_parameter(server, mock_gorelo):
    mock_gorelo.on("GET", POLICIES, error_envelope(400, [("070101", "Unknown operating system.", "Os")]))
    text = await call_tool_error(server, "list_policies", {})
    assert "list_policies" in text and "HTTP 400" in text and "os: Unknown operating system." in text


def test_list_policies_says_how_to_read_on_and_where_the_tag_ids_come_from():
    doc = flat(assets_module.list_policies.__doc__)
    assert "highest Priority first" in doc and "list_asset_tags" in doc and "override are not listed" in doc
    assert "Paging: pass next_cursor as cursor, same filters (os), until has_more is false." in doc


# -- get_policy ---------------------------------------------------------------------------------------------------------


async def test_get_policy_sends_one_get_and_returns_the_record_unchanged(server, mock_gorelo):
    row = policy_record(3)
    mock_gorelo.on("GET", f"{POLICIES}/103", envelope(row))
    assert await call_tool(server, "get_policy", {"policy_id": 103}) == row
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", f"{POLICIES}/103", {}, b"")
    assert len(mock_gorelo.requests) == 1


def test_get_policy_field_map_names_the_path_placeholder(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "get_policy")
    assert spec.field_map == {"policy_id": "policyId"}
    assert set(spec.field_map.values()) == set(spec_index.op("GET /v1/assets/policies/{policyId}").path_placeholders)


@pytest.mark.parametrize("bad", [0, -1, True, "5", 1.5, None])
async def test_get_policy_refuses_a_bad_id_before_any_request(server, mock_gorelo, bad):
    text = await call_tool_error(server, "get_policy", {"policy_id": bad})
    assert "policy_id" in text
    assert mock_gorelo.requests == []


async def test_get_policy_maps_a_404_to_the_tool(server, mock_gorelo):
    mock_gorelo.on("GET", f"{POLICIES}/999", error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(server, "get_policy", {"policy_id": 999})
    assert "get_policy" in text and "HTTP 404" in text


async def test_get_policy_refuses_a_null_record(server, mock_gorelo):
    mock_gorelo.on("GET", f"{POLICIES}/5", envelope(None))
    assert "get_policy" in await call_tool_error(server, "get_policy", {"policy_id": 5})


# -- list_asset_tags ----------------------------------------------------------------------------------------------------


async def test_list_asset_tags_is_one_unpaged_get_with_no_query(server, mock_gorelo):
    rows = [tag_record(1), tag_record(2)]
    mock_gorelo.on("GET", ASSET_TAGS, envelope(rows))
    result = await call_tool(server, "list_asset_tags")
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", ASSET_TAGS, {}, b"")
    assert result == {"items": rows, "count": 2}


async def test_list_asset_tags_refuses_an_argument_it_does_not_have(server, mock_gorelo):
    assert "page_size" in await call_tool_error(server, "list_asset_tags", {"page_size": 5})
    assert mock_gorelo.requests == []


async def test_list_asset_tags_shows_a_gorelo_error(server, mock_gorelo):
    mock_gorelo.on("GET", ASSET_TAGS, error_envelope(500, [("070500", "Boom.")]))
    text = await call_tool_error(server, "list_asset_tags")
    assert "list_asset_tags" in text and "HTTP 500" in text


def test_list_asset_tags_says_where_the_ids_are_used_and_that_one_agents_tags_are_elsewhere():
    doc = flat(assets_module.list_asset_tags.__doc__)
    assert "the Tags of a policy carry" in doc and "list_policies" in doc and "list_agent_tags gives the tags of one agent" in doc
    assert "Not paged" in doc and "New first, then by name" in doc


def test_the_excluded_single_tag_op_is_not_declared_by_any_tool():
    assert not any("GET /v1/assets/tags/{tagId}" in spec.ops for spec in REGISTRY.specs)


# -- the writes: declarations -------------------------------------------------------------------------------------------


@pytest.fixture
def full(server_factory):
    """Core with the gated tools registered (delete_asset_type)."""
    return server_factory(toolsets={"core"}, destructive=True)


def test_the_new_writes_are_declared_with_their_ops_kinds_and_hints(spec_index):
    for name, (kind, ops, hint) in NEW_WRITE_TOOLS.items():
        spec = next(s for s in REGISTRY.specs if s.name == name)
        assert (spec.toolset, spec.kind, spec.ops, spec.destructive_hint) == ("core", kind, ops, hint), name
        assert all(op in spec_index.ops for op in spec.ops) and not set(spec.ops) & FORBIDDEN_OPS, name


def test_the_body_field_maps_match_the_spec_commands_of_the_new_writes(spec_index):
    agent = next(s for s in REGISTRY.specs if s.name == "update_agent")
    assert set(agent.field_map.values()) - {"agentAssetId"} == set(spec_index.op("PATCH /v1/assets/agents/{agentAssetId}").body["fields"])
    assert "agentAssetId" in spec_index.op("PATCH /v1/assets/agents/{agentAssetId}").path_placeholders
    create = next(s for s in REGISTRY.specs if s.name == "create_asset_type")
    assert set(create.field_map.values()) == set(spec_index.op("POST /v1/assets/types").body["fields"]) == {"Name"}
    update = next(s for s in REGISTRY.specs if s.name == "update_asset_type")
    assert set(update.field_map.values()) - {"assetTypeId"} == set(spec_index.op("PATCH /v1/assets/types/{assetTypeId}").body["fields"])
    delete = next(s for s in REGISTRY.specs if s.name == "delete_asset_type")
    assert set(delete.field_map.values()) == set(spec_index.op("DELETE /v1/assets/types/{assetTypeId}").path_placeholders)


async def test_the_new_writes_expose_exactly_the_documented_parameters(full):
    tools = {t.name: t for t in await list_tools(full)}
    expected = {
        "update_agent": (
            ["agent_id", "description", "hardware_type_id", "contact_id", "warranty_start_date", "warranty_end_date", "clear_fields"],
            ["agent_id"],
        ),
        "create_asset_type": (["name"], ["name"]),
        "update_asset_type": (["asset_type_id", "name"], ["asset_type_id", "name"]),
        "delete_asset_type": (["asset_type_id", "confirm"], ["asset_type_id"]),
    }
    for name, (params, required) in expected.items():
        tool = tools[name]
        assert list(tool.inputSchema["properties"]) == params, name
        assert tool.inputSchema.get("required", []) == required, name
        assert all(p.get("description") for p in tool.inputSchema["properties"].values()), name
        assert all(len(p["description"]) <= 220 for p in tool.inputSchema["properties"].values()), name
        assert len(tool.description) <= 900, name
        assert tool.annotations.readOnlyHint is False, name
        assert tool.annotations.destructiveHint is NEW_WRITE_TOOLS[name][2], name
    assert tools["update_agent"].inputSchema["properties"]["clear_fields"]["items"]["enum"] == [
        "description", "contact_id", "warranty_start_date", "warranty_end_date"
    ]
    assert "list_asset_types" in tools["update_agent"].inputSchema["properties"]["hardware_type_id"]["description"]
    confirm = tools["delete_asset_type"].inputSchema["properties"]["confirm"]
    assert confirm["default"] is False and confirm["type"] == "boolean"


async def test_the_gated_tool_exists_only_when_deletes_are_enabled(server_factory):
    plain = {t.name for t in await list_tools(server_factory(toolsets={"core"}))}
    gated = {t.name for t in await list_tools(server_factory(toolsets={"core"}, destructive=True))}
    assert "delete_asset_type" not in plain and "delete_asset_type" in gated
    assert {"update_agent", "create_asset_type", "update_asset_type"} <= plain


def test_the_new_write_texts_say_what_the_user_needs_to_know():
    agent = flat(assets_module.update_agent.__doc__)
    for fragment in (
        "read back by id", "clear_fields empties description, contact_id and the two warranty dates",
        "hardware_type_id (an asset type) cannot be cleared", "filled in again by Gorelo's warranty lookup", "a date set here is kept",
        "active contact of the agent's client", "agent awaiting adoption (no client) takes none", "Custom fields cannot be written",
        "hardware_type_id -> list_asset_types", "Side effects:", "cannot delete or uninstall agents",
    ):
        assert fragment in agent, fragment
    create = flat(assets_module.create_asset_type.__doc__)
    assert "409" in create and "names the Id of the existing type" in create and "Side effects:" in create
    update = flat(assets_module.update_asset_type.__doc__)
    assert "built-in (default) type cannot be renamed (409)" in update and "400 on name" in update and "no-op" in update
    delete = flat(assets_module.delete_asset_type.__doc__)
    for fragment in ("409", "default types can never be deleted", "deleting it again is a 404", "Ask the user first; needs confirm=true."):
        assert fragment in delete, fragment
    for text in (agent, create, update, delete):
        assert chr(0x2014) not in text and chr(0x2013) not in text


# -- update_agent -------------------------------------------------------------------------------------------------------

AGENT = uid(41)
AGENT_PATH = f"{AGENTS}/{AGENT}"


def update_agent_args(**extra):
    return {"agent_id": AGENT, **extra}


async def test_update_agent_sends_only_the_changed_fields_then_reads_the_agent_back(server, mock_gorelo):
    row = agent_record(41, Id=AGENT, Description="Front desk PC")
    mock_gorelo.on("PATCH", AGENT_PATH, envelope({"Id": AGENT}))
    mock_gorelo.on("GET", AGENT_PATH, envelope(row))
    result = await call_tool(server, "update_agent", update_agent_args(description="Front desk PC"))
    patch, get = mock_gorelo.requests
    assert (patch.method, patch.path, patch.query, patch.json) == ("PATCH", AGENT_PATH, {}, {"Description": "Front desk PC"})
    assert (get.method, get.path, get.query, get.content) == ("GET", AGENT_PATH, {}, b"")
    assert result == row and len(mock_gorelo.requests) == 2


async def test_update_agent_sends_every_field_under_its_pascal_case_name(server, mock_gorelo):
    mock_gorelo.on("PATCH", AGENT_PATH, envelope({"Id": AGENT}))
    mock_gorelo.on("GET", AGENT_PATH, envelope(agent_record(41, Id=AGENT)))
    await call_tool(
        server,
        "update_agent",
        update_agent_args(
            description="D", hardware_type_id=118, contact_id=7962, warranty_start_date="2024-03-31", warranty_end_date="2027-03-31"
        ),
    )
    assert mock_gorelo.requests[0].json == {
        "Description": "D", "HardwareTypeId": 118, "ContactId": 7962, "WarrantyStartDate": "2024-03-31", "WarrantyEndDate": "2027-03-31"
    }


async def test_update_agent_clear_fields_are_sent_as_json_null(server, mock_gorelo):
    mock_gorelo.on("PATCH", AGENT_PATH, envelope({"Id": AGENT}))
    mock_gorelo.on("GET", AGENT_PATH, envelope(agent_record(41, Id=AGENT)))
    await call_tool(
        server, "update_agent", update_agent_args(clear_fields=["description", "contact_id", "warranty_start_date", "warranty_end_date", "contact_id"])
    )
    patch = mock_gorelo.requests[0]
    assert patch.json == {"Description": None, "ContactId": None, "WarrantyStartDate": None, "WarrantyEndDate": None}
    assert b'"Description":null' in patch.content.replace(b" ", b"")


async def test_update_agent_can_set_one_field_and_clear_another(server, mock_gorelo):
    mock_gorelo.on("PATCH", AGENT_PATH, envelope({"Id": AGENT}))
    mock_gorelo.on("GET", AGENT_PATH, envelope(agent_record(41, Id=AGENT)))
    await call_tool(server, "update_agent", update_agent_args(hardware_type_id=5, clear_fields=["warranty_end_date"]))
    assert mock_gorelo.requests[0].json == {"HardwareTypeId": 5, "WarrantyEndDate": None}


async def test_update_agent_normalizes_an_upper_case_id(server, mock_gorelo):
    row = agent_record(41, Id=AGENT)
    mock_gorelo.on("PATCH", AGENT_PATH, envelope({"Id": AGENT.upper()}))
    mock_gorelo.on("GET", AGENT_PATH, envelope(row))
    assert await call_tool(server, "update_agent", update_agent_args(agent_id=AGENT.upper(), contact_id=3)) == row
    assert [r.path for r in mock_gorelo.requests] == [AGENT_PATH, AGENT_PATH]


def unusable_agent_read_back(found):
    return {
        "Id": AGENT,
        "warning": f"the write succeeded; re-reading it returned no usable record of this agent ({found}). Do not repeat the write; check with get_agent.",
    }


async def test_update_agent_returns_a_warning_when_the_read_back_fails(server, mock_gorelo):
    mock_gorelo.on("PATCH", AGENT_PATH, envelope({"Id": AGENT}))
    mock_gorelo.on("GET", AGENT_PATH, error_envelope(500, [("070500", "Boom.")]))
    result = await call_tool(server, "update_agent", update_agent_args(contact_id=3))
    assert set(result) == {"Id", "warning"} and result["Id"] == AGENT
    assert "the write succeeded" in result["warning"] and "HTTP 500" in result["warning"] and "Do not repeat the write" in result["warning"]


async def test_update_agent_returns_a_warning_when_the_read_back_answers_success_with_no_record(server, mock_gorelo):
    # for an agent id it does not know, Gorelo answers HTTP 200 with Data null on this GET (get_agent handles that too)
    mock_gorelo.on("PATCH", AGENT_PATH, envelope({"Id": AGENT}))
    mock_gorelo.on("GET", AGENT_PATH, envelope(None))
    result = await call_tool(server, "update_agent", update_agent_args(contact_id=3))
    assert set(result) == {"Id", "warning"} and "Data is null" in result["warning"] and "Do not repeat the write" in result["warning"]


@pytest.mark.parametrize(
    "answer, found",
    [
        (envelope({}), "an empty object"),
        (envelope(agent_record(42)), f"the record of agent {uid(42)}"),
        (envelope({"Name": "x"}), "a record without an Id"),
    ],
)
async def test_update_agent_returns_a_warning_when_the_read_back_is_not_this_agent(server, mock_gorelo, answer, found):
    mock_gorelo.on("PATCH", AGENT_PATH, envelope({"Id": AGENT}))
    mock_gorelo.on("GET", AGENT_PATH, answer)
    assert await call_tool(server, "update_agent", update_agent_args(contact_id=3)) == unusable_agent_read_back(found)
    assert [r.method for r in mock_gorelo.requests] == ["PATCH", "GET"]


@pytest.mark.parametrize("answer", [envelope(None), envelope({}), envelope({"Id": 0}), envelope([AGENT])])
async def test_update_agent_without_a_usable_id_in_the_answer_is_an_unconfirmed_write_and_reads_nothing_back(server, mock_gorelo, answer):
    mock_gorelo.on("PATCH", AGENT_PATH, answer)
    text = await call_tool_error(server, "update_agent", update_agent_args(contact_id=3))
    assert "update_agent" in text and "verify it with a read before repeating it" in text
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]


async def test_update_agent_answering_another_id_is_an_unconfirmed_write_naming_both(server, mock_gorelo):
    mock_gorelo.on("PATCH", AGENT_PATH, envelope({"Id": uid(42)}))
    text = await call_tool_error(server, "update_agent", update_agent_args(contact_id=3))
    assert text == (
        "Gorelo returned an unexpected response for update_agent: PATCH /v1/assets/agents/{agentAssetId}: "
        f"Gorelo reported success for agent {AGENT} but answered with Id {uid(42)}; check both with get_agent. "
        "The change may or may not have been applied. Verify with a read before retrying."
    )
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({}, "nothing to change: give at least one of description, hardware_type_id, contact_id, warranty_start_date, warranty_end_date or clear_fields"),
        ({"agent_id": "abc", "contact_id": 3}, "agent_id"),
        ({"description": " "}, "description: must not be empty or whitespace only"),
        ({"description": "x" * 2001}, "description: at most 2000 characters, got 2001"),
        ({"warranty_end_date": "2027-03-31T00:00:00Z"}, "warranty_end_date: expected a calendar date written YYYY-MM-DD"),
        ({"warranty_start_date": "2027-02-30"}, "warranty_start_date: 2027-02-30 is not a real calendar date"),
        ({"contact_id": 0}, "contact_id"),
        ({"hardware_type_id": -4}, "hardware_type_id"),
        ({"clear_fields": []}, "clear_fields"),
        ({"clear_fields": ["hardware_type_id"]}, "clear_fields"),
        ({"clear_fields": ["name"]}, "clear_fields"),
        ({"description": "D", "clear_fields": ["description"]}, "description: cannot be given a value and listed in clear_fields in the same call"),
        ({"warranty_end_date": "2027-03-31", "clear_fields": ["warranty_end_date"]}, "warranty_end_date: cannot be given a value and listed in clear_fields"),
    ],
)
async def test_update_agent_refuses_bad_input_locally_naming_the_parameter(server, mock_gorelo, arguments, fragment):
    text = await call_tool_error(server, "update_agent", {"agent_id": AGENT, **arguments} if "agent_id" not in arguments else arguments)
    assert fragment in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", [True, "5", 5.5])
async def test_update_agent_ids_are_strict(server, mock_gorelo, bad):
    for param in ("contact_id", "hardware_type_id"):
        assert param in await call_tool_error(server, "update_agent", update_agent_args(**{param: bad}))
    assert mock_gorelo.requests == []


async def test_update_agent_maps_gorelo_errors_to_the_parameters(server, mock_gorelo):
    mock_gorelo.on(
        "PATCH",
        AGENT_PATH,
        error_envelope(
            400,
            [
                ("070101", "The contact must be an active contact of the agent's client.", "ContactId"),
                ("070101", "Unknown asset type.", "HardwareTypeId"),
                ("070101", "Date must not carry a time.", "WarrantyEndDate"),
            ],
        ),
    )
    text = await call_tool_error(server, "update_agent", update_agent_args(contact_id=3, hardware_type_id=9, warranty_end_date="2027-03-31"))
    assert "Gorelo rejected update_agent (HTTP 400" in text
    assert "contact_id: The contact must be an active contact of the agent's client." in text
    assert "hardware_type_id: Unknown asset type." in text and "warranty_end_date: Date must not carry a time." in text
    assert len(mock_gorelo.requests) == 1


async def test_update_agent_maps_an_unknown_agent_404_to_the_tool(server, mock_gorelo):
    mock_gorelo.on("PATCH", AGENT_PATH, error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(server, "update_agent", update_agent_args(contact_id=3))
    assert "update_agent" in text and "HTTP 404" in text
    assert len(mock_gorelo.requests) == 1


async def test_update_agent_timeout_is_unconfirmed_and_is_not_sent_again(server, mock_gorelo):
    mock_gorelo.on("PATCH", AGENT_PATH, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_agent", update_agent_args(contact_id=3))
    assert "did not confirm update_agent" in text and "may or may not have been applied" in text
    assert len(mock_gorelo.requests) == 1


# -- asset type writes: read-back helpers -------------------------------------------------------------------------------


def type_row(type_id, name):
    return {"Id": type_id, "Name": name}


# -- create_asset_type --------------------------------------------------------------------------------------------------


async def test_create_asset_type_posts_the_name_then_returns_its_row_from_the_list(server, mock_gorelo):
    rows = [type_row(1, "Desktop"), type_row(118, "Firewall")]
    mock_gorelo.on("POST", TYPES, envelope({"Id": 118}))
    mock_gorelo.on("GET", TYPES, envelope(rows))
    result = await call_tool(server, "create_asset_type", {"name": "Firewall"})
    post, get = mock_gorelo.requests
    assert (post.method, post.path, post.query, post.json) == ("POST", TYPES, {}, {"Name": "Firewall"})
    assert (get.method, get.path, get.query, get.content) == ("GET", TYPES, {}, b"")
    assert result == {"Id": 118, "Name": "Firewall"} and len(mock_gorelo.requests) == 2


async def test_create_asset_type_warns_when_the_list_cannot_be_read(server, mock_gorelo):
    mock_gorelo.on("POST", TYPES, envelope({"Id": 118}))
    mock_gorelo.on("GET", TYPES, error_envelope(500, [("070500", "Boom.")]))
    result = await call_tool(server, "create_asset_type", {"name": "Firewall"})
    assert set(result) == {"Id", "warning"} and result["Id"] == 118
    assert result["warning"] == (
        "the write succeeded; re-reading it failed: GET /v1/assets/types answered HTTP 500. "
        "Do not repeat the write; check with list_asset_types."
    )


async def test_create_asset_type_warns_when_the_list_does_not_show_the_new_type(server, mock_gorelo):
    mock_gorelo.on("POST", TYPES, envelope({"Id": 118}))
    mock_gorelo.on("GET", TYPES, envelope([type_row(1, "Desktop")]))
    result = await call_tool(server, "create_asset_type", {"name": "Firewall"})
    assert result == {
        "Id": 118,
        "warning": "the write succeeded; the list of asset types does not show type 118. Do not repeat the write; check with list_asset_types.",
    }


async def test_create_asset_type_warns_when_the_read_back_times_out(server, mock_gorelo):
    mock_gorelo.on("POST", TYPES, envelope({"Id": 118}))
    mock_gorelo.on("GET", TYPES, httpx.ReadTimeout("slow"))
    result = await call_tool(server, "create_asset_type", {"name": "Firewall"})
    assert set(result) == {"Id", "warning"} and "GET /v1/assets/types timed out" in result["warning"]


@pytest.mark.parametrize("answer", [envelope(None), envelope({}), envelope({"Id": 0}), envelope({"Id": True})])
async def test_create_asset_type_without_a_usable_id_is_an_unconfirmed_write(server, mock_gorelo, answer):
    mock_gorelo.on("POST", TYPES, answer)
    text = await call_tool_error(server, "create_asset_type", {"name": "Firewall"})
    assert "create_asset_type" in text and "verify it with a read before repeating it" in text
    assert [r.method for r in mock_gorelo.requests] == ["POST"]


async def test_a_name_that_exists_is_a_409_and_the_error_names_the_existing_type(server, mock_gorelo):
    mock_gorelo.on(
        "POST",
        TYPES,
        {
            **error_envelope(409, [("ResourceAlreadyExists", "An asset type named 'Firewall' already exists.", "Name")]),
            "DataContext": {"TraceId": TEST_TRACE_ID, "ExistingId": 118},
        },
    )
    mock_gorelo.on("GET", TYPES, envelope([type_row(1, "Desktop"), type_row(118, "firewall")]))
    text = await call_tool_error(server, "create_asset_type", {"name": "Firewall"})
    assert text == (
        "Gorelo rejected create_asset_type (HTTP 409, code ResourceAlreadyExists): name: An asset type named 'Firewall' already "
        "exists. The asset type with this name already exists: Id 118 (firewall); use that id as hardware_type_id, or choose "
        f"another name. [trace {TEST_TRACE_ID}]"
    )
    assert [r.method for r in mock_gorelo.requests] == ["POST", "GET"]


async def test_a_409_whose_name_is_not_listed_still_points_at_the_list(server, mock_gorelo):
    mock_gorelo.on("POST", TYPES, error_envelope(409, [("ResourceAlreadyExists", "Already exists.", "Name")]))
    mock_gorelo.on("GET", TYPES, envelope([type_row(1, "Desktop")]))
    text = await call_tool_error(server, "create_asset_type", {"name": "Firewall"})
    assert "Already exists. No listed asset type has exactly this name; look for it with list_asset_types." in text
    assert text.endswith(f"[trace {TEST_TRACE_ID}]")


async def test_a_409_whose_list_read_fails_keeps_gorelos_text_and_points_at_the_list(server, mock_gorelo):
    mock_gorelo.on("POST", TYPES, error_envelope(409, [("ResourceAlreadyExists", "Already exists.", "Name")]))
    mock_gorelo.on("GET", TYPES, error_envelope(500, [("070500", "Boom.")]))
    text = await call_tool_error(server, "create_asset_type", {"name": "Firewall"})
    assert "HTTP 409" in text and "Already exists." in text and "A type with this name exists already; find its Id with list_asset_types." in text


async def test_a_400_is_not_given_the_existing_type_lookup(server, mock_gorelo):
    mock_gorelo.on("POST", TYPES, error_envelope(400, [("070101", "Name is too long.", "Name")]))
    text = await call_tool_error(server, "create_asset_type", {"name": "Firewall"})
    assert "name: Name is too long." in text and "HTTP 400" in text
    assert [r.method for r in mock_gorelo.requests] == ["POST"]


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"name": ""}, "name: must not be empty or whitespace only"),
        ({"name": "   "}, "name: must not be empty or whitespace only"),
        ({"name": "x" * 101}, "name: at most 100 characters, got 101"),
        ({"name": 5}, "name"),
        ({}, "name"),
    ],
)
async def test_create_asset_type_refuses_bad_input_before_any_request(server, mock_gorelo, arguments, fragment):
    assert fragment in await call_tool_error(server, "create_asset_type", arguments)
    assert mock_gorelo.requests == []


async def test_create_asset_type_accepts_a_name_of_exactly_one_hundred_characters(server, mock_gorelo):
    name = "n" * 100
    mock_gorelo.on("POST", TYPES, envelope({"Id": 7}))
    mock_gorelo.on("GET", TYPES, envelope([type_row(7, name)]))
    assert await call_tool(server, "create_asset_type", {"name": name}) == type_row(7, name)


async def test_create_asset_type_timeout_is_unconfirmed_and_is_not_sent_again(server, mock_gorelo):
    mock_gorelo.on("POST", TYPES, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "create_asset_type", {"name": "Firewall"})
    assert "did not confirm create_asset_type" in text and "may or may not have been applied" in text
    assert [r.method for r in mock_gorelo.requests] == ["POST"]


# -- update_asset_type --------------------------------------------------------------------------------------------------


async def test_update_asset_type_patches_the_name_then_returns_its_row_from_the_list(server, mock_gorelo):
    mock_gorelo.on("PATCH", f"{TYPES}/118", envelope({"Id": 118}))
    mock_gorelo.on("GET", TYPES, envelope([type_row(1, "Desktop"), type_row(118, "Firewall appliance")]))
    result = await call_tool(server, "update_asset_type", {"asset_type_id": 118, "name": "Firewall appliance"})
    patch, get = mock_gorelo.requests
    assert (patch.method, patch.path, patch.query, patch.json) == ("PATCH", f"{TYPES}/118", {}, {"Name": "Firewall appliance"})
    assert (get.method, get.path) == ("GET", TYPES)
    assert result == type_row(118, "Firewall appliance")


async def test_update_asset_type_warns_when_the_list_cannot_show_the_type(server, mock_gorelo):
    mock_gorelo.on("PATCH", f"{TYPES}/118", envelope({"Id": 118}))
    mock_gorelo.on("GET", TYPES, envelope([]))
    result = await call_tool(server, "update_asset_type", {"asset_type_id": 118, "name": "X"})
    assert set(result) == {"Id", "warning"} and "does not show type 118" in result["warning"]


async def test_update_asset_type_answering_another_id_is_an_unconfirmed_write(server, mock_gorelo):
    mock_gorelo.on("PATCH", f"{TYPES}/118", envelope({"Id": 119}))
    text = await call_tool_error(server, "update_asset_type", {"asset_type_id": 118, "name": "X"})
    assert "answered with Id 119" in text and "asset type 118" in text and "update_asset_type" in text
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]


async def test_update_asset_type_without_an_id_in_the_answer_is_an_unconfirmed_write(server, mock_gorelo):
    mock_gorelo.on("PATCH", f"{TYPES}/118", envelope(None))
    text = await call_tool_error(server, "update_asset_type", {"asset_type_id": 118, "name": "X"})
    assert "verify it with a read before repeating it" in text
    assert [r.method for r in mock_gorelo.requests] == ["PATCH"]


async def test_a_built_in_type_is_a_409_shown_as_gorelo_wrote_it(server, mock_gorelo):
    mock_gorelo.on("PATCH", f"{TYPES}/1", error_envelope(409, [("ResourceUpdateBlocked", "A built-in asset type cannot be renamed.")]))
    text = await call_tool_error(server, "update_asset_type", {"asset_type_id": 1, "name": "X"})
    assert "Gorelo rejected update_asset_type (HTTP 409, code ResourceUpdateBlocked)" in text and "built-in" in text
    assert len(mock_gorelo.requests) == 1


async def test_a_name_used_by_another_type_is_a_400_on_name(server, mock_gorelo):
    mock_gorelo.on("PATCH", f"{TYPES}/118", error_envelope(400, [("070101", "Name is already used.", "Name")]))
    text = await call_tool_error(server, "update_asset_type", {"asset_type_id": 118, "name": "Desktop"})
    assert "name: Name is already used." in text


async def test_an_unknown_type_is_a_404_naming_the_tool(server, mock_gorelo):
    mock_gorelo.on("PATCH", f"{TYPES}/999", error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(server, "update_asset_type", {"asset_type_id": 999, "name": "X"})
    assert "update_asset_type" in text and "HTTP 404" in text


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"asset_type_id": 118, "name": ""}, "name: must not be empty or whitespace only"),
        ({"asset_type_id": 118, "name": "x" * 101}, "name: at most 100 characters, got 101"),
        ({"asset_type_id": 0, "name": "X"}, "asset_type_id"),
        ({"asset_type_id": -1, "name": "X"}, "asset_type_id"),
        ({"asset_type_id": True, "name": "X"}, "asset_type_id"),
        ({"asset_type_id": "5", "name": "X"}, "asset_type_id"),
        ({"asset_type_id": 118}, "name"),
        ({"name": "X"}, "asset_type_id"),
    ],
)
async def test_update_asset_type_refuses_bad_input_before_any_request(server, mock_gorelo, arguments, fragment):
    assert fragment in await call_tool_error(server, "update_asset_type", arguments)
    assert mock_gorelo.requests == []


# -- delete_asset_type (gated) ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("confirm", [None, False])
async def test_delete_asset_type_without_confirm_is_refused_with_zero_http(full, mock_gorelo, confirm):
    arguments = {"asset_type_id": 118} if confirm is None else {"asset_type_id": 118, "confirm": confirm}
    text = await call_tool_error(full, "delete_asset_type", arguments)
    assert "confirm: refusing to delete asset type 118 without confirm=true." in text
    assert "removed from the account's asset types" in text and "never deletes a default type" in text
    assert "Nothing has been sent to Gorelo." in text and "Call again with confirm=true" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", ["true", 1, "yes", [True]])
async def test_delete_asset_type_confirm_is_strict(full, mock_gorelo, bad):
    assert "confirm" in await call_tool_error(full, "delete_asset_type", {"asset_type_id": 118, "confirm": bad})
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", [0, -3, True, "5", 1.5])
async def test_delete_asset_type_refuses_a_bad_id_before_any_request(full, mock_gorelo, bad):
    assert "asset_type_id" in await call_tool_error(full, "delete_asset_type", {"asset_type_id": bad, "confirm": True})
    assert mock_gorelo.requests == []


async def test_delete_asset_type_with_confirm_sends_one_delete_and_returns_the_id(full, mock_gorelo):
    mock_gorelo.on("DELETE", f"{TYPES}/118", envelope({"Id": 118}))
    result = await call_tool(full, "delete_asset_type", {"asset_type_id": 118, "confirm": True})
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("DELETE", f"{TYPES}/118", {}, b"")
    assert result == {"Id": 118} and len(mock_gorelo.requests) == 1


@pytest.mark.parametrize("answer", [envelope(None), envelope({}), envelope({"Id": 5}), envelope({"Id": True})])
async def test_delete_asset_type_answer_that_does_not_carry_the_id_is_an_unconfirmed_write(full, mock_gorelo, answer):
    mock_gorelo.on("DELETE", f"{TYPES}/118", answer)
    text = await call_tool_error(full, "delete_asset_type", {"asset_type_id": 118, "confirm": True})
    assert "delete_asset_type" in text and "DELETE /v1/assets/types/{assetTypeId}" in text
    assert len(mock_gorelo.requests) == 1


@pytest.mark.parametrize(
    "status, code, message",
    [
        (409, "ResourceDeleteBlocked", "3 agents and 2 custom assets still have this type."),
        (409, "ResourceNotDeletable", "A default asset type cannot be deleted."),
        (404, "070202", "The requested resource was not found."),
    ],
)
async def test_delete_asset_type_shows_gorelos_refusals(full, mock_gorelo, status, code, message):
    mock_gorelo.on("DELETE", f"{TYPES}/118", error_envelope(status, [(code, message)]))
    text = await call_tool_error(full, "delete_asset_type", {"asset_type_id": 118, "confirm": True})
    assert f"Gorelo rejected delete_asset_type (HTTP {status}, code {code}): {message}" in text
    assert len(mock_gorelo.requests) == 1


async def test_delete_asset_type_timeout_is_unconfirmed_and_is_not_sent_again(full, mock_gorelo):
    mock_gorelo.on("DELETE", f"{TYPES}/118", httpx.ReadTimeout("slow"))
    text = await call_tool_error(full, "delete_asset_type", {"asset_type_id": 118, "confirm": True})
    assert "did not confirm delete_asset_type" in text and "Verify with a read before retrying." in text
    assert len(mock_gorelo.requests) == 1


def test_no_other_tool_text_in_this_module_names_the_gated_delete():
    for name, spec in ((s.name, s) for s in REGISTRY.specs if s.fn.__module__ == assets_module.__name__):
        if name != "delete_asset_type":
            assert "delete_asset_type" not in flat(spec.fn.__doc__ or ""), name


# --------------------------------------------------------------------------
# Contract 533e6ec8e09e (1.7.3): list_agent_apps and list_agent_patches take Query, PageSize and Cursor
# (the paging was read live on 2026-12-08, docs/api-probes/2026-12-08-agent-paging.md; the offline tests follow the published text)
# --------------------------------------------------------------------------

PAGED_SUB_TOOLS = ["list_agent_apps", "list_agent_patches"]


def page_answer(name, items, *, next_cursor=None, total=None, last_scan="2026-12-08T08:00:00Z"):
    return envelope({"LastScannedOn": last_scan, "Items": items}, pagination(next_cursor, len(items) if total is None else total))


def test_the_apps_and_patches_ops_are_paged_in_the_spec_and_the_tools_declare_the_new_parameters(spec_index):
    apps = spec_index.op("GET /v1/assets/agents/{agentAssetId}/apps")
    patches = spec_index.op("GET /v1/assets/agents/{agentAssetId}/patches")
    assert apps.paged and patches.paged
    assert set(apps.query_params) == {"Query", "PageSize", "Cursor"}
    assert set(patches.query_params) == {"Query", "PageSize", "Cursor", "ExcludeDefinitionUpdates"}
    for name, expected in (
        ("list_agent_apps", ["agent_id", "query", "page_size", "cursor"]),
        ("list_agent_patches", ["agent_id", "query", "exclude_definition_updates", "page_size", "cursor"]),
    ):
        spec = next(s for s in REGISTRY.specs if s.name == name)
        assert [p for p in inspect.signature(spec.fn).parameters if p != "ctx"] == expected
        assert spec.field_map["query"] == "Query" and spec.field_map["page_size"] == "PageSize"
        assert spec.field_map["cursor"] == "Cursor" and spec.field_map["agent_id"] == "agentAssetId"
    assert next(s for s in REGISTRY.specs if s.name == "list_agent_patches").field_map["exclude_definition_updates"] == "ExcludeDefinitionUpdates"


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
async def test_the_default_call_sends_no_query_at_all_and_returns_gorelos_object_unchanged(server, mock_gorelo, name):
    body = SUB_BODIES[name]
    mock_gorelo.on("GET", sub_path(name), page_answer(name, body["Items"], last_scan=body["LastScannedOn"]))
    result = await call_tool(server, name, {"agent_id": uid(7)})
    assert result == body  # no has_more or next_cursor: the whole list was asked for
    assert mock_gorelo.last.query == {} and len(mock_gorelo.requests) == 1


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
async def test_page_size_is_sent_as_pagesize_and_the_result_carries_the_paging_facts(server, mock_gorelo, name):
    mock_gorelo.on("GET", sub_path(name), page_answer(name, [{"Name": "a"}, {"Name": "b"}], next_cursor="c2", total=5))
    result = await call_tool(server, name, {"agent_id": uid(7), "page_size": 2})
    assert mock_gorelo.last.query == {"PageSize": "2"}
    assert result == {
        "LastScannedOn": "2026-12-08T08:00:00Z", "Items": [{"Name": "a"}, {"Name": "b"}],
        "has_more": True, "next_cursor": "c2", "total_count": 5, "page_size": 2,
    }


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
async def test_items_is_the_last_key_of_a_page(server, mock_gorelo, name):
    # a client that keeps only the first part of a long answer must see has_more and next_cursor, so the rows come last
    mock_gorelo.on("GET", sub_path(name), page_answer(name, [{"Name": "a"}, {"Name": "b"}], next_cursor="c2", total=5))
    page = await call_tool(server, name, {"agent_id": uid(7), "page_size": 2})
    assert list(page) == ["LastScannedOn", "has_more", "next_cursor", "total_count", "page_size", "Items"]


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
async def test_items_is_the_last_key_of_a_whole_list_even_when_gorelo_sends_it_first(server, mock_gorelo, name):
    mock_gorelo.on("GET", sub_path(name), envelope({"Items": [{"Name": "a"}], "LastScannedOn": "2026-12-08T08:00:00Z"}))
    whole = await call_tool(server, name, {"agent_id": uid(7)})
    assert list(whole) == ["LastScannedOn", "Items"] and whole["Items"] == [{"Name": "a"}]


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
async def test_a_cursor_alone_is_sent_as_cursor_and_the_last_page_says_so(server, mock_gorelo, name):
    mock_gorelo.on("GET", sub_path(name), page_answer(name, [{"Name": "z"}], total=5))
    result = await call_tool(server, name, {"agent_id": uid(7), "cursor": "c2"})
    assert mock_gorelo.last.query == {"Cursor": "c2"}
    assert result["has_more"] is False and result["next_cursor"] is None and result["total_count"] == 5
    assert result["page_size"] is None and result["LastScannedOn"] == "2026-12-08T08:00:00Z"


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
async def test_query_passes_through_with_and_without_a_page(server, mock_gorelo, name):
    mock_gorelo.on("GET", sub_path(name), page_answer(name, [{"Name": "x"}]))
    plain = await call_tool(server, name, {"agent_id": uid(7), "query": "chrome"})
    assert mock_gorelo.last.query == {"Query": "chrome"} and "has_more" not in plain
    await call_tool(server, name, {"agent_id": uid(7), "query": "chrome", "page_size": 50, "cursor": "c1"})
    assert mock_gorelo.last.query == {"Query": "chrome", "PageSize": "50", "Cursor": "c1"}


@pytest.mark.parametrize("given, sent", [(1, "1"), (500, "200"), (200, "200")])
async def test_page_size_is_clamped_to_1_to_200(server, mock_gorelo, given, sent):
    mock_gorelo.on("GET", sub_path("list_agent_apps"), page_answer("list_agent_apps", []))
    result = await call_tool(server, "list_agent_apps", {"agent_id": uid(7), "page_size": given})
    assert mock_gorelo.last.query == {"PageSize": sent} and result["page_size"] == int(sent)


@pytest.mark.parametrize("value, sent", [(True, "true"), (False, "false")])
async def test_exclude_definition_updates_is_sent_only_by_the_patch_list(server, mock_gorelo, value, sent):
    mock_gorelo.on("GET", sub_path("list_agent_patches"), page_answer("list_agent_patches", [{"Title": "KB1"}]))
    await call_tool(server, "list_agent_patches", {"agent_id": uid(7), "exclude_definition_updates": value})
    assert mock_gorelo.last.query == {"ExcludeDefinitionUpdates": sent}
    mock_gorelo.on("GET", sub_path("list_agent_apps"), page_answer("list_agent_apps", []))
    text = await call_tool_error(server, "list_agent_apps", {"agent_id": uid(7), "exclude_definition_updates": value})
    assert "exclude_definition_updates" in text
    assert len(mock_gorelo.requests) == 1  # the apps call never reached Gorelo


async def test_the_patch_list_sends_no_exclude_flag_by_default(server, mock_gorelo):
    mock_gorelo.on("GET", sub_path("list_agent_patches"), page_answer("list_agent_patches", [{"Title": "KB1"}]))
    await call_tool(server, "list_agent_patches", {"agent_id": uid(7)})
    assert "ExcludeDefinitionUpdates" not in mock_gorelo.last.query


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
@pytest.mark.parametrize(
    "args, found",
    [
        ({"query": ""}, "query"),
        ({"query": "  "}, "query"),
        ({"cursor": ""}, "cursor"),
        ({"cursor": "   "}, "cursor"),
        ({"page_size": True}, "page_size"),
        ({"page_size": 0}, "page_size"),
        ({"page_size": -5}, "page_size"),
        ({"page_size": "10"}, "page_size"),
    ],
)
async def test_the_paging_parameters_are_checked_before_any_request(server, mock_gorelo, name, args, found):
    text = await call_tool_error(server, name, {"agent_id": uid(7), **args})
    assert found in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
async def test_a_400_names_the_query_page_size_and_cursor_parameters(server, mock_gorelo, name):
    mock_gorelo.on("GET", sub_path(name), error_envelope(400, [
        ("070101", "Query is too long.", "Query"),
        ("070101", "PageSize must be at most 200.", "PageSize"),
        ("070101", "The cursor is not valid.", "Cursor"),
    ]))
    text = await call_tool_error(server, name, {"agent_id": uid(7), "query": "x", "page_size": 5, "cursor": "bad"})
    assert "query: Query is too long." in text and "page_size: PageSize must be at most 200." in text
    assert "cursor: The cursor is not valid." in text


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
@pytest.mark.parametrize(
    "answer, found",
    [
        (envelope({"LastScannedOn": None, "Items": [{"Name": "a"}]}), "without DataContext.Pagination"),
        (envelope({"Items": []}, {"HasMore": "yes"}), "HasMore"),
        (envelope({"Items": []}, {"HasMore": True, "NextCursor": None, "TotalCount": 3}), "NextCursor"),
        (envelope({"Items": []}, {"HasMore": False, "TotalCount": "3"}), "TotalCount"),
    ],
)
async def test_a_page_answer_that_cannot_be_trusted_is_a_shape_error(server, mock_gorelo, name, answer, found):
    mock_gorelo.on("GET", sub_path(name), answer)
    text = await call_tool_error(server, name, {"agent_id": uid(7), "page_size": 5})
    assert found in text


@pytest.mark.parametrize("name", PAGED_SUB_TOOLS)
async def test_a_page_with_no_rows_and_no_pagination_reads_as_the_end(server, mock_gorelo, name):
    mock_gorelo.on("GET", sub_path(name), envelope({"LastScannedOn": None, "Items": []}))
    result = await call_tool(server, name, {"agent_id": uid(7), "page_size": 5})
    assert result["has_more"] is False and result["next_cursor"] is None and result["total_count"] is None and result["Items"] == []


def test_the_paged_texts_say_when_a_page_is_asked_for_and_that_filters_must_not_change():
    for name, extra in (("list_agent_apps", ""), ("list_agent_patches", "exclude_definition_updates")):
        spec = next(s for s in REGISTRY.specs if s.name == name)
        doc = flat(spec.fn.__doc__)
        assert "whole list unless page_size or cursor is given" in doc and "SAME" in doc and "has_more" in doc
        assert extra in doc
        assert len(spec.fn.__doc__) <= 900


@pytest.mark.parametrize("bad", ["yes", "true", 1, 0])
async def test_exclude_definition_updates_takes_a_real_boolean_only(server, mock_gorelo, bad):
    text = await call_tool_error(server, "list_agent_patches", {"agent_id": uid(7), "exclude_definition_updates": bad})
    assert "exclude_definition_updates" in text
    assert mock_gorelo.requests == []


# --------------------------------------------------------------------------
# client_device_report
# --------------------------------------------------------------------------

AVAILABLE = "/patches/available"
REPORT_ZERO_UNKNOWN = {"os": 0, "offline": 0, "posture": {"antivirus": 0, "firewall": 0, "patches": 0, "apps": 0}}


def report_row(n, **extra):
    return full_row(n, **{"Os": "Windows", **extra})


def available_path(n):
    return f"{AGENTS}/{uid(n)}{AVAILABLE}"


def available_answer(*titles, scanned="2026-11-09T06:00:00Z"):
    return envelope({
        "LastScannedOn": scanned,
        "WindowsUpdateStatus": {"Id": 1, "Name": "Ok"},
        "Items": [{"Title": title, "Category": "Security", "IsFailed": False} for title in titles],
    })


def test_client_device_report_is_a_core_read_tool_with_the_list_and_the_available_updates_ops(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "client_device_report")
    assert (spec.toolset, spec.kind, spec.ops) == (
        "core", "read", ["GET /v1/assets/agents", "GET /v1/assets/agents/{agentAssetId}/patches/available"]
    )
    assert not set(spec.ops) & FORBIDDEN_OPS and all(op in spec_index.ops for op in spec.ops)
    assert assets_module.REPORT_PENDING_CAP == 40 and assets_module.REPORT_OFFLINE_DAYS_DEFAULT == 14


async def test_client_device_report_texts_stay_within_the_caps(server):
    tool = next(t for t in await list_tools(server) if t.name == "client_device_report")
    assert len(tool.description) <= 900
    assert all(0 < len(p["description"]) <= 220 for p in tool.inputSchema["properties"].values())
    text = flat(tool.description)
    for fragment in ("last scan", "no new scan starts", "2000", "40 Windows devices", "Device names are data"):
        assert fragment in text, fragment
    assert "list_clients" in tool.inputSchema["properties"]["client_id"]["description"]
    assert tool.inputSchema["properties"]["offline_days"]["default"] == 14


async def test_the_report_of_an_empty_client_is_all_zeros_and_says_so_without_a_note(server, mock_gorelo, clock):
    mock_gorelo.on("GET", AGENTS, paged_envelope([]))
    result = await call_tool(server, "client_device_report", {"client_id": 9101})
    assert mock_gorelo.last.query == {"ClientIds": "9101", "PageSize": "200"}
    assert result == {
        "client_id": 9101, "devices_total": 0, "scan_truncated": False, "by_os": {}, "offline_days": 14, "offline": [],
        "offline_recent": [],
        "posture_failing": {item: {"count": 0, "devices": []} for item in ("antivirus", "firewall", "patches", "apps")},
        "healthy_count": 0, "unknown": REPORT_ZERO_UNKNOWN,
    }


async def test_the_report_of_a_mixed_client(server, mock_gorelo, clock):
    failing = posture_item(False, 3, "Out of Date")
    rows = [
        report_row(1),  # healthy and online
        report_row(2, SecurityPosture=posture(antivirus=failing), Name="B-HOST"),
        report_row(3, SecurityPosture=posture(firewall=failing, patches=failing)),
        report_row(4, SecurityPosture=posture(apps=failing)),
        offline_row(5, ago(days=20), Os="Windows"),
        offline_row(6, ago(days=3), Os="MacOS", SecurityPosture=posture()),  # not seen for 3 days: still inside 14
        offline_row(7, ago(days=40), Os="Linux", Name="A-HOST"),
        report_row(8, Os=""),  # no usable Os
        report_row(9, SecurityPosture={"Antivirus": posture_item()}),  # three items missing
        offline_row(10, None, Os="Windows"),  # not Online and no disconnect time
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "client_device_report", {"client_id": 9101})
    assert (result["devices_total"], result["scan_truncated"], result["offline_days"]) == (10, False, 14)
    assert result["by_os"] == {"Linux": 1, "MacOS": 1, "Windows": 7}
    assert result["offline"] == [
        {"id": uid(7), "name": "A-HOST", "last_seen": ago(days=40), "days_offline": 40},
        {"id": uid(5), "name": "HOST-05", "last_seen": ago(days=20), "days_offline": 20},
    ]
    posture_out = result["posture_failing"]
    ref = lambda n, name=None: {"id": uid(n), "name": name or f"HOST-{n:02d}", "state": "Out of Date"}  # noqa: E731
    assert posture_out["antivirus"] == {"count": 1, "devices": [ref(2, "B-HOST")]}
    assert posture_out["firewall"] == {"count": 1, "devices": [ref(3)]}
    assert posture_out["patches"] == {"count": 1, "devices": [ref(3)]}
    assert posture_out["apps"] == {"count": 1, "devices": [ref(4)]}
    # device 6 is not Online but was seen 3 days ago, inside the window: listed apart, not offline and not healthy
    assert result["offline_recent"] == [{"id": uid(6), "name": "HOST-06", "last_seen": ago(days=3)}]
    # healthy: 1 and 8 (Online, no failing item, nothing unreadable; 8 only lacks an Os)
    assert result["healthy_count"] == 2
    # every row is in exactly one of offline, offline_recent, unknown.offline or online (here 1, 2, 3, 4, 8, 9)
    assert 10 == len(result["offline"]) + len(result["offline_recent"]) + result["unknown"]["offline"] + 6
    assert "1 devices are not Online now but were last seen less than 14 days ago" in result["note"]
    assert "offline_recent, not in offline, and healthy_count leaves them out" in result["note"]
    assert result["unknown"] == {"os": 1, "offline": 1, "posture": {"antivirus": 0, "firewall": 1, "patches": 1, "apps": 1}}
    assert "unknown counts the devices whose row lacks a usable field" in result["note"]
    assert "pending_updates" not in result
    assert [r.path for r in mock_gorelo.requests] == [AGENTS]


async def test_the_offline_window_follows_offline_days_and_a_row_without_status_is_unknown(server, mock_gorelo, clock):
    rows = [offline_row(1, ago(days=10)), offline_row(2, ago(days=2)), report_row(3, Status=None)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "client_device_report", {"client_id": 9101, "offline_days": 7})
    assert [d["id"] for d in result["offline"]] == [uid(1)] and result["offline_days"] == 7
    assert result["healthy_count"] == 0 and result["unknown"]["offline"] == 1
    assert [d["id"] for d in result["offline_recent"]] == [uid(2)]


async def test_a_device_that_is_not_online_but_inside_the_window_is_listed_and_never_healthy(server, mock_gorelo, clock):
    rows = [report_row(1), offline_row(2, ago(days=1), Name="SRV"), offline_row(3, ago(days=5), status=(1, "Unreachable"), Name="AAA")]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "client_device_report", {"client_id": 9101})
    assert result["offline"] == []
    assert result["offline_recent"] == [
        {"id": uid(3), "name": "AAA", "last_seen": ago(days=5)}, {"id": uid(2), "name": "SRV", "last_seen": ago(days=1)},
    ]
    assert (result["devices_total"], result["healthy_count"]) == (3, 1)
    assert result["note"] == "2 devices are not Online now but were last seen less than 14 days ago: they are in offline_recent, not in offline, and healthy_count leaves them out"


UNKNOWN_NOTE = (
    "unknown counts the devices whose row lacks a usable field (Os; Status and LastDisconnectDateTime; a SecurityPosture item); "
    "they are not guessed. A device with an unknown status or check is not in healthy_count; an unknown Os alone does not keep a device out"
)


async def test_the_unknown_note_says_what_healthy_count_does_with_an_unknown_status_check_or_os(server, mock_gorelo, clock):
    rows = [report_row(1, Os=""), report_row(2, Status=None)]  # 1 lacks only the Os and is healthy, 2 lacks its status and is not
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "client_device_report", {"client_id": 9101})
    assert result["healthy_count"] == 1 and result["unknown"]["os"] == 1 and result["unknown"]["offline"] == 1
    assert result["note"] == UNKNOWN_NOTE
    assert "leaves out a device with any unknown" not in result["note"]


async def test_a_failing_posture_item_carries_the_state_gorelo_names(server, mock_gorelo, clock):
    rows = [
        report_row(1, SecurityPosture=posture(antivirus=posture_item(False, 6, "Missing"))),
        report_row(2, SecurityPosture=posture(antivirus=posture_item(False, 9, "Unknown"), firewall=posture_item(False, 5, "Disabled"))),
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    result = await call_tool(server, "client_device_report", {"client_id": 9101})
    out = result["posture_failing"]
    assert out["antivirus"]["devices"] == [
        {"id": uid(1), "name": "HOST-01", "state": "Missing"}, {"id": uid(2), "name": "HOST-02", "state": "Unknown"},
    ]
    assert out["firewall"]["devices"] == [{"id": uid(2), "name": "HOST-02", "state": "Disabled"}]


async def test_a_cut_scan_is_said_loudly_in_the_flag_and_the_note(server, mock_gorelo, clock):
    def page(start):
        return [report_row(start + i) for i in range(200)]

    pages = [page(1 + 200 * index) for index in range(11)]
    mock_gorelo.on("GET", AGENTS, paged_responder(pages, total_count=2200))
    result = await call_tool(server, "client_device_report", {"client_id": 9101})
    assert (result["devices_total"], result["scan_truncated"]) == (2000, True)
    assert result["note"].startswith("SCAN CUT: only the first 2000 agents of 2200 were read (cap 2000)")
    assert result["healthy_count"] == 2000


async def test_a_total_that_differs_from_the_rows_read_is_reported_by_the_report(server, mock_gorelo, clock):
    mock_gorelo.on("GET", AGENTS, paged_envelope([report_row(1)], total_count=3))
    result = await call_tool(server, "client_device_report", {"client_id": 9101})
    assert "Gorelo reported 3 agents but 1 rows were read" in result["note"]


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({}, "client_id"),
        ({"client_id": 0}, "client_id"),
        ({"client_id": True}, "client_id"),
        ({"client_id": [9101]}, "client_id"),
        ({"client_id": "9101"}, "client_id"),
        ({"client_id": 9101, "offline_days": 0}, "offline_days: must be a whole number from 1 to 3650"),
        ({"client_id": 9101, "offline_days": 3651}, "offline_days: must be a whole number from 1 to 3650"),
        ({"client_id": 9101, "offline_days": "7"}, "offline_days"),
        ({"client_id": 9101, "include_pending_updates": "true"}, "include_pending_updates"),
    ],
)
async def test_client_device_report_local_errors_name_the_parameter_and_send_nothing(
    server, mock_gorelo, clock, arguments, fragment
):
    assert fragment in await call_tool_error(server, "client_device_report", arguments)
    assert mock_gorelo.requests == []


async def test_a_gorelo_error_of_the_scan_names_client_id(server, mock_gorelo, clock):
    mock_gorelo.on("GET", AGENTS, error_envelope(400, [("070101", "Invalid client.", "ClientIds")]))
    text = await call_tool_error(server, "client_device_report", {"client_id": 9101})
    assert "client_id" in text and "Invalid client." in text


async def test_pending_updates_are_read_one_get_per_device_online_first_then_by_name(server, mock_gorelo, clock):
    rows = [
        report_row(1, Name="ZED"),
        offline_row(2, ago(days=1), Os="Windows", Name="ALPHA"),  # not Online: after the online ones
        report_row(3, Name="MID"),
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    mock_gorelo.on("GET", available_path(1), available_answer("KB1", "KB2"))
    mock_gorelo.on("GET", available_path(2), available_answer())
    mock_gorelo.on("GET", available_path(3), available_answer("KB3", scanned=None))
    result = await call_tool(server, "client_device_report", {"client_id": 9101, "include_pending_updates": True})
    assert [r.path for r in mock_gorelo.requests] == [AGENTS, available_path(3), available_path(1), available_path(2)]
    assert result["pending_updates"] == [
        {"id": uid(3), "name": "MID", "last_scanned_on": None, "count": 1, "titles": ["KB3"]},
        {"id": uid(1), "name": "ZED", "last_scanned_on": "2026-11-09T06:00:00Z", "count": 2, "titles": ["KB1", "KB2"]},
        {"id": uid(2), "name": "ALPHA", "last_scanned_on": "2026-11-09T06:00:00Z", "count": 0, "titles": []},
    ]
    assert result["pending_updates_skipped"] == [] and result["pending_updates_unsupported"] == []
    assert result["note"].startswith("1 devices are not Online now but were last seen less than 14 days ago")  # ALPHA


async def test_pending_updates_stop_at_40_devices_and_name_the_rest(server, mock_gorelo, clock):
    rows = [report_row(n, Name=f"D{n:03d}") for n in range(1, 43)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    for n in range(1, 43):
        mock_gorelo.on("GET", available_path(n), available_answer(f"KB{n}"))
    result = await call_tool(server, "client_device_report", {"client_id": 9101, "include_pending_updates": True})
    assert len(mock_gorelo.requests) == 1 + 40
    assert [d["name"] for d in result["pending_updates"]] == [f"D{n:03d}" for n in range(1, 41)]
    assert result["pending_updates_skipped"] == [{"id": uid(41), "name": "D041"}, {"id": uid(42), "name": "D042"}]
    assert "40 devices (cap 40); 2 are listed in pending_updates_skipped and were NOT read" in result["note"]


async def test_exactly_40_devices_skip_nothing(server, mock_gorelo, clock):
    rows = [report_row(n) for n in range(1, 41)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    for n in range(1, 41):
        mock_gorelo.on("GET", available_path(n), available_answer())
    result = await call_tool(server, "client_device_report", {"client_id": 9101, "include_pending_updates": True})
    assert len(result["pending_updates"]) == 40 and result["pending_updates_skipped"] == []


async def test_online_devices_use_the_cap_before_offline_ones(server, mock_gorelo, clock):
    rows = [offline_row(n, ago(days=1), Os="Windows", Name=f"A{n:03d}") for n in range(1, 4)]
    rows += [report_row(n, Name=f"Z{n:03d}") for n in range(4, 44)]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    for n in range(4, 44):
        mock_gorelo.on("GET", available_path(n), available_answer())
    result = await call_tool(server, "client_device_report", {"client_id": 9101, "include_pending_updates": True})
    assert {d["id"] for d in result["pending_updates"]} == {uid(n) for n in range(4, 44)}
    assert [d["id"] for d in result["pending_updates_skipped"]] == [uid(1), uid(2), uid(3)]


async def test_a_device_that_is_not_windows_is_not_asked_and_is_listed(server, mock_gorelo, clock):
    rows = [report_row(1), report_row(2, Os="MacOS", OsName="macOS", OsType="MacOS Workstation")]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    mock_gorelo.on("GET", available_path(1), available_answer())
    result = await call_tool(server, "client_device_report", {"client_id": 9101, "include_pending_updates": True})
    assert [r.path for r in mock_gorelo.requests] == [AGENTS, available_path(1)]
    assert result["pending_updates_unsupported"] == [{"id": uid(2), "name": "HOST-02", "os": "MacOS"}]
    assert "1 devices are not Windows and were not asked" in result["note"]


async def test_a_device_whose_os_fields_are_all_blank_is_unknown_and_is_read_not_called_not_windows(server, mock_gorelo, clock):
    rows = [
        report_row(1, Name="BLANK", Os="", OsName="  ", OsType=""),  # blank text is no OS text: unknown for by_os, so it is read
        report_row(2, Name="NONE", Os=None, OsName=None, OsType=None),
        report_row(3, Name="MAC", Os="MacOS", OsName="macOS", OsType="MacOS Workstation"),
    ]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    mock_gorelo.on("GET", available_path(1), available_answer("KB1"))
    mock_gorelo.on("GET", available_path(2), available_answer("KB2"))
    result = await call_tool(server, "client_device_report", {"client_id": 9101, "include_pending_updates": True})
    assert result["unknown"]["os"] == 2 and result["by_os"] == {"MacOS": 1}
    assert {d["id"] for d in result["pending_updates"]} == {uid(1), uid(2)}  # blank is read like null
    assert [d["id"] for d in result["pending_updates_unsupported"]] == [uid(3)]
    assert sorted(r.path for r in mock_gorelo.requests) == sorted([AGENTS, available_path(1), available_path(2)])


async def test_a_failed_per_device_read_fails_the_call_and_names_the_device(server, mock_gorelo, clock):
    rows = [report_row(1, Name="FIRST"), report_row(2, Name="SECOND")]
    mock_gorelo.on("GET", AGENTS, paged_envelope(rows))
    mock_gorelo.on("GET", available_path(1), available_answer("KB1"))
    mock_gorelo.on("GET", available_path(2), error_envelope(400, [("070101", "Not supported for this device.", "DeviceId")]))
    text = await call_tool_error(server, "client_device_report", {"client_id": 9101, "include_pending_updates": True})
    assert f"'SECOND' ({uid(2)})" in text and "no report is returned" in text
    assert "Not supported for this device." in text and "reported as zero" in text


async def test_a_pending_updates_answer_without_an_item_list_fails_the_call_instead_of_reporting_zero(
    server, mock_gorelo, clock
):
    mock_gorelo.on("GET", AGENTS, paged_envelope([report_row(1, Name="ONLY")]))
    mock_gorelo.on("GET", available_path(1), envelope({"LastScannedOn": None}))
    text = await call_tool_error(server, "client_device_report", {"client_id": 9101, "include_pending_updates": True})
    assert f"'ONLY' ({uid(1)})" in text and "Items" in text

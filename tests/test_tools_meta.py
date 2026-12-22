"""tools/meta.py: health_check (toolset "core")."""

import inspect
import json
import typing
from typing import Annotated

import httpx
import pytest
from conftest import (
    TEST_TRACE_ID,
    call_tool,
    call_tool_error,
    envelope,
    error_envelope,
    list_tools,
    make_ctx,
    paged_envelope,
    pagination,
    uid,
)

import tools.alerts as alerts_module
import tools.assets as assets_module
import tools.clients as clients_module
import tools.contacts as contacts_module
import tools.meta as meta_module
import tools.org as org_module
from gorelo_client import GoreloAPIError, is_forbidden_op
from tools._common import REGISTRY
from version import VERSION

pytestmark = pytest.mark.anyio

CLIENTS = "/v1/clients"
SHAPE_PREFIX = "Gorelo returned an unexpected response for health_check"
BASE_401 = f"Gorelo rejected health_check (HTTP 401, code 070401): Invalid API key. [trace {TEST_TRACE_ID}]"


def region_hint(host):
    return (
        f"Hint: Gorelo answered 401 from {host}; check GORELO_API_KEY (the raw key, no Bearer prefix) and "
        "GORELO_BASE_URL: it must be the host of the region your Gorelo account is hosted in (US api.usw.gorelo.io, "
        "Australia api.aue.gorelo.io)."
    )


# Every tool of the core module group (meta, clients, contacts, org, assets, alerts), all in toolset "core".
CORE_TOOLS = {
    "health_check",
    "list_clients", "get_client", "create_client", "update_client", "list_client_locations",
    "list_contacts", "get_contact", "create_contact", "update_contact",
    "list_org_groups", "list_org_users",
    "list_agents", "get_agent", "list_custom_assets",
    "post_alert", "list_alerts",
    "list_agent_apps", "get_agent_hardware", "list_agent_patches", "list_agent_available_updates", "list_agent_tags",
    "list_asset_types", "list_scripts", "get_script",  # 1.4.0 (contract 05200951c89e)
    # 1.5.0 (contract 6c30770dffc0): the 19 regular tools these modules gained. The three gated ones (delete_asset_type,
    # delete_client_location, delete_client_domain; 1.5.2 adds delete_contact) are not in the group: no core tool here is destructive.
    "list_org_roles", "get_org_group", "get_org_user",
    "get_alert", "set_alert_status",
    "update_agent", "list_policies", "get_policy", "list_asset_tags", "create_asset_type", "update_asset_type",
    "list_client_types", "list_client_custom_fields", "get_client_location", "create_client_location", "update_client_location",
    "create_client_domain", "update_client_domain", "list_contact_tags",
    "create_contact_tag", "update_contact_tag",  # 1.7.3 (contract 533e6ec8e09e)
}


@pytest.fixture
def server(server_factory):
    return server_factory(toolsets={"core"})


def flat(text):
    return " ".join(text.split())


def a_client(client_id=9101, name="Example Co"):
    return {"Id": client_id, "Name": name, "Status": {"Id": 1, "Name": "Active"}, "Domains": []}


# --------------------------------------------------------------------------
# Declaration
# --------------------------------------------------------------------------


def test_health_check_is_declared_as_a_core_read_tool_over_get_clients():
    spec = next(s for s in REGISTRY.specs if s.name == "health_check")
    assert (spec.toolset, spec.kind, spec.ops, spec.destructive_hint) == ("core", "read", ["GET /v1/clients"], False)
    assert not any(is_forbidden_op(op) for op in spec.ops)  # by shape, never by the exact text of the key


def test_the_docstring_says_what_it_returns_and_that_a_failure_is_data_not_an_error():
    doc = flat(meta_module.health_check.__doc__)
    assert "returns {ok, api, api_host, total_clients, version, toolsets, destructive, gated_tools, spec_sha256, skills}" in doc
    assert "version is the version of this server." in doc
    assert "skills is how many skills this server serves (0 is a real answer)." in doc
    assert "total_clients is the number of clients Gorelo lists by default (Archived clients are not counted)." in doc
    # every gated tool, the contract writes and approve_invoice included, not a list of kinds that goes stale
    assert "gated_tools names the gated tools switched on ([] means none)" in doc
    assert "delete, void" not in doc
    assert "Side effects:" not in doc  # read only
    assert "api_host is the Gorelo host this server calls" in doc
    assert "api_host is the Gorelo host this server calls (GORELO_BASE_URL)." in doc
    assert "{ok: false, error, status, version} instead of a tool error" in doc


def test_the_module_text_says_destructive_means_whether_the_gated_tools_are_on_not_only_the_delete_tools():
    # GORELO_ENABLE_DESTRUCTIVE (the `destructive` field of the result) registers the delete and void tools
    # and also create_approved_invoice, so "whether delete tools are on" described only part of what it switches
    module_text = flat(meta_module.__doc__)
    assert "whether the gated tools are on" in module_text
    assert "the names of the gated tools that are registered" in module_text and "never values" in module_text
    assert "whether delete tools are on" not in module_text
    gated = {spec.name for spec in REGISTRY.specs if spec.kind == "destructive"}
    assert "create_approved_invoice" in gated and any(name.startswith("delete_") for name in gated)


async def test_the_tool_has_no_parameters_and_is_read_only(server):
    tool = next(t for t in await list_tools(server) if t.name == "health_check")
    assert tool.inputSchema.get("properties", {}) == {}
    assert not tool.inputSchema.get("required")
    assert (tool.annotations.readOnlyHint, tool.annotations.destructiveHint) == (True, False)


async def test_extra_arguments_are_refused_before_any_http_call(server, mock_gorelo):
    text = await call_tool_error(server, "health_check", {"page_size": 5})
    assert "page_size" in text
    assert mock_gorelo.requests == []


# --------------------------------------------------------------------------
# The core modules as a whole
# --------------------------------------------------------------------------


def core_specs():
    return [spec for spec in REGISTRY.specs if spec.name in CORE_TOOLS]


def test_every_core_tool_is_registered_once_in_the_core_toolset():
    specs = core_specs()
    assert sorted(spec.name for spec in specs) == sorted(CORE_TOOLS) and len(CORE_TOOLS) == 46  # 16 until list_alerts joined, 17 until 1.4.0 added eight (25), 1.5.0 added 19 regular ones, 1.7.3 the two contact tag writes
    assert {spec.toolset for spec in specs} == {"core"}


def test_no_core_tool_is_destructive_and_none_can_reach_a_delete(spec_index):
    for spec in core_specs():
        assert spec.kind in ("read", "write"), spec.name
        assert not [op for op in spec.ops if op.startswith("DELETE")], spec.name
        assert not any(is_forbidden_op(op) for op in spec.ops), spec.name
        assert all(op in spec_index.ops for op in spec.ops), spec.name


def test_only_the_update_and_set_tools_overwrite_data():
    overwriting = {spec.name for spec in core_specs() if spec.destructive_hint}
    # 1.5.0 added set_alert_status and the update tools of agents, asset types, client locations and client domains
    assert overwriting == {
        "update_client", "update_contact", "set_alert_status", "update_agent", "update_asset_type", "update_client_location",
        "update_client_domain", "update_contact_tag",
    }
    assert {name for name in overwriting if not name.startswith(("update_", "set_"))} == set()


def test_every_core_tool_has_an_ascii_docstring_without_dashes():
    em_dash, en_dash = chr(0x2014), chr(0x2013)
    for spec in core_specs():
        doc = spec.fn.__doc__
        assert doc and doc.isascii() and em_dash not in doc and en_dash not in doc, spec.name


# --------------------------------------------------------------------------
# shared helpers, strict ids, concision and size
# --------------------------------------------------------------------------

CORE_MODULES = (meta_module, clients_module, contacts_module, org_module, assets_module, alerts_module)

# Words a module must not define itself any more: tools/_common.py has positive_id, positive_ids, guid, guids,
# created_id, expect_object and describe_value (tools/_common.py), and a private copy could drift.
PRIVATE_COPIES = (
    "_positive_id", "_positive_ids", "_describe", "_describe_value", "_guid", "_UUID", "_written_client",
    "_written_contact", "_alert_result",
)


def test_no_core_module_keeps_a_private_copy_of_a_shared_helper():
    for module in CORE_MODULES:
        for name in PRIVATE_COPIES:
            assert not hasattr(module, name), f"{module.__name__} still defines {name}"


def test_the_core_modules_declare_plain_optional_types_and_no_schema_skipping_aliases():
    # server.compact_input_schema now drops the null branch and "default": null from every advertised schema, so
    # the core modules write plain `X | None` and no longer hide the null branch with SkipJsonSchema aliases.
    for module in CORE_MODULES:
        assert "SkipJsonSchema" not in inspect.getsource(module), module.__name__
        for alias in ("OptStr", "OptStrs", "OptId", "OptIds"):
            assert not hasattr(module, alias), f"{module.__name__} still defines {alias}"
    for spec in core_specs():
        for name, parameter in inspect.signature(spec.fn).parameters.items():
            if parameter.default is not None:
                continue
            annotation = parameter.annotation
            base = typing.get_args(annotation)[0] if typing.get_origin(annotation) is Annotated else annotation
            assert type(None) in typing.get_args(base), f"{spec.name}.{name} is declared as {base!r}, not `X | None`"


def test_the_core_modules_use_the_shared_helpers_for_ids_and_write_answers():
    source = {module.__name__: inspect.getsource(module) for module in CORE_MODULES}
    assert "positive_id(" in source["tools.clients"] and "positive_ids(" in source["tools.clients"]
    assert "created_id(" in source["tools.clients"] and "expect_object(" in source["tools.clients"]
    assert "positive_id(" in source["tools.contacts"] and "positive_ids(" in source["tools.contacts"]
    assert "created_id(" in source["tools.contacts"] and "expect_object(" in source["tools.contacts"]
    assert "guid(" in source["tools.assets"] and "positive_ids(" in source["tools.assets"]
    assert "positive_id(" in source["tools.alerts"] and "describe_value(" in source["tools.alerts"]


# Every core tool with its id parameters, so that StrictId is checked on all of them in one place.
ID_PARAMS = {
    "list_clients": ["status_ids", "group_ids"],
    "get_client": ["client_id"],
    "create_client": ["client_type_id"],  # 1.5.0
    "update_client": ["client_id", "status_id", "clear_custom_property_ids", "group_ids", "client_type_id"],
    "list_client_locations": ["client_id"],
    "get_client_location": ["client_id", "location_id"],  # 1.5.0
    "create_client_location": ["client_id", "primary_contact_id", "billing_contact_ids"],
    "update_client_location": ["client_id", "location_id", "primary_contact_id", "billing_contact_ids", "remove_billing_contact_ids"],
    "create_client_domain": ["client_id"],
    "update_client_domain": ["client_id", "domain_id"],
    "list_contacts": ["client_id", "client_ids", "status_ids", "location_ids"],
    "get_contact": ["contact_id"],
    "create_contact": ["client_id", "location_id", "tag_ids"],
    "update_contact": ["contact_id", "location_id", "tag_ids"],
    "list_org_users": ["status_ids", "group_ids"],
    "get_org_group": ["group_id"],
    "get_org_user": ["user_id"],
    "get_policy": ["policy_id"],
    "update_agent": ["contact_id", "hardware_type_id"],
    "update_asset_type": ["asset_type_id"],
    "create_contact_tag": ["raise_ticket_priority_id"],  # 1.7.3
    "update_contact_tag": ["raise_ticket_priority_id", "tag_id"],
    "list_agents": ["status_ids", "client_ids"],
    "list_custom_assets": ["client_ids"],
    "post_alert": ["client_id"],
    "list_alerts": ["client_ids", "type_ids"],
    "list_scripts": ["type_ids"],
}


BASE_ARGS = {
    "list_clients": {},
    "get_client": {"client_id": 1},
    "create_client": {"name": "N", "location_name": "L"},
    "update_client": {"client_id": 1, "name": "N"},
    "list_client_locations": {"client_id": 1},
    "get_client_location": {"client_id": 1, "location_id": 2},
    "create_client_location": {"client_id": 1, "name": "N"},
    "update_client_location": {"client_id": 1, "location_id": 2, "name": "N"},
    "create_client_domain": {"client_id": 1, "name": "example.invalid"},
    "update_client_domain": {"client_id": 1, "domain_id": 2, "name": "example.invalid"},
    "list_contacts": {},
    "get_contact": {"contact_id": 1},
    "create_contact": {"client_id": 1, "first_name": "a", "last_name": "b", "primary_email": "c"},
    "update_contact": {"contact_id": 1, "job_title": "X", "secondary_email": []},
    "list_org_users": {},
    "get_org_group": {"group_id": 1},
    "get_org_user": {"user_id": 1},
    "get_policy": {"policy_id": 1},
    "update_agent": {"agent_id": uid(1), "contact_id": 1},
    "update_asset_type": {"asset_type_id": 1, "name": "N"},
    "create_contact_tag": {"name": "N", "raise_ticket_priority_id": 2},
    "update_contact_tag": {"tag_id": 1, "name": "N", "raise_ticket_priority_id": 2},
    "list_agents": {},
    "list_custom_assets": {},
    "post_alert": {"name": "n", "client_id": 1, "resource": "r", "severity": 1},
    "list_alerts": {},
    "list_scripts": {},
}


# Documented exception (1.7.0): one ticket_id accepts a GUID, a display number (TCK-1234) or a number (1234) in EVERY tool that takes one
# ticket, so set_alert_status.ticket_id is `str | StrictId` and its schema is {"anyOf": [string, integer]}. It is not an integer-only id,
# so the strict-integer table and the "no anyOf" check below leave it out; the two tests at the end of this block pin what it IS: both
# branches exactly (nothing else, so no null branch can hide in the anyOf), and a boolean or a decimal refused naming the parameter.
TICKET_REFERENCE_PARAMS = {("set_alert_status", "ticket_id")}


def is_integer_id(name, prop, tool=None):
    """An integer id or a list of them, whether or not the schema also spells out a null branch (anyOf)."""
    if not (name.endswith("_id") or name.endswith("_ids")):
        return False
    if (tool, name) in TICKET_REFERENCE_PARAMS:
        return False
    return any(
        branch.get("type") == "integer" or (branch.get("type") == "array" and branch["items"].get("type") == "integer")
        for branch in prop.get("anyOf", [prop])
    )


async def test_the_table_of_id_parameters_covers_every_integer_id_parameter_of_the_package(server):
    found = {}
    for tool in await core_tools(server):
        ids = sorted(name for name, prop in tool.inputSchema.get("properties", {}).items() if is_integer_id(name, prop, tool.name))
        if ids:
            found[tool.name] = ids
    assert found == {name: sorted(params) for name, params in ID_PARAMS.items()}
    assert set(BASE_ARGS) == set(ID_PARAMS)


async def test_a_ticket_reference_parameter_is_text_or_integer_and_nothing_else(server, mock_gorelo):
    tools = {tool.name: tool for tool in await core_tools(server)}
    for tool_name, param in sorted(TICKET_REFERENCE_PARAMS):
        prop = tools[tool_name].inputSchema["properties"][param]
        assert sorted(branch.get("type") for branch in prop["anyOf"]) == ["integer", "string"], (tool_name, param)
        assert "default" not in prop or prop["default"] is not None
        base = {"alert_ids": [uid(1)], "status": "ticketed"}
        for bad in (True, 5.5, ["x"]):
            text = await call_tool_error(server, tool_name, {**base, param: bad})
            assert param in text, (tool_name, param, bad, text)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("name", sorted(ID_PARAMS))
async def test_every_integer_id_parameter_is_strict_so_true_and_text_and_decimals_are_refused(server, mock_gorelo, name):
    for param in ID_PARAMS[name]:
        plural = param.endswith("s")
        for bad in ([True], ["5"], [5.0]) if plural else (True, "5", 5.0):
            text = await call_tool_error(server, name, {**BASE_ARGS[name], param: bad})
            assert param in text and "valid integer" in text, (name, param, bad, text)
    assert mock_gorelo.requests == []


async def test_the_only_core_tools_with_a_strict_flag_or_level_refuse_text_and_numbers(server, mock_gorelo):
    for name, arguments, param in (
        ("post_alert", {"name": "n", "client_id": 1, "resource": "r", "severity": True}, "severity"),
    ):
        text = await call_tool_error(server, name, arguments)
        assert param in text
    assert mock_gorelo.requests == []


MAX_DESCRIPTION = 900  # never more than 900 characters per tool
MAX_PARAMETER = 220  # and never more than 220 per parameter
# Typical limits: most descriptions 700 or less, parameters 160 or less. Pinned for the whole
# core module group so that a later edit cannot quietly grow the tool list again.
TYPICAL_DESCRIPTION = 700
TYPICAL_PARAMETER = 160
# update_client carries the 1.4.0 group_ids guidance (read GroupIds first, [9] drops the rest, who sees the client): 795 measured
# 1.5.0: set_alert_status (857) says the bulk limits, that one id also works and what a dismissal records; update_agent (870) says what
# each of its five fields does to an agent (the contact, the hardware type, the clear options)
# 1.5.0: update_client_location (795) says that it reads the location first and that a current billing contact left off
# is refused unless remove_billing_contact_ids names it
DESCRIPTION_OVERRIDES = {"update_client": 810, "set_alert_status": 860, "update_agent": 875, "update_client_location": 800}
# update_contact.secondary_email says that the list replaces all of them, that the current ones are get_contact's Alias and so
# that adding one means sending them all: 171 measured
# update_client_location.billing_contact_ids says that the list is the COMPLETE new one, where the current one is read (get_client_location)
# and that a current contact left off is refused unless named in remove_billing_contact_ids: 190 measured
PARAMETER_OVERRIDES = {("update_contact", "secondary_email"): 205, ("update_client_location", "billing_contact_ids"): 190}


async def core_tools(server):
    return [tool for tool in await list_tools(server) if tool.name in CORE_TOOLS]


async def test_every_core_tool_and_parameter_description_stays_within_the_size_limits(server):
    tools = await core_tools(server)
    assert len(tools) == len(CORE_TOOLS)
    for tool in tools:
        assert 40 < len(tool.description) <= MAX_DESCRIPTION, tool.name
        assert len(tool.description) <= DESCRIPTION_OVERRIDES.get(tool.name, TYPICAL_DESCRIPTION), tool.name
        for pname, prop in tool.inputSchema.get("properties", {}).items():
            assert 0 < len(prop["description"]) <= PARAMETER_OVERRIDES.get((tool.name, pname), TYPICAL_PARAMETER), f"{tool.name}.{pname}"
            assert len(prop["description"]) <= MAX_PARAMETER, f"{tool.name}.{pname}"


# The size budget of the core module group: measured as (json.dumps of each tool
# as the client sees it, exclude_none) with every toolset on and destructive tools on. The advertised schemas are
# compacted centrally (server.compact_input_schema), so what the modules still control is their descriptions.
# Measured 24_910 bytes for 1.3.0; the limit was 25_300, which left 390 bytes. The eight 1.4.0 tools (contract 05200951c89e: six
# agent and asset type reads, list_scripts, get_script) add 6_301 bytes and the new 1.4.0 parameters of list_clients, update_client,
# list_alerts and post_alert 1_630 more: 32_841 measured, the limit is that plus about 1 percent rounded up to the next 100.
# For 1.4.2 the group measures 32_890 bytes (64 more, the update_contact texts about the secondary emails); the limit is unchanged.
# For 1.5.0 the group measures 56_728 bytes: the 19 regular tools that release 1.5.0 added to these modules (the three gated ones are not
# in the group) and the new parameters of list_org_users, create_client, update_client, list_contacts, create_contact and update_contact.
# The limit is that plus about 1 percent, rounded up to the next 100.
# Since 1.5.0 (the billing contact guard of update_client_location and its new parameter, the "Resolve ids
# first" and "Side effects: None (read-only)." lines of eleven reads, text fixes) the group measures 57_910 bytes: the limit
# is that plus about 1 percent, rounded up to the next 100.
# For 1.7.0 the group measures 58_612 bytes: the `view` parameter and the longer text of list_agents, the ticket reference
# text of set_alert_status and the `version` of health_check. The limit is that plus about 1 percent, rounded up to the next 100.
# For 1.7.3 the group measures 63_673 bytes: the two contact tag writes, the paging parameters of list_agent_apps and list_agent_patches
# and the list_contact_tags text. The limit is that plus about 1 percent, rounded up to the next 100.
# For 2.0.0 the group measures 64_463 bytes: the derived titles left it. client_device_report, create_custom_asset and
# update_custom_asset are in the core toolset but not among the 46 names in CORE_TOOLS, so this budget does not count them.
# The limit is that rounded up to the next 100 (64_500) plus about 1 percent.
CORE_BUDGET_BYTES = 65_200


async def test_the_core_tool_list_stays_within_its_size_budget(server_factory):
    from settings import TOOLSETS

    server = server_factory(toolsets=frozenset(TOOLSETS), destructive=True)
    sizes = {tool.name: len(json.dumps(tool.model_dump(mode="json", exclude_none=True))) for tool in await core_tools(server)}
    assert set(sizes) == CORE_TOOLS
    assert sum(sizes.values()) <= CORE_BUDGET_BYTES, sizes


async def test_core_optional_parameters_do_not_advertise_a_null_branch(server):
    # The modules declare plain `X | None`; what keeps the null branch and "default": null out of the advertised
    # schema is server.compact_input_schema (see test_schema_compaction.py). Validation still accepts an explicit
    # null (see the per-tool tests); the schema just does not spend bytes on it.
    for tool in await core_tools(server):
        advertised = json.dumps(tool.inputSchema)
        assert '"type": "null"' not in advertised and '"default": null' not in advertised, tool.name
        for pname, prop in tool.inputSchema.get("properties", {}).items():
            if (tool.name, pname) in TICKET_REFERENCE_PARAMS:
                continue  # a ticket reference is a real union of two types; see test_a_ticket_reference_parameter_is_text_or_integer_and_nothing_else
            assert "anyOf" not in prop, f"{tool.name}.{pname}"


@pytest.mark.parametrize("destructive", [False, True])
async def test_the_whole_package_is_visible_whether_or_not_deletes_are_enabled(server_factory, destructive):
    server = server_factory(toolsets={"core"}, destructive=destructive)
    assert CORE_TOOLS <= {tool.name for tool in await list_tools(server)}


async def test_no_core_tool_is_registered_when_the_core_toolset_is_off(server_factory):
    server = server_factory(toolsets={"tickets", "time", "billing", "uptime", "projects", "forms"})
    assert not CORE_TOOLS & {tool.name for tool in await list_tools(server)}


async def test_every_core_tool_returns_a_json_object(server_factory, mock_gorelo):
    # one call per tool shape: a list result, a single record, a boolean answer and a diagnosis
    mock_gorelo.on("GET", "/v1/organization/groups", envelope([]))
    mock_gorelo.on("GET", "/v1/clients/9101", envelope(a_client()))
    mock_gorelo.on("POST", "/v1/alerts", envelope(True))
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], total_count=1))
    server = server_factory(toolsets={"core"})
    calls = [
        ("list_org_groups", {}),
        ("get_client", {"client_id": 9101}),
        ("post_alert", {"name": "n", "client_id": 9101, "resource": "r", "severity": 1}),
        ("list_clients", {}),
        ("health_check", {}),
    ]
    for name, arguments in calls:
        assert isinstance(await call_tool(server, name, arguments), dict), name


# --------------------------------------------------------------------------
# The healthy path
# --------------------------------------------------------------------------


async def test_a_healthy_api_reports_the_client_count_and_the_server_configuration(
    server_factory, mock_gorelo, spec_index
):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], next_cursor="c1", total_count=40))
    server = server_factory(toolsets={"core", "tickets"}, destructive=True)
    result = await call_tool(server, "health_check")
    assert result == {
        "ok": True,
        "api": "reachable",
        "api_host": "api.usw.gorelo.io",
        "total_clients": 40,
        "version": VERSION,
        "toolsets": ["core", "tickets"],
        "destructive": True,
        "gated_tools": ["delete_asset_type", "delete_client_domain", "delete_client_location", "delete_contact", "delete_ticket_comment"],  # core gained three gated tools in 1.5.0 and delete_contact in 1.5.2
        "spec_sha256": spec_index.sha256,
        "skills": result["skills"],
    }
    assert isinstance(result["skills"], int) and not isinstance(result["skills"], bool) and result["skills"] >= 0


async def test_destructive_off_and_a_single_toolset_are_reported_as_they_are(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], total_count=1))
    result = await call_tool(server, "health_check")
    assert result["toolsets"] == ["core"] and result["destructive"] is False and "note" not in result
    assert result["gated_tools"] == []  # an empty list is a real answer ("none"), not a missing one


async def test_the_registered_gated_tools_are_reported_by_name_whether_all_or_some_are_switched_on(server_factory, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], total_count=1))
    every = await call_tool(server_factory(toolsets={"core", "tickets", "time", "uptime"}, destructive=True), "health_check")
    assert every["gated_tools"] == [
        "delete_asset_type", "delete_client_domain", "delete_client_location", "delete_contact",
        "delete_ticket_comment", "delete_time_entry", "delete_uptime_check",
    ]
    some = await call_tool(
        server_factory(toolsets={"core", "tickets", "time", "uptime"}, destructive=True, destructive_tools=frozenset({"delete_time_entry"})),
        "health_check",
    )
    assert some["destructive"] is True and some["gated_tools"] == ["delete_time_entry"]
    off = await call_tool(server_factory(toolsets={"core", "tickets", "time"}, destructive=False), "health_check")
    assert off["destructive"] is False and off["gated_tools"] == []
    assert "note" not in every and "note" not in some and "note" not in off


async def test_gated_tools_are_names_of_registered_tools_and_nothing_else(server_factory, mock_gorelo):
    from settings import TOOLSETS

    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], total_count=1))
    server = server_factory(toolsets=frozenset(TOOLSETS), destructive=True, destructive_tools=frozenset({"delete_item", "share_document"}))
    result = await call_tool(server, "health_check")
    registered = {tool.name for tool in await list_tools(server)}
    assert result["gated_tools"] == ["delete_item", "share_document"] and set(result["gated_tools"]) <= registered
    kinds = {spec.name: spec.kind for spec in REGISTRY.specs}
    assert {kinds[name] for name in result["gated_tools"]} == {"destructive"}
    assert all(isinstance(name, str) and name in kinds for name in result["gated_tools"])  # names, no values


async def test_exactly_one_get_with_page_size_one_is_sent(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], next_cursor="c1", total_count=40))
    await call_tool(server, "health_check")
    assert len(mock_gorelo.requests) == 1
    request = mock_gorelo.last
    assert (request.method, request.path) == ("GET", CLIENTS)
    assert request.query == {"PageSize": "1"}
    assert request.content == b"" and request.headers["x-api-key"]


async def test_a_tenant_with_no_clients_is_healthy_with_a_count_of_zero(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, envelope([], pagination(None, 0, has_more=False)))
    result = await call_tool(server, "health_check")
    assert result["ok"] is True and result["total_clients"] == 0


async def test_a_null_data_with_a_zero_total_is_an_empty_tenant_not_a_failure(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, envelope(None, pagination(None, 0, has_more=False)))
    assert (await call_tool(server, "health_check"))["total_clients"] == 0


async def test_called_without_the_lifespan_data_it_still_answers_and_says_what_is_missing(client_factory, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], total_count=40))
    async with client_factory() as client:
        result = await meta_module.health_check(make_ctx(client))
    assert result["ok"] is True and result["total_clients"] == 40
    assert (result["version"], result["toolsets"], result["destructive"], result["gated_tools"], result["spec_sha256"], result["skills"]) == (
        None, None, None, None, None, None
    )
    assert "version, toolsets, destructive, gated_tools, spec_sha256, skills could not be read" in result["note"]
    assert result["api_host"] == "api.usw.gorelo.io" and "api_host" not in result["note"]


async def test_a_partly_missing_lifespan_names_only_what_is_missing(client_factory, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], total_count=40))
    async with client_factory() as client:
        result = await meta_module.health_check(make_ctx(client, toolsets=["core"], destructive=False))
    assert result["toolsets"] == ["core"] and result["destructive"] is False and result["spec_sha256"] is None
    assert result["gated_tools"] is None and result["version"] is None
    assert result["note"].startswith("version, gated_tools, spec_sha256, skills could not be read")


async def test_the_version_is_the_one_of_the_project_and_a_missing_one_is_named(client_factory, mock_gorelo, server_factory):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], total_count=40))
    assert (await call_tool(server_factory(toolsets={"core"}), "health_check"))["version"] == VERSION == "2.0.0"
    async with client_factory() as client:
        result = await meta_module.health_check(
            make_ctx(client, toolsets=["core"], destructive=False, gated_tools=[], spec=type("S", (), {"sha256": "a" * 64})())
        )
    assert result["version"] is None and result["note"].startswith("version, skills could not be read from the server's lifespan context")


async def test_zero_skills_is_a_count_not_a_missing_value(client_factory, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()], total_count=40))
    spec = type("S", (), {"sha256": "a" * 64})()
    async with client_factory() as client:
        result = await meta_module.health_check(
            make_ctx(client, version="2.0.0", toolsets=["core"], destructive=False, gated_tools=[], spec=spec, skills=0)
        )
    assert result["skills"] == 0 and "note" not in result


async def test_without_a_gorelo_client_the_tool_raises_instead_of_pretending_to_diagnose():
    with pytest.raises(RuntimeError, match="the Gorelo client is not available"):
        await meta_module.health_check(make_ctx())


# --------------------------------------------------------------------------
# Gorelo failures come back as data
# --------------------------------------------------------------------------


async def test_an_unauthorized_key_is_reported_not_raised(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, error_envelope(401, [("070401", "Invalid API key.")]))
    result = await call_tool(server, "health_check")
    assert result == {"ok": False, "error": f"{BASE_401} {region_hint('api.usw.gorelo.io')}", "status": 401, "version": VERSION}
    assert "GORELO_API_KEY" in result["error"] and "GORELO_BASE_URL" in result["error"]


async def test_a_missing_scope_is_reported_with_the_scope_name(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, error_envelope(403, [("080203", "API key does not have 'Clients' scope")]))
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] == 403
    assert "the API key does not have the 'Clients' scope" in result["error"]


async def test_a_server_error_with_a_gateway_page_is_reported_with_its_status(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, httpx.Response(502, text="Bad gateway", headers={"content-type": "text/plain"}))
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] == 502
    assert result["error"].startswith(SHAPE_PREFIX) and "HTTP 502" in result["error"]


async def test_a_timeout_is_reported_with_no_status_and_says_retrying_is_safe(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, httpx.ReadTimeout("slow"))
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] is None
    assert result["error"].startswith("Gorelo did not answer health_check (the request timed out)")
    assert "retrying is safe" in result["error"]
    assert len(mock_gorelo.requests) == 1  # a read that timed out is not retried by the client


async def test_a_connection_failure_is_reported(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, httpx.ConnectError("refused"))
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] is None
    assert "the connection failed" in result["error"]


async def test_a_persistent_rate_limit_is_reported_with_status_429(server, mock_gorelo):
    mock_gorelo.on(
        "GET",
        CLIENTS,
        httpx.Response(429, json={"error": "rate_limited", "retry_after": "0s"}),
        headers={"Retry-After": "0"},
    )
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] == 429
    assert "rate limiting requests (HTTP 429) for health_check" in result["error"]


async def test_a_failed_envelope_with_http_200_is_a_failure(server, mock_gorelo):
    body = error_envelope(200, [("070101", "Something went wrong.")])
    mock_gorelo.on("GET", CLIENTS, body)
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] == 200
    assert "Something went wrong." in result["error"]


# --------------------------------------------------------------------------
# api_host: the host that was called is named; a 401 names the two settings to check
# --------------------------------------------------------------------------

AU_SETTINGS = {"toolsets": {"core"}, "base_url": "https://api.aue.gorelo.io/v1"}


async def test_the_result_names_the_host_it_called(server_factory, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, paged_envelope([a_client()]))
    result = await call_tool(server_factory(**AU_SETTINGS), "health_check")
    assert result["ok"] is True and result["api_host"] == "api.aue.gorelo.io"
    assert mock_gorelo.last.headers["host"] == "api.aue.gorelo.io"  # the request really went there


async def test_a_401_names_the_host_that_was_called_and_the_variable_that_changes_it(server_factory, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, error_envelope(401, [("070401", "Invalid API key.")]))
    result = await call_tool(server_factory(**AU_SETTINGS), "health_check")
    assert result == {"ok": False, "error": f"{BASE_401} {region_hint('api.aue.gorelo.io')}", "status": 401, "version": VERSION}


async def test_a_401_gateway_json_that_is_not_an_envelope_gets_the_hint_too(server, mock_gorelo):
    # a malformed key gets the gateway's own JSON, not the Gorelo envelope
    gateway = {"error": "Invalid or missing API key format", "timestamp": "2026-10-17T10:00:00Z"}
    mock_gorelo.on("GET", CLIENTS, gateway, status=401)
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] == 401
    assert result["error"].startswith(SHAPE_PREFIX) and result["error"].endswith(region_hint("api.usw.gorelo.io"))
    assert "GORELO_API_KEY" in result["error"] and "GORELO_BASE_URL" in result["error"]


async def test_a_401_from_a_plain_text_page_gets_the_hint_too(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, httpx.Response(401, text="Unauthorized", headers={"content-type": "text/plain"}))
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] == 401
    assert result["error"].startswith(SHAPE_PREFIX) and result["error"].endswith(region_hint("api.usw.gorelo.io"))


@pytest.mark.parametrize("status, code", [(403, "080203"), (404, "070404"), (500, "070500")])
async def test_only_a_401_gets_the_region_hint(server, mock_gorelo, status, code):
    mock_gorelo.on("GET", CLIENTS, error_envelope(status, [(code, "Refused.")]))
    result = await call_tool(server, "health_check")
    assert result["status"] == status and "Hint:" not in result["error"] and "GORELO_BASE_URL" not in result["error"]


async def test_a_client_whose_host_cannot_be_read_still_gets_the_hint():
    class Unreadable:
        base_url = ""

        async def get_page(self, op_key, **kwargs):
            raise GoreloAPIError(
                status=401, op_key=op_key, kind="http", notifications=[{"code": "070401", "message": "Invalid API key."}]
            )

    result = await meta_module.health_check(make_ctx(Unreadable()))
    assert result["status"] == 401 and region_hint("an address it could not read") in result["error"]


# --------------------------------------------------------------------------
# An unexpected shape is a failure (the legacy check only looked at the HTTP status)
# --------------------------------------------------------------------------


async def test_the_legacy_lowercase_body_is_not_healthy(server, mock_gorelo):
    # Status 200 and valid JSON, but not the PascalCase envelope: the old check said ok, and the old
    # tools read it as zero rows.
    mock_gorelo.on("GET", CLIENTS, {"data": [{"id": 1, "name": "Acme"}], "nextCursor": None, "hasMore": False})
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] == 200
    assert result["error"].startswith(SHAPE_PREFIX) and "refusing to guess" in result["error"]


async def test_an_html_page_with_http_200_is_not_healthy(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, httpx.Response(200, text="<html>maintenance</html>", headers={"content-type": "text/html"}))
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] == 200
    assert "refusing to guess" in result["error"]


@pytest.mark.parametrize(
    "body, fragment",
    [
        pytest.param(envelope({"Id": 1}, pagination(None, 1)), "expected Data to be a list but got an object", id="data-is-an-object"),
        pytest.param(envelope([a_client()]), "paged response without Pagination", id="no-pagination"),
        pytest.param(
            envelope([a_client()], {"NextCursor": None, "HasMore": False}),
            "has no TotalCount",
            id="no-total-count",
        ),
        pytest.param(paged_envelope(["not an object"], total_count=1), "rows are not client objects (found str)", id="rows-are-strings"),
        pytest.param(
            paged_envelope([{"id": 9101, "name": "Example Co"}], total_count=1),
            "first client row has no Id field",
            id="row-has-no-id",
        ),
        pytest.param(envelope([], pagination(None, 5, has_more=False)), "reports TotalCount=5 but returned no rows", id="total-without-rows"),
        pytest.param(
            envelope([a_client()], {"NextCursor": None, "HasMore": "no", "TotalCount": 1}),
            "HasMore is missing or not a boolean",
            id="has-more-not-boolean",
        ),
    ],
)
async def test_a_response_that_is_not_a_page_of_clients_is_not_healthy(server, mock_gorelo, body, fragment):
    mock_gorelo.on("GET", CLIENTS, body)
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["status"] == 200
    assert fragment in result["error"]
    assert set(result) == {"ok", "error", "status", "version"} and result["version"] == VERSION


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(error_envelope(500, [("070500", "Internal error")]), id="http-error"),
        pytest.param(httpx.ReadTimeout("slow"), id="timeout"),
        pytest.param(envelope([a_client()], {"NextCursor": None, "HasMore": False}), id="unexpected-shape"),
    ],
)
async def test_every_failure_result_carries_the_server_version_and_none_of_the_other_self_knowledge(server, mock_gorelo, response):
    # the version is local, so a person can read it when Gorelo cannot be reached; the rest of the self-knowledge stays out
    mock_gorelo.on("GET", CLIENTS, response)
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and result["version"] == VERSION == "2.0.0"
    assert not {"toolsets", "destructive", "gated_tools", "spec_sha256", "api", "api_host"} & set(result)


async def test_a_failure_with_no_version_in_the_lifespan_context_reports_none_not_a_guess():
    class Failing:
        base_url = "https://api.usw.gorelo.io/v1"

        async def get_page(self, op_key, **kwargs):
            raise GoreloAPIError(status=500, op_key=op_key, kind="http", notifications=[{"code": "070500", "message": "x"}])

    result = await meta_module.health_check(make_ctx(Failing()))
    assert result["ok"] is False and result["version"] is None


async def test_a_failure_never_claims_the_api_is_reachable(server, mock_gorelo):
    mock_gorelo.on("GET", CLIENTS, error_envelope(500, [("070500", "Internal error")]))
    result = await call_tool(server, "health_check")
    assert result["ok"] is False and "api" not in result and "total_clients" not in result

"""tools/contacts.py: list_contacts, get_contact, create_contact, update_contact and the gated delete_contact."""

import copy
import json
import logging
import re
import sys
import typing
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
    make_ctx,
    paged_envelope,
    paged_responder,
    pagination,
)
from fastmcp.exceptions import ToolError

import tools.contacts as contacts_module
from gorelo_client import FORBIDDEN_OPS
from server import PRIVATE_LOG_ATTRIBUTE, LogValueFilter
from tools._common import REGISTRY

pytestmark = pytest.mark.anyio

LATEST_SPEC = Path(__file__).resolve().parent.parent / "backups" / "swagger-latest.json"
CONTACT_SCALE = "1 Active, 3 Temporary, 4 Archived"

CONTACTS = "/v1/contacts"
CONTACT_5 = "/v1/contacts/5"  # update_contact: the id is in the path only (the command has no ContactId)

CREATE_PARAMS = [
    "client_id", "first_name", "last_name", "primary_email", "location_id", "secondary_email", "mobile_phone",
    "mobile_phone_country_code", "office_phone", "office_phone_country_code", "job_title", "department",
    "time_zone", "description", "tag_ids",
]
UPDATE_PARAMS = [
    "contact_id", "first_name", "last_name", "primary_email", "location_id", "mobile_phone",
    "mobile_phone_country_code", "office_phone", "office_phone_country_code", "job_title", "department",
    "time_zone", "description", "clear_fields", "secondary_email", "tag_ids",
]

TOOLS = {
    # name: (kind, ops, destructive_hint, parameters in order, required parameters)
    "list_contacts": (
        "read", ["GET /v1/contacts"], False,
        [
            "client_id", "client_ids", "location_ids", "status_ids", "query", "created_since", "created_before",
            "updated_since", "updated_before", "page_size", "cursor",
        ],
        [],
    ),
    "list_contact_tags": ("read", ["GET /v1/contacts/tags"], False, [], []),
    "create_contact_tag": (
        "write", ["POST /v1/contacts/tags", "GET /v1/contacts/tags"], False,
        ["name", "description", "raise_ticket_priority_id"], ["name"],
    ),
    "update_contact_tag": (
        "write", ["PATCH /v1/contacts/tags/{tagId}", "GET /v1/contacts/tags"], True,
        ["tag_id", "name", "description", "raise_ticket_priority_id", "clear_fields"], ["tag_id"],
    ),
    "get_contact": ("read", ["GET /v1/contacts/{contactId}"], False, ["contact_id"], ["contact_id"]),
    "create_contact": (
        "write", ["POST /v1/contacts"], False, CREATE_PARAMS, ["client_id", "first_name", "last_name", "primary_email"]
    ),
    "update_contact": (
        "write", ["GET /v1/contacts/{contactId}", "PATCH /v1/contacts/{contactId}"], True, UPDATE_PARAMS, ["contact_id"]
    ),
}

# The UpdateContactCommand fields. SecondaryEmail comes only from the caller; ClientId is never sent.
COMMAND_KEYS = {
    "FirstName", "LastName", "ClientId", "LocationId", "PrimaryEmail", "MobilePhone",
    "MobilePhoneCountryCode", "OfficePhone", "OfficePhoneCountryCode", "JobTitle", "Department", "TimeZone",
    "Description", "TagIds", "SecondaryEmail",
}
# The command fields clear_fields can send as an explicit null (contract 46a5742d3069 makes them nullable).
NULLABLE_KEYS = (
    "MobilePhone", "MobilePhoneCountryCode", "OfficePhone", "OfficePhoneCountryCode", "JobTitle", "Department",
    "TimeZone", "Description",
)
SPARSE_RECORD = {
    "LocationId": None, "MobilePhone": None, "MobilePhoneCountryCode": None, "OfficePhone": None,
    "OfficePhoneCountryCode": None, "JobTitle": None, "Department": None, "TimeZone": None, "Description": None,
}

# The `note` of an update that cleared a stored region code together with its phone, pinned word for word.
MOBILE_NOTE = (
    "mobile_phone_country_code (was US) was cleared together with mobile_phone, because Gorelo would otherwise keep a "
    "region code with no phone number."
)
OFFICE_NOTE = (
    "office_phone_country_code (was US) was cleared together with office_phone, because Gorelo would otherwise keep a "
    "region code with no phone number."
)
BOTH_NOTE = (
    "mobile_phone_country_code (was US) and office_phone_country_code (was CA) were cleared together with mobile_phone "
    "and office_phone, because Gorelo would otherwise keep a region code with no phone number."
)
# The two phone pairs: phone parameter, region parameter, their command fields and the note of the pair's stored region code.
PHONE_PAIR_CASES = [
    pytest.param("mobile_phone", "mobile_phone_country_code", "MobilePhone", "MobilePhoneCountryCode", MOBILE_NOTE, id="mobile"),
    pytest.param("office_phone", "office_phone_country_code", "OfficePhone", "OfficePhoneCountryCode", OFFICE_NOTE, id="office"),
]


@pytest.fixture
def server(server_factory):
    return server_factory(toolsets={"core"})


def contact_record(contact_id=5, **extra):
    """A contact as GET /v1/contacts/{contactId} returns it: command fields plus response-only fields."""
    record = {
        "Id": contact_id,
        "FirstName": "Jane",
        "LastName": "Doe",
        "ClientId": 9101,
        "LocationId": 9001,
        "PrimaryEmail": "jane.doe@example.invalid",
        "MobilePhone": "5555550142",
        "MobilePhoneCountryCode": "US",
        "OfficePhone": "5555550199",
        "OfficePhoneCountryCode": "US",
        "JobTitle": "Engineer",
        "Department": "IT",
        "TimeZone": "UTC",
        "Description": "Notes",
        "TagIds": [3, 7],
        "Alias": "jdoe",
        "Status": {"Id": 1, "Name": "Active"},
        "IsTemporaryContact": False,
        "MergedWithContactId": None,
        "CreatedOn": "2026-01-01T00:00:00Z",
        "UpdatedOn": None,
    }
    record.update(extra)
    return record


def trace(text):
    return f"{text} [trace {TEST_TRACE_ID}]"


def flat(text):
    return " ".join(text.split())


def only(record, *drop):
    return {key: value for key, value in record.items() if key not in drop}


def applied(record, body):
    """What Gorelo does with a partial update (probed 2026-12-04): a field sent replaces the stored one (null clears it),
    SecondaryEmail replaces the Alias, TagIds replaces the tags; a field left out is kept."""
    after = dict(record)
    for key, value in body.items():
        if key == "SecondaryEmail":
            after["Alias"] = ",".join(value) or None
        else:
            after[key] = sorted(value) if key == "TagIds" else value
    return after


def routed_update(mock, record=None, answer=None, contact_id=5):
    """GET /v1/contacts/5 returns `record`; PATCH /v1/contacts/5 returns `answer` (default: the record with the body
    applied the way Gorelo applies it)."""
    record = contact_record() if record is None else record
    path = f"{CONTACTS}/{contact_id}"
    mock.on("GET", path, envelope(record))
    mock.on("PATCH", path, (lambda request: envelope(applied(record, request.json))) if answer is None else envelope(answer))


def forget(mock):
    """Drop every route and recorded request: MockGorelo.reset keeps the routes, and the first one registered wins."""
    mock.reset()
    mock._routes.clear()


def patched(mock):
    """The PATCH requests."""
    return [r for r in mock.requests if r.method == "PATCH"]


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


async def test_the_defaults_the_model_sees_are_none_meaning_not_given(server):
    # "Not given" is how the compacted schema (server.compact_input_schema, see test_schema_compaction.py) shows an
    # optional parameter: it is not in "required" and it advertises no default at all, not even "default": null.
    listed = {t.name: t for t in await list_tools(server)}
    tools = {name: tool.inputSchema["properties"] for name, tool in listed.items()}
    required = {name: set(tool.inputSchema.get("required", [])) for name, tool in listed.items()}
    assert tools["list_contacts"]["page_size"]["default"] == 200
    for name in ("client_id", "client_ids", "status_ids", "query", "cursor"):
        assert "default" not in tools["list_contacts"][name] and name not in required["list_contacts"], name
    for name in UPDATE_PARAMS[1:]:
        assert "default" not in tools["update_contact"][name] and name not in required["update_contact"], name
    for name in CREATE_PARAMS[4:]:
        assert "default" not in tools["create_contact"][name] and name not in required["create_contact"], name


def has_body_field(op, path):
    return path in op.body["fields"]


@pytest.mark.parametrize("name", ["create_contact", "update_contact"])
def test_every_field_map_path_is_a_body_field_of_the_op(name, spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == name)
    op = spec_index.op(spec.ops[-1])
    for param, path in spec.field_map.items():
        if param == "contact_id":  # update_contact: the path placeholder, kept for error naming; never a body field
            assert name == "update_contact" and path in op.path_placeholders
            assert not has_body_field(op, path) and "ContactId" not in op.body["fields"]
            continue
        assert has_body_field(op, path), f"{name}: {param} -> {path} is not in {op.key}"


def test_the_field_maps_cover_the_command_fields_the_tools_can_set(spec_index):
    create = next(s for s in REGISTRY.specs if s.name == "create_contact").field_map
    update = next(s for s in REGISTRY.specs if s.name == "update_contact").field_map
    assert set(create.values()) == set(spec_index.op("POST /v1/contacts").body["fields"])
    # everything but ClientId, which update_contact copies from the record and never takes as a parameter, plus the
    # path placeholder contact_id (the command has no ContactId, so it is not a body field)
    body_params = {param: path for param, path in update.items() if param != "contact_id"}
    assert update["contact_id"] == "contactId"
    assert set(body_params.values()) == set(spec_index.op("PATCH /v1/contacts/{contactId}").body["fields"]) - {"ClientId"}
    assert "client_id" not in update


def test_the_field_map_of_get_contact_names_the_path_placeholder(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "get_contact")
    assert spec.field_map == {"contact_id": "contactId"}
    assert set(spec.field_map.values()) == set(spec_index.op("GET /v1/contacts/{contactId}").path_placeholders)


def test_list_contacts_field_map_uses_client_ids_and_never_the_legacy_client_id(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "list_contacts")
    op = spec_index.op("GET /v1/contacts")
    assert spec.field_map["client_id"] == "ClientIds" and spec.field_map["client_ids"] == "ClientIds"
    assert {path.lower() for path in spec.field_map.values()} == {q.lower() for q in op.query_params} - {"clientid"}


def test_update_contact_command_is_exactly_the_spec_command(spec_index):
    op = spec_index.op("PATCH /v1/contacts/{contactId}")
    assert COMMAND_KEYS == set(op.body["fields"])
    assert op.body["required"] == []
    assert set(contacts_module.KEPT_PARAMS) | {"secondary_email", "tag_ids"} == set(contacts_module.UPDATE_FIELD_MAP)
    assert "ContactId" not in op.body["fields"]  # the contact id is in the path (contract e15cb5a18ec2)


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_docstrings_follow_the_template(name):
    spec = next(s for s in REGISTRY.specs if s.name == name)
    doc = spec.fn.__doc__
    if name == "list_contact_tags":  # the 1.5.0 read states its ids and that it changes nothing
        assert "Resolve ids first:" in doc and "Side effects: None (read-only)." in doc
    else:
        assert (TOOLS[name][0] == "write") == ("Side effects:" in doc)  # only writes have side effects to state
    assert ("Paging:" in doc) == (name == "list_contacts")


@pytest.mark.parametrize(
    "name, param, resolver",
    [
        ("list_contacts", "client_id", "list_clients"),
        ("list_contacts", "client_ids", "list_clients"),
        ("get_contact", "contact_id", "list_contacts"),
        ("create_contact", "client_id", "list_clients"),
        ("create_contact", "location_id", "list_client_locations"),
        ("update_contact", "contact_id", "list_contacts"),
        ("update_contact", "location_id", "list_client_locations"),
    ],
)
async def test_each_id_description_names_the_tool_that_resolves_it(server, name, param, resolver):
    tool = next(t for t in await list_tools(server) if t.name == name)
    assert resolver in tool.inputSchema["properties"][param]["description"]


def test_the_update_docstring_says_what_is_sent_what_alias_is_and_what_secondary_email_replaces():
    doc = flat(contacts_module.update_contact.__doc__)
    for fragment in (
        "Only what you pass is sent; Gorelo keeps the rest.", "clearing a phone also clears its region code",
        "get_contact's Alias holds the secondary emails; secondary_email REPLACES all ([] erases), so to add one send the "
        "complete list.",
        "The location can be moved, not cleared; the contact cannot move to another client.",
        "on a mismatch the error gives the previous values", "Side effects: overwrites the contact",
    ):
        assert fragment in doc, fragment
    for gone in ("cannot show", "re-sends", "in the Gorelo app", "clear_secondary_email_ok", "between the read and the write"):
        assert gone not in doc, gone


async def test_the_update_parameters_explain_clear_fields_and_secondary_email(server):
    tool = next(t for t in await list_tools(server) if t.name == "update_contact")
    props = tool.inputSchema["properties"]
    # the names clear_fields accepts are in the schema (a Literal list), not repeated in the text
    assert props["clear_fields"]["type"] == "array"
    assert props["clear_fields"]["items"] == {"type": "string", "enum": list(contacts_module.CLEARABLE_FIELDS)}
    assert "location_id" not in props["clear_fields"]["items"]["enum"]  # Gorelo cannot clear a contact's location
    assert "Clearing a phone also clears its region code." in props["clear_fields"]["description"]
    secondary = props["secondary_email"]["description"]
    assert secondary == (
        "COMPLETE list; replaces ALL secondary emails ([] erases them). The current ones are get_contact's Alias "
        "(comma-separated): to add one, send them all. Omit it to keep them."
    )
    assert len(secondary) <= 220  # MAX_PARAM_DESCRIPTION_CHARS of tests/test_integration.py
    assert len(tool.description) <= 900


async def test_no_contacts_text_says_the_api_cannot_show_the_secondary_emails(server):
    for tool in await list_tools(server):
        if tool.name in TOOLS:
            texts = [tool.description, *[p["description"] for p in tool.inputSchema["properties"].values()]]
            for text in texts:
                assert "cannot show" not in text and "never included" not in text and "does not return it" not in text
    listed = {t.name: flat(t.description) for t in await list_tools(server)}
    assert "Alias holds the secondary emails" in listed["get_contact"]
    assert "Alias holds the secondary emails" in listed["list_contacts"]


def test_the_create_docstring_says_nothing_is_inferred():
    doc = flat(contacts_module.create_contact.__doc__)
    assert "nothing else is inferred or defaulted" in doc and "creates a real contact" in doc
    # 1.5.2: a mistaken contact is removed with the gated delete_contact (the condition sits right next to the name) or in the app
    assert "a mistaken one is removed with delete_contact, when deletes are enabled, or in the Gorelo app" in doc
    assert "cannot delete contacts" not in doc


async def test_the_contact_status_texts_are_the_new_scale_in_every_contacts_tool(server):
    listed = {tool.name: tool for tool in await list_tools(server) if tool.name in TOOLS}
    assert set(listed) == set(TOOLS)
    status = listed["list_contacts"].inputSchema["properties"]["status_ids"]["description"]
    assert status == (
        "1 Active, 3 Temporary, 4 Archived, up to 100. Omit it and Archived contacts are left out; give it and only those "
        "are returned."
    )
    assert len(status) <= 160
    listing = flat(listed["list_contacts"].description)
    assert "Archived contacts are left out unless status_ids asks for status 4; deleted contacts are never listed." in listing
    assert len(listing) <= 700
    for tool in listed.values():  # no word of the old scale in any text the model reads
        for text in [tool.description, *[p["description"] for p in tool.inputSchema["properties"].values()]]:
            assert "Inactive" not in text and "Archive." not in text, tool.name


@pytest.mark.skipif(not LATEST_SPEC.exists(), reason="backups/swagger-latest.json is missing")
def test_the_contact_status_scale_is_the_one_in_the_spec_text():
    # the StatusIds text of the full OpenAPI snapshot (contract a7954b24844b), read as the spec states it
    spec = json.loads(LATEST_SPEC.read_text(encoding="utf-8"))
    parameters = spec["paths"][CONTACTS]["get"]["parameters"]
    text = " ".join(next(p for p in parameters if p["name"] == "StatusIds")["description"].split())
    assert text == (
        "Comma-separated contact status ids to include: 1 Active, 3 Temporary, 4 Archived. Default excludes Archived; "
        "when supplied, only the listed statuses are returned. Any other value is a 400. Up to 100 values. Deleted contacts "
        "are never listed."
    )
    listed = text.split("include:")[1].split("Default")[0]
    scale = {int(number): label for number, label in re.findall(r"(\d+) ([A-Za-z ]+?)(?:,|\.)", listed)}
    assert scale == contacts_module.CONTACT_STATUS_LABELS and contacts_module.STATUS_IDS_MAX == 100


def test_the_module_text_names_the_contact_status_scale():
    doc = flat(contacts_module.__doc__)
    assert "1 Active, 3 Temporary, 4 Archived" in doc and "2 Inactive is gone" in doc


# --------------------------------------------------------------------------
# list_contacts
# --------------------------------------------------------------------------


async def test_the_query_text_says_it_also_matches_phone_numbers_as_published_in_contract_732a9fee8c84(server):
    tool = next(t for t in await list_tools(server) if t.name == "list_contacts")
    text = tool.inputSchema["properties"]["query"]["description"]
    assert text == (
        "Matches email addresses, first name, last name and, with 8+ digits, phone numbers (last 8 digits)."
    )
    assert len(text) <= 160  # the core parameter cap of tests/test_tools_meta.py


async def test_list_contacts_with_no_filters_sends_only_the_page_size(server, mock_gorelo):
    rows = [contact_record(5), contact_record(6, FirstName="Joe")]
    mock_gorelo.on("GET", CONTACTS, paged_envelope(rows, total_count=1234))
    result = await call_tool(server, "list_contacts")
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", CONTACTS, {"PageSize": "200"}, b"")
    assert result == {
        "items": rows, "count": 2, "total_count": 1234, "has_more": False, "next_cursor": None,
        "page_size": 200, "filters": {},
    }


async def test_a_single_client_is_sent_as_client_ids_never_the_legacy_client_id(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACTS, paged_envelope([contact_record()], total_count=1))
    result = await call_tool(server, "list_contacts", {"client_id": 9101})
    assert mock_gorelo.last.query == {"ClientIds": "9101", "PageSize": "200"}
    assert "ClientId" not in mock_gorelo.last.query
    assert result["filters"] == {"client_id": 9101}


async def test_several_clients_are_sent_as_one_comma_separated_client_ids(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACTS, paged_envelope([contact_record()], total_count=1))
    result = await call_tool(server, "list_contacts", {"client_ids": [9101, 9102, 12]})
    assert mock_gorelo.last.query == {"ClientIds": "9101,9102,12", "PageSize": "200"}
    assert result["filters"] == {"client_ids": [9101, 9102, 12]}


async def test_client_id_and_client_ids_together_are_a_local_error(server, mock_gorelo):
    text = await call_tool_error(server, "list_contacts", {"client_id": 9101, "client_ids": [9102]})
    assert text == "client_id or client_ids: give only one of them (client_id for a single client, client_ids for several)"
    assert mock_gorelo.requests == []


async def test_an_empty_client_ids_list_is_not_the_same_as_no_filter(server, mock_gorelo):
    text = await call_tool_error(server, "list_contacts", {"client_ids": []})
    assert "client_ids: expected at least one id, got an empty list" in text
    assert mock_gorelo.requests == []
    both = await call_tool_error(server, "list_contacts", {"client_id": 9101, "client_ids": []})
    assert both.startswith("client_id or client_ids: give only one of them")


async def test_list_contacts_sends_every_filter_under_its_spec_name(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACTS, paged_envelope([contact_record()], next_cursor="c2", total_count=500))
    result = await call_tool(
        server,
        "list_contacts",
        {
            "client_ids": [9101],
            "status_ids": [1, 3],
            "query": "jane@",
            "created_since": "2026-01-01T00:00:00Z",
            "created_before": "2026-02-01T09:00:00-05:00",
            "updated_since": "2026-03-01T00:00:00+00:00",
            "updated_before": "2026-04-01T12:30:15.250000Z",
            "page_size": 25,
            "cursor": "c1",
        },
    )
    assert mock_gorelo.last.query == {
        "ClientIds": "9101",
        "StatusIds": "1,3",
        "Query": "jane@",
        "CreatedSince": "2026-01-01T00:00:00Z",
        "CreatedBefore": "2026-02-01T14:00:00Z",
        "UpdatedSince": "2026-03-01T00:00:00Z",
        "UpdatedBefore": "2026-04-01T12:30:15.250000Z",
        "PageSize": "25",
        "Cursor": "c1",
    }
    assert result["has_more"] is True and result["next_cursor"] == "c2" and result["page_size"] == 25
    assert result["filters"] == {
        "client_ids": [9101],
        "status_ids": [1, 3],
        "query": "jane@",
        "created_since": "2026-01-01T00:00:00Z",
        "created_before": "2026-02-01T14:00:00Z",
        "updated_since": "2026-03-01T00:00:00Z",
        "updated_before": "2026-04-01T12:30:15.250000Z",
    }


async def test_list_contacts_follows_the_cursor_with_the_same_filters(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACTS, paged_responder([[contact_record(5)], [contact_record(6)]], total_count=2))
    first = await call_tool(server, "list_contacts", {"client_id": 9101, "page_size": 1})
    second = await call_tool(server, "list_contacts", {"client_id": 9101, "page_size": 1, "cursor": first["next_cursor"]})
    assert first["has_more"] is True and second["has_more"] is False and second["items"] == [contact_record(6)]
    assert [r.query for r in mock_gorelo.requests] == [
        {"ClientIds": "9101", "PageSize": "1"},
        {"ClientIds": "9101", "PageSize": "1", "Cursor": "c1"},
    ]


@pytest.mark.parametrize("asked, sent", [(500, 200), (0, 1), (-9, 1), (50, 50)])
async def test_list_contacts_clamps_page_size_and_reports_the_size_used(server, mock_gorelo, asked, sent):
    mock_gorelo.on("GET", CONTACTS, paged_envelope([contact_record()]))
    result = await call_tool(server, "list_contacts", {"page_size": asked})
    assert mock_gorelo.last.query["PageSize"] == str(sent) and result["page_size"] == sent


async def test_list_contacts_reports_an_empty_page_as_an_empty_page(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACTS, envelope([], pagination(None, 0, has_more=False)))
    result = await call_tool(server, "list_contacts", {"client_id": 1})
    assert result["items"] == [] and result["count"] == 0 and result["total_count"] == 0


@pytest.mark.parametrize("statuses, sent", [([1], "1"), ([3], "3"), ([4], "4"), ([1, 3, 4], "1,3,4"), ([4, 4], "4,4")])
async def test_list_contacts_accepts_each_status_of_the_scale_and_sends_it_comma_joined(server, mock_gorelo, statuses, sent):
    mock_gorelo.on("GET", CONTACTS, paged_envelope([contact_record()]))
    result = await call_tool(server, "list_contacts", {"status_ids": statuses})
    assert mock_gorelo.last.query == {"StatusIds": sent, "PageSize": "200"}
    assert result["filters"] == {"status_ids": statuses}


@pytest.mark.parametrize(
    "statuses, fragment",
    [
        ([2], f"status_ids[0]: expected {CONTACT_SCALE}, got 2"),
        ([1, 5], f"status_ids[1]: expected {CONTACT_SCALE}, got 5"),
        ([0], f"status_ids[0]: expected {CONTACT_SCALE}, got 0"),
        ([-4], f"status_ids[0]: expected {CONTACT_SCALE}, got -4"),
        ([2**63], "status_ids[0]: expected a positive whole number such as 123, got a number above "),
        ([3] * 101, "status_ids: at most 100 values, got 101"),
    ],
)
async def test_list_contacts_refuses_a_status_off_the_scale_or_too_many_before_any_http(server, mock_gorelo, statuses, fragment):
    assert fragment in await call_tool_error(server, "list_contacts", {"status_ids": statuses})
    assert mock_gorelo.requests == []


async def test_list_contacts_accepts_exactly_100_status_values(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACTS, paged_envelope([contact_record()]))
    await call_tool(server, "list_contacts", {"status_ids": [1] * 100})
    assert mock_gorelo.last.query["StatusIds"] == ",".join(["1"] * 100)


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"client_id": 0}, "client_id: expected a positive whole number"),
        ({"client_id": -4}, "client_id: expected a positive whole number"),
        ({"client_ids": [9101, 0]}, "client_ids[1]: expected a positive whole number"),
        ({"client_ids": [-1]}, "client_ids[0]: expected a positive whole number"),
        ({"status_ids": []}, "status_ids: expected at least one id, got an empty list"),
        ({"status_ids": [1, 0]}, f"status_ids[1]: expected {CONTACT_SCALE}, got 0"),
        ({"query": ""}, "query: must not be empty or whitespace only"),
        ({"created_since": "2026-01-01T00:00:00"}, "created_since: '2026-01-01T00:00:00' has no UTC offset"),
        ({"updated_before": "last week"}, "updated_before: 'last week' is not an ISO 8601 datetime"),
        ({"cursor": ""}, "cursor: must not be empty or whitespace only"),
    ],
)
async def test_list_contacts_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, arguments, fragment):
    assert fragment in await call_tool_error(server, "list_contacts", arguments)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "property_name, param",
    [
        ("ClientIds", "client_id or client_ids"),
        ("StatusIds", "status_ids"),
        ("PageSize", "page_size"),
        ("UpdatedBefore", "updated_before"),
        ("Query", "query"),
    ],
)
async def test_list_contacts_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("GET", CONTACTS, error_envelope(400, [("070101", "Rejected value.", property_name)]))
    text = await call_tool_error(server, "list_contacts", {})
    assert text == trace(f"Gorelo rejected list_contacts (HTTP 400, code 070101): {param}: Rejected value.")


async def test_list_contacts_refuses_the_legacy_lowercase_body_instead_of_returning_zero_rows(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACTS, {"data": [{"id": 5}], "nextCursor": None, "hasMore": False})
    text = await call_tool_error(server, "list_contacts", {})
    assert text.startswith("Gorelo returned an unexpected response for list_contacts")


# --------------------------------------------------------------------------
# get_contact
# --------------------------------------------------------------------------


async def test_get_contact_returns_the_record_unchanged(server, mock_gorelo):
    record = contact_record()
    mock_gorelo.on("GET", CONTACT_5, envelope(record))
    result = await call_tool(server, "get_contact", {"contact_id": 5})
    assert result == record and "SecondaryEmail" not in result
    request = mock_gorelo.last
    assert (request.method, request.path, request.query, request.content) == ("GET", CONTACT_5, {}, b"")
    assert len(mock_gorelo.requests) == 1


async def test_get_contact_maps_a_missing_contact_to_a_tool_error(server, mock_gorelo):
    mock_gorelo.on("GET", "/v1/contacts/99999", error_envelope(404, [("070404", "Contact not found.")]))
    text = await call_tool_error(server, "get_contact", {"contact_id": 99999})
    assert text == trace("Gorelo rejected get_contact (HTTP 404, code 070404): Contact not found.")


@pytest.mark.parametrize("property_name", ["contactId", "ContactId"])
async def test_get_contact_maps_a_gorelo_error_about_the_id_to_contact_id(server, mock_gorelo, property_name):
    mock_gorelo.on("GET", CONTACT_5, error_envelope(400, [("070101", "The id is not valid.", property_name)]))
    text = await call_tool_error(server, "get_contact", {"contact_id": 5})
    assert text == trace("Gorelo rejected get_contact (HTTP 400, code 070101): contact_id: The id is not valid.")


@pytest.mark.parametrize("bad", [0, -2])
async def test_get_contact_rejects_an_id_that_cannot_exist_naming_contact_id(server, mock_gorelo, bad):
    text = await call_tool_error(server, "get_contact", {"contact_id": bad})
    assert text.startswith("contact_id: expected a positive whole number")
    assert mock_gorelo.requests == []


async def test_get_contact_refuses_a_success_without_data(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, envelope(None))
    assert "Data is null" in await call_tool_error(server, "get_contact", {"contact_id": 5})


@pytest.mark.parametrize("data, found", [({}, "an empty object"), ([contact_record()], "a list of 1 item"), (False, "a boolean")])
async def test_get_contact_refuses_a_record_that_is_not_an_object(server, mock_gorelo, data, found):
    mock_gorelo.on("GET", CONTACT_5, envelope(data))
    text = await call_tool_error(server, "get_contact", {"contact_id": 5})
    assert text.startswith("Gorelo returned an unexpected response for get_contact: GET /v1/contacts/{contactId}: expected Data to be a non-empty object")
    assert f"but got {found}" in text and "refusing to guess" in text


# --------------------------------------------------------------------------
# create_contact
# --------------------------------------------------------------------------

REQUIRED_FOUR = {"client_id": 9101, "first_name": "Jane", "last_name": "Doe", "primary_email": "jane@example.invalid"}


async def test_create_contact_sends_exactly_the_four_required_fields_and_nothing_else(server, mock_gorelo):
    created = contact_record(5, LocationId=None, MobilePhone=None, JobTitle=None, TimeZone=None)
    mock_gorelo.on("POST", CONTACTS, envelope(created))
    result = await call_tool(server, "create_contact", REQUIRED_FOUR)
    assert result == created
    request = mock_gorelo.last
    assert (request.method, request.path, request.query) == ("POST", CONTACTS, {})
    assert request.json == {
        "ClientId": 9101, "FirstName": "Jane", "LastName": "Doe", "PrimaryEmail": "jane@example.invalid"
    }


async def test_create_contact_infers_nothing_and_reads_nothing_first(server, mock_gorelo):
    # The legacy tool fetched the client and its locations and filled in a time zone, regions and a
    # location. Gorelo accepts the four fields, so exactly one request is made.
    mock_gorelo.on("POST", CONTACTS, envelope(contact_record()))
    await call_tool(server, "create_contact", REQUIRED_FOUR)
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("POST", CONTACTS)]
    body = mock_gorelo.last.json
    for invented in ("LocationId", "TimeZone", "MobilePhoneCountryCode", "OfficePhoneCountryCode", "JobTitle", "Department", "Description"):
        assert invented not in body


async def test_create_contact_sends_every_optional_field_under_its_pascal_name(server, mock_gorelo):
    mock_gorelo.on("POST", CONTACTS, envelope(contact_record()))
    await call_tool(
        server,
        "create_contact",
        {
            **REQUIRED_FOUR,
            "location_id": 9001,
            "secondary_email": ["a@example.invalid", "b@example.invalid"],
            "mobile_phone": "5555550142",
            "mobile_phone_country_code": "US",
            "office_phone": "5555550100",
            "office_phone_country_code": "CA",
            "job_title": "Engineer",
            "department": "IT",
            "time_zone": "UTC",
            "description": "Created by test",
        },
    )
    assert mock_gorelo.last.json == {
        "ClientId": 9101,
        "FirstName": "Jane",
        "LastName": "Doe",
        "PrimaryEmail": "jane@example.invalid",
        "LocationId": 9001,
        "SecondaryEmail": ["a@example.invalid", "b@example.invalid"],
        "MobilePhone": "5555550142",
        "MobilePhoneCountryCode": "US",
        "OfficePhone": "5555550100",
        "OfficePhoneCountryCode": "CA",
        "JobTitle": "Engineer",
        "Department": "IT",
        "TimeZone": "UTC",
        "Description": "Created by test",
    }


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_a_region_without_its_phone_is_a_local_error_naming_the_region_and_nothing_is_sent(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    # Gorelo answers HTTP 400, code 070101, "OfficePhone is required when OfficePhoneCountryCode is provided" (live, on a test
    # client, 2026-10-24), so the region code is refused here, before any request, for each pair
    text = await call_tool_error(server, "create_contact", {**REQUIRED_FOUR, region: "US"})
    assert text == (
        f"{region}: Gorelo refuses a region code without its phone number; pass {phone} too, or leave {region} out"
    )
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_a_region_next_to_its_phone_is_sent_with_it(server, mock_gorelo, phone, region, phone_key, region_key, note):
    mock_gorelo.on("POST", CONTACTS, envelope(contact_record()))
    await call_tool(server, "create_contact", {**REQUIRED_FOUR, phone: "5555550142", region: "US"})
    assert mock_gorelo.last.json == {
        "ClientId": 9101, "FirstName": "Jane", "LastName": "Doe", "PrimaryEmail": "jane@example.invalid",
        phone_key: "5555550142", region_key: "US",
    }


async def test_the_other_phone_does_not_satisfy_a_region(server, mock_gorelo):
    text = await call_tool_error(
        server,
        "create_contact",
        {**REQUIRED_FOUR, "mobile_phone_country_code": "US", "office_phone": "5555550100", "office_phone_country_code": "CA"},
    )
    assert text.startswith("mobile_phone_country_code: Gorelo refuses a region code without its phone number; pass mobile_phone too")
    assert mock_gorelo.requests == []


async def test_a_blank_phone_next_to_a_region_is_still_refused_as_blank(server, mock_gorelo):
    # the phone was given, so it is the blank phone that is wrong, and the message says so (not the region)
    text = await call_tool_error(
        server, "create_contact", {**REQUIRED_FOUR, "office_phone": "  ", "office_phone_country_code": "US"}
    )
    assert text.startswith("office_phone: must not be empty or whitespace only")
    assert "Gorelo refuses a region code" not in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "phone, region",
    [("mobile_phone", "mobile_phone_country_code"), ("office_phone", "office_phone_country_code")],
)
async def test_a_phone_without_its_region_is_a_local_error_naming_the_region(server, mock_gorelo, phone, region):
    text = await call_tool_error(server, "create_contact", {**REQUIRED_FOUR, phone: "5555550142"})
    assert text.startswith(f"{region}: required when {phone} is given")
    assert "assumes none" in text
    assert mock_gorelo.requests == []


async def test_the_other_phones_region_does_not_satisfy_a_phone(server, mock_gorelo):
    text = await call_tool_error(
        server, "create_contact", {**REQUIRED_FOUR, "mobile_phone": "1", "office_phone_country_code": "US"}
    )
    assert text.startswith("mobile_phone_country_code: required when mobile_phone is given")
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("region_param", ["mobile_phone_country_code", "office_phone_country_code"])
@pytest.mark.parametrize("dial_code", ["1", "+1", "us", "USA", ""])
async def test_a_dial_code_or_a_badly_written_region_is_rejected(server, mock_gorelo, region_param, dial_code):
    text = await call_tool_error(server, "create_contact", {**REQUIRED_FOUR, region_param: dial_code})
    assert text.startswith(f"{region_param}: expected a 2 letter ISO region code in capitals")
    assert "dial codes like 1 or +1 are not accepted" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"first_name": ""}, "first_name: must not be empty or whitespace only"),
        ({"last_name": "   "}, "last_name: must not be empty or whitespace only"),
        ({"primary_email": ""}, "primary_email: must not be empty or whitespace only"),
        ({"job_title": ""}, "job_title: must not be empty or whitespace only"),
        ({"department": " "}, "department: must not be empty or whitespace only"),
        ({"time_zone": ""}, "time_zone: must not be empty or whitespace only"),
        ({"description": ""}, "description: must not be empty or whitespace only"),
        ({"mobile_phone_country_code": "US", "mobile_phone": ""}, "mobile_phone: must not be empty or whitespace only"),
        ({"secondary_email": []}, "secondary_email: must not be an empty list; omit it to create the contact without secondary emails"),
        ({"secondary_email": ["a@example.invalid", " "]}, "secondary_email: every address must be non-empty text"),
        ({"client_id": 0}, "client_id: expected a positive whole number"),
        ({"location_id": 0}, "location_id: expected a positive whole number"),
        ({"location_id": -5}, "location_id: expected a positive whole number"),
    ],
)
async def test_create_contact_local_errors_name_the_parameter_and_send_nothing(server, mock_gorelo, arguments, fragment):
    assert fragment in await call_tool_error(server, "create_contact", {**REQUIRED_FOUR, **arguments})
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("missing", ["client_id", "first_name", "last_name", "primary_email"])
async def test_create_contact_requires_the_four_fields(server, mock_gorelo, missing):
    arguments = {k: v for k, v in REQUIRED_FOUR.items() if k != missing}
    assert missing in await call_tool_error(server, "create_contact", arguments)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "property_name, param",
    [
        ("ClientId", "client_id"),
        ("FirstName", "first_name"),
        ("LastName", "last_name"),
        ("PrimaryEmail", "primary_email"),
        ("SecondaryEmail", "secondary_email"),
        ("LocationId", "location_id"),
        ("MobilePhone", "mobile_phone"),
        ("MobilePhoneCountryCode", "mobile_phone_country_code"),
        ("OfficePhone", "office_phone"),
        ("OfficePhoneCountryCode", "office_phone_country_code"),
        ("JobTitle", "job_title"),
        ("Department", "department"),
        ("TimeZone", "time_zone"),
        ("Description", "description"),
    ],
)
async def test_create_contact_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("POST", CONTACTS, error_envelope(400, [("070101", "Value is not valid.", property_name)]))
    text = await call_tool_error(server, "create_contact", REQUIRED_FOUR)
    assert text == trace(f"Gorelo rejected create_contact (HTTP 400, code 070101): {param}: Value is not valid.")


async def test_create_contact_shows_gorelos_phone_message_on_the_phone_parameter(server, mock_gorelo):
    message = "Mobile phone validation failed: Invalid phone number format: Missing or invalid default region."
    mock_gorelo.on("POST", CONTACTS, error_envelope(400, [("070101", message, "MobilePhone")]))
    text = await call_tool_error(
        server, "create_contact", {**REQUIRED_FOUR, "mobile_phone": "555", "mobile_phone_country_code": "US"}
    )
    assert f"mobile_phone: {message}" in text


async def test_create_contact_reports_a_body_gorelo_could_not_read_without_inventing_a_parameter(server, mock_gorelo):
    mock_gorelo.on("POST", CONTACTS, error_envelope(400, [("070201", "Invalid or malformed request body.")]))
    text = await call_tool_error(server, "create_contact", REQUIRED_FOUR)
    assert text == trace("Gorelo rejected create_contact (HTTP 400, code 070201): Invalid or malformed request body.")


async def test_create_contact_that_times_out_says_gorelo_did_not_confirm_and_is_not_retried(server, mock_gorelo):
    mock_gorelo.on("POST", CONTACTS, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "create_contact", REQUIRED_FOUR)
    assert text.startswith("Gorelo did not confirm create_contact") and "Verify with a read before retrying" in text
    assert len(mock_gorelo.requests) == 1


@pytest.mark.parametrize(
    "data, problem",
    [
        (None, "Data is null, not an object with an Id"),
        ({}, "Data is an object without an Id"),
        ([], "Data is an empty list, not an object with an Id"),
        (False, "Data is a boolean, not an object with an Id"),
        (7, "Data is a number, not an object with an Id"),
        ({"FirstName": "Jane"}, "Data is an object without an Id"),
        ({"Id": None}, "Data.Id is null"),
        ({"Id": 0}, "Data.Id is zero or negative"),
        ({"Id": True}, "Data.Id is a boolean"),
        ({"Id": " "}, "Data.Id is blank"),
    ],
)
async def test_create_contact_refuses_an_answer_that_is_not_a_record_with_an_id(server, mock_gorelo, data, problem):
    # created_id(): a write whose answer cannot be used raises (shape, write_unconfirmed), never returns success
    mock_gorelo.on("POST", CONTACTS, envelope(data))
    text = await call_tool_error(server, "create_contact", REQUIRED_FOUR)
    assert text.startswith("Gorelo returned an unexpected response for create_contact: POST /v1/contacts: ")
    assert f"Gorelo reported success but the answer carries no usable Id for the record ({problem})" in text
    assert "the write may have been applied, so verify it with a read before repeating it" in text
    assert len(mock_gorelo.requests) == 1  # never repeated by the tool


# --------------------------------------------------------------------------
# update_contact: the body holds only the caller's changes
# --------------------------------------------------------------------------


async def test_update_contact_reads_the_contact_then_sends_only_the_change(server, mock_gorelo):
    routed_update(mock_gorelo)
    result = await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert result == contact_record(JobTitle="CTO")
    assert [(r.method, r.path) for r in mock_gorelo.requests] == [("GET", CONTACT_5), ("PATCH", CONTACT_5)]
    get, patch = mock_gorelo.requests
    assert get.query == {} and get.content == b""
    assert patch.query == {} and patch.json == {"JobTitle": "CTO"}


async def test_update_contact_puts_the_id_in_the_path_and_sends_no_contact_or_client_id(server, mock_gorelo):
    routed_update(mock_gorelo)
    routed_update(mock_gorelo, record=contact_record(6), contact_id=6)
    await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    await call_tool(server, "update_contact", {"contact_id": 6, "job_title": "CTO"})
    patches = patched(mock_gorelo)
    assert [(r.path, r.raw_path) for r in patches] == [(CONTACT_5, CONTACT_5), ("/v1/contacts/6", "/v1/contacts/6")]
    for request in patches:
        assert not set(request.json) & {"ContactId", "contactId", "Id", "ClientId"}
    assert not any(r.method == "PATCH" and r.path == CONTACTS for r in mock_gorelo.requests)  # never the removed form


def test_update_contact_declares_the_published_operation_and_no_override_is_involved(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "update_contact")
    assert spec.ops == ["GET /v1/contacts/{contactId}", "PATCH /v1/contacts/{contactId}"]
    assert all(op in spec_index.ops and op not in spec_index.override_ops for op in spec.ops)  # published, not swapped in
    assert not spec_index.op(spec.ops[1]).is_live_override
    assert "PATCH /v1/contacts" not in spec_index.ops  # the collection form is gone from the published spec
    op = spec_index.op(spec.ops[1])
    assert op.path_params == {"contactId": {"type": "integer", "format": "int64"}}
    assert "ContactId" not in op.body["fields"] and op.body["required"] == []  # a partial update since contract 46a5742d3069
    for key in NULLABLE_KEYS:
        assert op.body["fields"][key]["nullable"] is True, key
    doc = contacts_module.__doc__ or ""
    assert "PATCH /v1/contacts/{contactId}" in doc and "no ContactId field" in doc and "section retired" in doc
    assert "PARTIAL update" in doc and "46a5742d3069" in doc


async def test_update_contact_reports_a_405_as_an_error_never_as_a_success(server, mock_gorelo):
    # what the retired collection form answered; if Gorelo ever moves the operation again this must stay loud
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, httpx.Response(405, headers={"Allow": "GET, POST"}))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert text.startswith("Gorelo returned an unexpected response for update_contact: PATCH /v1/contacts/{contactId}: ")
    assert "HTTP 405" in text and [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


@pytest.mark.parametrize(
    "param, value, key",
    [
        ("first_name", "Janet", "FirstName"),
        ("last_name", "Smith", "LastName"),
        ("primary_email", "janet@example.invalid", "PrimaryEmail"),
        ("location_id", 9002, "LocationId"),
        ("mobile_phone", "5555550100", "MobilePhone"),
        ("mobile_phone_country_code", "CA", "MobilePhoneCountryCode"),
        ("office_phone", "5555550101", "OfficePhone"),
        ("office_phone_country_code", "GB", "OfficePhoneCountryCode"),
        ("job_title", "CTO", "JobTitle"),
        ("department", "Ops", "Department"),
        ("time_zone", "America/New_York", "TimeZone"),
        ("description", "New notes", "Description"),
    ],
)
async def test_each_changeable_field_sends_exactly_its_own_field(server, mock_gorelo, param, value, key):
    routed_update(mock_gorelo)
    await call_tool(server, "update_contact", {"contact_id": 5, param: value})
    assert patched(mock_gorelo)[0].json == {key: value}


async def test_several_changes_are_applied_in_one_body_and_cleared_fields_are_explicit_nulls(server, mock_gorelo):
    routed_update(mock_gorelo)
    await call_tool(
        server,
        "update_contact",
        {
            "contact_id": 5,
            "first_name": "Janet",
            "mobile_phone": "5555550100",
            "mobile_phone_country_code": "CA",
            "job_title": "CTO",
            "clear_fields": ["department", "description"],
        },
    )
    assert patched(mock_gorelo)[0].json == {
        "FirstName": "Janet", "MobilePhone": "5555550100", "MobilePhoneCountryCode": "CA", "JobTitle": "CTO",
        "Department": None, "Description": None,
    }
    assert len(mock_gorelo.requests) == 2


async def test_a_contact_with_stored_nulls_is_updated_without_copying_or_requiring_anything(server, mock_gorelo):
    sparse = contact_record(LastName=None, ClientId=None, **SPARSE_RECORD)
    routed_update(mock_gorelo, record=sparse)
    result = await call_tool(server, "update_contact", {"contact_id": 5, "department": "Ops"})
    assert patched(mock_gorelo)[0].json == {"Department": "Ops"}
    assert result["Department"] == "Ops" and "note" not in result


async def test_a_record_missing_a_field_the_call_does_not_touch_does_not_block_the_update(server, mock_gorelo):
    routed_update(mock_gorelo, record=only(contact_record(), "TimeZone", "MobilePhone", "TagIds", "Alias"))
    await call_tool(server, "update_contact", {"contact_id": 5, "department": "Ops"})
    assert patched(mock_gorelo)[0].json == {"Department": "Ops"}


@pytest.mark.parametrize("key", ["MobilePhone", "MobilePhoneCountryCode"])
async def test_a_record_missing_a_field_a_phone_rule_needs_is_refused_before_the_write(server, mock_gorelo, key):
    routed_update(mock_gorelo, record=only(contact_record(), key))
    other = "mobile_phone_country_code" if key == "MobilePhone" else "mobile_phone"
    value = "CA" if key == "MobilePhone" else "5555550100"
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, other: value})
    assert f"GET /v1/contacts/{{contactId}}: the contact record has no {key}" in text and "nothing was written" in text
    assert patched(mock_gorelo) == []


async def test_update_contact_cannot_move_a_contact(server, mock_gorelo):
    tool = next(t for t in await list_tools(server) if t.name == "update_contact")
    assert "client_id" not in tool.inputSchema["properties"]
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "client_id": 9101, "job_title": "X"})
    assert "client_id" in text and mock_gorelo.requests == []


# --------------------------------------------------------------------------
# update_contact: clearing
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "param, key",
    [
        ("job_title", "JobTitle"),
        ("department", "Department"),
        ("time_zone", "TimeZone"),
        ("description", "Description"),
    ],
)
async def test_clear_fields_sends_an_explicit_null_for_the_named_field_only(server, mock_gorelo, param, key):
    routed_update(mock_gorelo)
    result = await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": [param]})
    assert patched(mock_gorelo)[0].json == {key: None}
    assert result[key] is None and "note" not in result


async def test_every_clearable_field_can_be_cleared_at_once(server, mock_gorelo):
    routed_update(mock_gorelo)
    result = await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": list(contacts_module.CLEARABLE_FIELDS)})
    assert patched(mock_gorelo)[0].json == {contacts_module.UPDATE_FIELD_MAP[p]: None for p in contacts_module.CLEARABLE_FIELDS}
    assert "note" not in result  # the region codes were asked for by name


async def test_a_repeated_name_in_clear_fields_is_cleared_once(server, mock_gorelo):
    routed_update(mock_gorelo)
    await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": ["job_title", "job_title"]})
    assert patched(mock_gorelo)[0].json == {"JobTitle": None}


async def test_clearing_a_field_that_is_already_null_still_sends_the_null(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(Department=None))
    await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": ["department"]})
    assert patched(mock_gorelo)[0].json == {"Department": None}


async def test_an_empty_clear_fields_list_is_a_local_error_and_sends_nothing(server, mock_gorelo):
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "clear_fields": []})
    assert "clear_fields: must not be an empty list; omit it when nothing should be cleared" in text
    assert mock_gorelo.requests == []


# What update_contact says when asked to clear the location (live, 2026-12-04: "LocationId": null keeps the location).
LOCATION_CANNOT_BE_CLEARED = (
    "clear_fields: Gorelo cannot clear a contact's location through the API (leaving it out or sending null keeps it; "
    "verified 2026-12-04); pass location_id to move the contact to another location of its client, or clear it in the "
    "Gorelo app"
)

CANNOT_BE_CLEARED = [
    (["first_name"], "clear_fields: first_name cannot be cleared (Gorelo ignores null and refuses a blank)"),
    (["last_name"], "clear_fields: this tool never blanks a last name; pass a new value in last_name instead"),
    (["primary_email"], "clear_fields: primary_email cannot be cleared (Gorelo ignores null and refuses a blank)"),
    (["secondary_email"], "clear_fields: secondary_email is not cleared through clear_fields; pass secondary_email=[]"),
    (["client_id"], "clear_fields: unknown field 'client_id'; accepted: mobile_phone,"),
    (["location_id"], LOCATION_CANNOT_BE_CLEARED),
    (["JobTitle"], "clear_fields: unknown field 'JobTitle'"),
    (["job_title", "bogus"], "clear_fields: unknown field 'bogus'"),
]


@pytest.mark.parametrize("clear_fields, fragment", CANNOT_BE_CLEARED)
async def test_clear_fields_is_a_literal_list_so_the_schema_refuses_every_other_name(server, mock_gorelo, clear_fields, fragment):
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "clear_fields": clear_fields})
    assert "clear_fields." in text and "Input should be" in text
    for accepted in contacts_module.CLEARABLE_FIELDS:
        assert f"'{accepted}'" in text, accepted
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("clear_fields, fragment", CANNOT_BE_CLEARED)
async def test_update_contact_called_directly_still_explains_why_a_name_cannot_be_cleared(
    client_factory, mock_gorelo, clear_fields, fragment
):
    async with client_factory() as client:
        with pytest.raises(ToolError) as caught:
            await contacts_module.update_contact(make_ctx(client), contact_id=5, clear_fields=clear_fields)
    assert fragment in str(caught.value)
    assert mock_gorelo.requests == []


def test_the_clearable_names_are_the_literal_of_the_schema_and_never_the_required_fields():
    assert contacts_module.CLEARABLE_FIELDS == typing.get_args(contacts_module.ClearableField)
    assert not set(contacts_module.CLEARABLE_FIELDS) & set(contacts_module.REQUIRED_FIELDS)
    assert "secondary_email" not in contacts_module.CLEARABLE_FIELDS
    assert set(contacts_module.CLEARABLE_FIELDS) <= set(contacts_module.UPDATE_FIELD_MAP)


async def test_a_field_cannot_be_given_a_value_and_cleared_in_the_same_call(server, mock_gorelo):
    text = await call_tool_error(
        server, "update_contact", {"contact_id": 5, "job_title": "CTO", "clear_fields": ["job_title"]}
    )
    assert text == "job_title: cannot be given a value and listed in clear_fields in the same call"
    assert mock_gorelo.requests == []


async def test_a_blank_value_next_to_clear_fields_is_just_a_second_way_of_saying_clear(server, mock_gorelo):
    routed_update(mock_gorelo)
    await call_tool(
        server, "update_contact",
        {"contact_id": 5, "job_title": "", "department": "  ", "clear_fields": ["job_title", "department"]},
    )
    assert patched(mock_gorelo)[0].json == {"JobTitle": None, "Department": None}


@pytest.mark.parametrize("param", ["mobile_phone", "office_phone", "job_title", "department", "time_zone", "description"])
@pytest.mark.parametrize("blank", ["", "   "])
async def test_a_blank_optional_value_is_rejected_with_the_way_to_clear_it(server, mock_gorelo, param, blank):
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, param: blank})
    assert text == f'{param}: must not be empty or whitespace only; to remove the stored value pass clear_fields=["{param}"]'
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "param, message",
    [
        ("first_name", "first_name: must not be empty; Gorelo refuses a blank first_name, omit it to keep it"),
        ("last_name", "last_name: must not be empty; this tool never blanks a last name, omit it to keep it"),
        ("primary_email", "primary_email: must not be empty; Gorelo refuses a blank primary_email, omit it to keep it"),
    ],
)
async def test_a_blank_required_value_is_rejected(server, mock_gorelo, param, message):
    assert await call_tool_error(server, "update_contact", {"contact_id": 5, param: " "}) == message
    assert mock_gorelo.requests == []


# --------------------------------------------------------------------------
# update_contact: the location and the secondary emails (the record's Alias)
# --------------------------------------------------------------------------


async def test_an_update_without_secondary_email_sends_no_secondary_email(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(Alias="a@example.invalid"))
    result = await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert patched(mock_gorelo)[0].json == {"JobTitle": "CTO"}
    assert result["Alias"] == "a@example.invalid" and "note" not in result


async def test_a_secondary_email_list_is_sent_whole_and_matched_against_alias(server, mock_gorelo):
    routed_update(mock_gorelo, answer=contact_record(Alias="B@Example.invalid, a@example.invalid"))
    await call_tool(server, "update_contact", {"contact_id": 5, "secondary_email": ["a@example.invalid", " b@example.invalid"]})
    assert patched(mock_gorelo)[0].json == {"SecondaryEmail": ["a@example.invalid", " b@example.invalid"]}


@pytest.mark.parametrize("alias", [None, "", "  "])
async def test_an_empty_secondary_email_list_erases_them_and_alias_must_be_empty(server, mock_gorelo, alias):
    routed_update(mock_gorelo, answer=contact_record(Alias=alias))
    await call_tool(server, "update_contact", {"contact_id": 5, "secondary_email": []})
    assert patched(mock_gorelo)[0].json == {"SecondaryEmail": []}
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


@pytest.mark.parametrize(
    "sent, alias",
    [
        ([], "old@example.invalid"),
        (["a@example.invalid"], None),
        (["a@example.invalid"], "a@example.invalid,old@example.invalid"),
        (["a@example.invalid", "b@example.invalid"], "a@example.invalid"),
    ],
)
async def test_an_alias_that_does_not_match_the_list_sent_is_unconfirmed_and_gives_the_previous_alias(
    server, mock_gorelo, sent, alias
):
    routed_update(mock_gorelo, record=contact_record(Alias="before@example.invalid"), answer=contact_record(Alias=alias))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "secondary_email": sent})
    assert "Alias does not match the secondary_email list that was sent" in text
    assert 'secondary_email: "before@example.invalid"' in text and "may have been applied" in text


async def test_an_answer_without_alias_does_not_confirm_a_secondary_email_list(server, mock_gorelo):
    routed_update(mock_gorelo, answer=only(contact_record(), "Alias"))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "secondary_email": []})
    assert "Alias does not match" in text


async def test_a_blank_secondary_address_is_a_local_error(server, mock_gorelo):
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "secondary_email": ["ok@example.invalid", ""]})
    assert text.startswith("secondary_email: every address must be non-empty text")
    assert mock_gorelo.requests == []


async def unknown_parameter_text(server, tool: str, name: str, hint: str = "") -> str:
    """The alias layer's plain answer to an unknown parameter name (tools/_aliases.py): names only, the optional close spelling, then the
    tool's own parameter list as tools/list shows it (required ones marked). `hint` is the exact "Did you mean" or "Use ..." sentence."""
    schema = next(t for t in await list_tools(server) if t.name == tool).input_schema
    required = set(schema.get("required") or ())
    listing = ", ".join(f"{p} (required)" if p in required else p for p in schema["properties"])
    return f"{tool}: unknown parameter '{name}'.{hint} Parameters: {listing}"


@pytest.mark.parametrize("flag", [True, False, "true"])
async def test_the_removed_secondary_email_flag_is_refused_by_the_schema(server, mock_gorelo, flag):
    tool = next(t for t in await list_tools(server) if t.name == "update_contact")
    assert "clear_secondary_email_ok" not in tool.inputSchema["properties"]
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "CTO", "clear_secondary_email_ok": flag})
    assert text == await unknown_parameter_text(server, "update_contact", "clear_secondary_email_ok", " Did you mean 'secondary_email'?")
    assert mock_gorelo.requests == []


async def test_a_new_location_is_sent_and_nothing_else(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(LocationId=9007))
    await call_tool(server, "update_contact", {"contact_id": 5, "location_id": 9002})
    assert patched(mock_gorelo)[0].json == {"LocationId": 9002}


async def test_clearing_the_location_is_refused_before_any_http_call_naming_clear_fields(client_factory, mock_gorelo):
    async with client_factory() as client:
        with pytest.raises(ToolError) as caught:
            await contacts_module.update_contact(make_ctx(client), contact_id=5, clear_fields=["location_id"])
    assert str(caught.value) == LOCATION_CANNOT_BE_CLEARED
    assert mock_gorelo.requests == []


async def test_clearing_the_location_through_the_server_is_refused_by_the_schema_with_no_http_call(server, mock_gorelo):
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "clear_fields": ["location_id"]})
    assert "clear_fields." in text and "Input should be 'mobile_phone', 'mobile_phone_country_code'" in text
    assert mock_gorelo.requests == []


async def test_a_location_cannot_be_cleared_next_to_other_clears_either(client_factory, mock_gorelo):
    async with client_factory() as client:
        with pytest.raises(ToolError) as caught:
            await contacts_module.update_contact(make_ctx(client), contact_id=5, clear_fields=["job_title", "location_id"])
    assert str(caught.value) == LOCATION_CANNOT_BE_CLEARED
    assert mock_gorelo.requests == []


# --------------------------------------------------------------------------
# update_contact: at least one change, ids, regions
# --------------------------------------------------------------------------


async def test_update_contact_with_nothing_to_change_is_a_local_error(server, mock_gorelo):
    text = await call_tool_error(server, "update_contact", {"contact_id": 5})
    assert text.startswith("nothing to update: pass at least one of first_name,")
    assert "secondary_email, tag_ids or clear_fields" in text
    assert mock_gorelo.requests == []


async def test_update_contact_rejects_an_id_that_cannot_exist_naming_contact_id(server, mock_gorelo):
    for bad in (0, -1):
        text = await call_tool_error(server, "update_contact", {"contact_id": bad, "job_title": "X"})
        assert text.startswith("contact_id: expected a positive whole number")
    assert mock_gorelo.requests == []


async def test_update_contact_rejects_a_location_that_cannot_exist(server, mock_gorelo):
    for bad in (0, -1):
        text = await call_tool_error(server, "update_contact", {"contact_id": 5, "location_id": bad})
        assert text.startswith("location_id: expected a positive whole number")
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("region_param", ["mobile_phone_country_code", "office_phone_country_code"])
@pytest.mark.parametrize("dial_code", ["1", "+1", "us", "USA", ""])
async def test_update_contact_rejects_a_dial_code_or_a_badly_written_region(server, mock_gorelo, region_param, dial_code):
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, region_param: dial_code})
    assert text.startswith(f"{region_param}: expected a 2 letter ISO region code in capitals")
    assert mock_gorelo.requests == []


async def test_a_new_phone_keeps_the_region_the_contact_already_has(server, mock_gorelo):
    routed_update(mock_gorelo)
    await call_tool(server, "update_contact", {"contact_id": 5, "mobile_phone": "5555550100"})
    assert patched(mock_gorelo)[0].json == {"MobilePhone": "5555550100"}


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
@pytest.mark.parametrize("stored", [None, "", "  "])
async def test_a_new_phone_for_a_contact_with_no_region_needs_one_and_nothing_is_written(
    server, mock_gorelo, phone, region, phone_key, region_key, note, stored
):
    routed_update(mock_gorelo, record=contact_record(**{phone_key: None, region_key: stored}))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, phone: "5555550100"})
    assert text.startswith(f"{region}: {phone} needs an ISO region code")
    assert f'pass {region}, for example "US"' in text and patched(mock_gorelo) == []


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_clearing_only_the_region_of_a_filled_phone_is_a_local_error(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo)
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "clear_fields": [region]})
    assert text.startswith(f"{region}: {phone} needs an ISO region code") and f"clear {phone} as well, or keep {region}" in text
    assert patched(mock_gorelo) == []


async def test_a_pair_the_caller_does_not_touch_is_never_looked_at(server, mock_gorelo):
    for pair in ({"MobilePhoneCountryCode": None}, {"MobilePhone": None}):  # a phone without a code, a code without a phone
        forget(mock_gorelo)
        routed_update(mock_gorelo, record=contact_record(**pair))
        result = await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
        assert patched(mock_gorelo)[0].json == {"JobTitle": "CTO"} and "note" not in result


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_a_region_code_passed_for_a_contact_without_that_phone_is_refused_after_the_read(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo, record=contact_record(**{phone_key: None, region_key: None}))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, region: "CA"})
    assert text == (
        f"{region}: Gorelo refuses a region code without its phone number; pass {phone} too, or leave {region} out "
        f"(contact 5 would have no {phone} after this update)"
    )
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_a_region_code_passed_next_to_the_clear_of_its_phone_is_refused(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo)
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, region: "CA", "clear_fields": [phone]})
    assert text.startswith(f"{region}: Gorelo refuses a region code") and patched(mock_gorelo) == []


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_the_phone_passed_with_its_region_code_is_sent_with_both(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo, record=contact_record(**{phone_key: None, region_key: None}))
    result = await call_tool(server, "update_contact", {"contact_id": 5, phone: "5555550100", region: "CA"})
    assert patched(mock_gorelo)[0].json == {phone_key: "5555550100", region_key: "CA"} and "note" not in result


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_a_new_phone_takes_the_region_code_the_contact_holds_without_a_phone(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo, record=contact_record(**{phone_key: None}))
    await call_tool(server, "update_contact", {"contact_id": 5, phone: "5555550100"})
    assert patched(mock_gorelo)[0].json == {phone_key: "5555550100"}


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_clearing_a_phone_alone_sends_null_for_both_and_notes_the_stored_code(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo)
    result = await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": [phone]})
    assert patched(mock_gorelo)[0].json == {phone_key: None, region_key: None}
    assert result["note"] == note and result[region_key] is None


async def test_clearing_both_phones_gives_one_note(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(OfficePhoneCountryCode="CA"))
    result = await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": ["mobile_phone", "office_phone"]})
    assert result["note"] == BOTH_NOTE


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_clearing_a_phone_with_no_stored_code_or_naming_the_code_adds_no_note(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo, record=contact_record(**{region_key: None}))
    result = await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": [phone]})
    assert patched(mock_gorelo)[0].json == {phone_key: None, region_key: None} and "note" not in result
    forget(mock_gorelo)
    routed_update(mock_gorelo)
    result = await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": [phone, region]})
    assert patched(mock_gorelo)[0].json == {phone_key: None, region_key: None} and "note" not in result


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_clearing_the_code_of_a_contact_without_that_phone_sends_only_the_code(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo, record=contact_record(**{phone_key: None}))
    result = await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": [region]})
    assert patched(mock_gorelo)[0].json == {region_key: None} and "note" not in result


async def test_create_and_update_refuse_a_lone_region_code_in_the_same_words(server, mock_gorelo):
    created = await call_tool_error(server, "create_contact", {**REQUIRED_FOUR, "office_phone_country_code": "US"})
    routed_update(mock_gorelo, record=contact_record(OfficePhone=None, OfficePhoneCountryCode=None))
    updated = await call_tool_error(server, "update_contact", {"contact_id": 5, "office_phone_country_code": "US"})
    assert updated == created + " (contact 5 would have no office_phone after this update)"


def test_the_module_text_explains_the_region_code_rule():
    doc = flat(contacts_module.__doc__)
    for fragment in (
        "null MobilePhone alone answers 200 and LEAVES the region code behind", "null region while the phone stays is a 400",
        "clearing a phone also sends null for its region code", "A pair this call does not touch is never looked at",
    ):
        assert fragment in doc, fragment


# --------------------------------------------------------------------------
# update_contact: what Gorelo returns on the read
# --------------------------------------------------------------------------


async def test_a_missing_contact_stops_at_the_read_with_a_tool_error(server, mock_gorelo):
    mock_gorelo.on("GET", "/v1/contacts/99999", error_envelope(404, [("070404", "Contact not found.")]))
    text = await call_tool_error(server, "update_contact", {"contact_id": 99999, "job_title": "X"})
    assert text == trace("Gorelo rejected update_contact (HTTP 404, code 070404): Contact not found.")
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


async def test_a_record_without_data_stops_at_the_read(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, envelope(None))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert "Data is null" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


@pytest.mark.parametrize(
    "record, found",
    [(only(contact_record(), "Id"), "no Id"), (contact_record(contact_id=6), "contact 6")],
)
async def test_a_record_that_is_not_the_contact_is_refused(server, mock_gorelo, record, found):
    routed_update(mock_gorelo, record=record)
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "department": "Ops"})
    assert f"asked for contact 5 but Gorelo returned {found}; refusing to update" in text
    assert patched(mock_gorelo) == []


@pytest.mark.parametrize("data, found", [([contact_record()], "a list of 1 item"), ({}, "an empty object"), (True, "a boolean")])
async def test_a_record_that_is_not_an_object_is_refused_before_the_write(server, mock_gorelo, data, found):
    mock_gorelo.on("GET", CONTACT_5, envelope(data))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "department": "Ops"})
    assert text.startswith("Gorelo returned an unexpected response for update_contact: GET /v1/contacts/{contactId}: ")
    assert f"expected Data to be a non-empty object but got {found}; refusing to guess" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


async def test_an_id_that_arrives_as_a_string_in_the_record_and_the_answer_still_matches(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(contact_id="5"))
    await call_tool(server, "update_contact", {"contact_id": 5, "department": "Ops"})
    assert patched(mock_gorelo)[0].path == CONTACT_5


# --------------------------------------------------------------------------
# update_contact: checking the answer
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer, fragment",
    [
        (contact_record(contact_id=77), "is the record of contact 77, not of contact 5"),
        (only(contact_record(), "Id"), "does not carry the Id 5"),
        (contact_record(contact_id=True), "does not carry the Id 5"),
    ],
)
async def test_an_answer_that_is_not_this_contact_is_a_write_unconfirmed_error(server, mock_gorelo, answer, fragment):
    routed_update(mock_gorelo, answer=answer)
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert fragment in text and "may have been applied" in text and "get_contact" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_a_new_id_in_the_answer_says_the_contact_may_have_been_replaced(server, mock_gorelo):
    routed_update(mock_gorelo, answer=contact_record(contact_id=77))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert "Gorelo may have deactivated contact 5 and created contact 77" in text


@pytest.mark.parametrize(
    "param, key, before",
    [
        ("first_name", "FirstName", "Jane"),
        ("last_name", "LastName", "Doe"),
        ("primary_email", "PrimaryEmail", "jane.doe@example.invalid"),
        ("location_id", "LocationId", 9001),
        ("mobile_phone", "MobilePhone", "5555550142"),
        ("mobile_phone_country_code", "MobilePhoneCountryCode", "US"),
        ("office_phone", "OfficePhone", "5555550199"),
        ("office_phone_country_code", "OfficePhoneCountryCode", "US"),
        ("department", "Department", "IT"),
        ("time_zone", "TimeZone", "UTC"),
        ("description", "Description", "Notes"),
    ],
)
@pytest.mark.parametrize("after", [None, "changed"])
async def test_a_field_the_caller_did_not_change_must_not_differ_in_the_answer(
    server, mock_gorelo, param, key, before, after
):
    routed_update(mock_gorelo, answer=contact_record(JobTitle="CTO", **{key: after}))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert f"{param} was not in this call but differs from the value read before it" in text
    assert f"{param}: {json.dumps(before)}" in text  # the previous value, so it can be put back
    assert "may have been applied" in text and "get_contact(contact_id=5)" in text and "CTO" not in text


async def test_null_and_blank_are_the_same_for_a_field_that_was_empty(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(Department=None, Description=""), answer=contact_record(JobTitle="CTO", Department="", Description=None))
    await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})


@pytest.mark.parametrize("shown", ["Engineer", "x"])
async def test_a_cleared_field_that_is_not_empty_is_unconfirmed(server, mock_gorelo, shown):
    routed_update(mock_gorelo, answer=contact_record(JobTitle=shown))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "clear_fields": ["job_title"]})
    assert "job_title was to be cleared but is not empty" in text and 'job_title: "Engineer"' in text


async def test_a_cleared_field_the_answer_does_not_show_is_unconfirmed(server, mock_gorelo):
    routed_update(mock_gorelo, answer=only(contact_record(), "JobTitle"))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "clear_fields": ["job_title"]})
    assert "job_title was to be cleared but the answer does not show it" in text


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_a_region_code_that_survives_the_clear_of_its_phone_is_unconfirmed(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo, answer=contact_record(**{phone_key: None}))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "clear_fields": [phone]})
    assert f"{region} was to be cleared but is not empty" in text and f'{region}: "US"' in text


@pytest.mark.parametrize("phone, region, phone_key, region_key, note", PHONE_PAIR_CASES)
async def test_gorelo_may_rewrite_a_phone_the_caller_changed_but_not_erase_it_or_its_code(
    server, mock_gorelo, phone, region, phone_key, region_key, note
):
    routed_update(mock_gorelo, answer=contact_record(**{phone_key: "0555 555 0100", region_key: "CA"}))
    await call_tool(server, "update_contact", {"contact_id": 5, phone: "555550100"})  # no error: both are filled
    for answer, fragment in (
        (contact_record(**{phone_key: None}), f"{phone} was sent but the answer shows it empty"),
        (contact_record(**{region_key: None}), f"{region} was not in this call but differs"),
    ):
        forget(mock_gorelo)
        routed_update(mock_gorelo, answer=answer)
        assert fragment in await call_tool_error(server, "update_contact", {"contact_id": 5, phone: "555550100"})


async def test_tags_and_other_problems_are_reported_together(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(TagIds=[2]), answer=contact_record(TagIds=[2], Department="Other"))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "tag_ids": [8]})
    assert "TagIds differ" in text and "department was not in this call" in text and "tag_ids: [2]" in text


def test_a_contact_change_error_keeps_the_previous_values_out_of_the_log(caplog):
    secret = "previous-private-note"
    record, answer = contact_record(Description=secret), contact_record(Description="other")
    with pytest.raises(contacts_module.ContactChangeError) as caught:
        contacts_module._check_answer(5, record, {"JobTitle": "Engineer"}, answer)
    error = caught.value
    assert secret in str(error) and (error.kind, error.write_unconfirmed, error.op_key) == (
        "shape", True, "PATCH /v1/contacts/{contactId}"
    )
    assert PRIVATE_LOG_ATTRIBUTE == "log_summary"
    assert error.log_summary == (
        "PATCH /v1/contacts/{contactId} on contact 5: the answer does not confirm description; previous values withheld "
        "from the log"
    )
    clone = copy.copy(error)
    assert type(clone) is contacts_module.ContactChangeError and clone.log_summary == error.log_summary
    try:
        raise ToolError(str(error)) from error
    except ToolError:
        log = logging.LogRecord("fastmcp", logging.ERROR, __file__, 1, "Error calling tool 'update_contact'", None, sys.exc_info())
    LogValueFilter().filter(log)
    assert log.exc_info is None and secret not in log.getMessage()
    assert log.getMessage() == f"Error calling tool 'update_contact' [{error.log_summary}]"


@pytest.mark.parametrize("name", ["ClientId", "FirstName", "LastName", "PrimaryEmail"])
async def test_a_400_asking_for_a_former_required_field_says_the_old_contract_is_back(server, mock_gorelo, name):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, error_envelope(400, [("070101", f"{name} is required", name)]))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert "contract before 2026-12-04" in text and "Nothing was written" in text and f"{name} is required" in text
    assert text.endswith(f"[trace {TEST_TRACE_ID}]")


async def test_a_400_about_a_field_that_was_sent_is_an_ordinary_rejection(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, error_envelope(400, [("070101", "FirstName is required", "FirstName")]))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "first_name": "Janet"})
    assert "contract before" not in text and "first_name: FirstName is required" in text


@pytest.mark.parametrize(
    "stored, shown",
    [([3, 7], [3]), ([3, 7], []), ([3, 7], None), ([], [4]), ([3], "3")],
)
async def test_tags_the_call_did_not_send_must_not_change(server, mock_gorelo, stored, shown):
    routed_update(mock_gorelo, record=contact_record(TagIds=stored), answer=contact_record(JobTitle="CTO", TagIds=shown))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert "tag_ids was not in this call but TagIds differ" in text
    assert ("tag_ids: " + (json.dumps(stored))) in text


async def test_tags_in_another_order_and_an_alias_written_another_way_are_unchanged(server, mock_gorelo):
    routed_update(
        mock_gorelo,
        record=contact_record(TagIds=[3, 7], Alias="a@example.invalid,b@example.invalid"),
        answer=contact_record(JobTitle="CTO", TagIds=[7, 3], Alias="B@Example.invalid, a@example.invalid"),
    )
    await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})


@pytest.mark.parametrize(
    "stored, shown",
    [("a@example.invalid", None), ("a@example.invalid", "b@example.invalid"), (None, "a@example.invalid")],
)
async def test_secondary_emails_the_call_did_not_send_must_not_change(server, mock_gorelo, stored, shown):
    routed_update(mock_gorelo, record=contact_record(Alias=stored), answer=contact_record(JobTitle="CTO", Alias=shown))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert "secondary_email was not in this call but Alias differs" in text
    assert ("secondary_email: empty" if stored is None else f'secondary_email: "{stored}"') in text


@pytest.mark.parametrize("shown", [None, "8", {}, "missing"])
@pytest.mark.parametrize("sent", [[], [8]])
async def test_tag_ids_sent_need_a_list_in_the_answer(server, mock_gorelo, sent, shown):
    answer = only(contact_record(), "TagIds") if shown == "missing" else contact_record(TagIds=shown)
    routed_update(mock_gorelo, answer=answer)
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "tag_ids": sent})
    assert "TagIds differ from the tag_ids that were sent" in text and "tag_ids: [3, 7]" in text


SENT_VALUES = [
    ("first_name", "FirstName", "Janet"),
    ("last_name", "LastName", "Smith"),
    ("primary_email", "PrimaryEmail", "janet@example.invalid"),
    ("location_id", "LocationId", 9002),
    ("job_title", "JobTitle", "CTO"),
    ("department", "Department", "Ops"),
    ("time_zone", "TimeZone", "America/New_York"),
    ("description", "Description", "New notes"),
]


@pytest.mark.parametrize("param, key, value", SENT_VALUES)
@pytest.mark.parametrize("shown", ["stored", None, "missing"])
async def test_a_sent_value_the_answer_does_not_show_is_unconfirmed(server, mock_gorelo, param, key, value, shown):
    if shown == "missing":
        answer = only(contact_record(), key)
    else:
        answer = contact_record() if shown == "stored" else contact_record(**{key: None})
    routed_update(mock_gorelo, answer=answer)
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, param: value})
    assert f"{param} was sent but the answer does not show it as sent" in text
    assert f"{param}: {json.dumps(contact_record()[key])}" in text and str(value) not in text


@pytest.mark.parametrize(
    "param, key, sent, shown",
    [
        ("job_title", "JobTitle", "  CTO ", "CTO"),
        ("description", "Description", "Notes two\n", "Notes two"),
        ("first_name", "FirstName", "Janet", " Janet "),
        ("primary_email", "PrimaryEmail", " Janet@Example.invalid", "janet@example.invalid"),
    ],
)
async def test_surrounding_whitespace_and_the_case_of_the_email_are_tolerated(server, mock_gorelo, param, key, sent, shown):
    routed_update(mock_gorelo, answer=contact_record(**{key: shown}))
    await call_tool(server, "update_contact", {"contact_id": 5, param: sent})


async def test_the_case_of_another_text_is_not_tolerated(server, mock_gorelo):
    routed_update(mock_gorelo, answer=contact_record(JobTitle="cto"))
    assert "job_title was sent" in await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})


@pytest.mark.parametrize("name", ["ClientId", "FirstName", "LastName", "PrimaryEmail"])
async def test_a_temporary_contact_gets_gorelos_own_error_not_the_old_contract_message(server, mock_gorelo, name):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record(ClientId=None)))
    mock_gorelo.on("PATCH", CONTACT_5, error_envelope(400, [("070101", f"{name} is required", name)]))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert "contract before" not in text and "needs an update" not in text and f"{name} is required" in text
    assert "Contact 5 has no client in Gorelo (ClientId is null: a temporary contact). Nothing was written." in text
    assert text.endswith(f"[trace {TEST_TRACE_ID}]")
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]  # no refusal before the write


# --------------------------------------------------------------------------
# update_contact: what Gorelo returns on the write
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "property_name, param",
    [
        ("contactId", "contact_id"),
        ("ContactId", "contact_id"),
        ("FirstName", "first_name"),
        ("PrimaryEmail", "primary_email"),
        ("SecondaryEmail", "secondary_email"),
        ("LocationId", "location_id"),
        ("MobilePhone", "mobile_phone"),
        ("MobilePhoneCountryCode", "mobile_phone_country_code"),
        ("OfficePhone", "office_phone"),
        ("JobTitle", "job_title"),
        ("TimeZone", "time_zone"),
        ("Description", "description"),
    ],
)
async def test_update_contact_maps_a_gorelo_error_to_the_snake_case_parameter(server, mock_gorelo, property_name, param):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, error_envelope(400, [("070101", "Value is not valid.", property_name)]))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert text == trace(f"Gorelo rejected update_contact (HTTP 400, code 070101): {param}: Value is not valid.")


async def test_a_property_the_tool_has_no_parameter_for_keeps_gorelos_own_name(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, error_envelope(400, [("070101", "Client is not active.", "ClientId")]))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert text == trace("Gorelo rejected update_contact (HTTP 400, code 070101): ClientId: Client is not active.")


async def test_update_contact_that_times_out_on_the_write_says_to_verify_and_is_not_retried(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert text.startswith("Gorelo did not confirm update_contact") and "Verify with a read before retrying" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_update_contact_after_a_server_error_on_the_write_says_it_may_have_been_applied(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, httpx.Response(503, text="down", headers={"content-type": "text/plain"}))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert "The change may or may not have been applied" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_a_read_that_times_out_is_a_plain_read_failure(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert text.startswith("Gorelo did not answer update_contact") and "retrying is safe" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET"]


@pytest.mark.parametrize(
    "answer, found",
    [
        (True, "a boolean"),
        (False, "a boolean"),
        (None, "null"),
        ({}, "an empty object"),
        ([], "an empty list"),
        ("ok", "a string"),
    ],
)
async def test_when_the_write_does_not_answer_with_a_record_the_tool_raises_and_does_not_read_back(
    server, mock_gorelo, answer, found
):
    # expect_object(): the write may have been applied, so the model must verify it, never repeat it.
    # A read-back would show the OLD record after a `false` and look like success, so there is none.
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, envelope(answer))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert text.startswith("Gorelo returned an unexpected response for update_contact: PATCH /v1/contacts/{contactId}: ")
    assert f"expected Data to be a non-empty object but got {found}" in text
    assert "the write may have been applied, so verify it with a read before repeating it" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_update_contact_returns_the_record_the_write_answered_with(server, mock_gorelo):
    fresh = contact_record(JobTitle="CTO")
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, envelope(fresh))
    result = await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert result == fresh
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


# --------------------------------------------------------------------------
# Strict ids
# --------------------------------------------------------------------------

STRICT_CASES = [
    ("list_contacts", {}, "client_id"),
    ("get_contact", {"contact_id": 5}, "contact_id"),
    ("create_contact", dict(REQUIRED_FOUR), "client_id"),
    ("create_contact", dict(REQUIRED_FOUR), "location_id"),
    ("update_contact", {"contact_id": 5, "job_title": "X"}, "contact_id"),
    ("update_contact", {"contact_id": 5, "job_title": "X"}, "location_id"),
]


@pytest.mark.parametrize("name, arguments, param", STRICT_CASES)
@pytest.mark.parametrize("bad", [True, False, "5", "abc", 5.0, 5.5, [5]])
async def test_a_single_id_is_strict_and_nothing_is_sent(server, mock_gorelo, name, arguments, param, bad):
    text = await call_tool_error(server, name, {**arguments, param: bad})
    assert param in text and "valid integer" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("name, arguments, param", [c for c in STRICT_CASES if c[2] in ("contact_id", "client_id") and c[0] != "list_contacts"])
async def test_a_required_id_cannot_be_null(server, mock_gorelo, name, arguments, param):
    text = await call_tool_error(server, name, {**arguments, param: None})
    assert param in text and "valid integer" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("param", ["client_ids", "status_ids"])
@pytest.mark.parametrize("bad", [[True], ["5"], [5.0], [1, True], [None], "5", 5])
async def test_the_id_lists_are_strict_item_by_item(server, mock_gorelo, param, bad):
    text = await call_tool_error(server, "list_contacts", {param: bad})
    assert param in text and ("valid integer" in text or "valid list" in text)
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("value", [2**63, 10**30])
async def test_ids_above_the_largest_gorelo_id_are_refused_naming_the_parameter(server, mock_gorelo, value):
    for name, arguments, param in (
        ("get_contact", {}, "contact_id"),
        ("list_contacts", {}, "client_id"),
        ("create_contact", dict(REQUIRED_FOUR), "location_id"),
    ):
        text = await call_tool_error(server, name, {**arguments, param: value})
        assert text.startswith(f"{param}: expected a positive whole number such as 123, got a number above ")
    text = await call_tool_error(server, "list_contacts", {"client_ids": [1, value]})
    assert text.startswith("client_ids[1]: expected a positive whole number such as 123, got a number above ")
    assert mock_gorelo.requests == []


async def test_an_explicit_null_for_every_optional_parameter_is_still_accepted(server, mock_gorelo):
    # the schema no longer advertises null for optional parameters, but validation still accepts it
    routed_update(mock_gorelo)
    nulls = {name: None for name in UPDATE_PARAMS[1:] if name != "secondary_email"}
    await call_tool(
        server, "update_contact",
        {"contact_id": 5, **nulls, "job_title": "CTO", "secondary_email": None},
    )
    assert patched(mock_gorelo)[0].json == {"JobTitle": "CTO"}
    mock_gorelo.on("GET", CONTACTS, paged_envelope([contact_record()]))
    await call_tool(
        server, "list_contacts",
        {"client_id": None, "client_ids": None, "status_ids": None, "query": None, "cursor": None, "created_since": None},
    )
    assert mock_gorelo.last.query == {"PageSize": "200"}


async def test_the_optional_parameters_default_to_null_without_advertising_a_null_branch(server):
    # The server compacts every advertised schema (server.compact_input_schema, see test_schema_compaction.py): an
    # optional parameter shows only its real type and description, with no null branch and no "default": null.
    # The declared types are plain `X | None`, so an explicit null is still accepted (see the test above).
    tools = {t.name: t.inputSchema["properties"] for t in await list_tools(server)}
    assert all("anyOf" not in p for name in ("list_contacts", "create_contact", "update_contact") for p in tools[name].values())
    assert not [
        (name, pname)
        for name in ("list_contacts", "create_contact", "update_contact")
        for pname, p in tools[name].items()
        if "default" in p and p["default"] is None
    ]
    update = tools["update_contact"]
    assert update["clear_fields"]["type"] == "array"
    assert update["clear_fields"]["items"] == {"type": "string", "enum": list(contacts_module.CLEARABLE_FIELDS)}
    assert update["location_id"]["type"] == "integer" and "default" not in update["location_id"]
    assert tools["list_contacts"]["client_ids"]["items"] == {"type": "integer"}


# --------------------------------------------------------------------------
# Contract 6c30770dffc0 (release 1.5.0): contact tags and the LocationIds filter
# --------------------------------------------------------------------------

TAGS = "/v1/contacts/tags"


async def test_list_contact_tags_reads_the_unpaged_list_and_sends_no_query(server, mock_gorelo):
    rows = [
        {"Id": 3, "Name": "Approver", "CreatedOn": None, "UpdatedOn": None, "Description": "Can approve"},
        {"Id": 7, "Name": "VIP", "CreatedOn": None, "UpdatedOn": None, "Description": None},
    ]
    mock_gorelo.on("GET", TAGS, envelope(rows))
    result = await call_tool(server, "list_contact_tags", {})
    assert result == {"items": rows, "count": 2}
    assert (mock_gorelo.last.method, mock_gorelo.last.path, mock_gorelo.last.query) == ("GET", TAGS, {})


async def test_list_contact_tags_reports_an_empty_list_as_count_zero(server, mock_gorelo):
    mock_gorelo.on("GET", TAGS, envelope([]))
    assert await call_tool(server, "list_contact_tags", {}) == {"items": [], "count": 0}


async def test_list_contact_tags_maps_a_gorelo_error_and_refuses_a_non_list_answer(server, mock_gorelo):
    mock_gorelo.on("GET", TAGS, in_order(
        error_envelope(403, [("080203", "API key does not have 'Contacts' read access", None)]),
        envelope({"Id": 1}),
    ))
    text = await call_tool_error(server, "list_contact_tags", {})
    assert "Contacts" in text and "list_contact_tags" in text
    assert "expected Data to be a list" in await call_tool_error(server, "list_contact_tags", {})


async def test_list_contacts_sends_location_ids_comma_joined_as_locationids(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACTS, paged_envelope([contact_record()]))
    result = await call_tool(server, "list_contacts", {"location_ids": [9001, 9002], "client_id": 9101})
    assert mock_gorelo.last.query == {"ClientIds": "9101", "LocationIds": "9001,9002", "PageSize": "200"}
    assert result["filters"] == {"client_id": 9101, "location_ids": [9001, 9002]}


@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"location_ids": []}, "location_ids"),
        ({"location_ids": [0]}, "location_ids"),
        ({"location_ids": list(range(1, 102))}, "location_ids"),
    ],
)
async def test_list_contacts_refuses_a_bad_location_ids_before_any_http(server, mock_gorelo, arguments, fragment):
    text = await call_tool_error(server, "list_contacts", arguments)
    assert fragment in text and mock_gorelo.requests == []


async def test_list_contacts_maps_a_locationids_error_to_the_parameter(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACTS, error_envelope(400, [("070101", "A filter accepts at most 100 ids.", "LocationIds")]))
    text = await call_tool_error(server, "list_contacts", {"location_ids": [1]})
    assert text == trace("Gorelo rejected list_contacts (HTTP 400, code 070101): location_ids: A filter accepts at most 100 ids.")


async def test_create_contact_sends_tag_ids_as_tagids_and_checks_the_answer(server, mock_gorelo):
    mock_gorelo.on("POST", CONTACTS, envelope(contact_record(TagIds=[3, 7])))
    result = await call_tool(server, "create_contact", {**REQUIRED_FOUR, "tag_ids": [7, 3]})
    assert mock_gorelo.last.json == {
        "ClientId": 9101, "FirstName": "Jane", "LastName": "Doe", "PrimaryEmail": "jane@example.invalid",
        "TagIds": [7, 3],
    }
    assert result["TagIds"] == [3, 7]


async def test_create_contact_without_tag_ids_sends_no_tagids(server, mock_gorelo):
    mock_gorelo.on("POST", CONTACTS, envelope(contact_record(TagIds=[])))
    await call_tool(server, "create_contact", REQUIRED_FOUR)
    assert "TagIds" not in mock_gorelo.last.json


@pytest.mark.parametrize(
    "tags, fragment",
    [([], "tag_ids: must not be an empty list"), ([0], "tag_ids"), ([True], "tag_ids"), (list(range(1, 102)), "tag_ids: at most 100")],
)
async def test_create_contact_refuses_bad_tag_ids_before_any_http(server, mock_gorelo, tags, fragment):
    text = await call_tool_error(server, "create_contact", {**REQUIRED_FOUR, "tag_ids": tags})
    assert fragment in text and mock_gorelo.requests == []


async def test_create_contact_maps_a_tagids_error_to_the_parameter(server, mock_gorelo):
    mock_gorelo.on("POST", CONTACTS, error_envelope(400, [("070101", "Tag 99 is not an active contact tag.", "TagIds")]))
    text = await call_tool_error(server, "create_contact", {**REQUIRED_FOUR, "tag_ids": [99]})
    assert text == trace("Gorelo rejected create_contact (HTTP 400, code 070101): tag_ids: Tag 99 is not an active contact tag.")


async def test_create_contact_answer_that_shows_other_tags_is_a_write_unconfirmed_error(server, mock_gorelo):
    mock_gorelo.on("POST", CONTACTS, envelope(contact_record(TagIds=[3])))
    text = await call_tool_error(server, "create_contact", {**REQUIRED_FOUR, "tag_ids": [3, 7]})
    assert "TagIds differ" in text and "get_contact" in text and len(mock_gorelo.requests) == 1


async def test_update_contact_without_tag_ids_sends_no_tagids_even_when_the_contact_has_tags(server, mock_gorelo):
    # the spec says "omit to leave it unchanged": re-sending a stored tag that has become inactive would be a 400 on TagIds
    routed_update(mock_gorelo, record=contact_record(TagIds=[2, 9]))
    await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    body = patched(mock_gorelo)[0].json
    assert body == {"JobTitle": "CTO"}


async def test_update_contact_of_a_contact_with_no_tags_sends_no_tagids(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(TagIds=[]))
    await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "CTO"})
    assert "TagIds" not in patched(mock_gorelo)[0].json


async def test_update_contact_with_tag_ids_sends_that_list_instead_of_the_stored_one(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(TagIds=[2, 9]), answer=contact_record(TagIds=[4, 5]))
    result = await call_tool(server, "update_contact", {"contact_id": 5, "tag_ids": [5, 4]})
    assert patched(mock_gorelo)[0].json == {"TagIds": [5, 4]}
    assert result["TagIds"] == [4, 5]


async def test_update_contact_tag_ids_alone_is_enough_to_update(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(TagIds=[]), answer=contact_record(TagIds=[7]))
    await call_tool(server, "update_contact", {"contact_id": 5, "tag_ids": [7]})
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_update_contact_with_an_empty_tag_ids_clears_every_tag_with_an_explicit_empty_list(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(TagIds=[2, 9]), answer=contact_record(TagIds=[]))
    result = await call_tool(server, "update_contact", {"contact_id": 5, "tag_ids": []})
    body = patched(mock_gorelo)[0].json
    assert body == {"TagIds": []}
    assert result["TagIds"] == []


async def test_update_contact_clear_fields_never_touches_the_tags(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(TagIds=[2, 9]))
    await call_tool(server, "update_contact", {"contact_id": 5, "clear_fields": ["job_title"]})
    body = patched(mock_gorelo)[0].json
    assert body == {"JobTitle": None}
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "clear_fields": ["tag_ids"]})
    assert "clear_fields" in text and len(patched(mock_gorelo)) == 1


@pytest.mark.parametrize(
    "tags, fragment",
    [([0], "tag_ids"), ([True], "tag_ids"), (list(range(1, 102)), "tag_ids: at most 100"), ("3", "tag_ids")],
)
async def test_update_contact_refuses_bad_tag_ids_before_any_http(server, mock_gorelo, tags, fragment):
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "tag_ids": tags})
    assert fragment in text and mock_gorelo.requests == []


async def test_update_contact_maps_a_tagids_error_to_the_parameter(server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("PATCH", CONTACT_5, error_envelope(400, [("070101", "Tag 99 is not an active contact tag.", "TagIds")]))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "tag_ids": [99]})
    assert text == trace("Gorelo rejected update_contact (HTTP 400, code 070101): tag_ids: Tag 99 is not an active contact tag.")


async def test_update_contact_answer_that_shows_other_tags_is_a_write_unconfirmed_error(server, mock_gorelo):
    routed_update(mock_gorelo, record=contact_record(TagIds=[2]), answer=contact_record(TagIds=[2]))
    text = await call_tool_error(server, "update_contact", {"contact_id": 5, "tag_ids": [8]})
    assert "TagIds differ" in text and "get_contact" in text


async def test_update_contact_ignores_the_tagids_of_the_record_whatever_its_shape(server, mock_gorelo):
    # the stored tags are never copied, so a record without TagIds, or with an odd one, is no reason to refuse
    mock_gorelo.on("GET", CONTACT_5, envelope(only(contact_record(), "TagIds")))
    mock_gorelo.on("PATCH", CONTACT_5, envelope(contact_record(JobTitle="X", TagIds=[4])))
    await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert "TagIds" not in patched(mock_gorelo)[0].json
    forget(mock_gorelo)
    routed_update(mock_gorelo, record=contact_record(TagIds="3,7"))
    await call_tool(server, "update_contact", {"contact_id": 5, "job_title": "X"})
    assert "TagIds" not in patched(mock_gorelo)[0].json
    # given tag_ids, the list is sent as the caller gave it
    forget(mock_gorelo)
    routed_update(mock_gorelo, record=contact_record(), answer=contact_record(TagIds=[4]))
    await call_tool(server, "update_contact", {"contact_id": 5, "tag_ids": [4]})
    assert patched(mock_gorelo)[0].json == {"TagIds": [4]}


async def test_the_tag_and_location_ids_name_the_tool_that_resolves_them(server):
    tools = {t.name: t for t in await list_tools(server)}
    for name in ("create_contact", "update_contact"):
        assert "list_contact_tags" in tools[name].inputSchema["properties"]["tag_ids"]["description"]
    assert "list_client_locations" in tools["list_contacts"].inputSchema["properties"]["location_ids"]["description"]
    assert "[] removes them all" in tools["update_contact"].inputSchema["properties"]["tag_ids"]["description"]


def test_list_contact_tags_docstring_names_what_it_resolves():
    doc = flat(contacts_module.list_contact_tags.__doc__)
    assert "tag_ids" in doc and "create_contact" in doc and "update_contact" in doc


# --------------------------------------------------------------------------
# delete_contact (gated, 1.5.2)
# --------------------------------------------------------------------------

DELETE_ARGS = {"contact_id": 5, "confirm": True}
DELETED_KEYS = ["Id", "FirstName", "LastName", "PrimaryEmail", "ClientId", "deleted"]


@pytest.fixture
def gated_server(server_factory):
    """core toolset with the gated tools registered."""
    return server_factory(toolsets={"core"}, destructive=True)


NO_ANSWER = object()


def routed_delete(mock, record=None, answer=NO_ANSWER):
    """GET /v1/contacts/5 returns the record, DELETE /v1/contacts/5 answers {"Id": 5} (Gorelo's DeleteContactResult) unless told."""
    mock.on("GET", CONTACT_5, envelope(contact_record() if record is None else record))
    mock.on("DELETE", CONTACT_5, envelope({"Id": 5} if answer is NO_ANSWER else answer))


def sent(mock):
    return [(r.method, r.path, r.query) for r in mock.requests]


async def test_delete_contact_does_not_exist_unless_deletes_are_enabled(server, server_factory, mock_gorelo):
    assert "delete_contact" not in {t.name for t in await list_tools(server)}
    assert "unknown tool" in (await call_tool_error(server, "delete_contact", DELETE_ARGS)).lower()
    assert mock_gorelo.requests == []
    enabled = {t.name for t in await list_tools(server_factory(toolsets={"core"}, destructive=True))}
    assert "delete_contact" in enabled
    only = {
        t.name
        for t in await list_tools(server_factory(toolsets={"core"}, destructive=True, destructive_tools=frozenset({"delete_contact"})))
    }
    assert "delete_contact" in only and "delete_client_location" not in only


def test_delete_contact_is_declared_core_destructive_with_the_read_and_the_delete(spec_index):
    spec = next(s for s in REGISTRY.specs if s.name == "delete_contact")
    assert (spec.toolset, spec.kind, spec.ops) == ("core", "destructive", ["GET /v1/contacts/{contactId}", "DELETE /v1/contacts/{contactId}"])
    assert all(op in spec_index.ops for op in spec.ops) and not set(spec.ops) & FORBIDDEN_OPS
    assert spec_index.op("DELETE /v1/contacts/{contactId}").method == "DELETE"


def test_only_the_delete_of_a_contact_left_the_forbidden_operations():
    from gorelo_client import is_forbidden_op

    assert not is_forbidden_op("DELETE /v1/contacts/{contactId}") and not is_forbidden_op("DELETE /v1/contacts/{id}")
    for op in (
        "DELETE /v1/clients/{clientId}", "DELETE /v1/tickets/{ticketId}", "DELETE /v1/assets/agents/{agentAssetId}",
        "DELETE /v1/assets/custom/{customAssetId}", "DELETE /v1/contracts/{contractId}", "POST /v1/api-keys",
        "DELETE /v1/api-keys/{apiKeyId}",
    ):
        assert is_forbidden_op(op), op


async def test_delete_contact_exposes_exactly_contact_id_and_a_false_confirm(gated_server):
    tool = next(t for t in await list_tools(gated_server) if t.name == "delete_contact")
    props = tool.inputSchema["properties"]
    assert list(props) == ["contact_id", "confirm"] and tool.inputSchema.get("required", []) == ["contact_id"]
    assert props["confirm"]["type"] == "boolean" and props["confirm"]["default"] is False
    assert props["confirm"]["description"] == "Must be true to delete; ask the user first."
    assert props["contact_id"]["description"] == "Contact id (list_contacts)."
    assert tool.annotations.destructiveHint is True and tool.annotations.readOnlyHint is False


def test_delete_contact_text_says_what_was_measured_and_what_the_contract_says_names_the_409_and_tells_the_model_to_ask():
    doc = flat(contacts_module.delete_contact.__doc__)
    assert doc.startswith("Delete one contact; returns {deleted: true, Id, FirstName, LastName, PrimaryEmail, ClientId}")
    assert "read first, so an unknown id is a clear not-found error" in doc
    # the published DELETE contract: a contact on an unclosed ticket (primary or secondary) is refused with 409; the fix is on the tickets
    assert (
        "Gorelo refuses (409) while the contact is the primary or a secondary contact of a ticket that is not closed "
        "(its message counts them): reassign it on those tickets or close them, then retry."
    ) in doc
    assert "primary or billing contact" not in doc and "still in use" not in doc and "linked records" not in doc
    assert "Resolve ids first: contact_id -> list_contacts." in doc
    # measured: a get answers 404 right after the delete; published: marked inactive, history kept; neither claim of the old text
    assert (
        "Gorelo marks the contact inactive and keeps its ticket and conversation history; it leaves every "
        "list and a get answers 404. This server cannot undo it."
    ) in doc
    assert "not set inactive" not in doc and "for good" not in doc and "gone from the API" not in doc
    assert "Name the contact (its name and client) to the user before asking." in doc
    assert doc.endswith("Ask the user first; needs confirm=true.")
    assert len(doc) <= 700  # the typical cap of a core tool text (tests/test_tools_meta.py)


@pytest.mark.parametrize("arguments", [{}, {"confirm": False}])
async def test_delete_contact_refuses_without_confirm_and_makes_no_http_call(gated_server, mock_gorelo, arguments):
    text = await call_tool_error(gated_server, "delete_contact", {"contact_id": 5, **arguments})
    assert text.startswith("confirm: refusing to delete contact 5 without confirm=true.")
    assert "Gorelo marks the contact inactive (its ticket and conversation history stays)" in text and "cannot undo it" in text
    assert "primary or a secondary contact of a ticket that is not closed" in text
    assert "not set inactive" not in text and "still in use" not in text
    assert "Nothing has been sent to Gorelo." in text
    assert "Call again with confirm=true if you really want to delete contact 5." in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", ["true", 1, "yes", None])
async def test_delete_contact_refuses_a_confirm_that_is_not_a_json_boolean(gated_server, mock_gorelo, bad):
    await call_tool_error(gated_server, "delete_contact", {"contact_id": 5, "confirm": bad})
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", [0, -2, True, "5", 1.5])
async def test_delete_contact_rejects_an_id_that_cannot_exist_before_any_http_even_with_confirm(gated_server, mock_gorelo, bad):
    text = await call_tool_error(gated_server, "delete_contact", {"contact_id": bad, "confirm": True})
    assert "contact_id" in text
    assert mock_gorelo.requests == []


async def test_delete_contact_reads_then_deletes_and_returns_what_was_deleted(gated_server, mock_gorelo):
    routed_delete(mock_gorelo)
    result = await call_tool(gated_server, "delete_contact", DELETE_ARGS)
    assert result == {
        "Id": 5, "FirstName": "Jane", "LastName": "Doe", "PrimaryEmail": "jane.doe@example.invalid", "ClientId": 9101,
        "deleted": True,
    }
    assert list(result) == DELETED_KEYS
    assert sent(mock_gorelo) == [("GET", CONTACT_5, {}), ("DELETE", CONTACT_5, {})]
    assert mock_gorelo.requests[1].content == b""  # the DELETE has no body


async def test_delete_contact_reports_what_the_read_showed_not_what_the_delete_answered(gated_server, mock_gorelo):
    routed_delete(mock_gorelo, record=contact_record(FirstName="Ann", LastName="Lee", PrimaryEmail="ann@example.invalid", ClientId=77))
    result = await call_tool(gated_server, "delete_contact", DELETE_ARGS)
    assert (result["FirstName"], result["LastName"], result["PrimaryEmail"], result["ClientId"]) == ("Ann", "Lee", "ann@example.invalid", 77)
    assert "JobTitle" not in result and "SecondaryEmail" not in result  # only the five fields and the flag


async def test_delete_contact_of_a_missing_contact_is_a_clear_not_found_error_and_never_sends_the_delete(gated_server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, error_envelope(404, [("070202", "The requested resource was not found.")]))
    text = await call_tool_error(gated_server, "delete_contact", DELETE_ARGS)
    assert text == trace(
        "contact_id: no contact has the id 5 (Gorelo answered HTTP 404), so nothing was deleted; it may be deleted already. "
        "Find the contact with list_contacts."
    )
    assert sent(mock_gorelo) == [("GET", CONTACT_5, {})]  # the DELETE would have answered 200 anyway


async def test_delete_contact_maps_other_errors_of_the_read_and_stops(gated_server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, error_envelope(400, [("070101", "The id is not valid.", "contactId")]))
    text = await call_tool_error(gated_server, "delete_contact", DELETE_ARGS)
    assert text == trace("Gorelo rejected delete_contact (HTTP 400, code 070101): contact_id: The id is not valid.")
    assert sent(mock_gorelo) == [("GET", CONTACT_5, {})]


@pytest.mark.parametrize("record", [None, {}, [], True, contact_record(5, Id=6), only(contact_record(), "Id"), contact_record(Id=True)])
async def test_delete_contact_does_not_delete_when_the_read_is_not_the_contact(gated_server, mock_gorelo, record):
    mock_gorelo.on("GET", CONTACT_5, envelope(record))
    text = await call_tool_error(gated_server, "delete_contact", DELETE_ARGS)
    assert "nothing was deleted" in text or "refusing to guess" in text
    assert sent(mock_gorelo) == [("GET", CONTACT_5, {})]


async def test_delete_contact_409_names_the_unclosed_tickets_as_the_cause_and_the_tickets_as_the_fix(gated_server, mock_gorelo):
    # shaped like the published contract: "the 409 message says how many tickets are holding it"
    message = "The contact is still attached to 3 unclosed tickets."
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("DELETE", CONTACT_5, error_envelope(409, [("070409", message)]))
    text = await call_tool_error(gated_server, "delete_contact", DELETE_ARGS)
    assert text == trace(
        f"Gorelo rejected delete_contact (HTTP 409, code 070409): {message[:-1]}. Gorelo refused to delete contact 5: it is "
        "still the primary contact, or one of the secondary contacts, of a ticket that is not closed (Gorelo's message says "
        "how many tickets). Nothing was deleted. Reassign the contact on those tickets, or close them, then try again."
    )
    assert "billing contact" not in text and "client's primary" not in text  # never measured, not in the contract
    assert sent(mock_gorelo) == [("GET", CONTACT_5, {}), ("DELETE", CONTACT_5, {})]  # not repeated


@pytest.mark.parametrize("status, expected", [(400, "HTTP 400"), (403, "HTTP 403"), (404, "HTTP 404")])
async def test_delete_contact_other_refusals_of_the_delete_are_gorelos_own_text(gated_server, mock_gorelo, status, expected):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("DELETE", CONTACT_5, error_envelope(status, [("070101", "No.")]))
    text = await call_tool_error(gated_server, "delete_contact", DELETE_ARGS)
    assert text.startswith(f"Gorelo rejected delete_contact ({expected}") and "still the primary contact" not in text


@pytest.mark.parametrize("answer", [None, {}, True, [], "5"])
async def test_delete_contact_with_no_record_in_the_answer_is_a_write_unconfirmed_error(gated_server, mock_gorelo, answer):
    routed_delete(mock_gorelo, answer=answer)
    text = await call_tool_error(gated_server, "delete_contact", DELETE_ARGS)
    assert "verify it with a read before repeating it" in text
    assert len(mock_gorelo.requests) == 2


@pytest.mark.parametrize("answer, shown", [({"Id": 6}, "6"), ({"Id": "5"}, "a string"), ({"Id": None}, "null"), ({"Id": True}, "a boolean"), ({"Name": "x"}, "missing")])
async def test_delete_contact_whose_answer_carries_another_id_is_a_write_unconfirmed_shape_error(gated_server, mock_gorelo, answer, shown):
    routed_delete(mock_gorelo, answer=answer)
    text = await call_tool_error(gated_server, "delete_contact", DELETE_ARGS)
    assert text.startswith("Gorelo returned an unexpected response for delete_contact: DELETE /v1/contacts/{contactId}: ")
    assert f"the answer's Id is {shown}, expected 5; the delete may have been applied" in text
    assert "verify it with a read before repeating it (get_contact: a 404 means the contact is gone)" in text
    assert "may or may not have been applied" not in text  # the message says it once, in its own words
    assert len(mock_gorelo.requests) == 2


async def test_delete_contact_that_times_out_is_not_repeated(gated_server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("DELETE", CONTACT_5, httpx.ReadTimeout("slow"))
    text = await call_tool_error(gated_server, "delete_contact", DELETE_ARGS)
    assert text.startswith("Gorelo did not confirm delete_contact")
    assert sent(mock_gorelo) == [("GET", CONTACT_5, {}), ("DELETE", CONTACT_5, {})]


async def test_delete_contact_5xx_is_write_unconfirmed_and_not_retried(gated_server, mock_gorelo):
    mock_gorelo.on("GET", CONTACT_5, envelope(contact_record()))
    mock_gorelo.on("DELETE", CONTACT_5, error_envelope(502, [("070500", "bad gateway")]))
    text = await call_tool_error(gated_server, "delete_contact", DELETE_ARGS)
    assert "may have applied the change" in text or "Gorelo may have applied" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "DELETE"]


async def test_delete_contact_cannot_reach_any_other_operation(gated_server, mock_gorelo):
    routed_delete(mock_gorelo)
    await call_tool(gated_server, "delete_contact", DELETE_ARGS)
    assert {r.method for r in mock_gorelo.requests} == {"GET", "DELETE"}
    assert {r.path for r in mock_gorelo.requests} == {CONTACT_5}


def test_rewritten_line_endings_do_not_make_a_sent_text_look_unconfirmed():
    from tools.contacts import _shown_as_sent

    assert _shown_as_sent("description", "one\r\ntwo\n", "one\ntwo")
    assert _shown_as_sent("description", "one\ntwo", "one\r\ntwo")
    assert not _shown_as_sent("description", "one\ntwo", "one two")


# --------------------------------------------------------------------------
# Contract 533e6ec8e09e (release 1.7.3): create_contact_tag and update_contact_tag (published text only, nothing probed live)
# --------------------------------------------------------------------------

TAG_9 = "/v1/contacts/tags/9"


def tag_row(tag_id=9, name="Board", description="Board members", priority=2, **extra):
    return {
        "Id": tag_id, "Name": name, "Description": description, "RaiseTicketPriorityId": priority,
        "CreatedOn": "2026-12-08T10:00:00Z", "UpdatedOn": None, **extra,
    }


def test_the_tag_ops_and_commands_are_in_the_spec_index_as_the_tools_use_them(spec_index):
    create = spec_index.op("POST /v1/contacts/tags")
    update = spec_index.op("PATCH /v1/contacts/tags/{tagId}")
    assert set(create.body["fields"]) == {"Name", "Description", "RaiseTicketPriorityId"} == set(update.body["fields"])
    assert set(contacts_module.CREATE_TAG_MAP.values()) == set(create.body["fields"])
    assert update.path_params["tagId"]["type"] == "integer"
    assert create.paged is False and update.paged is False
    row = spec_index.schemas["ContactTagListItemModel"]["fields"]
    assert row["RaiseTicketPriorityId"]["nullable"] is True


def test_the_tag_tools_texts_say_what_the_brief_says():
    create = flat(contacts_module.create_contact_tag.__doc__)
    assert "CANNOT be deleted through this server or the API" in create and "do not create test tags casually" in create
    assert "never lowers one" in create and "when its main contact changes to a contact with the tag" in create and "409" in create
    update = flat(contacts_module.update_contact_tag.__doc__)
    assert "name cannot be cleared" in update.lower() and "built-in tags cannot be changed (409)" in update
    assert "unknown id is a 404" in update and "400 on name" in update
    assert "RaiseTicketPriorityId" in flat(contacts_module.list_contact_tags.__doc__)
    assert "Rows hold Id, Name and Description." not in flat(contacts_module.list_contact_tags.__doc__)


async def test_create_contact_tag_posts_the_body_reads_the_list_back_and_returns_the_row(server, mock_gorelo):
    mock_gorelo.on("POST", TAGS, envelope({"Id": 9}))
    mock_gorelo.on("GET", TAGS, envelope([tag_row(1, "Old", None, None), tag_row()]))
    result = await call_tool(
        server, "create_contact_tag", {"name": "Board", "description": "Board members", "raise_ticket_priority_id": 2}
    )
    assert result == tag_row()
    assert [r.method for r in mock_gorelo.requests] == ["POST", "GET"]
    assert mock_gorelo.requests[0].json == {"Name": "Board", "Description": "Board members", "RaiseTicketPriorityId": 2}
    assert mock_gorelo.requests[1].query == {}


async def test_create_contact_tag_sends_only_the_name_when_that_is_all_it_is_given(server, mock_gorelo):
    mock_gorelo.on("POST", TAGS, envelope({"Id": 9}))
    mock_gorelo.on("GET", TAGS, envelope([tag_row(description=None, priority=None)]))
    result = await call_tool(server, "create_contact_tag", {"name": "Board"})
    assert result["Id"] == 9 and result["RaiseTicketPriorityId"] is None
    assert mock_gorelo.requests[0].json == {"Name": "Board"}


@pytest.mark.parametrize("priority", [1, 2, 3, 4])
async def test_create_contact_tag_takes_the_four_priorities(server, mock_gorelo, priority):
    mock_gorelo.on("POST", TAGS, envelope({"Id": 9}))
    mock_gorelo.on("GET", TAGS, envelope([tag_row(priority=priority)]))
    await call_tool(server, "create_contact_tag", {"name": "Board", "description": "Board members", "raise_ticket_priority_id": priority})
    assert mock_gorelo.requests[0].json["RaiseTicketPriorityId"] == priority


@pytest.mark.parametrize("bad", [0, 5, -1, 99])
async def test_create_contact_tag_refuses_a_priority_outside_1_to_4_before_any_request(server, mock_gorelo, bad):
    text = await call_tool_error(server, "create_contact_tag", {"name": "Board", "raise_ticket_priority_id": bad})
    assert "raise_ticket_priority_id" in text and "1 Urgent, 2 High, 3 Normal, 4 Low" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", [True, "2", 2.5])
async def test_create_contact_tag_refuses_a_priority_that_is_not_a_whole_number(server, mock_gorelo, bad):
    text = await call_tool_error(server, "create_contact_tag", {"name": "Board", "raise_ticket_priority_id": bad})
    assert "raise_ticket_priority_id" in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "args, param, found",
    [
        ({"name": ""}, "name", "empty"),
        ({"name": "   "}, "name", "empty"),
        ({"name": "x" * 251}, "name", "at most 250 characters, got 251"),
        ({"name": "x", "description": "y" * 251}, "description", "at most 250 characters, got 251"),
        ({"name": "x", "description": " "}, "description", "empty"),
    ],
)
async def test_create_contact_tag_checks_the_texts_before_any_request(server, mock_gorelo, args, param, found):
    text = await call_tool_error(server, "create_contact_tag", args)
    assert param in text and found in text
    assert mock_gorelo.requests == []


async def test_create_contact_tag_accepts_the_longest_texts(server, mock_gorelo):
    name, description = "n" * 250, "d" * 250
    mock_gorelo.on("POST", TAGS, envelope({"Id": 9}))
    mock_gorelo.on("GET", TAGS, envelope([tag_row(name=name, description=description, priority=None)]))
    result = await call_tool(server, "create_contact_tag", {"name": name, "description": description})
    assert result["Name"] == name and mock_gorelo.requests[0].json == {"Name": name, "Description": description}


async def test_create_contact_tag_a_409_names_the_existing_tag(server, mock_gorelo):
    mock_gorelo.on(
        "POST", TAGS,
        {
            **error_envelope(409, [("ResourceAlreadyExists", "A contact tag named 'Board' already exists.", "Name")]),
            "DataContext": {"TraceId": TEST_TRACE_ID, "ExistingId": 4},
        },
    )
    mock_gorelo.on("GET", TAGS, envelope([tag_row(1, "VIP"), tag_row(4, "board")]))
    text = await call_tool_error(server, "create_contact_tag", {"name": "Board"})
    assert text == (
        "Gorelo rejected create_contact_tag (HTTP 409, code ResourceAlreadyExists): name: A contact tag named 'Board' "
        "already exists. The contact tag with this name already exists: Id 4 (board); use that id in tag_ids, or choose "
        f"another name. [trace {TEST_TRACE_ID}]"
    )
    assert [r.method for r in mock_gorelo.requests] == ["POST", "GET"]


async def test_create_contact_tag_a_409_whose_list_read_fails_still_points_at_the_list(server, mock_gorelo):
    mock_gorelo.on("POST", TAGS, error_envelope(409, [("ResourceAlreadyExists", "Already exists.", "Name")]))
    mock_gorelo.on("GET", TAGS, error_envelope(500, [("070500", "Boom.")]))
    text = await call_tool_error(server, "create_contact_tag", {"name": "Board"})
    assert "Already exists. A tag with this name exists already; find its Id with list_contact_tags." in text


async def test_create_contact_tag_a_400_on_name_names_the_parameter(server, mock_gorelo):
    mock_gorelo.on("POST", TAGS, error_envelope(400, [("070101", "Name is too long.", "Name")]))
    text = await call_tool_error(server, "create_contact_tag", {"name": "Board"})
    assert text == trace("Gorelo rejected create_contact_tag (HTTP 400, code 070101): name: Name is too long.")


async def test_create_contact_tag_returns_id_and_warning_when_the_read_back_fails(server, mock_gorelo):
    mock_gorelo.on("POST", TAGS, envelope({"Id": 9}))
    mock_gorelo.on("GET", TAGS, error_envelope(500, [("070500", "Boom.")]))
    result = await call_tool(server, "create_contact_tag", {"name": "Board"})
    assert set(result) == {"Id", "warning"} and result["Id"] == 9
    assert "Do not repeat the write" in result["warning"] and "HTTP 500" in result["warning"]


async def test_create_contact_tag_returns_id_and_warning_when_the_list_does_not_show_the_tag(server, mock_gorelo):
    mock_gorelo.on("POST", TAGS, envelope({"Id": 9}))
    mock_gorelo.on("GET", TAGS, envelope([tag_row(1, "VIP")]))
    result = await call_tool(server, "create_contact_tag", {"name": "Board"})
    assert set(result) == {"Id", "warning"} and "does not show tag 9" in result["warning"]


@pytest.mark.parametrize(
    "shown, found",
    [
        (tag_row(name="Other", description=None, priority=None), "Name is not what was sent"),
        (tag_row(description="Changed", priority=None), "Description is not what was sent"),
        (tag_row(description=None, priority=3), "RaiseTicketPriorityId is 3, expected None"),
    ],
)
async def test_create_contact_tag_a_row_that_differs_from_what_was_sent_is_a_write_unconfirmed_error(server, mock_gorelo, shown, found):
    mock_gorelo.on("POST", TAGS, envelope({"Id": 9}))
    mock_gorelo.on("GET", TAGS, envelope([shown]))
    text = await call_tool_error(server, "create_contact_tag", {"name": "Board"})
    assert found in text and "verify it with a read before repeating it" in text and "tag 9 was created" in text


@pytest.mark.parametrize("answer", [envelope(None), envelope({}), envelope({"Id": 0}), envelope({"Id": True})])
async def test_create_contact_tag_without_a_usable_id_is_an_unconfirmed_write(server, mock_gorelo, answer):
    mock_gorelo.on("POST", TAGS, answer)
    text = await call_tool_error(server, "create_contact_tag", {"name": "Board"})
    assert "create_contact_tag" in text and "verify it with a read before repeating it" in text
    assert [r.method for r in mock_gorelo.requests] == ["POST"]


def tag_update_routes(mock, before, after, answer=None):
    mock.on("GET", TAGS, in_order(envelope(before), envelope(after)))
    mock.on("PATCH", TAG_9, envelope({"Id": 9}) if answer is None else answer)


async def test_update_contact_tag_sends_only_what_changes_and_returns_the_reread_row(server, mock_gorelo):
    tag_update_routes(mock_gorelo, [tag_row()], [tag_row(name="Directors")])
    result = await call_tool(server, "update_contact_tag", {"tag_id": 9, "name": "Directors"})
    assert result == tag_row(name="Directors")
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH", "GET"]
    assert mock_gorelo.requests[1].json == {"Name": "Directors"} and mock_gorelo.requests[1].path == TAG_9


async def test_update_contact_tag_sends_all_three_fields_when_given(server, mock_gorelo):
    tag_update_routes(mock_gorelo, [tag_row()], [tag_row(name="Directors", description="New", priority=1)])
    await call_tool(
        server, "update_contact_tag",
        {"tag_id": 9, "name": "Directors", "description": "New", "raise_ticket_priority_id": 1},
    )
    assert patched(mock_gorelo)[0].json == {"Name": "Directors", "Description": "New", "RaiseTicketPriorityId": 1}


async def test_update_contact_tag_clear_fields_send_explicit_nulls(server, mock_gorelo):
    tag_update_routes(mock_gorelo, [tag_row()], [tag_row(description=None, priority=None)])
    result = await call_tool(
        server, "update_contact_tag", {"tag_id": 9, "clear_fields": ["description", "raise_ticket_priority_id"]}
    )
    assert patched(mock_gorelo)[0].json == {"Description": None, "RaiseTicketPriorityId": None}
    assert result["Description"] is None and result["RaiseTicketPriorityId"] is None


async def test_update_contact_tag_a_cleared_field_that_is_still_set_is_a_write_unconfirmed_error(server, mock_gorelo):
    tag_update_routes(mock_gorelo, [tag_row()], [tag_row()])
    text = await call_tool_error(server, "update_contact_tag", {"tag_id": 9, "clear_fields": ["raise_ticket_priority_id"]})
    assert "RaiseTicketPriorityId is 2, expected None" in text and "verify it with a read before repeating it" in text
    assert "before the write the tag was Name 'Board'" in text


async def test_update_contact_tag_a_changed_field_that_was_not_sent_is_a_mismatch(server, mock_gorelo):
    tag_update_routes(mock_gorelo, [tag_row()], [tag_row(name="Directors", description="Surprise")])
    text = await call_tool_error(server, "update_contact_tag", {"tag_id": 9, "name": "Directors"})
    assert "Description is not what was sent" in text


async def test_update_contact_tag_a_name_that_did_not_change_is_a_mismatch(server, mock_gorelo):
    tag_update_routes(mock_gorelo, [tag_row()], [tag_row()])
    text = await call_tool_error(server, "update_contact_tag", {"tag_id": 9, "name": "Directors"})
    assert "Name is not what was sent" in text


async def test_update_contact_tag_an_answer_with_another_id_is_refused(server, mock_gorelo):
    tag_update_routes(mock_gorelo, [tag_row()], [tag_row()], answer=envelope({"Id": 10}))
    text = await call_tool_error(server, "update_contact_tag", {"tag_id": 9, "name": "Directors"})
    assert "answered with Id 10" in text and "verify it with a read before repeating it" in text


async def test_update_contact_tag_returns_id_and_warning_when_the_read_back_fails(server, mock_gorelo):
    mock_gorelo.on("GET", TAGS, in_order(envelope([tag_row()]), error_envelope(500, [("070500", "Boom.")])))
    mock_gorelo.on("PATCH", TAG_9, envelope({"Id": 9}))
    result = await call_tool(server, "update_contact_tag", {"tag_id": 9, "name": "Directors"})
    assert set(result) == {"Id", "warning"} and "HTTP 500" in result["warning"]


async def test_update_contact_tag_for_a_tag_the_list_does_not_show_still_lets_gorelo_decide(server, mock_gorelo):
    mock_gorelo.on("GET", TAGS, in_order(envelope([]), envelope([tag_row(name="Directors")])))
    mock_gorelo.on("PATCH", TAG_9, envelope({"Id": 9}))
    result = await call_tool(server, "update_contact_tag", {"tag_id": 9, "name": "Directors"})
    assert result["Name"] == "Directors"


@pytest.mark.parametrize(
    "args, found",
    [
        ({"tag_id": 9}, "nothing to update"),
        ({"tag_id": 9, "name": "Same", "clear_fields": ["name"]}, "clear_fields"),
        ({"tag_id": 9, "clear_fields": ["name"]}, "Input should be 'description' or 'raise_ticket_priority_id'"),
        ({"tag_id": 9, "clear_fields": []}, "must not be an empty list"),
        ({"tag_id": 9, "clear_fields": ["bogus"]}, "clear_fields"),
        ({"tag_id": 9, "description": "x", "clear_fields": ["description"]}, "cannot be given a value and listed in clear_fields"),
        ({"tag_id": 9, "raise_ticket_priority_id": 2, "clear_fields": ["raise_ticket_priority_id"]}, "cannot be given a value"),
        ({"tag_id": 9, "name": ""}, "name: must not be empty"),
        ({"tag_id": 9, "name": "x" * 251}, "name: at most 250 characters, got 251"),
        ({"tag_id": 9, "description": "y" * 251}, "description: at most 250 characters"),
        ({"tag_id": 9, "raise_ticket_priority_id": 0}, "raise_ticket_priority_id"),
        ({"tag_id": 9, "raise_ticket_priority_id": 5}, "raise_ticket_priority_id"),
        ({"tag_id": 0, "name": "x"}, "tag_id"),
        ({"tag_id": -3, "name": "x"}, "tag_id"),
        ({"tag_id": True, "name": "x"}, "tag_id"),
        ({"tag_id": "9", "name": "x"}, "tag_id"),
    ],
)
async def test_update_contact_tag_refuses_bad_input_before_any_request(server, mock_gorelo, args, found):
    text = await call_tool_error(server, "update_contact_tag", args)
    assert found in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize(
    "status, code, prop, text_in",
    [
        (409, "ResourceUpdateBlocked", None, "HTTP 409, code ResourceUpdateBlocked"),
        (404, "070404", None, "HTTP 404"),
        (400, "070101", "Name", "name: Name is used by another tag."),
    ],
)
async def test_update_contact_tag_maps_the_refusals_of_gorelo(server, mock_gorelo, status, code, prop, text_in):
    mock_gorelo.on("GET", TAGS, envelope([tag_row()]))
    mock_gorelo.on("PATCH", TAG_9, error_envelope(status, [(code, "Name is used by another tag.", prop)]))
    text = await call_tool_error(server, "update_contact_tag", {"tag_id": 9, "name": "Directors"})
    assert text_in in text and "update_contact_tag" in text
    assert [r.method for r in mock_gorelo.requests] == ["GET", "PATCH"]


async def test_update_contact_tag_a_400_on_the_path_id_names_tag_id(server, mock_gorelo):
    mock_gorelo.on("GET", TAGS, envelope([]))
    mock_gorelo.on("PATCH", TAG_9, error_envelope(400, [("070101", "The id is not valid.", "tagId")]))
    text = await call_tool_error(server, "update_contact_tag", {"tag_id": 9, "name": "x"})
    assert "tag_id: The id is not valid." in text


def test_the_tag_tools_are_registered_with_the_right_kind_and_hints():
    create = next(s for s in REGISTRY.specs if s.name == "create_contact_tag")
    update = next(s for s in REGISTRY.specs if s.name == "update_contact_tag")
    assert create.kind == "write" and update.kind == "write"
    assert not create.destructive_hint and update.destructive_hint is True
    assert update.field_map["tag_id"] == "tagId"


async def test_create_contact_tag_accepts_an_empty_description_and_a_padded_name_in_the_read_back(server, mock_gorelo):
    mock_gorelo.on("POST", TAGS, envelope({"Id": 9}))
    mock_gorelo.on("GET", TAGS, envelope([tag_row(name="  Board ", description="", priority=None)]))
    result = await call_tool(server, "create_contact_tag", {"name": "Board"})
    assert result["Id"] == 9 and result["Name"] == "  Board "


async def test_create_contact_tag_a_boolean_priority_in_the_read_back_is_not_the_number_sent(server, mock_gorelo):
    mock_gorelo.on("POST", TAGS, envelope({"Id": 9}))
    mock_gorelo.on("GET", TAGS, envelope([tag_row(description=None, priority=True)]))
    text = await call_tool_error(server, "create_contact_tag", {"name": "Board", "raise_ticket_priority_id": 1})
    assert "RaiseTicketPriorityId is True, expected 1" in text and "verify it with a read before repeating it" in text


async def test_update_contact_tag_a_boolean_priority_in_the_read_back_is_a_mismatch(server, mock_gorelo):
    tag_update_routes(mock_gorelo, [tag_row()], [tag_row(priority=True)])
    text = await call_tool_error(server, "update_contact_tag", {"tag_id": 9, "raise_ticket_priority_id": 1})
    assert "RaiseTicketPriorityId is True, expected 1" in text


async def test_update_contact_tag_returns_id_and_warning_when_the_read_back_does_not_show_the_tag(server, mock_gorelo):
    tag_update_routes(mock_gorelo, [tag_row()], [tag_row(1, "VIP")])
    result = await call_tool(server, "update_contact_tag", {"tag_id": 9, "name": "Directors"})
    assert set(result) == {"Id", "warning"} and result["Id"] == 9 and "does not show tag 9" in result["warning"]


async def test_create_contact_tag_a_409_with_several_case_variants_names_all_their_ids(server, mock_gorelo):
    mock_gorelo.on("POST", TAGS, error_envelope(409, [("ResourceAlreadyExists", "Already exists.", "Name")]))
    mock_gorelo.on("GET", TAGS, envelope([tag_row(4, "board"), tag_row(5, "BOARD"), tag_row(1, "VIP")]))
    text = await call_tool_error(server, "create_contact_tag", {"name": "Board"})
    assert "Several contact tags match this name ignoring case: Id 4 (board), Id 5 (BOARD)" in text
    assert "No listed contact tag" not in text

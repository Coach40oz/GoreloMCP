"""tools/closeout.py: close_out_ticket (log time, add a private note, set the status). Offline: MockGorelo plus an in-process client."""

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
    uid,
)

import tools  # noqa: F401  (importing the package registers every tool)
from tools._common import REGISTRY

pytestmark = pytest.mark.anyio

EM_DASH, EN_DASH = chr(0x2014), chr(0x2013)
TICKET = uid(1)
TICKET_PATH = f"/v1/tickets/{TICKET}"
ENTRY_ID = 561400
COMMENT_ID = uid(77)
STATUS_CLOSED = 4
STATUS_SOLVED = 3
STATUSES = [
    {"Id": 1, "Name": "New", "BaseStatus": {"Id": 1, "Name": "New"}},
    {"Id": 2, "Name": "Open", "BaseStatus": {"Id": 2, "Name": "Open"}},
    {"Id": 3, "Name": "Solved", "BaseStatus": {"Id": 3, "Name": "Solved"}},
    {"Id": 4, "Name": "Closed", "BaseStatus": {"Id": 4, "Name": "Closed"}},
    {"Id": 5, "Name": "Archived closed", "BaseStatus": {"Id": 4, "Name": "Closed"}},
]
BASE = {
    "ticket_id": TICKET,
    "status_id": STATUS_CLOSED,
    "user_id": 9201,
    "started_on": "2026-12-18T14:00:00Z",
    "ended_on": "2026-12-18T15:00:00Z",
    "billable_status_id": 1,
    "time_comment": "Replaced the switch",
    "note": "<p>Done, client told by phone.</p>",
}
LINE_REFUSAL = (
    "Service line 12 is not available for client 5001: it must exist, be active, fall within its contract dates and cover labour"
)


def ticket_detail(status_id=2, **overrides):
    override = {"ServiceLine": None, "BillingRole": None, "WorkType": None, "BillableStatus": None}
    detail = {
        "Id": TICKET,
        "Number": 1234,
        "DisplayNumber": "TCK-1234",
        "ClientId": 5001,
        "LocationId": None,
        "Status": {"Id": status_id, "Name": dict((s["Id"], s["Name"]) for s in STATUSES)[status_id]},
        "BillingOverride": override,
    }
    detail.update(overrides)
    return detail


def time_entry(entry_id=ENTRY_ID, **overrides):
    record = {
        "Id": entry_id,
        "Ticket": {"Id": TICKET, "Number": "1234", "Title": "Printer offline"},
        "Task": None,
        "User": {"Id": 9201, "Name": "Alex Example"},
        "StartedOn": "2026-12-18T14:00:00Z",
        "EndedOn": "2026-12-18T15:00:00Z",
        "ActualHours": 1.0,
        "BillableStatus": {"Id": 1, "Name": "Billable"},
        "ServiceLine": {"Id": 77, "Name": "Managed Services"},
        "Comment": "Replaced the switch",
    }
    record.update(overrides)
    return record


COMMENT = {"Id": COMMENT_ID, "Body": "<p>Done, client told by phone.</p>", "ConversationType": {"Id": 2, "Name": "Private"}}


def on_all(mock_gorelo, *, status_id=2, existing=(), ticket_after=None, **replace):
    """Routes for a clean run. `existing` are the entries GET /v1/time-entries answers with. A route that a test wants
    to answer differently is passed by name (ticket, statuses, entries, post_entry, get_entry, post_comment, get_comment,
    patch, contracts): a route registered first wins in MockGorelo, so a test never registers one twice."""
    routes = {
        "ticket": ("GET", TICKET_PATH, in_order(envelope(ticket_detail(status_id)), envelope(ticket_after or ticket_detail(STATUS_CLOSED)))),
        "statuses": ("GET", "/v1/tickets/statuses", envelope(STATUSES)),
        "entries": ("GET", "/v1/time-entries", paged_envelope(list(existing))),
        "post_entry": ("POST", "/v1/time-entries", envelope({"Id": ENTRY_ID})),
        "get_entry": ("GET", f"/v1/time-entries/{ENTRY_ID}", envelope(time_entry())),
        "post_comment": ("POST", f"{TICKET_PATH}/comments", envelope({"Id": COMMENT_ID})),
        "get_comment": ("GET", f"{TICKET_PATH}/comments/{COMMENT_ID}", envelope(COMMENT)),
        "patch": ("PATCH", TICKET_PATH, envelope({"Id": TICKET})),
    }
    for name, response in replace.items():
        assert name in routes or name in ("contracts", "lookup"), name
        if name in routes:
            routes[name] = (routes[name][0], routes[name][1], response)
    for method, path, response in routes.values():
        mock_gorelo.on(method, path, response)
    if "contracts" in replace:
        mock_gorelo.on("GET", "/v1/contracts", replace["contracts"])
    if "lookup" in replace:
        mock_gorelo.on("GET", "/v1/tickets", replace["lookup"])


def log(mock_gorelo):
    return [(r.method, r.path) for r in mock_gorelo.requests]


def writes(mock_gorelo):
    return [(r.method, r.path) for r in mock_gorelo.requests if r.method != "GET"]


@pytest.fixture
def server(server_factory):
    return server_factory()


# --------------------------------------------------------------------------
# Declaration
# --------------------------------------------------------------------------


def declared():
    return {spec.name: spec for spec in REGISTRY.specs}["close_out_ticket"]


def test_it_is_a_plain_write_in_the_time_toolset():
    spec = declared()
    assert (spec.kind, spec.toolset, spec.destructive_hint) == ("write", "time", False)
    assert spec.fn.__module__ == "tools.closeout"
    assert set(spec.ops) == {
        "GET /v1/tickets",
        "GET /v1/tickets/{ticketId}",
        "GET /v1/tickets/statuses",
        "GET /v1/time-entries",
        "GET /v1/contracts",
        "POST /v1/time-entries",
        "GET /v1/time-entries/{timeEntryId}",
        "POST /v1/tickets/{ticketId}/comments",
        "GET /v1/tickets/{ticketId}/comments/{commentId}",
        "PATCH /v1/tickets/{ticketId}",
    }


def test_every_declared_op_exists_and_none_is_forbidden(spec_index):
    from gorelo_client import FORBIDDEN_OPS

    for op in declared().ops:
        assert op in spec_index.ops and op not in FORBIDDEN_OPS


async def test_it_is_registered_without_the_destructive_flag_and_only_in_the_time_toolset(server_factory):
    assert "close_out_ticket" in {t.name for t in await list_tools(server_factory(destructive=False))}
    assert "close_out_ticket" in {t.name for t in await list_tools(server_factory(toolsets={"time"}))}
    assert "close_out_ticket" not in {t.name for t in await list_tools(server_factory(toolsets={"core", "tickets"}))}


async def test_the_schema_has_no_way_to_post_a_public_comment(server_factory):
    tool = {t.name: t for t in await list_tools(server_factory())}["close_out_ticket"]
    properties = set(tool.inputSchema["properties"])
    assert properties == {
        "ticket_id", "status_id", "user_id", "started_on", "ended_on", "actual_hours", "billable_status_id", "billing_role_id",
        "work_type_id", "service_line_id", "no_service_line", "auto_service_line", "time_comment", "note", "send_email",
    }
    for forbidden in ("conversation_type", "conversation_id", "created_on", "created_by_name", "attachments", "distance", "task_id"):
        assert forbidden not in properties
    assert tool.inputSchema["required"] == ["ticket_id", "status_id", "user_id"]
    for param, schema in tool.inputSchema["properties"].items():
        assert schema.get("description") and len(schema["description"]) <= 220, param
        assert EM_DASH not in schema["description"] and EN_DASH not in schema["description"]


async def test_the_role_and_work_type_texts_say_what_a_missing_one_means(server_factory):
    """A chat that is told nothing about the default asks the user about both: the text says what create_time_entry says."""
    tool = {t.name: t for t in await list_tools(server_factory())}["close_out_ticket"]
    create = {t.name: t for t in await list_tools(server_factory())}["create_time_entry"]
    for param in ("billing_role_id", "work_type_id"):
        text = tool.inputSchema["properties"][param]["description"]
        assert "Default: ticket's, else user's, else the provider's first." in text, param
        assert text == create.inputSchema["properties"][param]["description"], param


async def test_the_description_says_what_the_chat_must_know(server_factory):
    tool = {t.name: t for t in await list_tools(server_factory())}["close_out_ticket"]
    text = " ".join(tool.description.split())
    assert len(tool.description) <= 900 and EM_DASH not in text and EN_DASH not in text
    for fragment in (
        "log time, add a private note (optional), set the status, in that order",
        "refuses time on a closed ticket",
        "the status comes last",
        "billable_status_id is never guessed",
        "the note is always Private and emails nobody",
        "the status change may email the ticket's contact",
        "send_email=false skips it",
        "nothing is retried or undone",
        "Do NOT call close_out_ticket again",
        "create_ticket_comment and update_ticket",
        "Side effects:",
    ):
        assert fragment in text, fragment
    assert tool.annotations.readOnlyHint is False and tool.annotations.destructiveHint is False


async def test_a_missing_billable_status_is_named_in_the_parameter_text_and_in_the_refused_up_front_list(server_factory):
    tool = {t.name: t for t in await list_tools(server_factory())}["close_out_ticket"]
    assert tool.inputSchema["properties"]["billable_status_id"]["description"].startswith("Required. ")
    text = " ".join(tool.description.split())
    assert "Refused up front: no billable_status_id, a Closed ticket," in text


# --------------------------------------------------------------------------
# Success
# --------------------------------------------------------------------------


async def test_success_with_a_note_runs_the_exact_requests_in_the_fixed_order(server, mock_gorelo):
    on_all(mock_gorelo)
    result = await call_tool(server, "close_out_ticket", BASE)
    assert log(mock_gorelo) == [
        ("GET", TICKET_PATH),  # status of the ticket
        ("GET", "/v1/tickets/statuses"),  # once
        ("GET", "/v1/time-entries"),  # the repeat check (always runs)
        ("POST", "/v1/time-entries"),
        ("GET", f"/v1/time-entries/{ENTRY_ID}"),
        ("POST", f"{TICKET_PATH}/comments"),
        ("GET", f"{TICKET_PATH}/comments/{COMMENT_ID}"),
        ("PATCH", TICKET_PATH),
        ("GET", TICKET_PATH),
    ]
    assert result["completed"] == ["time_entry", "note", "status"]
    assert result["time_entry"] == time_entry()
    assert result["note"] == COMMENT
    assert result["ticket"] == ticket_detail(STATUS_CLOSED)
    assert set(result) == {"completed", "time_entry", "note", "ticket"}
    check = mock_gorelo.requests[2]
    assert check.query == {"TicketIds": TICKET, "UserIds": "9201", "PageSize": "200"}
    assert mock_gorelo.requests[3].json == {
        "TicketId": TICKET,
        "UserId": 9201,
        "StartedOn": "2026-12-18T14:00:00Z",
        "EndedOn": "2026-12-18T15:00:00Z",
        "BillableStatusId": 1,
        "Comment": "Replaced the switch",
    }
    assert mock_gorelo.requests[5].json == {"Body": "<p>Done, client told by phone.</p>", "ConversationTypeId": 2}
    assert mock_gorelo.requests[7].json == {"StatusId": STATUS_CLOSED}


async def test_success_without_a_note_posts_no_comment(server, mock_gorelo):
    on_all(mock_gorelo)
    result = await call_tool(server, "close_out_ticket", {k: v for k, v in BASE.items() if k != "note"})
    assert result["completed"] == ["time_entry", "status"] and "note" not in result
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries"), ("PATCH", TICKET_PATH)]
    assert not [r for r in mock_gorelo.requests if r.path.endswith("/comments")]


async def test_the_note_is_always_private_and_never_asks_for_an_email(server, mock_gorelo):
    on_all(mock_gorelo)
    await call_tool(server, "close_out_ticket", {**BASE, "send_email": False})
    body = mock_gorelo.calls("POST", f"{TICKET_PATH}/comments")[0].json
    assert body == {"Body": "<p>Done, client told by phone.</p>", "ConversationTypeId": 2}
    assert "SendEmail" not in body and "ConversationId" not in body and "CreatedOn" not in body


@pytest.mark.parametrize(
    "extra, body",
    [({}, {"StatusId": STATUS_CLOSED}), ({"send_email": False}, {"StatusId": STATUS_CLOSED, "SendEmail": False}),
     ({"send_email": True}, {"StatusId": STATUS_CLOSED, "SendEmail": True})],
)
async def test_send_email_goes_to_the_status_change_only_when_given(server, mock_gorelo, extra, body):
    on_all(mock_gorelo)
    await call_tool(server, "close_out_ticket", {**BASE, **extra})
    assert mock_gorelo.calls("PATCH", TICKET_PATH)[0].json == body


async def test_a_display_number_is_looked_up_first(server, mock_gorelo):
    on_all(mock_gorelo, lookup=paged_envelope([{"Id": TICKET, "Number": 1234, "DisplayNumber": "TCK-1234", "Title": "x"}]))
    result = await call_tool(server, "close_out_ticket", {**BASE, "ticket_id": "TCK-1234"})
    assert log(mock_gorelo)[0] == ("GET", "/v1/tickets") and mock_gorelo.requests[0].query["Query"] == "TCK-1234"
    assert result["completed"] == ["time_entry", "note", "status"]
    assert mock_gorelo.calls("POST", "/v1/time-entries")[0].json["TicketId"] == TICKET


async def test_a_bare_number_is_looked_up_too(server, mock_gorelo):
    on_all(mock_gorelo, lookup=paged_envelope([{"Id": TICKET, "Number": 1234, "DisplayNumber": "TCK-1234", "Title": "x"}]))
    result = await call_tool(server, "close_out_ticket", {**BASE, "ticket_id": 1234})
    assert result["completed"][-1] == "status"


async def test_it_works_with_the_tickets_toolset_off(server_factory, mock_gorelo):
    on_all(mock_gorelo)
    result = await call_tool(server_factory(toolsets={"time"}), "close_out_ticket", BASE)
    assert result["completed"] == ["time_entry", "note", "status"]


async def test_a_failed_time_read_back_still_counts_the_time_entry_as_done(server, mock_gorelo):
    on_all(mock_gorelo, get_entry=error_envelope(500, [("070500", "boom")]))
    result = await call_tool(server, "close_out_ticket", BASE)
    assert result["completed"] == ["time_entry", "note", "status"]
    assert result["time_entry"]["Id"] == ENTRY_ID and "warning" in result["time_entry"]
    assert len(mock_gorelo.calls("POST", "/v1/time-entries")) == 1


async def test_a_status_the_ticket_does_not_read_back_gets_a_warning(server, mock_gorelo):
    on_all(mock_gorelo, ticket_after=ticket_detail(2))
    result = await call_tool(server, "close_out_ticket", BASE)
    assert result["completed"][-1] == "status"
    assert "reads back with status 2 and not the requested 4" in result["ticket"]["warning"]
    assert len(mock_gorelo.calls("PATCH", TICKET_PATH)) == 1


async def test_auto_service_line_is_chosen_before_the_first_write(server, mock_gorelo):
    contracts = [
        {
            "Id": 10, "ClientId": 5001, "Name": "Support", "Status": {"Id": 1, "Name": "Active"}, "IsForAllLocations": True,
            "LocationIds": [], "StartDate": "2020-01-01", "EndDate": None,
            "ServiceLines": [{"Id": 901, "Name": "Remote", "LaborTerms": {"Id": 2, "Name": "Hourly"}}],
        }
    ]
    on_all(
        mock_gorelo,
        contracts=paged_envelope(contracts),
        ticket=in_order(envelope(ticket_detail()), envelope(ticket_detail()), envelope(ticket_detail(STATUS_CLOSED))),
        get_entry=envelope(time_entry(ServiceLine={"Id": 901, "Name": "Remote"})),
    )
    await call_tool(server, "close_out_ticket", {**BASE, "auto_service_line": True})
    first_write = next(i for i, (method, _) in enumerate(log(mock_gorelo)) if method != "GET")
    assert ("GET", "/v1/contracts") in log(mock_gorelo)[:first_write]
    assert mock_gorelo.calls("POST", "/v1/time-entries")[0].json["ServiceLineId"] == 901


async def test_an_ambiguous_auto_service_line_refuses_before_any_write(server, mock_gorelo):
    two = {
        "Id": 10, "ClientId": 5001, "Name": "Support", "Status": {"Id": 1, "Name": "Active"}, "IsForAllLocations": True,
        "LocationIds": [], "StartDate": "2020-01-01", "EndDate": None,
        "ServiceLines": [
            {"Id": 901, "Name": "A", "LaborTerms": {"Id": 2, "Name": "Hourly"}},
            {"Id": 902, "Name": "B", "LaborTerms": {"Id": 2, "Name": "Hourly"}},
        ],
    }
    on_all(mock_gorelo, contracts=paged_envelope([two]), ticket=envelope(ticket_detail()))
    text = await call_tool_error(server, "close_out_ticket", {**BASE, "auto_service_line": True})
    assert "pass service_line_id" in text
    assert writes(mock_gorelo) == []


# --------------------------------------------------------------------------
# Refusals before any write
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args, fragment",
    [
        ({"ticket_id": "{" + TICKET + "}"}, "ticket_id: the ticket GUID is malformed"),
        ({"user_id": 0}, "user_id: expected a positive whole number"),
        ({"status_id": 0}, "status_id: expected a positive whole number"),
        ({"started_on": "2026-12-18T14:00:00"}, "started_on: '2026-12-18T14:00:00' has no UTC offset"),
        ({"ended_on": "2026-12-18T13:00:00Z"}, "ended_on: must be later than started_on"),
        ({"ended_on": None}, "give at least two of them"),
        (
            {"billable_status_id": None},
            "billable_status_id: required here, 1 Billable, 2 No charge or 3 Non-billable; ask the user which (a default set "
            "on the ticket, if any, is in get_ticket, BillingOverride). Nothing was written",
        ),
        ({"billable_status_id": 7}, "billable_status_id: must be one of 1 (Billable), 2 (No charge), 3 (Non-billable), got 7"),
        ({"time_comment": "  "}, "time_comment: "),
        ({"note": "  "}, "note: "),
        ({"service_line_id": 12, "no_service_line": True}, "no_service_line: cannot be true together with service_line_id"),
        ({"auto_service_line": True, "service_line_id": 12}, "auto_service_line: cannot be true together"),
    ],
)
async def test_bad_input_is_refused_with_zero_requests(server, mock_gorelo, args, fragment):
    on_all(mock_gorelo)
    arguments = {k: v for k, v in {**BASE, **args}.items() if v is not None}
    text = await call_tool_error(server, "close_out_ticket", arguments)
    assert fragment in text
    assert mock_gorelo.requests == []


@pytest.mark.parametrize("bad", [True, "4", 4.0])
async def test_a_status_id_that_is_not_a_whole_number_is_refused_by_the_schema(server, mock_gorelo, bad):
    text = await call_tool_error(server, "close_out_ticket", {**BASE, "status_id": bad})
    assert "status_id" in text and mock_gorelo.requests == []


async def test_a_closed_ticket_is_refused_and_nothing_is_written(server, mock_gorelo):
    on_all(mock_gorelo, status_id=STATUS_CLOSED)
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "already Closed" in text and "refuses time on a closed ticket" in text
    assert "TCK-1234" in text and "Nothing was written" in text
    # the first thing it says: if this close-out was just done there is nothing left to do (a second call of one turn
    # meets this refusal); the way for a ticket that only needs time keeps the closing date and emails nobody
    assert text.index("nothing is left to do: check list_time_entries") < text.index("If the ticket only needs time")
    assert writes(mock_gorelo) == []
    assert ("GET", "/v1/time-entries") not in log(mock_gorelo)  # refused before the repeat check


async def test_the_closed_ticket_refusal_gives_the_path_that_keeps_the_closing_date_with_the_tickets_closed_on(server, mock_gorelo):
    on_all(mock_gorelo, status_id=STATUS_CLOSED, ticket=envelope(ticket_detail(STATUS_CLOSED, ClosedOn="2026-12-10T14:00:00Z")))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    path = [
        "do not call close_out_ticket: ask the user",
        "update_ticket to an open status other than New with send_email=false",
        "create_time_entry",
        f"update_ticket back to status_id={STATUS_CLOSED} with closed_on=2026-12-10T14:00:00Z",
        "keeps the closing date and emails nobody",
        "Reopen it and call close_out_ticket only when it should count as closed today",
    ]
    positions = [text.index(step) for step in path]
    assert positions == sorted(positions)
    assert "then call close_out_ticket again" not in text and "OTHER work" not in text
    assert text.endswith("Nothing was written")
    assert len(text) < 800 and EM_DASH not in text and EN_DASH not in text
    assert writes(mock_gorelo) == []


async def test_the_closed_ticket_refusal_says_where_to_read_closed_on_when_the_ticket_has_none(server, mock_gorelo):
    on_all(mock_gorelo, status_id=STATUS_CLOSED)  # ticket_detail carries no ClosedOn
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "closed_on set to the ticket's ClosedOn (get_ticket)" in text and "closed_on=None" not in text


async def test_any_status_with_the_closed_base_status_counts_as_closed(server, mock_gorelo):
    on_all(mock_gorelo, status_id=5)
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "already Closed" in text and writes(mock_gorelo) == []


async def test_an_unknown_status_id_is_refused_with_the_valid_ones(server, mock_gorelo):
    on_all(mock_gorelo)
    text = await call_tool_error(server, "close_out_ticket", {**BASE, "status_id": 99})
    assert "status_id: 99 is not a status of this account" in text and "3 Solved" in text and "Nothing was written" in text
    assert writes(mock_gorelo) == []
    assert len(mock_gorelo.calls("GET", "/v1/tickets/statuses")) == 1  # the list is read once


async def test_a_ticket_status_that_is_not_in_the_list_is_a_shape_error_and_writes_nothing(server, mock_gorelo):
    on_all(mock_gorelo, ticket=envelope(ticket_detail(2, Status={"Id": 88, "Name": "Mystery"})))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "not in the status list" in text and writes(mock_gorelo) == []


async def test_a_ticket_with_no_readable_status_is_a_shape_error(server, mock_gorelo):
    on_all(mock_gorelo, ticket=envelope(ticket_detail(2, Status=None)))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "Status" in text and writes(mock_gorelo) == []


async def test_an_unknown_ticket_number_is_refused_before_any_write(server, mock_gorelo):
    on_all(mock_gorelo, lookup=paged_envelope([]))
    text = await call_tool_error(server, "close_out_ticket", {**BASE, "ticket_id": "TCK-9999"})
    assert "ticket_id" in text and "TCK-9999" in text
    assert writes(mock_gorelo) == []


async def test_a_missing_ticket_404_is_refused_before_any_write(server, mock_gorelo):
    on_all(mock_gorelo, ticket=error_envelope(404, [("070404", "Ticket not found.")]))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "404" in text and writes(mock_gorelo) == []


async def test_a_repeat_with_the_same_user_and_start_is_refused(server, mock_gorelo):
    on_all(mock_gorelo, existing=[time_entry(500, StartedOn="2026-12-18T14:00:00+00:00")])
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "user 9201 already has time entry 500" in text and "would log the time twice" in text and "Nothing was written" in text
    # a second call of one turn lands here: the same work is checked first and only what is missing is done
    assert "If it is the same work, check list_ticket_comments and get_ticket first and do only what is missing" in text
    assert "if it is other work, give a different start (started_on)" in text
    assert writes(mock_gorelo) == []


async def test_another_user_or_another_start_is_not_a_repeat(server, mock_gorelo):
    other_user = time_entry(500, User={"Id": 9999, "Name": "Sam"})
    other_start = time_entry(501, StartedOn="2026-12-18T14:01:00Z")
    on_all(mock_gorelo, existing=[other_user, other_start])
    result = await call_tool(server, "close_out_ticket", BASE)
    assert result["completed"] == ["time_entry", "note", "status"]


async def test_without_started_on_the_repeat_check_still_runs_and_uses_the_derived_start(server, mock_gorelo):
    on_all(mock_gorelo)
    args = {k: v for k, v in BASE.items() if k not in ("started_on", "ended_on")}
    args.update({"ended_on": "2026-12-18T15:00:00Z", "actual_hours": 1.0})
    result = await call_tool(server, "close_out_ticket", args)
    assert result["completed"] == ["time_entry", "note", "status"]
    assert ("GET", "/v1/time-entries") in log(mock_gorelo)[:log(mock_gorelo).index(("POST", "/v1/time-entries"))]


async def test_the_same_call_twice_without_started_on_is_refused_the_second_time_with_zero_writes(server, mock_gorelo):
    args = {k: v for k, v in BASE.items() if k != "started_on"}
    args["actual_hours"] = 1.0
    listed = []  # the entries that GET /v1/time-entries lists: empty before the first call, the logged entry after it

    def entries(request):
        return paged_envelope(list(listed))

    on_all(
        mock_gorelo,
        entries=entries,
        ticket=in_order(envelope(ticket_detail()), envelope(ticket_detail(STATUS_CLOSED)), envelope(ticket_detail())),
    )
    await call_tool(server, "close_out_ticket", args)
    assert len(writes(mock_gorelo)) == 3
    # the entry that the first call logged is now listed, with the start Gorelo derived (14:00 = 15:00 minus 1 h)
    listed.append(time_entry(ENTRY_ID, StartedOn="2026-12-18T14:00:00.0000000+00:00"))
    mock_gorelo.requests.clear()
    text = await call_tool_error(server, "close_out_ticket", args)
    assert f"user 9201 already has time entry {ENTRY_ID}" in text and "ended_on minus actual_hours puts the start" in text
    assert "2026-12-18T14:00:00Z" in text and "Nothing was written" in text
    assert writes(mock_gorelo) == []


async def test_a_derived_start_that_differs_passes(server, mock_gorelo):
    on_all(mock_gorelo, existing=[time_entry(500, StartedOn="2026-12-18T13:59:00Z")])
    args = {k: v for k, v in BASE.items() if k != "started_on"}
    args["actual_hours"] = 1.0
    result = await call_tool(server, "close_out_ticket", args)
    assert result["completed"] == ["time_entry", "note", "status"]


async def test_a_derived_start_with_fractional_hours_is_compared_to_the_second(server, mock_gorelo):
    # 0.3333 h = 1199.88 s: 15:00:00 minus that is 14:40:00.12, the entry stored with a start of 14:40:00 is the same start
    args = {k: v for k, v in BASE.items() if k != "started_on"}
    args.update({"ended_on": "2026-12-18T15:00:00Z", "actual_hours": 0.3333})
    on_all(mock_gorelo, existing=[time_entry(500, StartedOn="2026-12-18T14:40:00Z")])
    text = await call_tool_error(server, "close_out_ticket", args)
    assert "already has time entry 500" in text and "starts at 2026-12-18T14:40:00Z" in text
    assert writes(mock_gorelo) == []


async def test_a_derived_start_a_whole_second_away_is_another_entry(server, mock_gorelo):
    args = {k: v for k, v in BASE.items() if k != "started_on"}
    args.update({"ended_on": "2026-12-18T15:00:00Z", "actual_hours": 0.3333})
    on_all(mock_gorelo, existing=[time_entry(500, StartedOn="2026-12-18T14:40:02Z")])
    result = await call_tool(server, "close_out_ticket", args)
    assert result["completed"] == ["time_entry", "note", "status"]


async def test_an_hours_value_too_large_to_derive_a_start_is_refused_before_any_request(server, mock_gorelo):
    on_all(mock_gorelo)
    args = {k: v for k, v in BASE.items() if k != "started_on"}
    args["actual_hours"] = 1e12
    text = await call_tool_error(server, "close_out_ticket", args)
    assert "actual_hours" in text and mock_gorelo.requests == []


async def test_an_incomplete_repeat_check_is_a_shape_error_not_a_pass(server, mock_gorelo):
    on_all(mock_gorelo, entries=paged_envelope(["not an object"]))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "not an object" in text and writes(mock_gorelo) == []


# --------------------------------------------------------------------------
# A step that stops the run
# --------------------------------------------------------------------------

DO_NOT = "Next: do not call close_out_ticket again; "
CHECK = "first check with "


async def test_a_refused_time_entry_stops_the_run_with_nothing_written(server, mock_gorelo):
    on_all(mock_gorelo, post_entry=error_envelope(400, [("070101", LINE_REFUSAL, "ServiceLineId")]))
    text = await call_tool_error(server, "close_out_ticket", {**BASE, "service_line_id": 12})
    assert "stopped at step 1 of 3 (time entry)" in text
    assert f"service_line_id: {LINE_REFUSAL}" in text  # Gorelo's message kept
    assert "Do not repeat this call unchanged" in text and "get_contract" in text and "auto_service_line" in text
    assert "Done: nothing was written." in text
    assert "Not done: time entry, private note, status change." in text
    assert "do not call close_out_ticket again" in text and "log the time with create_time_entry" in text
    assert "Not confirmed" not in text
    assert f"[trace {TEST_TRACE_ID}]" in text.split("Done:")[0]  # Gorelo's trace id stays with its message
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries")]  # nothing else, nothing retried


async def test_an_unconfirmed_time_entry_stops_the_run_and_says_to_check_first(server, mock_gorelo):
    on_all(mock_gorelo, post_entry=httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "stopped at step 1 of 3 (time entry)" in text and "Gorelo did not confirm" in text
    assert "Not confirmed: the time entry" in text and "Done: nothing confirmed." in text
    assert "Not done: private note, status change." in text
    assert DO_NOT in text and CHECK in text
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries")]


async def test_a_time_entry_answer_without_an_id_is_unconfirmed(server, mock_gorelo):
    on_all(mock_gorelo, post_entry=envelope({}))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "Not confirmed: the time entry" in text and DO_NOT in text
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries")]


async def test_a_refused_note_stops_after_the_time_entry_and_lists_it(server, mock_gorelo):
    on_all(mock_gorelo, post_comment=error_envelope(400, [("070101", "Body is too long.", "Body")]))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "stopped at step 2 of 3 (private note)" in text and "note: Body is too long." in text
    assert f"Done: time entry {ENTRY_ID}, 1.0 h." in text
    assert "Not done: private note, status change." in text
    assert DO_NOT in text and "Not confirmed" not in text
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries"), ("POST", f"{TICKET_PATH}/comments")]


async def test_an_unconfirmed_note_stops_the_run(server, mock_gorelo):
    on_all(mock_gorelo, post_comment=error_envelope(500, [("070500", "Internal error")]))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "stopped at step 2 of 3 (private note)" in text
    assert f"Done: time entry {ENTRY_ID}, 1.0 h." in text
    assert "Not confirmed: the private note" in text and "Not done: status change." in text
    assert DO_NOT in text and CHECK in text
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries"), ("POST", f"{TICKET_PATH}/comments")]


async def test_a_refused_status_change_lists_what_was_done(server, mock_gorelo):
    on_all(mock_gorelo, patch=error_envelope(409, [("070901", "The status cannot be set.")]))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "stopped at step 3 of 3 (status change)" in text and "The status cannot be set." in text
    assert f"Done: time entry {ENTRY_ID}, 1.0 h, private note {COMMENT_ID}." in text
    assert "Not done: status change." in text and DO_NOT in text and "Not confirmed" not in text
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries"), ("POST", f"{TICKET_PATH}/comments"), ("PATCH", TICKET_PATH)]


async def test_an_unconfirmed_status_change_stops_the_run_and_is_not_repeated(server, mock_gorelo):
    on_all(mock_gorelo, patch=httpx.ReadTimeout("slow"))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "stopped at step 3 of 3 (status change)" in text and "Not confirmed: the status change" in text
    assert f"Done: time entry {ENTRY_ID}, 1.0 h, private note {COMMENT_ID}." in text
    assert DO_NOT in text and CHECK in text
    assert len(mock_gorelo.calls("PATCH", TICKET_PATH)) == 1


async def test_without_a_note_the_steps_are_counted_as_two(server, mock_gorelo):
    on_all(mock_gorelo, patch=error_envelope(409, [("070901", "No.")]))
    text = await call_tool_error(server, "close_out_ticket", {k: v for k, v in BASE.items() if k != "note"})
    assert "stopped at step 2 of 2 (status change)" in text and f"Done: time entry {ENTRY_ID}, 1.0 h." in text


async def test_a_step_that_fails_is_never_retried_and_no_earlier_step_is_undone(server, mock_gorelo):
    on_all(mock_gorelo, patch=error_envelope(500, [("070500", "Internal error")]))
    await call_tool_error(server, "close_out_ticket", BASE)
    methods = [r.method for r in mock_gorelo.requests]
    assert "DELETE" not in methods
    assert len(mock_gorelo.calls("POST", "/v1/time-entries")) == 1
    assert len(mock_gorelo.calls("POST", f"{TICKET_PATH}/comments")) == 1
    assert len(mock_gorelo.calls("PATCH", TICKET_PATH)) == 1


async def test_the_error_names_the_snake_case_parameter_for_the_time_comment(server, mock_gorelo):
    on_all(mock_gorelo, post_entry=error_envelope(400, [("070101", "Too long.", "Comment")]))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "time_comment: Too long." in text


# --------------------------------------------------------------------------
# A target status Gorelo refuses: New once the ticket has left New
# --------------------------------------------------------------------------


async def test_new_is_refused_when_the_ticket_has_left_new_and_nothing_is_written(server, mock_gorelo):
    on_all(mock_gorelo, status_id=2)
    text = await call_tool_error(server, "close_out_ticket", {**BASE, "status_id": 1})
    assert "status_id: status 1 New has the base status New" in text
    assert "a ticket that has left New cannot be moved back to New" in text and "TCK-1234" in text
    assert "Nothing was written" in text
    assert writes(mock_gorelo) == [] and ("GET", "/v1/time-entries") not in log(mock_gorelo)


async def test_new_is_allowed_while_the_ticket_is_still_new(server, mock_gorelo):
    on_all(mock_gorelo, status_id=1, ticket_after=ticket_detail(1))
    result = await call_tool(server, "close_out_ticket", {**BASE, "status_id": 1})
    assert result["completed"] == ["time_entry", "note", "status"]
    assert mock_gorelo.calls("PATCH", TICKET_PATH)[0].json == {"StatusId": 1}


async def test_the_status_the_ticket_already_has_is_not_refused(server, mock_gorelo):
    on_all(mock_gorelo, status_id=2, ticket_after=ticket_detail(2))
    result = await call_tool(server, "close_out_ticket", {**BASE, "status_id": 2})
    assert result["completed"][-1] == "status"


# --------------------------------------------------------------------------
# The service line advice never offers auto_service_line when the refused line came from it
# --------------------------------------------------------------------------

AUTO_CONTRACT = {
    "Id": 10, "ClientId": 5001, "Name": "Support", "Status": {"Id": 1, "Name": "Active"}, "IsForAllLocations": True,
    "LocationIds": [], "StartDate": "2020-01-01", "EndDate": None,
    "ServiceLines": [{"Id": 901, "Name": "Remote", "LaborTerms": {"Id": 2, "Name": "Hourly"}}],
}


async def test_the_advice_does_not_offer_auto_service_line_when_the_line_came_from_it(server, mock_gorelo):
    on_all(
        mock_gorelo,
        contracts=paged_envelope([AUTO_CONTRACT]),
        ticket=in_order(envelope(ticket_detail()), envelope(ticket_detail())),
        post_entry=error_envelope(400, [("070101", LINE_REFUSAL, "ServiceLineId")]),
    )
    text = await call_tool_error(server, "close_out_ticket", {**BASE, "auto_service_line": True})
    assert "stopped at step 1 of 3 (time entry)" in text and "Do not repeat this call unchanged" in text
    assert "pass auto_service_line=true" not in text and "or pass auto_service_line" not in text
    assert "leave auto_service_line out and pass the service_line_id that fits" in text
    assert mock_gorelo.calls("POST", "/v1/time-entries")[0].json["ServiceLineId"] == 901


async def test_the_advice_offers_auto_service_line_for_a_line_the_caller_chose(server, mock_gorelo):
    on_all(mock_gorelo, post_entry=error_envelope(400, [("070101", LINE_REFUSAL, "ServiceLineId")]))
    text = await call_tool_error(server, "close_out_ticket", {**BASE, "service_line_id": 12})
    assert "or pass auto_service_line=true" in text


# --------------------------------------------------------------------------
# Gorelo's web firewall: prevent before the first write, and never invite a repeat of the call
# --------------------------------------------------------------------------

FIREWALL_PAGE = httpx.Response(403, text="<html><body>blocked</body></html>", headers={"content-type": "text/html"})
# wording that invites calling the tool again; "do not call close_out_ticket again" and "do not repeat a step that was" are the
# warnings and are removed before the check
INVITATIONS = (
    "repeat the call", "repeat this call", "retry", "retrying", "repeating", "call again", "try again", "call it again",
    "and repeat", "safe to send",
)


def assert_no_invitation(text):
    plain = text.replace("do not call close_out_ticket again", "").replace("do not repeat a step that was", "")
    plain = plain.replace("Do not repeat this call unchanged", "").replace("Do NOT call close_out_ticket again", "")
    for phrase in INVITATIONS:
        assert phrase not in plain.lower(), phrase
    assert "call close_out_ticket again" not in plain


@pytest.mark.parametrize(
    "param, extra",
    [
        ("note", {"note": "<p>onboot=1 set in the VM config</p>"}),
        ("time_comment", {"time_comment": "Set Onboot = 1 on the host"}),
    ],
)
async def test_text_the_firewall_blocks_is_refused_before_any_request(server, mock_gorelo, param, extra):
    on_all(mock_gorelo)
    text = await call_tool_error(server, "close_out_ticket", {**BASE, **extra})
    assert text.startswith(f"{param}: holds text that Gorelo's web firewall blocks")
    assert "boot" in text and "1 place with text shaped like an HTML event handler" in text
    assert "Nothing was sent" in text and "Nothing was written" in text and "Reword each place" in text
    assert mock_gorelo.requests == []


async def test_both_texts_are_scanned_and_the_clean_ones_pass(server, mock_gorelo):
    on_all(mock_gorelo)
    result = await call_tool(
        server, "close_out_ticket", {**BASE, "note": "<p>Start at boot: Yes, online, one = two</p>", "time_comment": "onboot: 1"}
    )
    assert result["completed"] == ["time_entry", "note", "status"]


async def test_a_firewall_block_of_the_time_entry_post_is_step_one_with_nothing_written(server, mock_gorelo):
    on_all(mock_gorelo, post_entry=FIREWALL_PAGE)
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "stopped at step 1 of 3 (time entry)" in text
    assert "Gorelo's web firewall blocked the time entry (HTTP 403" in text and "the time entry was not saved" in text
    assert "was checked before anything was sent and is not in the text, so the cause is not known" in text
    assert "tell the user which part of time_comment the firewall may object to." in text and "Done: nothing was written." in text
    assert "Not done: time entry, private note, status change." in text
    assert "Next: do not call close_out_ticket again; log the time, with time_comment reworded if the user agrees, with create_time_entry" in text
    assert "Not confirmed" not in text
    assert_no_invitation(text)
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries")]


async def test_a_firewall_block_of_the_note_post_after_the_time_entry_says_what_to_do_and_does_not_invite_a_repeat(
    server, mock_gorelo
):
    on_all(mock_gorelo, post_comment=FIREWALL_PAGE)
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "stopped at step 2 of 3 (private note)" in text
    assert "Gorelo's web firewall blocked the private note (HTTP 403" in text and "the private note was not saved" in text
    assert "which part of note the firewall may object to." in text and "cause is not known" in text
    assert f"Done: time entry {ENTRY_ID}, 1.0 h." in text and "Not done: private note, status change." in text
    assert "Next: do not call close_out_ticket again; post the note, reworded if the user agrees, with create_ticket_comment, then set the status with update_ticket (status_id=4)." in text
    assert "Reword it (onboot" not in text and "repeat the call" not in text
    assert_no_invitation(text)
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries"), ("POST", f"{TICKET_PATH}/comments")]


async def test_a_firewall_block_of_the_status_patch_names_update_ticket(server, mock_gorelo):
    on_all(mock_gorelo, patch=FIREWALL_PAGE)
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "stopped at step 3 of 3 (status change)" in text
    assert "Gorelo's web firewall blocked the status change (HTTP 403" in text and "the status change was not saved" in text
    assert "there is no text of this step to reword" in text and "which part of" not in text
    assert f"Done: time entry {ENTRY_ID}, 1.0 h, private note {COMMENT_ID}." in text
    assert "Next: do not call close_out_ticket again; set the status with update_ticket (status_id=4)." in text
    assert_no_invitation(text)
    assert writes(mock_gorelo) == [("POST", "/v1/time-entries"), ("POST", f"{TICKET_PATH}/comments"), ("PATCH", TICKET_PATH)]


STEP_ROUTES = {"time_entry": "post_entry", "note": "post_comment", "status": "patch"}
KIND_ANSWERS = {
    "firewall": FIREWALL_PAGE,
    "http 400": error_envelope(400, [("070101", "Body is not valid.", "Body")]),
    "http 409": error_envelope(409, [("070901", "Not allowed.")]),
    "http 500": error_envelope(500, [("070500", "Internal error")]),
    "scope 403": error_envelope(403, [("080203", "The API key lacks the 'Tickets' scope with write access.")]),
    "timeout": httpx.ReadTimeout("slow"),
    "connect": httpx.ConnectError("refused"),
    "no id": envelope({}),
}


@pytest.mark.parametrize("kind", list(KIND_ANSWERS))
@pytest.mark.parametrize("step", ["time_entry", "note", "status"])
async def test_no_stop_text_invites_calling_close_out_ticket_again_and_no_write_follows_a_stop(server, mock_gorelo, step, kind):
    routes = {STEP_ROUTES[step]: KIND_ANSWERS[kind]}
    if kind == "no id" and step == "status":
        routes = {"patch": envelope(None)}
    on_all(mock_gorelo, **routes)
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "stopped at step" in text and "do not call close_out_ticket again" in text
    assert_no_invitation(text)
    order = ["time_entry", "note", "status"]
    expected = {"time_entry": ("POST", "/v1/time-entries"), "note": ("POST", f"{TICKET_PATH}/comments"), "status": ("PATCH", TICKET_PATH)}
    taken = [expected[name] for name in order[: order.index(step) + 1]]
    assert writes(mock_gorelo) == taken  # the failed step was sent once, nothing follows it, nothing was retried


def test_a_rate_limit_and_a_connection_never_made_are_told_without_an_invitation():
    from gorelo_client import GoreloAPIError
    from tools.closeout import _stopped

    steps = ["time_entry", "note", "status"]
    errors = [
        GoreloAPIError("slow down", status=429, op_key="POST /v1/time-entries", kind="rate_limit"),
        GoreloAPIError("no route", op_key="POST /v1/time-entries", kind="transport"),
        GoreloAPIError("scope", status=403, op_key="PATCH /v1/tickets/{ticketId}", kind="http", notifications=[
            {"code": "080203", "message": "Missing the 'Tickets' scope with write access."}]),
    ]
    for err in errors:
        for position, step in enumerate(steps, start=1):
            text = str(_stopped(err, position=position, total=3, step=step, steps=steps, done=[], advice=None))
            assert "stopped at step" in text and "do not call close_out_ticket again" in text
            assert_no_invitation(text)


async def test_a_firewall_block_without_a_time_comment_does_not_name_time_comment(server, mock_gorelo):
    on_all(mock_gorelo, post_entry=FIREWALL_PAGE)
    text = await call_tool_error(server, "close_out_ticket", {k: v for k, v in BASE.items() if k != "time_comment"})
    assert "time_comment" not in text and "there is no text of this step to reword" in text
    assert "Next: do not call close_out_ticket again; log the time with create_time_entry, then" in text


# --------------------------------------------------------------------------
# Next is built from the steps of THIS call that are not done; Done is true about an unconfirmed step
# --------------------------------------------------------------------------

WRITE_TOOLS = ("create_time_entry", "create_ticket_comment", "update_ticket")
CHECK_TOOLS = ("list_time_entries", "list_ticket_comments", "get_ticket")
ROUTE_OF = {"time_entry": "post_entry", "note": "post_comment", "status": "patch"}


def next_of(text):
    return text.split("Next:")[1]


@pytest.mark.parametrize("with_note", [True, False], ids=["with-note", "without-note"])
@pytest.mark.parametrize("unconfirmed", [False, True], ids=["refused", "unconfirmed"])
@pytest.mark.parametrize("step", ["time_entry", "note", "status"])
async def test_next_names_exactly_the_tools_of_the_steps_not_done(server, mock_gorelo, step, unconfirmed, with_note):
    if step == "note" and not with_note:
        pytest.skip("no note, no note step")
    answer = error_envelope(500, [("070500", "Internal error")]) if unconfirmed else error_envelope(409, [("070901", "No.")])
    on_all(mock_gorelo, **{ROUTE_OF[step]: answer})
    args = BASE if with_note else {k: v for k, v in BASE.items() if k != "note"}
    text = await call_tool_error(server, "close_out_ticket", args)
    nxt = next_of(text)
    steps = ["time_entry"] + (["note"] if with_note else []) + ["status"]
    todo = steps[steps.index(step):]
    tool_of = dict(zip(("time_entry", "note", "status"), WRITE_TOOLS))
    check_of = dict(zip(("time_entry", "note", "status"), CHECK_TOOLS))
    for name in ("time_entry", "note", "status"):
        assert (tool_of[name] in nxt) == (name in todo), (name, nxt)  # the write tool of a step that is done is never named
    assert nxt.index("do not call close_out_ticket again") < 40
    if unconfirmed:
        assert f"first check with {check_of[step]} whether the" in nxt and "and only if it was not," in nxt
        assert (f"Not confirmed" in text) and (("Done: nothing confirmed." in text) == (step == "time_entry"))
    else:
        assert "first check" not in nxt
        for name in ("time_entry", "note", "status"):
            assert check_of[name] not in nxt
    assert "Done: nothing was written." not in text or (step == "time_entry" and not unconfirmed)
    if with_note is False:
        assert "create_ticket_comment" not in nxt


# --------------------------------------------------------------------------
# The repeat check on rows it cannot read
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "row",
    [
        time_entry(500, User=None, StartedOn="2026-12-18T14:00:00Z"),
        time_entry(500, User={"Id": "9201", "Name": "Alex"}, StartedOn="2026-12-18T14:00:00Z"),
    ],
    ids=["user-null", "user-id-a-string"],
)
async def test_a_row_whose_owner_cannot_be_read_is_the_queried_users_own_entry(server, mock_gorelo, row):
    on_all(mock_gorelo, existing=[row])
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "already has time entry 500" in text and "Nothing was written" in text
    assert writes(mock_gorelo) == []


@pytest.mark.parametrize("started", [None, "not a date", "14:00 yesterday"], ids=["null", "not-iso", "words"])
async def test_a_row_whose_start_cannot_be_read_stops_before_any_write(server, mock_gorelo, started):
    on_all(mock_gorelo, existing=[time_entry(500, StartedOn=started)])
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "StartedOn that cannot be read" in text and "check for a repeat could not be made" in text
    assert "list_time_entries by hand" in text and "create_time_entry, create_ticket_comment and update_ticket" in text
    assert "nothing was written" in text
    assert writes(mock_gorelo) == []


async def test_another_users_row_with_a_readable_owner_is_still_skipped(server, mock_gorelo):
    on_all(mock_gorelo, existing=[time_entry(500, User={"Id": 9999, "Name": "Sam"}, StartedOn=None)])
    result = await call_tool(server, "close_out_ticket", BASE)
    assert result["completed"] == ["time_entry", "note", "status"]


# --------------------------------------------------------------------------
# After a stop, the by-hand status change carries the status_id and the send_email value of the stopped call
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "send, shown",
    [(False, "(status_id=4, send_email=false)"), (True, "(status_id=4, send_email=true)"), (None, "(status_id=4)")],
    ids=["false", "true", "not-given"],
)
@pytest.mark.parametrize("step", ["time_entry", "note", "status"])
async def test_next_carries_the_status_id_and_the_send_email_of_the_stopped_call(server, mock_gorelo, step, send, shown):
    on_all(mock_gorelo, **{ROUTE_OF[step]: error_envelope(409, [("070901", "No.")])})
    args = {**BASE, "send_email": send} if send is not None else BASE
    text = await call_tool_error(server, "close_out_ticket", args)
    assert f"set the status with update_ticket {shown}" in next_of(text)
    if send is None:
        assert "send_email" not in next_of(text)  # nothing is said about it when it was not given


async def test_next_carries_the_other_status_id_too(server, mock_gorelo):
    on_all(mock_gorelo, post_comment=error_envelope(409, [("070901", "No.")]))
    text = await call_tool_error(server, "close_out_ticket", {**BASE, "status_id": STATUS_SOLVED, "send_email": False})
    assert "then set the status with update_ticket (status_id=3, send_email=false)." in next_of(text)


# --------------------------------------------------------------------------
# A stop after the time entry was logged keeps the warning and the note of that entry, and the repeat and Closed refusals
# --------------------------------------------------------------------------

LOST_LINE_WARNING = "service line 12 was sent but the entry reads back with no service line"
NO_LINE_NOTE = "The entry has no service line and bills at the billing role's default rate."
READ_BACK_FAILED = "the write succeeded; re-reading it failed"
STOP_AFTER_THE_ENTRY = {"note": "post_comment", "status": "patch"}


@pytest.mark.parametrize("step", ["note", "status"])
@pytest.mark.parametrize(
    "extra, entry_routes, key, fragment",
    [
        ({"service_line_id": 12}, {"get_entry": envelope(time_entry(ServiceLine=None))}, "warning", LOST_LINE_WARNING),
        ({}, {"get_entry": envelope(time_entry(ServiceLine=None))}, "note", NO_LINE_NOTE),
        ({}, {"get_entry": error_envelope(500, [("070500", "Internal error")])}, "warning", READ_BACK_FAILED),
    ],
    ids=["line-lost", "no-service-line", "read-back-failed"],
)
async def test_a_stop_after_the_time_entry_carries_its_warning_or_note_after_done(
    server, mock_gorelo, step, extra, entry_routes, key, fragment
):
    on_all(mock_gorelo, **entry_routes, **{STOP_AFTER_THE_ENTRY[step]: error_envelope(409, [("070901", "No.")])})
    text = await call_tool_error(server, "close_out_ticket", {**BASE, **extra})
    assert f"stopped at step {2 if step == 'note' else 3} of 3" in text
    assert f"Done: time entry {ENTRY_ID}" in text
    sentence = f"Time entry {key}: "
    assert sentence in text and fragment in text[text.index(sentence):]
    assert text.index("Done: time entry") < text.index(sentence) < text.index("Not done:")
    assert_no_invitation(text)


@pytest.mark.parametrize("step", ["note", "status"])
async def test_a_stop_after_a_clean_time_entry_adds_no_warning_or_note(server, mock_gorelo, step):
    on_all(mock_gorelo, **{STOP_AFTER_THE_ENTRY[step]: error_envelope(409, [("070901", "No.")])})
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "Time entry warning" not in text and "Time entry note" not in text
    assert f"Done: time entry {ENTRY_ID}, 1.0 h" in text


@pytest.mark.parametrize(
    "send, shown",
    [(False, "(status_id=4, send_email=false)"), (None, "(status_id=4)")],
    ids=["send-email-false", "not-given"],
)
async def test_the_refusal_of_a_repeat_carries_the_status_id_and_the_send_email_of_the_call(server, mock_gorelo, send, shown):
    on_all(mock_gorelo, existing=[time_entry(500, StartedOn="2026-12-18T14:00:00+00:00")])
    args = {**BASE, "send_email": send} if send is not None else BASE
    text = await call_tool_error(server, "close_out_ticket", args)
    assert f"update_ticket for the status {shown})" in text
    assert ("send_email" in text.split("update_ticket for the status")[1]) == (send is not None)
    assert writes(mock_gorelo) == []


async def test_a_closed_ticket_without_a_client_says_gorelo_refuses_time_on_it_and_gives_no_reopen_path(server, mock_gorelo):
    on_all(mock_gorelo, status_id=STATUS_CLOSED, ticket=envelope(ticket_detail(STATUS_CLOSED, ClientId=None)))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "already Closed" in text and "TCK-1234" in text
    assert "Gorelo refuses time on a ticket without a client" in text
    assert "update_ticket" not in text and "create_time_entry" not in text and "Reopen" not in text
    assert text.endswith("Nothing was written") and EM_DASH not in text and EN_DASH not in text
    assert writes(mock_gorelo) == []


async def test_a_closed_ticket_with_a_client_still_gets_the_reopen_path(server, mock_gorelo):
    on_all(mock_gorelo, status_id=STATUS_CLOSED)
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "update_ticket to an open status other than New" in text and "without a client" not in text


async def test_the_next_line_asks_to_fix_what_is_named_above_when_gorelo_refused_an_input(server, mock_gorelo):
    on_all(mock_gorelo, post_entry=error_envelope(400, [("070101", "Body is not valid.", "Body")]))
    text = await call_tool_error(server, "close_out_ticket", BASE)
    assert "log the time with create_time_entry (fix what is named above)" in next_of(text)


def test_the_next_line_does_not_ask_to_fix_anything_after_a_rate_limit_or_a_connection_never_made():
    from gorelo_client import GoreloAPIError
    from tools.closeout import _stopped

    steps = ["time_entry", "note", "status"]
    for err in (
        GoreloAPIError("slow down", status=429, op_key="POST /v1/time-entries", kind="rate_limit"),
        GoreloAPIError("no route", op_key="POST /v1/time-entries", kind="transport"),
    ):
        text = str(_stopped(err, position=1, total=3, step="time_entry", steps=steps, done=[], advice=None))
        assert "fix what is named above" not in text and "log the time with create_time_entry, then" in text

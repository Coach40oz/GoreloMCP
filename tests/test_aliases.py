"""tools/_aliases.py: exact parameter renames and plain messages for wrong arguments (offline, no sockets).

The middleware is mounted on a server built the way build_server builds it (real tools from the registry, a recording fake
Gorelo transport); any AliasMiddleware that build_server already mounts is removed first, so "without" really is without.
"""

import json
import logging
import re
from types import SimpleNamespace

import httpx
import pytest
from conftest import call_tool_raw, envelope, list_tools, uid
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from settings import TOOLSETS
from tools import _aliases
from tools._aliases import (
    ALIAS_TABLE,
    FIXED_HINTS,
    NESTED_ALIAS_TABLE,
    AliasMiddleware,
    AliasTableError,
    ToolShape,
    build_alias_middleware,
    shapes_of,
    validate_alias_table,
)
from tools._common import REGISTRY

pytestmark = pytest.mark.anyio

CANARY = "CANARY-VALUE-5150"
SELECTED = REGISTRY.select(frozenset(TOOLSETS), False, None)
SHAPES = shapes_of(REGISTRY.specs)


class Recorder:
    """A fake Gorelo: records every request and answers an empty paged list (GET) or a true (anything else)."""

    def __init__(self) -> None:
        self.seen: list[tuple] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.method, request.url.path, tuple(sorted(request.url.params.multi_items())), request.content))
        if request.method == "GET":
            return httpx.Response(200, json=envelope([], {"NextCursor": None, "HasMore": False, "TotalCount": 0}))
        return httpx.Response(200, json=envelope(True))


@pytest.fixture(autouse=True)
def _quiet_fastmcp():
    logger = logging.getLogger("fastmcp")
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    yield
    logger.setLevel(level)


@pytest.fixture
def make_app(server_factory):
    def factory(with_middleware: bool = True):
        recorder = Recorder()
        app = server_factory(recorder.transport)
        app.middleware[:] = [m for m in app.middleware if not isinstance(m, AliasMiddleware)]
        if with_middleware:
            app.add_middleware(build_alias_middleware(SELECTED, REGISTRY))
        return app, recorder

    return factory


async def outcome(app, recorder, name, arguments):
    recorder.seen.clear()
    result = await call_tool_raw(app, name, arguments)
    text = "\n".join(getattr(block, "text", "") for block in result.content)
    return result.is_error, text, list(recorder.seen)


# --------------------------------------------------------------------------
# The general rule X_id -> X_ids
# --------------------------------------------------------------------------

GENERAL_CASES = [
    ("list_documents", "client_id", "client_ids", 7001),
    ("list_agents", "client_id", "client_ids", 7001),
    ("search_agents", "client_id", "client_ids", 7001),  # also needs a row condition, added below
    ("list_contracts", "client_id", "client_ids", 7001),
    ("list_time_entries", "ticket_id", "ticket_ids", uid(5)),
]


@pytest.mark.parametrize("tool, alias, real, value", GENERAL_CASES)
async def test_the_seen_wrong_names_are_renamed_and_send_the_same_requests(make_app, tool, alias, real, value):
    app, recorder = make_app()
    extra = {"offline_days": 7} if tool == "search_agents" else {}
    via_alias = await outcome(app, recorder, tool, {alias: value, **extra})
    direct = await outcome(app, recorder, tool, {real: [value], **extra})
    assert via_alias == direct
    assert not via_alias[0], via_alias[1]
    assert via_alias[2], "the call must reach the fake Gorelo"


async def test_without_the_middleware_the_same_call_fails_with_the_raw_validator_text(make_app):
    app, recorder = make_app(with_middleware=False)
    is_error, text, seen = await outcome(app, recorder, "list_documents", {"client_id": 7001})
    assert is_error and not seen
    assert "client_id" in text and "client_ids" not in text


def general_pairs():
    """(tool, alias, real, kind) for every tool with an X_ids list parameter and no X_id parameter."""
    pairs = []
    for name, shape in SHAPES.items():
        for plural in sorted(shape.list_params):
            if plural.endswith("_ids") and plural[:-1] not in shape.params:
                pairs.append((name, plural[:-1], plural, shape.kind))
    return pairs


def test_the_general_rule_renames_on_every_read_tool_and_refuses_on_every_other_kind():
    pairs = general_pairs()
    reads = [p for p in pairs if p[3] == "read"]
    others = [p for p in pairs if p[3] != "read"]
    assert len(reads) > 50 and len(others) > 30
    for tool, alias, real, _ in [(c[0], c[1], c[2], "read") for c in GENERAL_CASES]:
        assert (tool, alias, real, "read") in reads
    middleware = AliasMiddleware(SHAPES)
    for tool, alias, real, _ in reads:
        shape = SHAPES[tool]
        base = {name: "x" for name in shape.required if name != real}
        # a chat sends the value of an undeclared parameter as text: "7" is 7 for a list of integers, and stays text elsewhere
        integers = real in shape.integer_lists
        for value, item in ((7, 7), ("7", 7 if integers else "7"), *(() if integers else (("abc", "abc"),))):
            fixed = middleware.fix(shape, {**base, alias: value})
            assert fixed == {**base, real: [item]} and type(fixed[real][0]) is type(item), (tool, alias, value)
            assert middleware.fix(shape, {**base, real: [value]}) == {**base, real: [value]}
    for tool, alias, real, kind in others:
        shape = SHAPES[tool]
        base = {name: "x" for name in shape.required if name not in (alias, real)}
        with pytest.raises(ToolError) as caught:
            middleware.fix(shape, {**base, alias: 7})
        text = str(caught.value)
        assert f"{tool}: unknown parameter '{alias}'. This tool takes '{real}', a list" in text, (tool, alias, kind)
        assert text.count("that replaces the whole list") == (1 if shape.replaces(real) else 0), (tool, alias)
        assert "Parameters: " in text


@pytest.mark.parametrize(
    "tool, args, alias, real, replaces",
    [
        ("update_ticket", {"ticket_id": uid(9)}, "tag_id", "tag_ids", True),
        ("update_contact", {"contact_id": 5}, "tag_id", "tag_ids", True),
        (
            "create_ticket",
            {
                "client_id": 1,
                "title": "t",
                "description": "d",
                "group_id": 1,
                "priority_id": 3,
                "source_id": 6,
                "status_id": 1,
                "type_id": 1,
            },
            "cc_contact_id",
            "cc_contact_ids",
            False,
        ),
    ],
)
async def test_a_write_with_a_single_id_for_a_list_is_refused_before_anything_is_sent(
    make_app, tool, args, alias, real, replaces
):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, tool, {**args, alias: 5})
    assert is_error and seen == []
    assert text.startswith(f"{tool}: unknown parameter '{alias}'. This tool takes '{real}', a list")
    assert ("that replaces the whole list." in text) is replaces
    assert "Parameters: " in text
    # the list form is the way, and it is not touched by the middleware
    direct = await outcome(app, recorder, tool, {**args, real: [5]})
    assert "unknown parameter" not in direct[1]


async def test_a_read_still_renames_where_a_write_with_the_same_alias_is_refused(make_app):
    app, recorder = make_app()
    assert not (await outcome(app, recorder, "list_tickets", {"tag_id": 5}))[0]


def test_a_tool_that_has_both_x_id_and_x_ids_is_left_alone():
    shape = ToolShape(
        "both",
        {
            "properties": {"x_id": {"type": "integer"}, "x_ids": {"type": "array", "items": {"type": "integer"}}},
            "additionalProperties": False,
        },
    )
    middleware = AliasMiddleware({"both": shape}, {}, {}, {})
    args = {"x_id": 5}
    assert middleware.fix(shape, args) is args
    # and a tool without X_ids is not touched either: the unknown name is refused
    shape2 = ToolShape("one", {"properties": {"y": {"type": "integer"}}, "additionalProperties": False})
    with pytest.raises(ToolError, match="unknown parameter 'y_id'"):
        AliasMiddleware({"one": shape2}, {}, {}, {}).fix(shape2, {"y_id": 5})


async def test_a_live_tool_with_both_names_keeps_x_id(make_app):
    seen = {}

    async def both(x_id: int | None = None, x_ids: list[int] | None = None) -> dict:
        seen.update(x_id=x_id, x_ids=x_ids)
        return {"ok": True}

    app = FastMCP("t")
    app.add_tool(both)
    app.add_middleware(build_alias_middleware([SimpleNamespace(name="both", fn=both)]))
    result = await call_tool_raw(app, "both", {"x_id": 5})
    assert not result.is_error and seen == {"x_id": 5, "x_ids": None}


@pytest.mark.parametrize("value", [[1, 2], None, True, 1.5, {"a": 1}])
async def test_a_list_or_null_or_other_non_scalar_given_to_an_id_alias_is_refused(make_app, value):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "list_documents", {"client_id": value})
    assert is_error and not seen
    assert "list_documents: parameter 'client_id' takes one id" in text and "'client_ids' with a list" in text


# What a Claude client really sends: the value of a parameter the tool does not declare arrives as TEXT.
TEXT_CASES = [case for case in GENERAL_CASES if isinstance(case[3], int)]


@pytest.mark.parametrize("tool, alias, real, value", TEXT_CASES)
async def test_a_whole_number_that_arrives_as_text_sends_the_same_requests(make_app, tool, alias, real, value):
    app, recorder = make_app()
    extra = {"offline_days": 7} if tool == "search_agents" else {}
    via_alias = await outcome(app, recorder, tool, {alias: str(value), **extra})
    direct = await outcome(app, recorder, tool, {real: [value], **extra})
    assert via_alias == direct and not via_alias[0] and via_alias[2], via_alias[1]


def test_the_lists_of_integers_are_known_and_a_list_that_also_takes_text_is_not_one_of_them():
    reads = [p for p in general_pairs() if p[3] == "read"]
    integers = {(tool, real) for tool, _, real, _ in reads if real in SHAPES[tool].integer_lists}
    assert ("list_documents", "client_ids") in integers and len(integers) > 40
    assert ("list_time_entries", "ticket_ids") not in integers  # GUIDs, numbers and display numbers: text stays text
    assert ("list_payments", "invoice_ids") not in integers


NOT_ONE_PLAIN_NUMBER = [
    "", " 7001 ", "7001\n", "07001", "7001.0", "-7001", "+7001", "7_001", "7001,7002", "[7001]", "true", "null", "\u0667", "9" * 20,
    CANARY, uid(1), "TCK-1042",
]  # fmt: skip


@pytest.mark.parametrize("value", NOT_ONE_PLAIN_NUMBER, ids=ascii)
async def test_any_other_text_for_a_list_of_integers_is_refused_plainly(make_app, value):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "list_documents", {"client_id": value})
    assert is_error and not seen
    what = "other text" if value else "an empty text"
    assert text == (
        f"list_documents: parameter 'client_id' takes one id, a whole number such as 123, and was given {what}; "
        "for several ids use 'client_ids' with a list such as [123, 456]."
    )


async def test_a_number_above_the_largest_id_as_text_gets_the_answer_of_the_number(make_app):
    app, recorder = make_app()
    as_text = await outcome(app, recorder, "list_documents", {"client_id": str(2**63)})
    as_list = await outcome(app, recorder, "list_documents", {"client_ids": [2**63]})
    assert as_text == as_list and as_text[0] and not as_text[2] and "largest Gorelo id" in as_text[1]


@pytest.mark.parametrize("sent", [["7001"], "7001", [True], 7001])
async def test_a_declared_list_of_integers_stays_strict(make_app, sent):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "list_documents", {"client_ids": sent})
    assert is_error and not seen and "client_ids" in text


async def test_a_write_converts_nothing(make_app):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "update_ticket", {"ticket_id": uid(9), "tag_id": "5"})
    assert is_error and not seen and "unknown parameter 'tag_id'" in text


@pytest.mark.parametrize(
    "tool, args, names, expected, last",
    [
        (
            "add_document_related_items",
            {"document_id": uid(2), "items": json.dumps([{"item_type": "contact", "item_id": CANARY}])},
            ("items", "related_items"),
            "related_items: expected a valid list, got a string (send a JSON list).",
            "a JSON list",
        ),
        (
            "list_payments",
            {"invoice_id": 5150},
            ("invoice_id", "invoice_ids"),
            "invoice_ids[0]: expected a valid string, got a number",
            "a JSON list",
        ),
        (
            "create_ticket_comment",
            {"ticket_id": uid(1), "comment": 5150},
            ("comment", "body"),
            "body: expected a valid string, got a number",
            "a value of the kind named above",
        ),
    ],
)
async def test_a_wrong_type_after_a_rename_is_one_plain_message(make_app, caplog, tool, args, names, expected, last):
    app, recorder = make_app()
    caplog.set_level(logging.INFO)
    is_error, text, seen = await outcome(app, recorder, tool, args)
    assert is_error and not seen
    assert text.startswith(f"{tool}: read '{names[0]}' as '{names[1]}', but the call does not fit. {expected}")
    assert text.endswith(f"Nothing was sent to Gorelo. Call again with '{names[1]}' and {last}.")
    for part in (CANARY, "5150", "input_value", "pydantic"):
        assert part not in text and part not in caplog.text


@pytest.mark.parametrize(
    "tool, args, failing, sent",
    [
        # client_id "123" becomes [123] and is fine; page_size is the wrong one
        ("list_tickets", {"client_id": "123", "page_size": "abc"}, "'page_size'", "'client_id' under its real name 'client_ids'"),
        # started_from is fine; user_ids is the wrong one
        (
            "list_time_entries",
            {"started_from": "2026-12-01T00:00:00Z", "user_ids": "7"},
            "'user_ids'",
            "'started_from' under its real name 'started_since'",
        ),
        # both items of the nested rename are fine; document_id is the wrong one
        (
            "update_document",
            {"document_id": 5150, "edits": [{"old_string": "a", "new_string": "b"}]},
            "'document_id'",
            "'edits[].old_string' under its real name 'edits[].find', 'edits[].new_string' under its real name 'edits[].replace'",
        ),
    ],
)
async def test_a_wrong_type_of_another_parameter_tells_to_fix_that_one_and_send_the_renamed_one_under_its_real_name(
    make_app, tool, args, failing, sent
):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, tool, args)
    assert is_error and not seen
    assert text.endswith(f"Nothing was sent to Gorelo. Fix {failing} as named above, and send {sent}."), text
    assert "Call again with" not in text
    for part in ("5150", "input_value", "pydantic"):
        assert part not in text


async def test_a_wrong_type_of_the_renamed_parameter_keeps_its_closing_sentence_beside_another_wrong_one(make_app):
    app, recorder = make_app()
    args = {"document_id": uid(2), "edits": [{"old_string": "a", "new_string": 5}]}
    is_error, text, seen = await outcome(app, recorder, "update_document", args)
    assert is_error and not seen
    assert text.endswith(
        "Nothing was sent to Gorelo. Call again with 'edits[].find', 'edits[].replace' and a value of the kind named above."
    ), text
    is_error, text, seen = await outcome(app, recorder, "list_tickets", {"client_id": "123", "client_ids": [1]})
    assert is_error and not seen and "both" in text  # a refused rename never reaches the wrong-type message


async def test_both_names_present_is_refused_naming_both(make_app):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "list_documents", {"client_id": 1, "client_ids": [2]})
    assert is_error and not seen
    assert "both 'client_id' and 'client_ids' were sent" in text


# --------------------------------------------------------------------------
# The synonym table
# --------------------------------------------------------------------------

TICKET = uid(9)
TABLE_CASES = [
    ("create_ticket_comment", {"ticket_id": TICKET, "comment": "hello"}, {"ticket_id": TICKET, "body": "hello"}),
    ("create_ticket_comment", {"ticket_id": TICKET, "body_html": "<p>hi</p>"}, {"ticket_id": TICKET, "body": "<p>hi</p>"}),
    ("create_ticket_comment", {"ticket_id": TICKET, "text": "hello"}, {"ticket_id": TICKET, "body": "hello"}),
    (
        "add_document_related_items",
        {"document_id": uid(2), "items": [{"item_type": "contact", "item_id": "42"}]},
        {"document_id": uid(2), "related_items": [{"item_type": "contact", "item_id": "42"}]},
    ),
    (
        "list_time_entries",
        {"started_from": "2026-01-01T00:00:00Z", "started_to": "2026-01-31T00:00:00Z"},
        {"started_since": "2026-01-01T00:00:00Z", "started_before": "2026-01-31T00:00:00Z"},
    ),
    (
        "update_document",
        {"document_id": uid(2), "edits": [{"old_string": "a", "new_string": "b"}, {"find": "c", "replace": "d"}]},
        {"document_id": uid(2), "edits": [{"find": "a", "replace": "b"}, {"find": "c", "replace": "d"}]},
    ),
]


@pytest.mark.parametrize("tool, sent, direct", TABLE_CASES)
async def test_every_table_rename_gives_the_same_outcome_and_requests_as_the_right_name(make_app, tool, sent, direct):
    app, recorder = make_app()
    first = await outcome(app, recorder, tool, sent)
    second = await outcome(app, recorder, tool, direct)
    assert first == second
    assert "unknown parameter" not in first[1] and "Unexpected keyword" not in first[1]


@pytest.mark.parametrize("tool, sent, direct", TABLE_CASES)
def test_every_table_rename_produces_the_right_arguments(tool, sent, direct):
    assert AliasMiddleware(SHAPES).fix(SHAPES[tool], sent) == direct


def test_the_table_has_exactly_the_pinned_entries():
    assert ALIAS_TABLE == {
        "create_ticket_comment": {"comment": "body", "body_html": "body", "text": "body"},
        "add_document_related_items": {"items": "related_items"},
        "list_time_entries": {"started_from": "started_since", "started_to": "started_before"},
    }
    assert NESTED_ALIAS_TABLE == {("update_document", "edits"): {"old_string": "find", "new_string": "replace"}}


@pytest.mark.parametrize(
    "tool, sent, both",
    [
        ("create_ticket_comment", {"ticket_id": TICKET, "comment": "a", "body": "b"}, ("comment", "body")),
        ("create_ticket_comment", {"ticket_id": TICKET, "text": "a", "body_html": "b", "body": "c"}, ("body_html", "body")),
        ("add_document_related_items", {"document_id": uid(2), "items": [], "related_items": []}, ("items", "related_items")),
        ("list_time_entries", {"started_from": "x", "started_since": "y"}, ("started_from", "started_since")),
    ],
)
def test_both_names_present_in_the_table_is_refused_naming_both(tool, sent, both):
    with pytest.raises(ToolError) as caught:
        AliasMiddleware(SHAPES).fix(SHAPES[tool], sent)
    assert f"'{both[0]}' and '{both[1]}'" in str(caught.value)


def test_the_nested_edits_rename_needs_exactly_the_alias_keys_and_no_real_name():
    shape = SHAPES["update_document"]
    middleware = AliasMiddleware(SHAPES)
    for item in (
        {"old_string": "a"},
        {"old_string": "a", "new_string": "b", "find": "c"},
        {"old_string": "a", "new_string": "b", "extra": 1},
        {"find": "a", "new_string": "b"},
    ):
        args = {"document_id": uid(2), "edits": [item]}
        assert middleware.fix(shape, args) is args  # left for the normal validation


async def test_an_edits_item_that_is_only_half_renamed_is_not_guessed(make_app):
    app, recorder = make_app()
    is_error, text, seen = await outcome(
        app, recorder, "update_document", {"document_id": uid(2), "edits": [{"old_string": CANARY, "find": "b", "replace": "c"}]}
    )
    assert is_error and not seen
    assert "unknown parameter" not in text  # the item is left to the normal validation


# --------------------------------------------------------------------------
# Plain messages
# --------------------------------------------------------------------------


async def test_is_private_gets_the_conversation_type_hint(make_app):
    app, recorder = make_app()
    is_error, text, seen = await outcome(
        app, recorder, "create_ticket_comment", {"ticket_id": TICKET, "body": "x", "is_private": CANARY}
    )
    assert is_error and not seen
    assert text.startswith("create_ticket_comment: unknown parameter 'is_private'.")
    assert "Use conversation_type ('private', 'public', 'side_conversation' or 'approval')." in text
    assert "Parameters: ticket_id (required), body (required), conversation_type," in text
    assert CANARY not in text


async def test_status_reason_lists_the_parameters_only(make_app):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "update_ticket", {"ticket_id": TICKET, "status_reason": CANARY})
    assert is_error and not seen
    assert text.startswith("update_ticket: unknown parameter 'status_reason'. Parameters: ticket_id (required), title, status_id")
    assert "Did you mean" not in text and CANARY not in text


async def test_document_id_on_upload_attachment_is_refused_with_the_parameter_list(make_app):
    app, recorder = make_app()
    is_error, text, seen = await outcome(
        app,
        recorder,
        "upload_attachment",
        {"item_type": "ticket", "item_id": TICKET, "filename": "a.txt", "document_id": CANARY},
    )
    assert is_error and not seen
    assert "upload_attachment: unknown parameter 'document_id'. Use item_type and item_id." in text
    assert "Parameters: item_type (required), item_id (required), filename (required)" in text
    assert CANARY not in text
    is_error, text, seen = await outcome(
        app, recorder, "upload_attachment", {"item_type": "ticket", "filename": "a.txt", "ticket_id": CANARY}
    )
    assert "unknown parameter 'ticket_id'. Use item_type and item_id." in text and "missing required parameter 'item_id'" in text


async def test_a_close_misspelling_gets_a_did_you_mean(make_app):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "list_documents", {"status_idz": [1]})
    assert is_error and not seen
    assert "unknown parameter 'status_idz'. Did you mean 'status_ids'?" in text


@pytest.mark.parametrize(
    "tool, args, not_named",
    [
        ("list_tickets", {"contract_id": "42"}, "contact_ids"),
        ("list_invoices", {"contact_id": "42"}, "contract_ids"),
        ("update_ticket", {"ticket_id": TICKET, "contract_id": 42}, "contact_id"),
        # the extra word "type" makes another kind of record: client_type_id is not a misspelled client_id
        ("update_custom_asset", {"client_type_id": 3}, "client_id"),
        ("post_alert", {"client_type_id": 3}, "client_id"),
        ("list_tickets", {"client_type_id": 3}, "client_ids"),
        # only one of the two starts with remove_: removing a line is the opposite of assigning one
        ("update_time_entry", {"remove_service_line_ids": [5]}, "service_line_id"),
        ("create_time_entry", {"remove_service_line_ids": [5]}, "service_line_id"),
        ("close_out_ticket", {"remove_service_line_ids": [5]}, "service_line_id"),
    ],
)
async def test_the_id_of_another_kind_of_record_is_not_called_a_misspelling(make_app, tool, args, not_named):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, tool, args)
    assert is_error and not seen and "unknown parameter" in text
    assert f"Did you mean '{not_named}'" not in text and "Parameters: " in text


@pytest.mark.parametrize(
    "tool, wrong, meant",
    [("list_tickets", "assignee_id", "lead_assignee_ids"), ("list_alerts", "agent_ids", "agent_asset_ids"),
     ("list_tickets", "contct_id", "contact_ids"), ("list_ticket_comments", "ticket_ids", "ticket_id"),
     # the wrong name is the longer one: related in the other direction, so the hint is kept
     ("create_time_entry", "billing_service_line_id", "service_line_id"),
     ("create_time_entry", "billing_work_type_id", "work_type_id"),
     ("update_time_entry", "billing_service_line_id", "service_line_id"),
     ("update_time_entry", "billing_work_type_id", "work_type_id"),
     ("close_out_ticket", "billing_service_line_id", "service_line_id"),
     ("close_out_ticket", "billing_work_type_id", "work_type_id")],
)  # fmt: skip
async def test_a_related_or_misspelled_id_still_gets_a_did_you_mean(make_app, tool, wrong, meant):
    app, recorder = make_app()
    assert f"unknown parameter '{wrong}'. Did you mean '{meant}'?" in (await outcome(app, recorder, tool, {wrong: "x"}))[1]


@pytest.mark.parametrize(
    "tool, wrong, meant",
    [("update_contract", "remove_line_ids", "remove_service_line_ids"), ("update_contract", "contract_ids", "contract_id")],
)
def test_a_close_spelling_on_a_gated_tool_gets_a_did_you_mean(tool, wrong, meant):
    # the gated contract tools are not in SELECTED, so this goes through the middleware's own check on the shape
    with pytest.raises(ToolError) as caught:
        AliasMiddleware(SHAPES).fix(SHAPES[tool], {wrong: "x"})
    assert f"unknown parameter '{wrong}'. Did you mean '{meant}'?" in str(caught.value)


def test_two_aliases_of_one_parameter_are_refused_by_the_names_that_were_sent():
    with pytest.raises(ToolError) as caught:
        AliasMiddleware(SHAPES).fix(SHAPES["create_ticket_comment"], {"ticket_id": TICKET, "comment": "a", "text": "b"})
    assert str(caught.value) == "create_ticket_comment: 'comment' and 'text' both mean 'body'; send only 'body'."


async def test_a_missing_required_parameter_is_one_plain_message(make_app):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "create_ticket_comment", {"ticket_id": TICKET})
    assert is_error and not seen
    assert text == "create_ticket_comment: missing required parameter 'body'."


async def test_unknown_and_missing_together(make_app):
    app, recorder = make_app()
    is_error, text, _ = await outcome(app, recorder, "create_ticket_comment", {"ticket_id": TICKET, "is_private": 1})
    assert text.startswith("create_ticket_comment: unknown parameter 'is_private'.")
    assert "missing required parameter 'body'." in text


async def test_a_wrong_type_keeps_the_framework_message_unchanged_and_the_log_holds_no_value(make_app, caplog):
    """The framework's own text for a wrong type echoes the caller's value back to the CALLER (input_value=...); that is today's
    behaviour and is kept. The server journal is what must stay clean (server.LogValueFilter): this layer logs nothing here."""
    app, recorder = make_app()
    plain, plain_recorder = make_app(with_middleware=False)
    caplog.set_level(logging.DEBUG, logger="gorelo-mcp")
    first = await outcome(app, recorder, "list_documents", {"client_ids": CANARY})
    second = await outcome(plain, plain_recorder, "list_documents", {"client_ids": CANARY})
    assert first == second and first[0] and not first[2]
    assert "unknown parameter" not in first[1]
    assert CANARY not in caplog.text


async def test_an_unknown_tool_name_passes_through_to_the_framework(make_app):
    app, recorder = make_app()
    plain, recorder2 = make_app(with_middleware=False)
    first = await outcome(app, recorder, "no_such_tool", {"client_id": 1})
    second = await outcome(plain, recorder2, "no_such_tool", {"client_id": 1})
    assert first == second and first[0]


async def test_a_long_or_odd_name_is_shortened_and_never_a_value(make_app):
    app, recorder = make_app()
    name = "z" * 200
    is_error, text, _ = await outcome(app, recorder, "list_documents", {name: CANARY})
    assert "z" * 41 not in text and "..." in text and CANARY not in text


# --------------------------------------------------------------------------
# A cap on the names a message holds
# --------------------------------------------------------------------------


async def test_100000_unknown_keys_give_a_short_message_and_return_quickly(make_app):
    import time

    app, recorder = make_app()
    arguments = {f"junk_{number:06d}_" + "x" * 30: CANARY for number in range(100_000)}
    started = time.perf_counter()
    is_error, text, seen = await outcome(app, recorder, "list_documents", arguments)
    elapsed = time.perf_counter() - started
    assert is_error and not seen
    assert len(text) < 2000, len(text)
    assert text.count("unknown parameter '") == 10 and "and 99990 more unknown parameters" in text and CANARY not in text
    assert elapsed < 1.0, elapsed


def test_the_unknown_names_are_the_first_ten_sorted():
    shape = ToolShape("demo", {"properties": {"a": {"type": "string"}}, "required": []})
    middleware = AliasMiddleware({"demo": shape}, {}, {}, {})
    with pytest.raises(ToolError) as caught:
        middleware.fix(shape, {"a": 1, **{f"k{number:02d}": 1 for number in range(25)}})
    text = str(caught.value)
    assert text.count("unknown parameter '") == 10 and "'k00'" in text and "'k09'" in text and "'k10'" not in text
    assert "and 15 more unknown parameters" in text


def test_missing_required_names_are_capped_the_same_way():
    names = [f"p{number:02d}" for number in range(14)]
    shape = ToolShape("demo", {"properties": {name: {"type": "string"} for name in names}, "required": names})
    middleware = AliasMiddleware({"demo": shape}, {}, {}, {})
    with pytest.raises(ToolError) as caught:
        middleware.fix(shape, {})
    text = str(caught.value)
    assert text.count("missing required parameter '") == 10 and "and 4 more missing required parameters" in text


def test_the_both_names_refusal_names_one_pair_only():
    shape = ToolShape("demo", {"properties": {"body": {"type": "string"}, "other": {"type": "string"}}, "required": []})
    middleware = AliasMiddleware({"demo": shape}, {"demo": {"comment": "body", "text": "body"}}, {}, {})
    with pytest.raises(ToolError) as caught:
        middleware.fix(shape, {"comment": 1, "text": 2, "body": 3})
    text = str(caught.value)
    assert text.count("were sent") == 1 and "'comment'" in text and "'text'" not in text


# --------------------------------------------------------------------------
# Logs
# --------------------------------------------------------------------------


async def test_one_info_line_per_rename_and_never_a_value(make_app, caplog):
    app, recorder = make_app()
    caplog.set_level(logging.DEBUG)
    await outcome(app, recorder, "list_time_entries", {"ticket_id": CANARY, "started_from": "2026-01-01T00:00:00Z"})
    lines = [r for r in caplog.records if r.name == "gorelo-mcp.aliases"]
    assert [r.levelno for r in lines] == [logging.INFO, logging.INFO]
    texts = sorted(r.getMessage() for r in lines)
    assert texts == [
        "parameter renamed: tool=list_time_entries alias=started_from real=started_since",
        "parameter renamed: tool=list_time_entries alias=ticket_id real=ticket_ids",
    ]
    assert CANARY not in caplog.text and "2026-01-01" not in caplog.text


async def test_a_refusal_logs_no_value(make_app, caplog):
    app, recorder = make_app()
    caplog.set_level(logging.DEBUG)
    await outcome(app, recorder, "create_ticket_comment", {"ticket_id": TICKET, "body": CANARY, "is_private": CANARY})
    assert CANARY not in caplog.text


async def test_the_nested_rename_logs_names_only(make_app, caplog):
    app, recorder = make_app()
    caplog.set_level(logging.INFO)
    await outcome(app, recorder, "update_document", {"document_id": uid(2), "edits": [{"old_string": CANARY, "new_string": "n"}]})
    messages = [r.getMessage() for r in caplog.records if r.name == "gorelo-mcp.aliases"]
    assert len(messages) == 2 and CANARY not in caplog.text
    assert any("alias=edits[].old_string real=edits[].find" in m for m in messages)


# --------------------------------------------------------------------------
# Schemas and start-time validation
# --------------------------------------------------------------------------


async def test_tools_list_is_identical_with_and_without_the_middleware(make_app):
    with_mw, _ = make_app()
    without, _ = make_app(with_middleware=False)
    first = [t.model_dump_json() for t in await list_tools(with_mw)]
    second = [t.model_dump_json() for t in await list_tools(without)]
    assert first and first == second


def test_the_real_table_validates_against_the_real_registry():
    validate_alias_table(SHAPES)
    build_alias_middleware(SELECTED, REGISTRY)


def test_a_table_entry_for_a_tool_that_does_not_exist_fails_the_start(monkeypatch):
    monkeypatch.setitem(_aliases.ALIAS_TABLE, "no_such_tool", {"a": "b"})
    with pytest.raises(AliasTableError, match="no_such_tool: no such tool"):
        build_alias_middleware(SELECTED, REGISTRY)


def test_a_table_entry_whose_target_does_not_exist_fails_the_start(monkeypatch):
    monkeypatch.setitem(_aliases.ALIAS_TABLE, "list_time_entries", {"started_from": "started_never"})
    with pytest.raises(AliasTableError, match="no parameter 'started_never'"):
        build_alias_middleware(SELECTED, REGISTRY)


def test_an_alias_that_is_a_real_parameter_fails_the_start(monkeypatch):
    monkeypatch.setitem(_aliases.ALIAS_TABLE, "list_time_entries", {"started_since": "started_before"})
    with pytest.raises(AliasTableError, match="alias 'started_since' is a real parameter"):
        build_alias_middleware(SELECTED, REGISTRY)


def test_a_bad_nested_or_hint_entry_fails_the_start(monkeypatch):
    monkeypatch.setitem(_aliases.NESTED_ALIAS_TABLE, ("update_document", "edits"), {"find": "replace", "x": "nope"})
    with pytest.raises(AliasTableError) as caught:
        build_alias_middleware(SELECTED, REGISTRY)
    assert "alias 'find' is a real property" in str(caught.value) and "no property 'nope'" in str(caught.value)
    monkeypatch.undo()
    monkeypatch.setitem(_aliases.NESTED_ALIAS_TABLE, ("list_documents", "client_ids"), {"a": "b"})
    with pytest.raises(AliasTableError, match="not a list of objects"):
        build_alias_middleware(SELECTED, REGISTRY)
    monkeypatch.undo()
    monkeypatch.setitem(_aliases.FIXED_HINTS, ("create_ticket_comment", "body"), (("nope",), "x"))
    with pytest.raises(AliasTableError, match="hint for 'body' names 'nope'"):
        build_alias_middleware(SELECTED, REGISTRY)


def test_a_test_registry_without_the_real_tools_skips_missing_tools_only(monkeypatch):
    from tools._common import Registry

    build_alias_middleware([], Registry())  # no tools at all: the real entries are skipped, not errors
    monkeypatch.setitem(_aliases.ALIAS_TABLE, "list_time_entries", {"started_from": "started_never"})
    build_alias_middleware([], Registry())  # the tool is absent too, so still skipped


# --------------------------------------------------------------------------
# A PRESENT argument is never "missing", whatever its value (False, 0, 0.0, "" and None are values)
# --------------------------------------------------------------------------

FALSY_VALUES = [False, 0, 0.0, "", None]


@pytest.mark.parametrize("value", FALSY_VALUES, ids=repr)
def test_a_falsy_value_for_a_required_parameter_is_present_to_the_alias_layer(value):
    shape = SHAPES["get_ticket"]
    assert "ticket_id" in shape.required
    arguments = {"ticket_id": value}
    assert AliasMiddleware(SHAPES).fix(shape, arguments) is arguments  # not refused as missing or unknown, and not changed


@pytest.mark.parametrize("value", FALSY_VALUES, ids=repr)
async def test_a_falsy_value_for_a_required_parameter_reaches_the_frameworks_own_type_check(make_app, value):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "get_ticket", {"ticket_id": value})
    assert is_error and not seen  # nothing is sent to Gorelo
    assert "missing required parameter" not in text and "unknown parameter" not in text, text  # the alias layer did not answer
    assert "ticket_id" in text, text  # the answer comes from the type check or from the tool and names the parameter


# --------------------------------------------------------------------------
# Hints: action words, lists that replace, toolsets, edits, type advice
# --------------------------------------------------------------------------


def refusal(tool, args, middleware=None):
    middleware = middleware or AliasMiddleware(SHAPES)
    with pytest.raises(ToolError) as caught:
        middleware.fix(SHAPES[tool], args)
    return str(caught.value)


@pytest.mark.parametrize(
    "tool, args",
    [
        ("update_contact", {"contact_id": 5, "remove_secondary_email": ["a@example.com"]}),
        ("update_contact", {"contact_id": 5, "delete_secondary_email": ["a@example.com"]}),
        ("update_ticket", {"ticket_id": TICKET, "delete_watcher_ids": [5]}),
        ("update_ticket", {"ticket_id": TICKET, "clear_watcher_ids": True}),
        ("update_ticket", {"ticket_id": TICKET, "add_watcher_ids": [5]}),
        ("update_ticket", {"ticket_id": TICKET, "add_tag_ids": [5]}),
        ("update_project", {"project_id": TICKET, "delete_watcher_ids": [5]}),
        ("update_contact", {"contact_id": 5, "new_tag_ids": [5]}),
        ("update_contact", {"contact_id": 5, "no_tag_ids": [5]}),
    ],
)
def test_a_name_that_differs_in_an_action_word_is_never_offered_as_a_spelling(tool, args):
    text = refusal(tool, args)
    assert "unknown parameter" in text and "Did you mean" not in text, text


def test_two_names_with_the_same_action_word_keep_their_did_you_mean():
    assert "Did you mean 'remove_service_line_ids'?" in refusal("update_contract", {"remove_line_ids": "x"})


@pytest.mark.parametrize(
    "tool, args, real",
    [
        ("update_contact", {"contact_id": 5, "add_tag_ids": [5]}, "tag_ids"),
        ("update_contact", {"contact_id": 5, "add_tag_id": 5}, "tag_ids"),
        ("update_contact", {"contact_id": 5, "add_secondary_email": ["a@example.com"]}, "secondary_email"),
        ("update_ticket", {"ticket_id": TICKET, "add_watcher_ids": [5]}, "watcher_ids"),
        ("update_ticket", {"ticket_id": TICKET, "add_group_ids": [5]}, "group_ids"),
    ],
)
async def test_an_add_name_on_a_write_is_told_that_the_list_replaces_the_whole_list(make_app, tool, args, real):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, tool, args)
    assert is_error and not seen
    assert f"This tool takes '{real}', a list that replaces the whole list." in text, text
    assert "Did you mean" not in text


def test_an_add_name_for_a_list_that_does_not_replace_says_no_such_thing():
    text = refusal("create_ticket", {"add_cc_contact_ids": [5]})
    assert "This tool takes 'cc_contact_ids', a list." in text and "replaces" not in text, text


def test_an_add_name_on_a_read_is_not_pointed_at_a_list():
    text = refusal("list_tickets", {"add_tag_ids": [5]})
    assert "This tool takes" not in text


@pytest.mark.parametrize(
    "tool, alias, real",
    [
        ("update_invoice", "remove_line_id", "remove_line_ids"),
        ("update_contract", "remove_service_line_id", "remove_service_line_ids"),
        ("update_item", "remove_sub_item_id", "remove_sub_item_ids"),
        ("update_client_location", "remove_billing_contact_id", "remove_billing_contact_ids"),
    ],
)
def test_a_list_named_remove_is_never_said_to_replace_the_whole_list(tool, alias, real):
    assert not SHAPES[tool].replaces(real)
    text = refusal(tool, {alias: 5})
    assert f"This tool takes '{real}', a list." in text and "replaces" not in text, text


def test_the_lists_that_replace_are_pinned_as_a_literal_set():
    found = {(name, param) for name, shape in SHAPES.items() for param in shape.list_params if shape.replaces(param)}
    assert found == {
        ("update_client", "group_ids"),
        ("update_client_location", "billing_contact_ids"),
        ("update_contact", "secondary_email"),
        ("update_contact", "tag_ids"),
        ("update_contract", "contact_ids"),  # described as "REPLACING the set"
        ("update_contract", "location_ids"),  # described as "replacing the set"
        ("update_item", "sub_items"),
        ("update_project", "group_ids"),
        ("update_project", "shared_with_contact_ids"),
        ("update_project", "tag_ids"),
        ("update_project", "watcher_ids"),
        ("update_project_comment", "attachments"),
        ("update_project_task", "agent_asset_ids"),
        ("update_project_task", "assisting_assignee_ids"),
        ("update_project_task", "blocked_by_task_ids"),
        ("update_project_task", "blocking_task_ids"),
        ("update_project_task", "custom_asset_ids"),
        ("update_project_task", "uptime_ids"),
        ("update_project_task", "watcher_ids"),
        ("update_task_comment", "attachments"),
        ("update_ticket", "agent_asset_ids"),
        ("update_ticket", "assisting_assignee_ids"),
        ("update_ticket", "cc_contact_ids"),
        ("update_ticket", "custom_asset_ids"),
        ("update_ticket", "group_ids"),
        ("update_ticket", "tag_ids"),
        ("update_ticket", "uptime_ids"),
        ("update_ticket", "watcher_ids"),
        ("update_ticket_comment", "attachments"),
        ("update_uptime_check", "tag_ids"),
    }


@pytest.mark.parametrize(
    "tool, param",
    [
        ("update_invoice", "add_lines"),
        ("update_invoice", "update_lines"),
        ("update_document", "edits"),
        ("update_ticket", "clear_fields"),
        ("update_project_task", "clear_fields"),
        ("update_project", "clear_fields"),
    ],
)
def test_a_list_of_additions_changes_edits_or_cleared_fields_never_replaces_the_stored_list(tool, param):
    shape = SHAPES[tool]
    assert param in shape.list_params
    assert not shape.replaces(param)


@pytest.mark.parametrize(
    "tool, args, real",
    [
        ("update_ticket", {"ticket_id": TICKET, "watcher_user_id": 5}, "watcher_ids"),
        ("update_ticket", {"ticket_id": TICKET, "watchers_id": 5}, "watcher_ids"),
        ("update_ticket", {"ticket_id": TICKET, "custom_assets_id": 5}, "custom_asset_ids"),
        ("update_contact", {"contact_id": 5, "tags_id": 5}, "tag_ids"),
        ("update_ticket", {"ticket_id": TICKET, "append_watcher_ids": [5]}, "watcher_ids"),
        ("update_contact", {"contact_id": 5, "append_secondary_email": ["a@example.com"]}, "secondary_email"),
        ("update_project", {"project_id": 7001, "watcher_user_id": 5}, "watcher_ids"),
    ],
)
def test_a_close_name_that_points_at_a_replacing_list_carries_the_warning(tool, args, real):
    text = refusal(tool, args)
    assert f"Did you mean '{real}'? It is a list that replaces the whole list." in text, text


@pytest.mark.parametrize("alias, real", [("contact_id", "contact_ids"), ("location_id", "location_ids")])
def test_a_list_described_as_replacing_is_said_to_replace(alias, real):
    text = refusal("update_contract", {alias: 5})
    assert f"This tool takes '{real}', a list that replaces the whole list." in text, text


@pytest.mark.parametrize("toolsets", [("core", "tickets"), ("core", "tickets", "time", "billing", "uptime")])
def test_the_filter_against_another_kind_of_record_does_not_depend_on_the_toolsets(toolsets):
    selected = REGISTRY.select(frozenset(toolsets), False, None)
    middleware = build_alias_middleware(selected, REGISTRY)
    for tool, args, not_named in (
        ("update_ticket", {"ticket_id": TICKET, "contract_id": 42}, "contact_id"),
        ("list_tickets", {"contract_id": "42"}, "contact_ids"),
        ("create_ticket", {"section_id": 7}, "location_id"),
    ):
        with pytest.raises(ToolError) as caught:
            middleware.fix(middleware.shapes[tool], args)
        text = str(caught.value)
        assert "unknown parameter" in text and f"Did you mean '{not_named}'" not in text, (toolsets, tool, text)


def test_an_edits_item_with_old_string_new_string_and_replace_all_gets_a_plain_message():
    item = {"old_string": CANARY, "new_string": "x", "replace_all": False}
    text = refusal("update_document", {"document_id": uid(2), "edits": [{"find": "a", "replace": "b"}, item]})
    assert text.startswith("update_document: edits (item 2) takes 'find' and 'replace' only"), text
    assert "'old_string', 'new_string', 'replace_all'" in text
    assert "one edit for each place" in text and "no replace all" in text
    for part in (CANARY, "pydantic", "input_value", "validation error"):
        assert part not in text


async def test_an_edits_item_with_replace_all_is_refused_before_anything_is_sent(make_app, caplog):
    app, recorder = make_app()
    caplog.set_level(logging.INFO)
    args = {"document_id": uid(2), "edits": [{"old_string": CANARY, "new_string": "x", "replace_all": True}]}
    is_error, text, seen = await outcome(app, recorder, "update_document", args)
    assert is_error and not seen
    assert "takes 'find' and 'replace' only" in text and "one edit for each place" in text
    for part in (CANARY, "pydantic", "input_value"):
        assert part not in text and part not in caplog.text


def test_an_edits_item_with_the_right_names_or_only_the_old_names_is_not_touched_by_the_new_message():
    middleware = AliasMiddleware(SHAPES)
    shape = SHAPES["update_document"]
    ok = {"document_id": uid(2), "edits": [{"find": "a", "replace": "b"}]}
    assert middleware.fix(shape, ok) is ok
    renamed = middleware.fix(shape, {"document_id": uid(2), "edits": [{"old_string": "a", "new_string": "b"}]})
    assert renamed["edits"] == [{"find": "a", "replace": "b"}]


@pytest.mark.parametrize("value", [1.5, [1], {"a": 1}])
async def test_a_value_that_is_not_text_is_not_told_to_drop_the_quotes(make_app, value):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "search_agents", {"client_id": "7", "offline_days": value})
    assert is_error and not seen
    assert "offline_days: expected a valid integer" in text, text
    assert "without quotes" not in text


async def test_a_number_sent_as_text_keeps_the_advice_about_quotes(make_app):
    app, recorder = make_app()
    is_error, text, seen = await outcome(app, recorder, "search_agents", {"client_id": "7", "offline_days": "7"})
    assert is_error and not seen
    assert "offline_days: expected a valid integer, got a string (send a number without quotes)." in text, text


# --------------------------------------------------------------------------
# Spelling help: the two ends of a range, words for the opposite action, ids of another kind of record
# --------------------------------------------------------------------------

LOWER_BOUNDS = ("from", "since", "after", "start")
UPPER_BOUNDS = ("to", "before", "until", "end")
ALL_BOUNDS = LOWER_BOUNDS + UPPER_BOUNDS
OPPOSITE_ACTION_WORDS = ("exclude", "except", "detach", "drop", "unlink", "unassign", "unset")
OLD_ACTION_WORDS = ("add", "remove", "clear", "delete", "new", "no")
DID_YOU_MEAN = re.compile(r"Did you mean '([^']+)'")


def _bound_of(name):
    """"lower" or "upper" when the last word of a name is a bound, else None."""
    word = name.rsplit("_", 1)[-1]
    return "lower" if word in LOWER_BOUNDS else "upper" if word in UPPER_BOUNDS else None


def _stem_of(name):
    return name.rsplit("_", 1)[0] if "_" in name else ""


def _spelled(stem, word):
    return f"{stem}_{word}" if stem else word


def _refusal_or_none(shape, args):
    try:
        AliasMiddleware(SHAPES).fix(shape, args)
    except ToolError as error:
        return str(error)
    return None


@pytest.mark.parametrize(
    "tool, wrong, meant",
    [
        ("list_tickets", "created_from", "created_since"),
        ("list_tickets", "created_start", "created_since"),
        ("list_tickets", "created_to", "created_before"),
        ("list_tickets", "created_end", "created_before"),
        ("list_tickets", "closed_until", "closed_before"),
        ("list_tickets", "updated_after", "updated_since"),
        ("search_tickets", "created_from", "created_since"),
        ("list_payments", "payment_date_from", "payment_date_since"),
        ("list_payments", "payment_date_to", "payment_date_before"),
        ("list_invoices", "due_date_from", "due_date_since"),
        ("list_invoices", "invoice_date_until", "invoice_date_before"),
        ("list_contracts", "end_date_from", "end_date_since"),
        ("list_contracts", "end_date_to", "end_date_before"),
        ("list_project_tasks", "due_from", "due_after"),
        ("list_project_tasks", "due_until", "due_before"),
        ("list_time_entries", "started_after", "started_since"),
        ("list_deletions", "from", "since"),
        ("list_deletions", "after", "since"),
    ],
)
def test_a_name_that_ends_in_a_bound_gets_the_parameter_with_the_same_stem_and_the_same_end(tool, wrong, meant):
    text = refusal(tool, {wrong: "2026-01-01T00:00:00Z"})
    assert f"unknown parameter '{wrong}'. Did you mean '{meant}'?" in text, text


def test_a_name_with_a_bound_never_gets_the_other_end_even_when_it_is_the_closest_match():
    # created_before is the closest spelling of created_from, but it is the other end of the range
    text = refusal("list_tickets", {"created_from": "x"})
    assert "created_before" not in text.split("Parameters:")[0], text
    assert "created_before" not in refusal("list_payments", {"payment_date_from": "x"}).split("Parameters:")[0]


def test_every_bound_of_every_tool_is_answered_with_the_parameter_of_the_same_stem_and_end():
    checked = 0
    for name, shape in SHAPES.items():
        if shape.open:
            continue
        for param in shape.params:
            end = _bound_of(param)
            if end is None:
                continue
            words = LOWER_BOUNDS if end == "lower" else UPPER_BOUNDS
            for word in words:
                wrong = _spelled(_stem_of(param), word)
                if wrong in shape.param_set or wrong in ALIAS_TABLE.get(name, {}):  # a table alias is renamed, not refused
                    continue
                text = _refusal_or_none(shape, {wrong: "x"})
                assert text is not None and f"unknown parameter '{wrong}'. Did you mean '{param}'?" in text, (name, wrong, text)
                checked += 1
    assert checked > 100


def test_no_hint_ever_names_the_other_end_of_a_range():
    stems = {_stem_of(p) for shape in SHAPES.values() for p in shape.params if _bound_of(p)}
    checked = 0
    for name, shape in SHAPES.items():
        if shape.open:
            continue
        for stem in sorted(stems):
            for word in ALL_BOUNDS:
                wrong = _spelled(stem, word)
                if wrong in shape.param_set or wrong in ALIAS_TABLE.get(name, {}):
                    continue
                text = _refusal_or_none(shape, {wrong: "x"})
                assert text is not None
                for meant in DID_YOU_MEAN.findall(text):
                    other = _bound_of(meant)
                    assert other is None or other == _bound_of(wrong), (name, wrong, text)
                checked += 1
    assert checked > 1000


def test_a_name_with_a_bound_and_no_parameter_of_its_stem_keeps_a_closest_match_of_its_own_end_only():
    # list_projects has no due filter: due_before is still offered updated_before (the same end), due_after is not offered it
    assert "Did you mean 'updated_before'?" in refusal("list_projects", {"due_before": "x"})
    assert "updated_before" not in refusal("list_projects", {"due_after": "x"}).split("Parameters:")[0]


@pytest.mark.parametrize(
    "tool, wrong, meant",
    [
        ("search_tickets", "include_closed", "exclude_closed"),
        ("update_ticket", "drop_watcher_ids", "watcher_ids"),
        ("update_ticket", "exclude_cc_contact_ids", "cc_contact_ids"),
        ("update_ticket", "detach_agent_asset_ids", "agent_asset_ids"),
        ("update_ticket", "unlink_custom_asset_ids", "custom_asset_ids"),
    ],
)
def test_a_word_for_the_opposite_action_is_never_offered_as_a_spelling(tool, wrong, meant):
    assert meant in SHAPES[tool].param_set
    text = refusal(tool, {wrong: [5]})
    assert f"unknown parameter '{wrong}'." in text and "Did you mean" not in text, text
    assert "replaces the whole list" not in text, text


def test_a_name_without_the_opposite_word_is_still_offered_the_include_name():
    text = refusal("client_device_report", {"pending_updates": True})
    assert "unknown parameter 'pending_updates'. Did you mean 'include_pending_updates'?" in text, text


def test_the_words_for_the_opposite_action_are_in_the_set_and_include_is_not():
    for word in OPPOSITE_ACTION_WORDS:
        assert word in _aliases._ACTION_WORDS
    assert "include" not in _aliases._ACTION_WORDS


def test_a_real_exclude_name_still_gets_its_own_spelling_help():
    assert "Did you mean 'exclude_closed'?" in refusal("search_tickets", {"exclude_closd": True})


def test_no_action_word_in_front_of_a_list_of_a_write_tool_gets_that_list_as_a_spelling():
    checked = 0
    for name, shape in SHAPES.items():
        if shape.kind == "read" or shape.open:
            continue
        for param in sorted(shape.list_params):
            for word in OPPOSITE_ACTION_WORDS + OLD_ACTION_WORDS:
                wrong = f"{word}_{param}"
                if wrong in shape.param_set or word in param.split("_"):  # clear_clear_fields is a stutter of clear_fields
                    continue
                text = _refusal_or_none(shape, {wrong: [5]})
                assert text is not None
                assert f"Did you mean '{param}'" not in text, (name, wrong, text)
                checked += 1
    assert checked > 500


@pytest.mark.parametrize(
    "tool, wrong",
    [
        ("update_invoice", "remove_ticket_ids"),
        ("update_invoice", "remove_client_ids"),
        ("update_invoice", "remove_item_ids"),
        ("update_client_location", "remove_contract_ids"),
        ("update_contract", "remove_device_ids"),
        ("update_item", "remove_line_ids"),
        ("update_invoice", "remove_sub_item_ids"),
    ],
)
def test_a_remove_name_for_another_kind_of_record_is_not_called_a_misspelling(tool, wrong):
    text = refusal(tool, {wrong: [5]})
    assert f"unknown parameter '{wrong}'." in text and "Did you mean" not in text, text


def test_two_remove_names_of_the_same_kind_of_record_keep_their_spelling_help():
    assert "Did you mean 'remove_service_line_ids'?" in refusal("update_contract", {"remove_line_ids": [5]})
    assert "Did you mean 'remove_line_ids'?" in refusal("update_invoice", {"remove_lines_ids": [5]})

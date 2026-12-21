"""tools/_aliases.py: exact parameter renames and plain messages for wrong arguments (offline, no sockets).

The middleware is mounted on a server built the way build_server builds it (real tools from the registry, a recording fake
Gorelo transport); any AliasMiddleware that build_server already mounts is removed first, so "without" really is without.
"""

import json
import logging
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
        for value in (7, "abc"):
            fixed = middleware.fix(shape, {**base, alias: value})
            assert fixed == {**base, real: [value]}, (tool, alias)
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
        {"document_id": uid(2), "items": [{"id": uid(3), "type": "ticket"}]},
        {"document_id": uid(2), "related_items": [{"id": uid(3), "type": "ticket"}]},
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

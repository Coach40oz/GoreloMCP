"""Exact parameter renames and plain messages for wrong arguments, in one central layer (release 2.0.0).

A chat that sends a wrong parameter name whose meaning is certain (`client_id` for `client_ids`, `old_string` for
`find`) is understood; every other wrong or missing argument gets one plain message built from names only.

This is a FastMCP middleware with an `on_call_tool` hook: it sees the tool name and the raw arguments before the
framework validates them. What it does, in order:

1. Renames, each applied only when the right name is ABSENT from the call (both present: refused, naming both).
   a. The general rule, derived from each registered tool's own signature when the middleware is built, never from a
      hand list: on a tool of kind "read", an unknown argument `X_id` is read as `X_ids = [value]` when the tool has a
      list parameter `X_ids` and no parameter `X_id`. The value must be one scalar (a string or an integer), else the
      call is refused. On any other kind (write, destructive) nothing is renamed: a single id there may have meant "add"
      and `tag_ids=[5]` would wipe the other tags of a real record, so the call is refused with a plain message.
      One value is converted here: a whole number that arrives as text. A Claude chat types an argument by the
      schema of the parameter it is sent under, and a name the tool does not declare has no schema, so `client_id=123`
      reaches the server as the text "123", while the list `client_ids` takes integers only and would refuse the text.
      So, after this rename only, when every item type of `X_ids` is integer, text that is exactly one whole number in
      its plain form (`0`, or a digit 1 to 9 followed by up to 18 digits, ASCII only: no sign, space, leading zero,
      decimal point or separator) becomes that number. Any other text there ("123,456", "[123]", "true", a name) is
      refused with a plain message that shows the list form. A list of text (GUIDs, display numbers) gets the text
      as it is. A declared parameter, a number sent as a number and every write convert nothing.
   b. ALIAS_TABLE (pure synonyms) and NESTED_ALIAS_TABLE (names inside the items of a list parameter).
2. Apart from that one conversion a rename never changes a value, adds a default or widens what a tool accepts: the
   call goes on to the normal validation and the tool behaves exactly as if the right name had been sent. The schemas
   that tools/list shows are not touched (the middleware never changes a tool).
3. One INFO log line per applied rename: the tool, the alias and the real name, never a value.
4. Plain messages. Unknown and missing parameter names are PRE-CHECKED here against the tool's own schema before the
   call goes on, because the text of the framework's validator carries the offending values. A wrong TYPE still reaches
   the framework and keeps its message, except after a rename: that message names a parameter the caller did not send
   (and quotes the value), so it is answered in plain words instead: both names, the position and the kind of each
   wrong value, never the value, and a last sentence that says what works ("Call again with 'related_items' and a
   JSON list."). When the parameter that failed is another one than the renamed, the last sentence says to fix that one
   as named above and to send the renamed one under its real name. The framework raises its public ValidationError through call_next, with the pydantic error as the
   cause. A close spelling ("Did you mean") is not offered across kinds of record: `contract_id` is a real
   parameter of other tools, so it is not a misspelling of `contact_id`; related names in either direction
   (`assignee_id` and `lead_assignee_id`, `billing_service_line_id` and `service_line_id`) still get it. Nor is it
  offered when the two names differ in an action word (add, remove, clear, delete, new, no, exclude, except, detach, drop,
  unlink, unassign, unset): `remove_secondary_email` is the opposite of `secondary_email`, and `add_tag_ids` is not `tag_ids`,
  which replaces the whole list. A name that ends in a bound (from, since, after, start; to, before, until, end) gets the
  parameter with the same stem and the same end of the range (`payment_date_since` for `payment_date_from`), never the other
  end. Two `remove_` names are compared by the record they name: `remove_ticket_ids` is not `remove_line_ids`. An unknown
  `add_` name on a write that has the list gets the sentence that names the list and says whether it replaces the stored
  one, as a single id does. Edits that carry `old_string`, `new_string` and `replace_all` get a plain message that says
  what update_document takes.
5. An unknown tool name passes through untouched to the framework's own error.

The tool schemas are read with fastmcp's own `Tool.from_function`, the call `add_tool` makes, so the names and the
required list are exactly what the validator uses.
"""

from __future__ import annotations

import difflib
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

from fastmcp.exceptions import ToolError, ValidationError
from fastmcp.server.middleware import Middleware
from fastmcp.tools import Tool
from pydantic import ValidationError as PydanticValidationError

from tools._common import describe_value

logger = logging.getLogger("gorelo-mcp.aliases")

# Pure synonyms: tool -> {alias: real name}. Each is pinned by a test. An alias that is a real parameter of its tool, or a
# real name the tool does not have, makes the server refuse to start (validate_alias_table).
ALIAS_TABLE: dict[str, dict[str, str]] = {
    "create_ticket_comment": {"comment": "body", "body_html": "body", "text": "body"},
    "add_document_related_items": {"items": "related_items"},
    "list_time_entries": {"started_from": "started_since", "started_to": "started_before"},
}

# Names inside each item of a list parameter: (tool, list parameter) -> {alias: real name}. An item is renamed only when it
# has exactly the alias keys and none of the real names.
NESTED_ALIAS_TABLE: dict[tuple[str, str], dict[str, str]] = {
    ("update_document", "edits"): {"old_string": "find", "new_string": "replace"},
}

# Wrong names whose meaning differs from the real parameter: never renamed, but the message says what to use.
# (tool, wrong name) -> (the real parameters the hint is about, hint text).
FIXED_HINTS: dict[tuple[str, str], tuple[tuple[str, ...], str]] = {
    ("create_ticket_comment", "is_private"): (
        ("conversation_type",),
        "use conversation_type ('private', 'public', 'side_conversation' or 'approval')",
    ),
    # upload_attachment takes item_type ('ticket', 'task', 'project' or 'document') and item_id (the record's UUID)
    ("upload_attachment", "document_id"): (("item_type", "item_id"), "use item_type and item_id"),
    ("upload_attachment", "ticket_id"): (("item_type", "item_id"), "use item_type and item_id"),
}

SIMILARITY_CUTOFF = 0.75
MAX_NAME_CHARS = 40
# One whole number in its plain form: ASCII digits, no sign, space, leading zero, decimal point or separator. 19 digits hold
# every int64 id; a number above the largest id is converted and then refused by the tool's own check, as [number] is.
_PLAIN_WHOLE_NUMBER = re.compile(r"0|[1-9][0-9]{0,18}")
# Words that turn a name into its opposite or into a different action: two names that differ in one of them are never
# offered as each other's spelling. `include` is not one of them: include_pending_updates is the real name of pending_updates.
_ACTION_WORDS = frozenset(
    {"add", "remove", "clear", "delete", "new", "no", "exclude", "except", "detach", "drop", "unlink", "unassign", "unset"}
)
# The last word of a name can be one end of a range: created_since is the lower end and created_before the upper end.
_LOWER_BOUNDS = frozenset({"from", "since", "after", "start"})
_UPPER_BOUNDS = frozenset({"to", "before", "until", "end"})
# Keys that Claude's own edit tool has and update_document does not: an item of the list with the alias keys and one of these
# is refused with a plain message that says what the tool takes.
NESTED_FOREIGN_KEYS: dict[tuple[str, str], frozenset[str]] = {("update_document", "edits"): frozenset({"replace_all"})}
MAX_NAMED = 10  # at most this many unknown names, and this many missing required names, are named in a message


class AliasTableError(RuntimeError):
    """The alias table does not match the registered tools: a programming error that fails the start."""


class ToolShape:
    """What the validator accepts for one tool: its parameter names, the required ones and the list parameters."""

    def __init__(
        self, name: str, schema: Mapping[str, Any], kind: str | None = "read", doc: str | None = None
    ) -> None:
        self.name = name
        self.kind = kind  # the registry's kind; only "read" tools get the general rename
        self.doc = doc or ""
        properties = schema.get("properties") or {}
        self.params: list[str] = list(properties)
        self.param_set: frozenset[str] = frozenset(properties)
        self.required: frozenset[str] = frozenset(schema.get("required") or ())
        self.list_params: frozenset[str] = frozenset(
            key for key, node in properties.items() if _is_list(node)
        )
        self._defs: Mapping[str, Any] = schema.get("$defs") or {}
        self._properties: Mapping[str, Any] = properties
        self.integer_lists: frozenset[str] = frozenset(key for key in self.list_params if self._item_types(key) == {"integer"})
        self.open: bool = schema.get("additionalProperties", False) not in (False, None)

    def item_names(self, param: str) -> frozenset[str] | None:
        """The property names of the items of list parameter `param`, or None when they are not an object with properties."""
        node = self._properties.get(param)
        for branch in _branches(node):
            if branch.get("type") == "array":
                item = self._resolve(branch.get("items"))
                props = item.get("properties") if isinstance(item, Mapping) else None
                if isinstance(props, Mapping):
                    return frozenset(props)
        return None

    def _item_types(self, param: str) -> set[Any]:
        """The JSON types the items of list parameter `param` may have; None is in the set for a node with no plain type."""
        types: set[Any] = set()
        for branch in _branches(self._properties.get(param)):
            if branch.get("type") == "array":
                for node in _branches(self._resolve(branch.get("items"))) or [{}]:
                    if not ("anyOf" in node or "oneOf" in node):
                        types.add(node.get("type"))
        return types

    def replaces(self, param: str) -> bool:
        """True when the parameter's description, or a docstring sentence that names it, says the list replaces the stored list."""
        # a list of what to take away, add, change or clear, or of edits with a replace text, never replaces the stored list
        if param.startswith(("remove_", "add_", "update_", "clear_")) or "replace" in (self.item_names(param) or ()):
            return False
        node = self._properties.get(param)
        described = " ".join(branch.get("description", "") for branch in _branches(node))
        if _says_replace(described):
            return True
        # a docstring sentence that names the parameter and says it replaces
        return any(param in part and _says_replace(part) for part in self.doc.replace("\n", " ").split("."))

    def _resolve(self, node: Any) -> Any:
        if isinstance(node, Mapping) and isinstance(node.get("$ref"), str):
            return self._defs.get(node["$ref"].rsplit("/", 1)[-1])
        return node


def _says_replace(text: str) -> bool:
    """True when the text says "replace", "replaces" or "replacing"."""
    lowered = text.lower()
    return "replace" in lowered or "replacing" in lowered


def _action_words(name: Any) -> frozenset[str]:
    """The action words (add, remove, clear, delete, new, no, exclude, ...) among the words of a parameter name."""
    return frozenset(str(name).split("_")) & _ACTION_WORDS


def _bound(name: Any) -> tuple[str, str] | None:
    """(stem, end) when the last word of the name is a bound: ("created", "lower") for created_since, ("", "upper") for
    "until". None for any other name."""
    stem, _, word = str(name).rpartition("_")
    if word in _LOWER_BOUNDS:
        return stem, "lower"
    if word in _UPPER_BOUNDS:
        return stem, "upper"
    return None


def _branches(node: Any) -> list[Mapping[str, Any]]:
    if not isinstance(node, Mapping):
        return []
    found: list[Mapping[str, Any]] = [node]
    for key in ("anyOf", "oneOf"):
        for branch in node.get(key) or ():
            found.extend(_branches(branch))
    return found


def _is_list(node: Any) -> bool:
    return any(branch.get("type") == "array" for branch in _branches(node))


def shapes_of(tools: Iterable[Any]) -> dict[str, ToolShape]:
    """The ToolShape of each tool (a ToolSpec: `name` and `fn`), read the way add_tool reads it."""
    return {
        tool.name: ToolShape(
            tool.name, Tool.from_function(tool.fn).parameters, getattr(tool, "kind", None), getattr(tool.fn, "__doc__", None)
        )
        for tool in tools
    }


def validate_alias_table(
    shapes: Mapping[str, ToolShape],
    table: Mapping[str, Mapping[str, str]] = ALIAS_TABLE,
    nested: Mapping[tuple[str, str], Mapping[str, str]] = NESTED_ALIAS_TABLE,
    hints: Mapping[tuple[str, str], tuple[tuple[str, ...], str]] = FIXED_HINTS,
    *,
    strict_tools: bool = True,
) -> None:
    """Raise AliasTableError when an entry does not fit the tools. strict_tools False skips an entry whose tool is not in
    `shapes` (a test registry that does not hold the real tools); every other check still runs."""
    problems: list[str] = []

    def shape_for(tool: str, entry: str) -> ToolShape | None:
        shape = shapes.get(tool)
        if shape is None and strict_tools:
            problems.append(f"{entry}: no such tool")
        return shape

    for tool, pairs in table.items():
        shape = shape_for(tool, tool)
        if shape is None:
            continue
        for alias, real in pairs.items():
            if real not in shape.params:
                problems.append(f"{tool}: '{alias}' -> '{real}', but {tool} has no parameter '{real}'")
            if alias in shape.params:
                problems.append(f"{tool}: alias '{alias}' is a real parameter of {tool}")
    for (tool, param), pairs in nested.items():
        shape = shape_for(tool, f"{tool}.{param}")
        if shape is None:
            continue
        names = shape.item_names(param) if param in shape.list_params else None
        if names is None:
            problems.append(f"{tool}: '{param}' is not a list of objects with named properties")
            continue
        for alias, real in pairs.items():
            if real not in names:
                problems.append(f"{tool}: items of '{param}' have no property '{real}'")
            if alias in names:
                problems.append(f"{tool}: alias '{alias}' is a real property of the items of '{param}'")
    for (tool, wrong), (reals, _text) in hints.items():
        shape = shape_for(tool, f"{tool} hint {wrong}")
        if shape is None:
            continue
        for real in reals:
            if real not in shape.params:
                problems.append(f"{tool}: the hint for '{wrong}' names '{real}', which is not a parameter")
        if wrong in shape.params:
            problems.append(f"{tool}: the hinted wrong name '{wrong}' is a real parameter")
    if problems:
        raise AliasTableError("parameter alias table does not match the tools: " + "; ".join(problems))


def _shown(name: Any) -> str:
    """A caller's argument NAME for a message: names only, shortened. Never a value."""
    text = str(name)
    text = "".join(ch if ch.isprintable() else "?" for ch in text)
    return text if len(text) <= MAX_NAME_CHARS else text[:MAX_NAME_CHARS] + "..."


def _id_subject(name: Any) -> str | None:
    """"client" for client_id and client_ids, None for a name that is not an id."""
    match = re.fullmatch(r"(.+)_ids?", str(name))
    return match[1] if match else None


def _is_scalar_id(value: Any) -> bool:
    return isinstance(value, (str, int)) and not isinstance(value, bool)


# What to send instead, by pydantic's error type; the rest of the message is pydantic's own expectation.
_TYPE_ADVICE = {
    "int_type": "send a number without quotes",
    "list_type": "send a JSON list",
    "string_type": "send text",
}


def _wrong_type_text(shape: ToolShape, renamed: list[tuple[str, str]], error: PydanticValidationError) -> str:
    """One plain message for a wrong type after a rename: names, positions and kinds of value, never a value. It ends with
    the action that works: call again with the real name (and a JSON list when every real name takes a list). When only
    other parameters failed, it says to fix those as named above and to send the renamed ones under their real names."""
    tool = shape.name
    pairs = ", ".join(f"'{_shown(alias)}' as '{real}'" for alias, real in renamed)
    parts: list[str] = []
    entries = error.errors(include_url=False, include_context=False)
    for entry in entries[:MAX_NAMED]:
        where = ""
        for part in entry["loc"]:
            where += f"[{part}]" if isinstance(part, int) else f"{'.' if where else ''}{_shown(part)}"
        expected = entry["msg"].replace("Input should be", "expected", 1)
        got = "" if entry["type"] in ("missing", "extra_forbidden") else f", got {describe_value(entry['input'])}"
        advice = _TYPE_ADVICE.get(entry["type"])
        if entry["type"] == "int_type" and not isinstance(entry["input"], str):
            advice = None  # "without quotes" is only right for a number sent as text
        parts.append(f"{where}: {expected}{got}{f' ({advice})' if advice else ''}.")
    if len(entries) > MAX_NAMED:
        parts.append(f"and {len(entries) - MAX_NAMED} more problems.")
    reals = list(dict.fromkeys(real for _, real in renamed))
    failed = [entry["loc"][0] for entry in entries if entry["loc"]]
    # a nested real name ("edits[].find") belongs to the parameter before the bracket
    if failed and len(failed) == len(entries) and not any(real.split("[", 1)[0] in failed for real in reals):
        fixing = " and ".join(f"'{_shown(name)}'" for name in dict.fromkeys(failed[:MAX_NAMED]))
        sending = ", ".join(f"'{_shown(alias)}' under its real name '{real}'" for alias, real in renamed)
        return f"{tool}: read {pairs}, but the call does not fit. {' '.join(parts)} Nothing was sent to Gorelo. Fix {fixing} as named above, and send {sending}."
    names = ", ".join(f"'{real}'" for real in reals)
    kind = "a JSON list" if all(real in shape.list_params for real in reals) else "a value of the kind named above"
    return f"{tool}: read {pairs}, but the call does not fit. {' '.join(parts)} Nothing was sent to Gorelo. Call again with {names} and {kind}."


class AliasMiddleware(Middleware):
    """See the module docstring."""

    def __init__(
        self,
        shapes: Mapping[str, ToolShape],
        table: Mapping[str, Mapping[str, str]] = ALIAS_TABLE,
        nested: Mapping[tuple[str, str], Mapping[str, str]] = NESTED_ALIAS_TABLE,
        hints: Mapping[tuple[str, str], tuple[tuple[str, ...], str]] = FIXED_HINTS,
        id_shapes: Mapping[str, ToolShape] | None = None,
    ) -> None:
        self.shapes = dict(shapes)
        self.table = {tool: dict(pairs) for tool, pairs in table.items()}
        self.nested = {key: dict(pairs) for key, pairs in nested.items()}
        self.hints = dict(hints)
        # what each id parameter of any DECLARED tool is about ("contract" for contract_id and contract_ids), whatever toolsets
        # are switched on: `id_shapes` holds every declared tool, `shapes` only the served ones
        declared = self.shapes if id_shapes is None else id_shapes
        self.id_subjects = {subject for shape in declared.values() for name in shape.params if (subject := _id_subject(name))}

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        message = context.message
        shape = self.shapes.get(message.name)
        arguments = message.arguments
        if shape is None or not isinstance(arguments, dict):
            return await call_next(context)  # an unknown tool name: the framework's own error
        fixed, renamed = self._fix(shape, arguments)
        if not renamed:
            return await call_next(context)
        try:
            return await call_next(context.copy(message=message.model_copy(update={"arguments": fixed})))
        except ValidationError as error:
            cause = error.__cause__
            if not isinstance(cause, PydanticValidationError):
                raise
            raise ValidationError(_wrong_type_text(shape, renamed, cause), log_level=error.log_level) from cause

    # ------------------------------------------------------------------

    def fix(self, shape: ToolShape, arguments: dict[str, Any]) -> dict[str, Any]:
        """The arguments after the renames, or `arguments` itself when nothing changed. Raises ToolError (a plain message)
        for a refused rename, an unknown parameter or a missing required one."""
        return self._fix(shape, arguments)[0]

    def _fix(self, shape: ToolShape, arguments: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[str, str]]]:
        """fix(), and the (alias, real name) pairs it applied."""
        tool = shape.name
        args = dict(arguments)
        renamed: list[tuple[str, str]] = []

        for alias, real in self.table.get(tool, {}).items():
            if alias in args:
                if real in args:
                    earlier = next((name for name, target in renamed if target == real), None)
                    if earlier is not None:  # two aliases of one parameter: the caller never sent the real name
                        raise ToolError(f"{tool}: '{earlier}' and '{alias}' both mean '{real}'; send only '{real}'.")
                    raise ToolError(self._both(tool, alias, real))
                args[real] = args.pop(alias)
                renamed.append((alias, real))

        for key in [key for key in args if key not in shape.param_set]:
            plural = f"{key}s"
            if not (
                shape.kind == "read" and isinstance(key, str) and key.endswith("_id") and plural in shape.list_params
            ):
                continue
            if plural in args:
                raise ToolError(self._both(tool, key, plural))
            if not _is_scalar_id(args[key]):
                raise ToolError(
                    f"{tool}: parameter '{key}' takes one id and was not given one; "
                    f"to filter by several, use '{plural}' with a list."
                )
            value = args.pop(key)
            if isinstance(value, str) and plural in shape.integer_lists:
                if not _PLAIN_WHOLE_NUMBER.fullmatch(value):
                    raise ToolError(
                        f"{tool}: parameter '{key}' takes one id, a whole number such as 123, and was given "
                        f"{'an empty text' if not value else 'other text'}; for several ids use '{plural}' with a list "
                        "such as [123, 456]."
                    )
                value = int(value)
            args[plural] = [value]
            renamed.append((key, plural))

        for (nested_tool, param), pairs in self.nested.items():
            if nested_tool == tool and isinstance(args.get(param), list):
                foreign = NESTED_FOREIGN_KEYS.get((nested_tool, param), frozenset())
                for position, item in enumerate(args[param], 1):
                    if isinstance(item, dict) and foreign and set(item) == set(pairs) | foreign:
                        raise ToolError(self._foreign_item(tool, param, position, pairs, item))
                items, count = self._rename_items(args[param], pairs)
                if count:
                    args[param] = items
                    for alias, real in pairs.items():
                        renamed.append((f"{param}[].{alias}", f"{param}[].{real}"))

        self._check_names(shape, args)
        for alias, real in renamed:
            logger.info("parameter renamed: tool=%s alias=%s real=%s", tool, alias, real)
        return (args if renamed else arguments), renamed

    @staticmethod
    def _list_for(shape: ToolShape, key: Any, args: Mapping[str, Any]) -> str | None:
        """The list parameter that a single id (`tag_id`), or on a write an `add_` name (`add_tag_ids`), was probably meant
        for, when the caller did not send it; None otherwise."""
        if not isinstance(key, str):
            return None
        if key.endswith("_id") and f"{key}s" in shape.list_params and f"{key}s" not in args:
            return f"{key}s"
        if shape.kind != "read" and key.startswith("add_"):
            base = key[len("add_") :]
            for name in (base, f"{base}s" if base.endswith("_id") else base):
                if name in shape.list_params and name not in args:
                    return name
        return None

    @staticmethod
    def _close_name(shape: ToolShape, key: Any) -> list[str]:
        """The parameter that a wrong name is probably a spelling of, as a list of one, or []. A name that ends in a bound
        (from, since, after, start: the lower end of a range; to, before, until, end: the upper end) gets the parameter with
        the same stem and the same end, ahead of the closest match (payment_date_since for payment_date_from); the closest
        match of the other end is never offered, as it would filter the opposite way."""
        sent = _bound(key)
        if sent is not None:
            mates = [name for name in shape.params if _bound(name) == sent]
            if mates:
                return difflib.get_close_matches(str(key), mates, n=1, cutoff=0) or mates[:1]
        close = difflib.get_close_matches(str(key), shape.params, n=1, cutoff=SIMILARITY_CUTOFF)
        other = _bound(close[0]) if close else None
        if sent is not None and other is not None and other[1] != sent[1]:
            return []
        return close

    def _other_record(self, wrong: Any, real: str) -> bool:
        """True when `wrong` is the id of another kind of record than `real`: contract_id is a parameter of other tools, so
        it is not a misspelled contact_id. assignee_id and lead_assignee_id, or agent_id and agent_asset_id, stay related, whichever
        of the two is the longer name."""
        sent, taken = _id_subject(wrong), _id_subject(real)
        if sent is None or taken is None or sent == taken:
            return False
        known = sent in self.id_subjects  # remove_line_ids is a real parameter of another tool, "line" alone is no id subject
        if sent.startswith("remove_") and taken.startswith("remove_"):
            # both take records away: compare the kinds of record, remove_ticket_ids is no spelling of remove_line_ids
            sent, taken = sent[len("remove_") :], taken[len("remove_") :]
            if sent == taken:
                return False
        words_sent, words_taken = set(sent.split("_")), set(taken.split("_"))
        # not related when the extra word is "type" (client_type_id is not client_id), or when only one of them starts with
        # "remove_" (remove_service_line_ids takes a line away, service_line_id assigns one); whatever tools are registered
        if (words_sent ^ words_taken) & {"type"} and (words_sent <= words_taken or words_taken <= words_sent):
            return True
        if sent.startswith("remove_") != taken.startswith("remove_"):
            return True
        if not known and sent not in self.id_subjects:
            return False
        # related in BOTH directions: the words of one subject are all words of the other (lead_assignee_id for assignee_id,
        # billing_service_line_id for service_line_id, remove_line_ids for remove_service_line_ids)
        return not (words_sent <= words_taken or words_taken <= words_sent)

    @staticmethod
    def _foreign_item(tool: str, param: str, position: int, pairs: Mapping[str, str], item: Mapping[str, Any]) -> str:
        """The message for an item that has the alias names plus keys the tool does not take: names only, never a value."""
        sent = ", ".join(f"'{_shown(key)}'" for key in item)
        real = [f"'{name}'" for name in pairs.values()]
        return (
            f"{tool}: {param} (item {position}) takes {' and '.join(real)} only, and was sent {sent}. Each find must occur "
            "exactly once in the document: there is no replace all. To change several places, send one edit for each place, "
            "each with a find long enough to be unique (copy a few more words around it from get_document), or send the "
            "whole new text with body. Nothing was sent to Gorelo."
        )

    @staticmethod
    def _both(tool: str, alias: str, real: str) -> str:
        return f"{tool}: both '{_shown(alias)}' and '{real}' were sent; send only '{real}'."

    @staticmethod
    def _rename_items(items: list[Any], pairs: Mapping[str, str]) -> tuple[list[Any], int]:
        out: list[Any] = []
        count = 0
        for item in items:
            if isinstance(item, dict) and set(item) == set(pairs):
                out.append({pairs[key]: value for key, value in item.items()})
                count += 1
            else:
                out.append(item)
        return out, count

    def _check_names(self, shape: ToolShape, args: Mapping[str, Any]) -> None:
        tool = shape.name
        unknown_all = [] if shape.open else sorted((key for key in args if key not in shape.param_set), key=str)
        missing_all = [name for name in shape.params if name in shape.required and name not in args]
        if not unknown_all and not missing_all:
            return
        unknown = unknown_all[:MAX_NAMED]  # the close-match runs for these only: a call with 100,000 keys stays cheap
        missing = missing_all[:MAX_NAMED]
        parts: list[str] = []
        for key in unknown:
            text = f"unknown parameter '{_shown(key)}'."
            hint = self.hints.get((tool, key))
            if hint is not None and all(real in shape.params for real in hint[0]):
                text += f" {hint[1][0].upper()}{hint[1][1:]}."
            elif (target := self._list_for(shape, key, args)) is not None:
                # a tool that is not a read: never renamed, since one id there may have meant "add"
                text += f" This tool takes '{target}', a list"
                text += " that replaces the whole list." if shape.replaces(target) else "."
            else:
                close = self._close_name(shape, key)
                if close and _action_words(key) == _action_words(close[0]) and not self._other_record(key, close[0]):
                    text += f" Did you mean '{close[0]}'?"
                    if shape.kind != "read" and close[0] in shape.list_params and shape.replaces(close[0]):
                        text += " It is a list that replaces the whole list."
            parts.append(text)
        if len(unknown_all) > len(unknown):
            parts.append(f"and {len(unknown_all) - len(unknown)} more unknown parameters.")
        for name in missing:
            parts.append(f"missing required parameter '{name}'.")
        if len(missing_all) > len(missing):
            parts.append(f"and {len(missing_all) - len(missing)} more missing required parameters.")
        listing = ", ".join(f"{name} (required)" if name in shape.required else name for name in shape.params)
        if unknown_all:
            parts.append(f"Parameters: {listing}")
        raise ToolError(f"{tool}: " + " ".join(parts))


def build_alias_middleware(tools: Iterable[Any], registry: Any = None) -> AliasMiddleware:
    """The middleware for `tools` (the selected ToolSpecs of build_server).

    The alias tables are checked first, against every tool of `registry` (the full declared set, so a table entry about a
    tool whose toolset is switched off is still checked) and against `tools`. With the real registry a table entry whose tool
    does not exist is an error; with a test registry that lacks the real tools such an entry is skipped. A wrong entry raises
    AliasTableError: the server does not start."""
    from tools._common import REGISTRY

    selected = list(tools)
    declared = list(registry.specs) if registry is not None else selected
    known = {tool.name: tool for tool in declared}
    known.update({tool.name: tool for tool in selected})
    shapes = shapes_of(known.values())
    validate_alias_table(shapes, ALIAS_TABLE, NESTED_ALIAS_TABLE, FIXED_HINTS, strict_tools=registry is REGISTRY)
    return AliasMiddleware(
        {tool.name: shapes[tool.name] for tool in selected}, ALIAS_TABLE, NESTED_ALIAS_TABLE, FIXED_HINTS, id_shapes=shapes
    )

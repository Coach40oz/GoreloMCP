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
   b. ALIAS_TABLE (pure synonyms) and NESTED_ALIAS_TABLE (names inside the items of a list parameter).
2. A rename never changes a value, adds a default or widens what a tool accepts: the call goes on to the normal
   validation and the tool behaves exactly as if the right name had been sent. The schemas that tools/list shows
   are not touched (the middleware never changes a tool).
3. One INFO log line per applied rename: the tool, the alias and the real name, never a value.
4. Plain messages. Unknown and missing parameter names are PRE-CHECKED here against the tool's own schema before the
   call goes on: the framework's validator raises a pydantic error whose text carries the offending values, and a
   middleware cannot rewrite that text without touching framework internals, so the names are checked first. A wrong TYPE
   still reaches the framework, and its message is kept as it is.
5. An unknown tool name passes through untouched to the framework's own error.

The tool schemas are read with fastmcp's own `Tool.from_function`, the call `add_tool` makes, so the names and the
required list are exactly what the validator uses.
"""

from __future__ import annotations

import difflib
import logging
from collections.abc import Iterable, Mapping
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools import Tool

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
        self.open: bool = schema.get("additionalProperties", False) not in (False, None)
        self._defs: Mapping[str, Any] = schema.get("$defs") or {}
        self._properties: Mapping[str, Any] = properties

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

    def replaces(self, param: str) -> bool:
        """True when the parameter's description, or a docstring sentence that names it, says the list replaces the stored list."""
        node = self._properties.get(param)
        described = " ".join(branch.get("description", "") for branch in _branches(node))
        if "replace" in described.lower():
            return True
        # a docstring sentence that names the parameter and says it replaces
        return any(param in part and "replace" in part.lower() for part in self.doc.replace("\n", " ").split("."))

    def _resolve(self, node: Any) -> Any:
        if isinstance(node, Mapping) and isinstance(node.get("$ref"), str):
            return self._defs.get(node["$ref"].rsplit("/", 1)[-1])
        return node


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


def _is_scalar_id(value: Any) -> bool:
    return isinstance(value, (str, int)) and not isinstance(value, bool)


class AliasMiddleware(Middleware):
    """See the module docstring."""

    def __init__(
        self,
        shapes: Mapping[str, ToolShape],
        table: Mapping[str, Mapping[str, str]] = ALIAS_TABLE,
        nested: Mapping[tuple[str, str], Mapping[str, str]] = NESTED_ALIAS_TABLE,
        hints: Mapping[tuple[str, str], tuple[tuple[str, ...], str]] = FIXED_HINTS,
    ) -> None:
        self.shapes = dict(shapes)
        self.table = {tool: dict(pairs) for tool, pairs in table.items()}
        self.nested = {key: dict(pairs) for key, pairs in nested.items()}
        self.hints = dict(hints)

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        message = context.message
        shape = self.shapes.get(message.name)
        arguments = message.arguments
        if shape is None or not isinstance(arguments, dict):
            return await call_next(context)  # an unknown tool name: the framework's own error
        fixed = self.fix(shape, arguments)
        if fixed is arguments:
            return await call_next(context)
        return await call_next(context.copy(message=message.model_copy(update={"arguments": fixed})))

    # ------------------------------------------------------------------

    def fix(self, shape: ToolShape, arguments: dict[str, Any]) -> dict[str, Any]:
        """The arguments after the renames, or `arguments` itself when nothing changed. Raises ToolError (a plain message)
        for a refused rename, an unknown parameter or a missing required one."""
        tool = shape.name
        args = dict(arguments)
        renamed: list[tuple[str, str]] = []

        for alias, real in self.table.get(tool, {}).items():
            if alias in args:
                if real in args:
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
            args[plural] = [args.pop(key)]
            renamed.append((key, plural))

        for (nested_tool, param), pairs in self.nested.items():
            if nested_tool == tool and isinstance(args.get(param), list):
                items, count = self._rename_items(args[param], pairs)
                if count:
                    args[param] = items
                    for alias, real in pairs.items():
                        renamed.append((f"{param}[].{alias}", f"{param}[].{real}"))

        self._check_names(shape, args)
        for alias, real in renamed:
            logger.info("parameter renamed: tool=%s alias=%s real=%s", tool, alias, real)
        return args if renamed else arguments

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
            plural = f"{key}s"
            if hint is not None and all(real in shape.params for real in hint[0]):
                text += f" {hint[1][0].upper()}{hint[1][1:]}."
            elif isinstance(key, str) and key.endswith("_id") and plural in shape.list_params and plural not in args:
                # a tool that is not a read: never renamed, since one id there may have meant "add"
                text += f" This tool takes '{plural}', a list"
                text += " that replaces the whole list." if shape.replaces(plural) else "."
            else:
                close = difflib.get_close_matches(str(key), shape.params, n=1, cutoff=SIMILARITY_CUTOFF)
                if close:
                    text += f" Did you mean '{close[0]}'?"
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
    return AliasMiddleware({tool.name: shapes[tool.name] for tool in selected}, ALIAS_TABLE, NESTED_ALIAS_TABLE, FIXED_HINTS)

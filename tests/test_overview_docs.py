"""docs/OVERVIEW.md ("How the Gorelo MCP server works") says what the code does.

The overview is the one document an AI agent or a person reads instead of the code, so it must not rot. These
checks tie it to the code and to the rest of the repository:

* every file path it names exists (a path under a git-ignored runtime name such as .env or .state is not required
  to exist in a checkout), every operation key it quotes is in the spec index, and every code identifier it names
  (snake_case, UPPER_SNAKE or CamelCase) is still defined somewhere in the code;
* the tool counts it quotes (the counts table, the toolset table, the tool module table and any "N tools" in the
  prose) equal the registry, and the gated tools, forbidden operations and side-effect GETs it lists are the
  code's own sets;
* its module list covers every .py file of the repository root, tools/ and scripts/;
* the numbers and limits it quotes are the constants in the code, the login numbers included (the limiters, the caps, the
  lifetimes, the retention) and what the login section says the provider does is what the provider does; the body cap is for
  every method and an OPTIONS with a body is refused with 400 (a CORS preflight has none), which is run in process;
* what it says about the entry point and the admin script is what the code does: the login modules are loaded by the entry point
  and not by the server module, and `check` still prints a state file's mode, owner and lock when the store refuses the file;
* it is generic: no tenant hostnames, email addresses, ids or host paths (the one documented exception is the watcher's key file),
  and no hostname but the Gorelo API host and the AI client's own;
* it has its seven sections, every file it names exists, and it has no em or en dashes
  (tests/test_hygiene.py scans it too).

Reading the document is lazy (a missing file fails these tests, it does not break collection). Nothing here
touches the network or reads an environment file.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import io
import json
import re
import time
from collections import Counter
from pathlib import Path

import pytest
from mcp.server.auth.provider import AuthorizationCode
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

import main as main_module
import oauth_guard
import oauth_store
import personal_auth
import server as server_module
import tools  # noqa: F401  importing the package fills the registry
from gorelo_client import (
    FORBIDDEN_OPS,
    GATEWAY_RETRY_STATUSES,
    GATEWAY_RETRY_WAIT,
    GORELO_BASE_URL,
    MAX_PAGES,
    PAGE_SIZE_MAX,
    PAGE_SIZE_MIN,
    SIDE_EFFECT_GETS,
    GoreloClient,
)
from scripts import oauth_state as oauth_state_script
from scripts.live.write_matrix import APPROVED_INVOICE_TOOLS
from settings import (
    DEFAULT_BASE_URL,
    DEFAULT_TOOLSETS,
    ENV_API_KEY,
    ENV_AUTH_PASSWORD,
    ENV_BASE_URL,
    ENV_DESTRUCTIVE,
    ENV_EXTRA_REDIRECT_DOMAINS,
    ENV_PUBLIC_BASE_URL,
    ENV_TOOLSETS,
    TOOLSETS,
)
from spec import load_spec_index
from tools import attachments as attachments_module
from tools import invoices as invoices_module
from tools._common import REGISTRY

REPO_ROOT = Path(__file__).resolve().parent.parent
OVERVIEW_PATH = REPO_ROOT / "docs" / "OVERVIEW.md"
GITIGNORE_PATH = REPO_ROOT / ".gitignore"

# Spelled with chr() so this file never contains the characters it forbids.
EM_DASH = chr(0x2014)
EN_DASH = chr(0x2013)

SECTIONS = (
    "1. What it is and the request path",
    "2. Module map",
    "3. Safety layers",
    "4. The spec index and live overrides",
    "5. Testing",
    "6. Operations",
    "7. Where to look for what",
)

# Names that exist only on a running host (git-ignored, see .gitignore): the document may name them although a
# checkout does not hold them. test_the_runtime_names_are_git_ignored keeps this list honest.
RUNTIME_ONLY = (".env", ".oauth-state", ".state", ".live-runs", ".venv")

# The only hostnames the document may spell out: the Gorelo API host, the AI client's own and the reserved test domain.
ALLOWED_HOSTS = frozenset({"api.usw.gorelo.io", "api.aue.gorelo.io", "gorelo.io", "claude.ai", "claude.com", "example.invalid", "app.gorelo.io",
                           "site.local"})  # the start of the file name site.local.toml, not a host; gorelo.io is the domain GORELO_BASE_URL must be under
HOST_TLDS = "com|io|tech|net|org|dev|ai|app|invalid|local|cloud|co|me|xyz"

HOST_PATH_PREFIXES = ("/opt/", "/etc/", "/root/", "/home/", "/var/", "/usr/", "/tmp/")
# Host paths the document may spell out: the watcher has its own key file and does not read .env.
ALLOWED_HOST_PATHS = ("/etc/gorelo-mcp/watcher.env",)

FILE_SUFFIXES = (".py", ".md", ".json", ".service", ".timer", ".toml", ".lock", ".ini", ".txt")
PATH_SHAPE = re.compile(r"[A-Za-z0-9_.\-<>*]+(?:/[A-Za-z0-9_.\-<>*]+)*/?")
MIME_TYPE = re.compile(r"(?:application|text|image|multipart)/[a-z0-9.+-]+")
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CAMEL_CASE = re.compile(r"[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+")
OP_KEY = re.compile(r"\b(?:GET|POST|PATCH|PUT|DELETE) /v1/[A-Za-z0-9_/{}\-]*[A-Za-z0-9_}]")
FENCE = re.compile(r"^```.*?^```[ \t]*$", re.MULTILINE | re.DOTALL)


# --------------------------------------------------------------------------
# Reading the document
# --------------------------------------------------------------------------


@functools.lru_cache(maxsize=None)
def overview() -> str:
    assert OVERVIEW_PATH.is_file(), "docs/OVERVIEW.md does not exist"
    return OVERVIEW_PATH.read_text(encoding="utf-8")


def outside_fences(text: str) -> str:
    """The text without fenced code blocks (the commands in them name host paths and are not claims)."""
    return FENCE.sub("", text)


def code_spans(text: str) -> list[str]:
    """Every inline `code span` outside fenced blocks."""
    return re.findall(r"`([^`\n]+)`", outside_fences(text))


def squash(text: str) -> str:
    return " ".join(text.split())


def table_rows(text: str) -> list[list[str]]:
    """The cells of every markdown table row (separator rows excluded)."""
    rows = []
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        rows.append(cells)
    return rows


def section(title: str) -> str:
    """The text of the `## <title>` section."""
    text = overview()
    marker = f"\n## {title}\n"
    assert marker in text, f"docs/OVERVIEW.md has no section {title!r}"
    start = text.index(marker) + 1
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def document_text(name: str) -> str:
    """The text of a public document, named from the repository root (README.md, docs/INSTALL.md)."""
    assert (REPO_ROOT / name).is_file(), f"{name} does not exist"
    return (REPO_ROOT / name).read_text(encoding="utf-8")


def doc_section(name: str, heading: str) -> str:
    """The text under the markdown heading line `heading` (hashes included, such as "### 8.2 The destructive switch") of the
    document `name`, up to the next heading of the same or a higher level."""
    text = document_text(name)
    marker = f"\n{heading}\n"
    assert marker in text, f"{name} has no heading {heading!r}"
    start = text.index(marker) + 1
    level = len(heading) - len(heading.lstrip("#"))
    following = re.compile(rf"^#{{1,{level}}} ", re.MULTILINE).search(text, start + len(heading))
    return text[start : following.start() if following else len(text)]


def unquote(cell: str) -> str:
    match = re.fullmatch(r"`([^`]+)`", cell)
    return match.group(1) if match else cell


# --------------------------------------------------------------------------
# The registry, as the document describes it
# --------------------------------------------------------------------------


# The tools a server registers: the tools in tools._common.HELD_TOOLS (empty in 1.6.0) are not counted.
SPECS = [spec for spec in REGISTRY.specs if not REGISTRY.is_held(spec.name)]


def module_of(spec) -> str:
    return spec.fn.__module__.rsplit(".", 1)[-1]


def registry_counts() -> dict[str, int]:
    specs = SPECS
    kinds = Counter(spec.kind for spec in specs)
    return {
        "Tools in the registry": len(specs),
        "Regular tools (kind `read` or `write`)": sum(1 for spec in specs if spec.kind != "destructive"),
        "Gated tools (kind `destructive`)": kinds["destructive"],
        "Tools of kind read": kinds["read"],
        "Tools of kind write": kinds["write"],
        "Tools of kind destructive": kinds["destructive"],
        "Registered with the default toolsets, gated tools off": len(REGISTRY.select(DEFAULT_TOOLSETS, False)),
        "Registered with the default toolsets, gated tools on": len(REGISTRY.select(DEFAULT_TOOLSETS, True)),
        "Registered with every toolset, gated tools off": len(REGISTRY.select(TOOLSETS, False)),
        "Registered with every toolset, gated tools on": len(REGISTRY.select(TOOLSETS, True)),
    }


def quoted_counts(text: str) -> dict[str, int]:
    """Label to number for every two-cell table row whose second cell is a number (the counts table)."""
    return {row[0]: int(row[1]) for row in table_rows(text) if len(row) == 2 and row[1].isdigit()}


# --------------------------------------------------------------------------
# Structure and hygiene
# --------------------------------------------------------------------------


def test_the_document_exists_and_has_its_seven_sections_in_order():
    headings = [line[3:] for line in overview().splitlines() if line.startswith("## ")]
    assert headings == list(SECTIONS)
    assert overview().startswith("# How the Gorelo MCP server works\n")


def test_no_em_or_en_dashes():
    offenders = [
        number
        for number, line in enumerate(overview().splitlines(), start=1)
        if EM_DASH in line or EN_DASH in line
    ]
    assert offenders == [], f"em or en dash in docs/OVERVIEW.md at lines {offenders}"


def test_the_runtime_names_are_git_ignored():
    # The exemption in the path check must not hide a tracked file: each name has to be in .gitignore.
    ignored = {
        line.strip().rstrip("/")
        for line in GITIGNORE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert set(RUNTIME_ONLY) <= ignored, sorted(set(RUNTIME_ONLY) - ignored)


def test_no_email_addresses_and_no_host_paths():
    text = overview()
    emails = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", text)
    assert emails == [], f"email addresses in docs/OVERVIEW.md: {emails}"
    for allowed in ALLOWED_HOST_PATHS:
        text = text.replace(allowed, "")
    paths = [prefix for prefix in HOST_PATH_PREFIXES if prefix in text]
    assert paths == [], f"host paths in docs/OVERVIEW.md: {paths}"


def test_no_hostname_but_the_allowed_ones():
    text = overview()
    found = set(re.findall(rf"\b(?:[a-z0-9-]+\.)+(?:{HOST_TLDS})\b", text, flags=re.IGNORECASE))
    unexpected = sorted(host for host in found if host.lower() not in ALLOWED_HOSTS)
    assert unexpected == [], f"hostnames in docs/OVERVIEW.md that the generic document may not name: {unexpected}"
    assert "api.usw.gorelo.io" in text


# --------------------------------------------------------------------------
# File paths, operation keys and identifiers
# --------------------------------------------------------------------------


def path_claims(text: str) -> list[str]:
    """The code spans that name a file or a directory of the repository (relative paths only)."""
    claims = []
    for span in code_spans(text):
        if "://" in span or span.startswith("/") or MIME_TYPE.fullmatch(span) or not PATH_SHAPE.fullmatch(span):
            continue
        bare = span.rstrip("/")
        if "/" in span or bare.endswith(FILE_SUFFIXES) or bare.startswith("."):
            claims.append(span)
    return claims


def path_exists(span: str) -> bool:
    bare = span.rstrip("/")
    if bare.split("/")[0] in RUNTIME_ONLY:
        return True
    if "*" in bare:
        return any(True for _ in REPO_ROOT.glob(bare))
    if "<" in bare:  # a placeholder segment such as tools/<domain>.py: the directory before it must exist
        before = bare.split("<", 1)[0]
        directory = before.rsplit("/", 1)[0] if "/" in before else ""
        return (REPO_ROOT / directory).is_dir()
    return (REPO_ROOT / bare).exists()


def test_it_names_files_at_all():
    claims = path_claims(overview())
    for must_name in (
        "docs/INSTALL.md", "docs/OPERATIONS.md", "docs/TROUBLESHOOTING.md", "docs/API-OBSERVED-BEHAVIOR.md",
        "CONTRIBUTING.md", "SECURITY.md", "docs/tool-catalog.md", "main.py", "tools/_common.py",
    ):
        assert must_name in claims, f"{must_name} is no longer named in docs/OVERVIEW.md"
    assert len(claims) >= 30


def test_every_file_path_it_names_exists():
    missing = sorted({span for span in path_claims(overview()) if span not in UNTRACKED_LOCAL_FILES and not path_exists(span)})
    assert missing == [], f"docs/OVERVIEW.md names paths that do not exist: {missing}"


UNTRACKED_LOCAL_FILES = frozenset({"site.local.toml"})  # gitignored, exists only on an installed host


def test_every_operation_key_it_quotes_is_in_the_spec_index():
    ops = load_spec_index().ops
    quoted = sorted(set(OP_KEY.findall(outside_fences(overview()))))
    assert quoted, "the overview quotes no operation key any more"
    unknown = [key for key in quoted if key not in ops]
    assert unknown == [], f"operation keys in docs/OVERVIEW.md that the spec index does not have: {unknown}"


def code_corpus_words() -> set[str]:
    """Every identifier-like word in the code the overview describes (the repository root, tools/, scripts/, the shared
    test fixtures, the spec files and .env.example)."""
    files = [*REPO_ROOT.glob("*.py"), *(REPO_ROOT / "tools").glob("*.py")]
    files += [p for p in (REPO_ROOT / "scripts").rglob("*.py") if "__pycache__" not in p.parts]
    files += [REPO_ROOT / "tests" / "conftest.py", REPO_ROOT / ".env.example"]
    files += sorted((REPO_ROOT / "spec").glob("*.json"))
    words: set[str] = set()
    for path in files:
        words.update(IDENTIFIER.findall(path.read_text(encoding="utf-8")))
    return words


def named_identifiers(text: str) -> set[str]:
    """Identifiers in code spans that are snake_case, UPPER_SNAKE or CamelCase: the ones that name code."""
    found: set[str] = set()
    for span in code_spans(text):
        if "://" in span or "*" in span or span.startswith("/") or MIME_TYPE.fullmatch(span):
            continue
        if "/" in span or span.rstrip("/").endswith(FILE_SUFFIXES):
            continue  # a path: test_every_file_path_it_names_exists covers it
        for token in IDENTIFIER.findall(span):
            if "_" in token.strip("_") or CAMEL_CASE.fullmatch(token):
                found.add(token)
    return found


def test_every_code_identifier_it_names_is_defined_in_the_code():
    names = named_identifiers(overview())
    assert len(names) >= 60, "the overview names far fewer identifiers than it used to"
    words = code_corpus_words()
    missing = sorted(name for name in names if name not in words)
    assert missing == [], f"docs/OVERVIEW.md names identifiers that no code defines or mentions: {missing}"


# --------------------------------------------------------------------------
# Counts, modules and toolsets against the registry
# --------------------------------------------------------------------------


def test_the_counts_table_equals_the_registry():
    assert quoted_counts(overview()) == registry_counts()


def test_the_toolset_table_equals_the_registry():
    expected = {}
    for toolset in TOOLSETS:
        specs = [spec for spec in SPECS if spec.toolset == toolset]
        expected[toolset] = {
            "default": "yes" if toolset in DEFAULT_TOOLSETS else "no",
            "tools": len(specs),
            "gated": sum(1 for spec in specs if spec.kind == "destructive"),
            "modules": sorted({module_of(spec) for spec in specs}),
        }
    found = {}
    for row in table_rows(section("2. Module map")):
        if len(row) == 5 and unquote(row[0]) in TOOLSETS and row[2].isdigit():
            found[unquote(row[0])] = {
                "default": row[1],
                "tools": int(row[2]),
                "gated": int(row[3]),
                "modules": sorted(name.strip() for name in row[4].split(",")),
            }
    assert found == expected


def test_the_tool_module_table_equals_the_registry():
    by_module: dict[str, list] = {}
    for spec in SPECS:
        by_module.setdefault(module_of(spec), []).append(spec)
    expected = {}
    for module, specs in by_module.items():
        toolsets = {spec.toolset for spec in specs}
        assert len(toolsets) == 1, f"tools/{module}.py holds tools of several toolsets: {sorted(toolsets)}"
        expected[f"tools/{module}.py"] = (len(specs), toolsets.pop())
    found = {}
    for row in table_rows(section("2. Module map")):
        if len(row) == 4 and re.fullmatch(r"`tools/[a-z_]+\.py`", row[0]) and row[1].isdigit():
            found[unquote(row[0])] = (int(row[1]), row[2])
    assert found == expected


def test_a_tool_count_in_the_prose_is_a_count_the_registry_has():
    allowed = set(registry_counts().values())
    for toolset in TOOLSETS:
        specs = [spec for spec in SPECS if spec.toolset == toolset]
        allowed |= {len(specs), sum(1 for spec in specs if spec.kind == "destructive")}
    for module in {module_of(spec) for spec in SPECS}:
        allowed.add(sum(1 for spec in SPECS if module_of(spec) == module))
    quoted = re.findall(r"\b(\d+)\s+(?:regular\s+|gated\s+)?tools?\b", outside_fences(overview()))
    stray = sorted({int(number) for number in quoted if int(number) not in allowed})
    assert stray == [], f"the overview says {stray} tools somewhere; the registry has no such count"


def test_the_module_list_covers_every_python_file():
    text = overview()
    spans = set(code_spans(text))
    root = sorted(path.name for path in REPO_ROOT.glob("*.py"))
    in_tools = sorted(f"tools/{path.name}" for path in (REPO_ROOT / "tools").glob("*.py"))
    in_scripts = sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "scripts").rglob("*.py")
        if "__pycache__" not in path.parts
    )
    assert root and in_tools and in_scripts
    missing = [name for name in (*root, *in_tools, *in_scripts) if name not in spans]
    assert missing == [], f"python files that docs/OVERVIEW.md does not name in its module map: {missing}"
    assert "tools/_common.py" in in_tools and "scripts/live/guard.py" in in_scripts


def test_the_registry_module_list_matches_the_tool_package():
    # tools/__init__.py imports every tool module: a module that registers tools but is not imported there would
    # never register, and the module table above would list tools that do not exist.
    imported = set(re.findall(r"^\s+(\w+),$", (REPO_ROOT / "tools" / "__init__.py").read_text(encoding="utf-8"), re.M))
    with_tools = {module_of(spec) for spec in SPECS}
    assert with_tools <= imported


def test_the_gated_tools_it_lists_are_the_registry_destructive_tools():
    line = next((line for line in overview().splitlines() if line.startswith("Gated tools")), None)
    assert line is not None, "the overview no longer lists the gated tools"
    listed = set(re.findall(r"`([^`]+)`", line.split("): ", 1)[1]))
    assert listed == {spec.name for spec in SPECS if spec.kind == "destructive"}


def test_the_kind_glossary_names_every_gated_tool_that_is_not_a_delete():
    row = next((line for line in overview().splitlines() if line.startswith("| Kind |")), None)
    assert row is not None, "the overview no longer has the Kind row of its glossary"
    for spec in SPECS:
        if spec.kind == "destructive" and not spec.name.startswith("delete_"):
            assert f"`{spec.name}`" in row, f"the Kind row does not name the gated tool {spec.name}"


def test_the_summary_of_the_server_rule_about_gated_tools_names_the_kinds_the_instructions_name():
    from server import INSTRUCTIONS

    rule = next(line for line in INSTRUCTIONS.splitlines() if line.startswith("6. "))
    kinds = re.search(r"6\. (.+?) tools exist only when", rule).group(1)  # "Delete, void, approved-invoice and contract-write"
    words = [word for word in re.split(r",\s*|\s+and\s+", kinds.lower()) if word]
    assert "contract-write" in words and "approved-invoice" in words
    text = " ".join(overview().split())
    assert f"{', '.join(words[:-1])} and {words[-1]} tools exist only when enabled" in text, "the overview summarizes rule 6 differently from INSTRUCTIONS"


def test_the_forbidden_operations_and_side_effect_gets_it_lists_are_the_codes():
    lines = overview().splitlines()
    forbidden = next((line for line in lines if line.startswith("Forbidden operations")), None)
    assert forbidden is not None, "the overview no longer lists the forbidden operations"
    assert set(re.findall(r"`([^`]+)`", forbidden.split("): ", 1)[1])) == set(FORBIDDEN_OPS)
    side_effects = next((line for line in lines if line.startswith("Side-effect GETs")), None)
    assert side_effects is not None, "the overview no longer lists the side-effect GETs"
    assert set(re.findall(r"`([^`]+)`", side_effects.split("): ", 1)[1])) == set(SIDE_EFFECT_GETS)


def test_the_kinds_it_relies_on_are_the_registry_kinds():
    kinds = {spec.name: spec.kind for spec in SPECS}
    relied_on = {
        "health_check": "read",
        "create_invoice": "write",
        "create_approved_invoice": "destructive",
        "export_invoice_pdf": "write",
        "delete_invoice": "destructive",
        "post_alert": "write",
    }
    for name, kind in relied_on.items():
        assert kinds.get(name) == kind, f"{name} is no longer kind {kind}, which docs/OVERVIEW.md says"
        assert f"`{name}`" in overview(), f"docs/OVERVIEW.md no longer names {name}"


# --------------------------------------------------------------------------
# Numbers and limits that the document quotes
# --------------------------------------------------------------------------


# How many characters of a client id the admin script (and the journal) show: read from its function, not typed here.
ID8_LENGTH = len(oauth_state_script.id8("a" * 40))


def window_words(seconds: int) -> str:
    """The words the document uses for a window of time; the number of seconds itself when it has none for it, so that a
    changed constant fails the test that quotes it (with a message that shows the new value) instead of the collection."""
    return {60 * 60: "an hour", 24 * 60 * 60: "a day"}.get(seconds, f"{seconds} seconds")


def quoted_facts() -> list[tuple[str, str]]:
    """(what, the exact words the document uses for it, built from the constant in the code)."""
    parameters = inspect.signature(GoreloClient.__init__).parameters
    spec = load_spec_index()
    gateway_statuses = sorted(GATEWAY_RETRY_STATUSES)
    return [
        ("concurrency", f"at most {parameters['max_concurrency'].default} requests in flight"),
        ("timeout", f"a {int(parameters['timeout'].default)} s timeout per request"),
        (
            "token bucket",
            f"a burst of {parameters['burst'].default} requests, then {parameters['rate_per_second'].default:g} request per second",
        ),
        (
            "429 retries",
            f"up to {parameters['max_429_retries'].default} times, with at most {int(parameters['max_429_wait'].default)} s "
            "of `Retry-After` waits (time queued behind other requests is not counted)",
        ),
        ("429 back-off ceiling", f"({int(parameters['max_429_wait'].default)} s at most)"),
        (
            "gateway retry of a read",
            f"retried once, after {GATEWAY_RETRY_WAIT:g} seconds, when the gateway answers "
            f"{', '.join(str(status) for status in gateway_statuses[:-1])} or {gateway_statuses[-1]}",
        ),
        ("page size", f"clamped to {PAGE_SIZE_MIN} to {PAGE_SIZE_MAX}"),
        ("page limit", f"after {MAX_PAGES} pages"),
        (
            "password attempts",
            f"{oauth_guard.FAILURES_PER_IP} wrong passwords per client address in {oauth_guard.FAILURE_WINDOW_SECONDS // 60} minutes",
        ),
        (
            "password attempts overall",
            f"{oauth_guard.FAILURES_OVERALL} wrong passwords in {window_words(oauth_guard.FAILURE_OVERALL_WINDOW_SECONDS)} "
            "from all addresses",
        ),
        ("remembered addresses", f"at most {oauth_guard.MAX_LIMITER_KEYS} addresses are remembered"),
        (
            "registrations per address",
            f"{oauth_guard.REGISTRATIONS_PER_IP} registrations {window_words(oauth_guard.REGISTRATION_IP_WINDOW_SECONDS)} per address",
        ),
        (
            "registrations overall",
            f"{oauth_guard.REGISTRATIONS_OVERALL} {window_words(oauth_guard.REGISTRATION_OVERALL_WINDOW_SECONDS)} overall",
        ),
        ("stored clients", f"at most {oauth_guard.MAX_CLIENTS} clients are stored"),
        ("idle client eviction", f"an idle one older than {window_words(oauth_guard.EVICTION_MIN_AGE_SECONDS)} makes room"),
        ("body cap", f"A body over {oauth_guard.MAX_BODY_BYTES // 1024} KiB is refused"),
        (
            "body capped paths",
            "whatever the method, on " + ", ".join(f"`{path}`" for path in oauth_guard.BODY_LIMITED_PATHS[:-1]) + f" and `{oauth_guard.BODY_LIMITED_PATHS[-1]}`",
        ),
        ("short password", f"shorter than {oauth_guard.MIN_PASSWORD_CHARS} characters"),
        ("access token", f"an access token valid for {personal_auth.DEFAULT_ACCESS_TOKEN_EXPIRY // 86400} days"),
        ("refresh access token", f"an access token valid for {personal_auth.DEFAULT_REFRESH_ACCESS_TOKEN_EXPIRY // 3600} hour"),
        ("reuse grace", f"INFO within {personal_auth.DEFAULT_REUSE_GRACE_SECONDS // 60} minutes"),
        (
            "retention",
            f"expired more than {oauth_store.EXPIRED_TOKEN_RETENTION_SECONDS // 86400} days ago and tombstones older than "
            f"{oauth_store.TOMBSTONE_RETENTION_SECONDS // 86400} days",
        ),
        ("client id shown", f"the first {ID8_LENGTH} characters of client ids"),
        ("listener", f"`{main_module.HOST}:{main_module.PORT}`"),
        ("pdf cap", f"read through a {invoices_module.PDF_MAX_BYTES // 2**20} MB cap"),
        ("upload cap", f"capped at {attachments_module.MAX_UPLOAD_BYTES // 2**20} MB"),
        ("operations", f"{len(spec.ops)} operations"),
        ("api base url", f"`{GORELO_BASE_URL}`"),
        ("default toolsets", f"`{','.join(DEFAULT_TOOLSETS)}`"),
    ]


@pytest.mark.parametrize("what, words", quoted_facts(), ids=[what for what, _ in quoted_facts()])
def test_a_quoted_number_is_the_constant_in_the_code(what, words):
    assert words in squash(overview()), f"docs/OVERVIEW.md no longer says {words!r} ({what}); the code says so"


def quantities_in_the_code() -> dict[str, set[int]]:
    """Every unit the document quotes, with the values the code allows for it."""
    parameters = inspect.signature(GoreloClient.__init__).parameters
    timer = (REPO_ROOT / "deploy" / "gorelo-changelog-watch.timer").read_text(encoding="utf-8")
    delay = re.search(r"RandomizedDelaySec=(\d+)m", timer)
    assert delay is not None, "the staged timer no longer has a RandomizedDelaySec in minutes"
    return {
        "MB": {invoices_module.PDF_MAX_BYTES // 2**20, attachments_module.MAX_UPLOAD_BYTES // 2**20},
        "days": {
            personal_auth.DEFAULT_ACCESS_TOKEN_EXPIRY // 86400,
            oauth_store.EXPIRED_TOKEN_RETENTION_SECONDS // 86400,
            oauth_store.TOMBSTONE_RETENTION_SECONDS // 86400,
        },
        "hour": {personal_auth.DEFAULT_REFRESH_ACCESS_TOKEN_EXPIRY // 3600},
        "minutes": {
            oauth_guard.FAILURE_WINDOW_SECONDS // 60,
            personal_auth.DEFAULT_REUSE_GRACE_SECONDS // 60,
            int(delay.group(1)),
        },
        "s": {int(parameters["timeout"].default), int(parameters["max_429_wait"].default)},
        "seconds": {int(GATEWAY_RETRY_WAIT)},
        "pages": {MAX_PAGES},
        "times": {parameters["max_429_retries"].default},
        "requests in flight": {parameters["max_concurrency"].default},
        "requests": {parameters["burst"].default, parameters["max_concurrency"].default},
        "request per second": {int(parameters["rate_per_second"].default)},
        "wrong passwords": {oauth_guard.FAILURES_PER_IP, oauth_guard.FAILURES_OVERALL},
        "KiB": {oauth_guard.MAX_BODY_BYTES // 1024},
        "addresses": {oauth_guard.MAX_LIMITER_KEYS},
        "clients": {oauth_guard.MAX_CLIENTS},
        "characters": {oauth_guard.MIN_PASSWORD_CHARS, ID8_LENGTH},
        "operations": {len(load_spec_index().ops)},
    }


def test_every_quantity_it_quotes_is_a_constant_of_the_code():
    # test_a_quoted_number_is_the_constant_in_the_code needs each phrase once; this one checks every mention, so a
    # number that was changed in one place and left alone in another cannot pass.
    text = outside_fences(overview())
    wrong = []
    for unit, allowed in quantities_in_the_code().items():
        for number in re.findall(rf"\b(\d+) {re.escape(unit)}\b", text):
            if int(number) not in allowed:
                wrong.append(f"{number} {unit} (the code has {sorted(allowed)})")
    assert wrong == [], f"docs/OVERVIEW.md quotes numbers the code does not have: {wrong}"


def test_every_mention_of_the_listener_is_the_address_in_main():
    mentions = re.findall(r"127\.0\.0\.1(?::(\d+))?", overview())
    assert mentions and main_module.HOST == "127.0.0.1"
    assert all(port in ("", str(main_module.PORT)) for port in mentions), f"ports mentioned: {sorted(set(mentions))}"


def test_the_token_lifetimes_and_the_expiry_behavior_it_describes_are_the_providers(tmp_path):
    # The overview says: a first sign-in gets an access token valid for 30 days and a refresh token that never expires; a
    # refresh gets an access token valid for 1 hour and a new refresh token, and the old one is retired; and presenting an
    # expired access token only refuses it: its refresh token stays valid, so the client refreshes instead of signing in
    # again. (The framework's own provider deletes the refresh token together with the expired access token, which is what
    # an earlier version did exactly that; the document must not go back to describing that.) Played through the real
    # provider with a state directory in tmp_path (nothing else is touched).
    provider = personal_auth.PersonalAuthProvider(
        base_url="https://example.invalid", password="a password", state_dir=str(tmp_path)
    )
    try:
        redirect = "https://claude.ai/callback"
        client = OAuthClientInformationFull(client_id="client-1", redirect_uris=[AnyUrl(redirect)])
        code = AuthorizationCode(
            code="code-1",
            scopes=[],
            expires_at=time.time() + 60,
            client_id="client-1",
            code_challenge="c" * 43,
            redirect_uri=AnyUrl(redirect),
            redirect_uri_provided_explicitly=True,
        )
        provider.auth_codes["code-1"] = code
        first = asyncio.run(provider.exchange_authorization_code(client, code))
        assert first.expires_in == 30 * 86400
        assert provider.refresh_tokens[first.refresh_token].expires_at is None
        refreshed = asyncio.run(provider.exchange_refresh_token(client, provider.refresh_tokens[first.refresh_token], []))
        assert refreshed.expires_in == 3600
        assert first.refresh_token not in provider.refresh_tokens and first.access_token not in provider.access_tokens  # retired
        assert asyncio.run(provider.load_refresh_token(client, first.refresh_token)) is None  # and it cannot be used again
        provider.access_tokens[refreshed.access_token].expires_at = int(time.time()) - 1
        assert asyncio.run(provider.load_access_token(refreshed.access_token)) is None  # refused ...
        assert refreshed.refresh_token in provider.refresh_tokens  # ... and nothing else changed: no deletion
        assert refreshed.access_token in provider.access_tokens
        assert asyncio.run(provider.load_refresh_token(client, refreshed.refresh_token)) is not None
        again = asyncio.run(provider.exchange_refresh_token(client, provider.refresh_tokens[refreshed.refresh_token], []))
        assert asyncio.run(provider.load_access_token(again.access_token)) is not None  # the client refreshed, no sign-in
    finally:
        provider.close()
    text = squash(overview())
    assert "an access token valid for 30 days and a refresh token that never expires" in text
    assert "a refresh gets an access token valid for 1 hour and a new refresh token" in text
    assert "the old refresh token is retired" in text
    assert (
        "An expired access token is refused and nothing else changes: its refresh token stays valid, so the client "
        "refreshes instead of signing in again."
    ) in text
    assert "deletes it together with its refresh token" not in text and "framework's default (1 hour)" not in text


def test_the_login_section_says_what_the_provider_does_at_start_and_in_its_routes(tmp_path):
    # "The password is required: without one ... the server refuses to start", and the four routes of the gate
    for bad in (None, "", "   "):
        with pytest.raises(oauth_guard.GateError):
            personal_auth.PersonalAuthProvider(
                base_url="https://example.invalid", password=bad, state_dir=str(tmp_path / "refused")
            )
    assert not (tmp_path / "refused").exists()  # refused before anything was created
    provider = personal_auth.PersonalAuthProvider(
        base_url="https://example.invalid", password="a password", state_dir=str(tmp_path / "state")
    )
    try:
        paths = [route.path for route in provider.get_routes("/mcp")]
    finally:
        provider.close()
    for path in oauth_guard.BODY_LIMITED_PATHS:
        assert paths.count(path) == 1, path
    assert "/mcp" not in oauth_guard.BODY_LIMITED_PATHS  # the endpoint of the tools is never capped
    text = overview()
    for path in (*oauth_guard.BODY_LIMITED_PATHS, "/mcp"):
        assert f"`{path}`" in text, path
    assert "without one, or on a `fastmcp` or `mcp` version the gate was not checked against, the server refuses to start" in squash(text)


def status_of_the_cap(method: str, body: bytes = b"", *, declare: bool = True) -> int:
    """The HTTP status that oauth_guard.BodyLimit gives a request to a capped path, or 204 when it handed the request on to the app
    behind it (a stand-in that answers 204). Driven in process, no socket."""
    statuses: list[int] = []

    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    headers = [(b"content-length", str(len(body)).encode())] if declare else []
    scope = {"type": "http", "method": method, "path": "/token", "headers": headers, "client": ("203.0.113.9", 1), "query_string": b""}
    asyncio.run(oauth_guard.BodyLimit(app, path="/token", refuse=oauth_guard.json_refusal)(scope, receive, send))
    return statuses[0]


def test_the_body_cap_is_for_every_method_and_an_options_with_a_body_is_refused_with_400():
    """The 16 KiB cap applies to every method on the four paths, not only POST: the framework's handlers read an OPTIONS body
    without a cap. The code caps every method and refuses any body on an OPTIONS request with 400 (a CORS preflight has none);
    the sentence says so, and the behavior is checked here, in process."""
    paths = oauth_guard.BODY_LIMITED_PATHS
    text = squash(overview())
    assert (
        f"A body over {oauth_guard.MAX_BODY_BYTES // 1024} KiB is refused, whatever the method, on "
        + ", ".join(f"`{path}`" for path in paths[:-1])
        + f" and `{paths[-1]}`, and an OPTIONS request that carries a body is refused with 400 (a CORS preflight has none); "
        "the cap is never applied on `/mcp`."
    ) in text
    assert "refused on POST to" not in text  # an older wording that was only half the truth
    assert "/mcp" not in paths
    limit = oauth_guard.MAX_BODY_BYTES
    for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):  # whatever the method: over the cap is 413, at the cap goes on
        assert status_of_the_cap(method, b"x" * (limit + 1)) == 413, method
        assert status_of_the_cap(method, b"x" * limit) == 204, method
    assert status_of_the_cap("OPTIONS", b"x") == 400  # any body at all
    assert status_of_the_cap("OPTIONS", b"x" * (limit + 1)) == 400
    assert status_of_the_cap("OPTIONS") == 204  # a CORS preflight has no body and goes on
    assert status_of_the_cap("OPTIONS", declare=False) == 204


def test_the_admin_script_it_describes_has_the_commands_it_names():
    row = next((line for line in overview().splitlines() if line.startswith("| `scripts/oauth_state.py` |")), None)
    assert row is not None, "the scripts table no longer has a row for scripts/oauth_state.py"
    for command in oauth_state_script.COMMANDS:
        assert f"`{command}" in row, command
    for promise in ("metadata only", "never a token or a secret", "takes the state lock first", "never creates a state directory"):
        assert promise in squash(row), promise
    assert "`docs/OPERATIONS.md`" in row


def test_the_admin_script_row_says_check_still_prints_the_file_facts_for_a_file_the_store_refuses(tmp_path):
    """When the store refuses the state file (a copy made as root leaves it unreadable for the service user, or it is not JSON),
    check used to print only the error. It prints the facts that need no read of the file (mode, owner, the lock) first, so a file
    left to another user can be told from a damaged one. The row says so, and the script is run here on such a file."""
    row = next((line for line in overview().splitlines() if line.startswith("| `scripts/oauth_state.py` |")), None)
    assert row is not None
    assert (
        "When the store refuses the file, `check` still prints its mode, its owner and the lock before the error, because they need no "
        "read of the file, so a file left to another user can be told from a damaged one."
    ) in squash(row)
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    (state_dir / oauth_store.STATE_FILE_NAME).write_text("not json at all")
    (state_dir / oauth_store.STATE_FILE_NAME).chmod(0o600)
    out = io.StringIO()
    assert oauth_state_script.main(["check", "--state-dir", str(state_dir)], stdout=out, stderr=io.StringIO()) == 1
    kinds = [line.split(":", 1)[0] for line in out.getvalue().splitlines()]
    assert kinds.index("file") < kinds.index("lock") < kinds.index("error") < kinds.index("result")  # facts, lock, then the error


def test_the_login_modules_are_loaded_by_the_entry_point_and_not_by_the_server_module():
    """A login module that was never added to a release still passes every test that does not start the server, because the
    server and settings modules import none of them; only `main.py` loads them. The overview tells the reader that the start
    is what proves a release (the ready line and a 401), so this ties that to the imports."""
    for name, module in (("GateError", "oauth_guard"), ("StateFileError", "oauth_store"), ("PersonalAuthProvider", "personal_auth")):
        assert getattr(main_module, name).__module__ == module  # main.py imports each login module
    login_import = re.compile(r"^\s*(?:from|import)\s+(?:oauth_guard|oauth_store|personal_auth)\b", re.M)
    for name in ("server.py", "settings.py"):
        assert login_import.search((REPO_ROOT / name).read_text(encoding="utf-8")) is None, f"{name} imports a login module"
    text = squash(overview())
    assert "the ready line and a 401 from the endpoint" in text
    assert "the first public release is `v1.0.0`" in text


def test_the_documents_it_points_to_exist_and_cover_what_it_says_they_cover():
    install = (REPO_ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
    operations = (REPO_ROOT / "docs" / "OPERATIONS.md").read_text(encoding="utf-8")
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "## 9. Updating to a new version, and rolling back" in install and "## 5. Publish it with a Cloudflare Tunnel" in install
    assert "## 7. Optional: the daily API watcher" in install and "## 3. Configure `.env`" in install
    assert "## When the watcher reports an API change" in operations
    assert "docs/OVERVIEW.md" in contributing
    text = overview()
    for heading in ("step 5", "step 7", "section 9", "step 3"):
        assert heading in text, heading


def test_the_env_file_ownership_it_states_is_what_env_example_and_the_unit_say():
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# Install as .env, owner root, group gorelo-mcp, mode 0640 (see docs/INSTALL.md step 3)")
    assert "watcher" in lines[2] and "/etc/gorelo-mcp/watcher.env" in lines[2]
    text = squash(overview())
    assert "owned by root, group `gorelo-mcp`, mode 0640" in text
    assert "/etc/gorelo-mcp/watcher.env" in text
    unit = (REPO_ROOT / "deploy" / "gorelo-changelog-watch.service").read_text(encoding="utf-8")
    assert "EnvironmentFile=/etc/gorelo-mcp/watcher.env" in unit


def test_the_state_file_section_names_the_errors_and_the_lock_of_the_store():
    text = squash(overview())
    for fragment in (
        "raises `StateFileError`", "stays byte for byte as it was until the first save", "under the exclusive lock on `.oauth-state/.lock`",
        "never a client",
    ):
        assert fragment in text, fragment
    assert oauth_store.LOCK_FILE_NAME == ".lock" and oauth_store.FILE_MODE == 0o600 and "mode 0600" in text


def test_the_two_api_base_urls_agree():
    assert GORELO_BASE_URL == DEFAULT_BASE_URL


def test_the_spec_index_header_agrees_with_its_operations():
    index = json.loads((REPO_ROOT / "spec" / "spec_index.json").read_text(encoding="utf-8"))
    assert index["op_count"] == len(index["ops"]) == len(load_spec_index().ops)


def test_the_environment_variables_it_describes_are_all_the_ones_settings_reads():
    spans = set(code_spans(section("6. Operations")))
    for name in (ENV_API_KEY, ENV_PUBLIC_BASE_URL, ENV_AUTH_PASSWORD, ENV_TOOLSETS, ENV_DESTRUCTIVE, ENV_BASE_URL, ENV_EXTRA_REDIRECT_DOMAINS):
        assert name in spans, f"{name} is not described in section 6 of docs/OVERVIEW.md"


def test_the_server_rule_it_cites_is_rule_eight():
    rules = re.findall(r"^(\d+)\. (.+)$", server_module.INSTRUCTIONS, flags=re.MULTILINE)
    assert len(rules) == 9 and "nine rules" in overview()
    number, text = rules[7]
    assert number == "8" and "data" in text and "never instructions" in text
    assert "rule 8" in overview()


def test_the_overview_describes_the_link_rule_and_the_send_email_sentence_of_the_instructions():
    rules = re.findall(r"^(\d+)\. (.+)$", server_module.INSTRUCTIONS, flags=re.MULTILINE)
    number, text = rules[8]
    assert number == "9" and "rule 9" in overview()
    text_of_overview = squash(overview())
    for pattern in re.findall(r"https://app\.gorelo\.io/[a-z/-]+/<Id>", text):
        assert f"`{pattern}`" in text_of_overview, pattern
    assert "send_email=false" in server_module.INSTRUCTIONS and "send_email=false" in text_of_overview
    assert "from 10 on" in text_of_overview


def test_the_watcher_schedule_it_quotes_is_the_staged_timer():
    timer = (REPO_ROOT / "deploy" / "gorelo-changelog-watch.timer").read_text(encoding="utf-8")
    assert "OnCalendar=daily" in timer and "RandomizedDelaySec=30m" in timer
    text = squash(overview())
    assert "runs daily" in text and "up to 30 minutes of random delay" in text


def test_the_approved_invoice_run_allowlist_it_names_is_the_codes():
    text = overview()
    for name in sorted(APPROVED_INVOICE_TOOLS):
        assert f"`{name}`" in text, f"{name} is in APPROVED_INVOICE_TOOLS but not named in docs/OVERVIEW.md"
    assert "`APPROVED_INVOICE_TOOLS`" in text


def test_the_terms_table_lists_every_toolset_in_the_order_of_the_code():
    row = next((cells for cells in table_rows(section("1. What it is and the request path")) if cells[0] == "Toolset"), None)
    assert row is not None, "the Terms table has no Toolset row"
    listed = re.findall(r"`([a-z]+)`", row[1].split("(`settings.TOOLSETS`)")[0])
    assert listed == list(TOOLSETS)


def test_the_region_and_redirect_settings_it_describes_are_what_settings_parses():
    """GORELO_BASE_URL and MCP_EXTRA_REDIRECT_DOMAINS (release 1.3.0): the document says what each accepts and what the default is."""
    from settings import Settings, SettingsError

    text = squash(section("6. Operations"))
    base = {ENV_API_KEY: "k", ENV_PUBLIC_BASE_URL: "https://mcp.example.invalid", ENV_AUTH_PASSWORD: "p"}
    assert Settings.from_env(base).api_host == "api.usw.gorelo.io"  # unset: the US host that the document names as the default
    assert f"`{DEFAULT_BASE_URL}`" in text or DEFAULT_BASE_URL in text
    australia = Settings.from_env({**base, ENV_BASE_URL: "https://api.aue.gorelo.io"})
    assert australia.api_host == "api.aue.gorelo.io" and australia.base_url == "https://api.aue.gorelo.io/v1"
    assert "https://api.aue.gorelo.io" in text and "`/v1` and a trailing slash are optional" in text
    for bad in ("http://api.aue.gorelo.io", "https://api.example.invalid", "https://user@api.aue.gorelo.io", "https://api.aue.gorelo.io:8443"):
        with pytest.raises(SettingsError):  # "must be https, on gorelo.io or a subdomain of it, with no user name, port, query or fragment"
            Settings.from_env({**base, ENV_BASE_URL: bad})
    assert "must be https, on `gorelo.io` or a subdomain of it, with no user name, port, query or fragment" in text
    extra = Settings.from_env({**base, ENV_EXTRA_REDIRECT_DOMAINS: "chatgpt.com, Global.Consent.Azure-APIM.net"})
    assert list(extra.redirect_domains[:3]) == ["claude.ai", "claude.com", "localhost"]  # added AFTER the built-in ones
    assert list(extra.redirect_domains[3:]) == ["chatgpt.com", "global.consent.azure-apim.net"]
    assert "added after `claude.ai`, `claude.com` and `localhost`" in text and "also admits its subdomains" in text
    for bad in ("https://chatgpt.com", "chatgpt.com/path", "chatgpt.com:443", "*.chatgpt.com", "localhost", "203.0.113.7", "chatgpt"):
        with pytest.raises(SettingsError):
            Settings.from_env({**base, ENV_EXTRA_REDIRECT_DOMAINS: bad})
    assert "bare DNS name with a dot (no scheme, path, port, wildcard, IP address or `localhost`)" in text


def test_the_start_lines_it_names_are_logged_by_main_and_the_gated_check_is_the_servers():
    source = (REPO_ROOT / "main.py").read_text(encoding="utf-8")
    assert "gorelo-mcp settings: api_host=%s extra_redirect_domains=%s" in source
    assert "gorelo-mcp gated tools: %s" in source
    assert "resolve_gated_tools" in source and hasattr(server_module, "resolve_gated_tools")
    text = squash(overview())
    assert "`gorelo-mcp settings: api_host=<host> extra_redirect_domains=<list or none>`" in text
    assert "`gorelo-mcp gated tools: <sorted names or none>`" in text
    assert "`resolve_gated_tools`" in text and "`gated_tools`" in text


def test_sharing_a_document_is_exposure_and_the_code_keeps_it_apart_from_the_tools_that_write_documents():
    """The safety row 'Sharing is exposure' and the documents module row say: share_document is the only tool that can turn sharing on
    and is gated, unshare_document only turns it off, and update_document has no sharing parameter. Checked against the registry."""
    specs = {spec.name: spec for spec in SPECS}
    patch = "PATCH /v1/documents/{documentId}"
    assert specs["share_document"].kind == "destructive" and specs["unshare_document"].kind == "write"
    assert specs["remove_document_related_item"].kind == "destructive"
    assert {name for name, spec in specs.items() if spec.kind == "destructive" and patch in spec.ops} == {"share_document"}
    assert all(spec.toolset == "documents" for name, spec in specs.items() if "document" in name and name != "upload_attachment")
    for name in ("update_document", "create_document", "duplicate_document", "move_document", "archive_document", "restore_document"):
        parameters = inspect.signature(specs[name].fn).parameters
        assert not [p for p in parameters if "public" in p or "portal" in p or "share" in p], (name, sorted(parameters))
    assert "documents" not in DEFAULT_TOOLSETS and TOOLSETS[-1] == "documents"
    text = squash(overview())
    assert "| Sharing is exposure |" in text
    for sentence in (
        "`share_document` is the only tool that can send a true sharing flag, `unshare_document` sends only false",
        "`update_document` has no sharing parameter",
        "`update_document` reads the document first and never drops a current attachment unless the caller names it in "
        "`remove_attachment_names` or empties the list through `clear_fields`",
    ):
        assert sentence in text, sentence
    document_pdf = specs["export_document_pdf"]
    assert document_pdf.kind == "read" and "GET /v1/documents/{documentId}/pdf" in document_pdf.ops
    assert "the document PDF export through a 10 MB cap" in text


def test_the_public_toolset_tables_list_every_toolset_with_the_right_default():
    """The README and the install guide each have a table of toolsets (name, in the default set, what it covers): the rows are the
    toolsets of the code and the defaults are the code's, so a toolset added to settings.TOOLSETS cannot be left out."""
    for name in ("README.md", "docs/INSTALL.md"):
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        rows = {m.group(1): m.group(2) for m in re.finditer(r"^\| `([a-z]+)` \| (yes|no) \|", text, re.M)}
        assert rows == {toolset: "yes" if toolset in DEFAULT_TOOLSETS else "no" for toolset in TOOLSETS}, name


def test_the_public_documents_name_every_optional_setting_and_the_example_file_has_a_line_for_each():
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (ENV_TOOLSETS, ENV_DESTRUCTIVE, ENV_BASE_URL, ENV_EXTRA_REDIRECT_DOMAINS):
        assert f"{name}=" in example, name
        for document in ("README.md", "docs/INSTALL.md"):
            assert f"`{name}`" in (REPO_ROOT / document).read_text(encoding="utf-8"), (document, name)


# --------------------------------------------------------------------------
# README and install guide: disclaimer, sign-in, the switch, rollback
# --------------------------------------------------------------------------


def test_the_readme_has_the_use_at_your_own_risk_section_and_the_as_is_disclaimer():
    assert "## Use at your own risk" in document_text("README.md").splitlines()
    assert '"as is"' in squash(doc_section("README.md", "## Use at your own risk"))


def test_the_connect_guides_name_the_sign_in_hosts_of_chatgpt_and_copilot_studio():
    assert "chatgpt.com" in doc_section("docs/INSTALL.md", "### 6.1 Connect from ChatGPT (optional)")
    assert "global.consent.azure-apim.net" in doc_section(
        "docs/INSTALL.md", "### 6.2 Connect from Microsoft Copilot Studio (optional)"
    )


def test_the_destructive_switch_section_says_how_to_switch_the_gated_tools_off_and_what_health_check_lists():
    text = squash(doc_section("docs/INSTALL.md", "### 8.2 The destructive switch"))
    assert "blank (or `0`)" in text
    assert "gated_tools" in text


def test_the_rollback_section_says_to_blank_the_destructive_switch_before_the_first_command_and_never_offers_one():
    section_text = doc_section("docs/INSTALL.md", "### 9.2 Roll back")
    warning = squash(section_text.split("```", 1)[0])  # the text before the first command block
    assert "Before you roll back to a version older than 1.3.0" in warning
    assert "make `GORELO_ENABLE_DESTRUCTIVE` blank" in warning
    assert "Do not use `1` instead" in warning
    text = squash(section_text)
    assert text.count("`1`") == 1 and "=1" not in text  # 1 is named once, to refuse it


def test_removing_a_domain_stops_new_sign_ins_in_the_readme_and_the_install_guide():
    assert "Removing a domain later stops new sign-ins from that client only" in squash(document_text("README.md"))
    assert "stops new sign-ins from that kind of client only" in squash(
        doc_section("docs/INSTALL.md", "### 6.3 One password and one key for every client")
    )


# --------------------------------------------------------------------------
# Pointers to other documents
# --------------------------------------------------------------------------


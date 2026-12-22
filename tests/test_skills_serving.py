"""skills_serving.py and its wiring in server.build_server: skills handed out through the MCP Skills extension.

Three layers: the checks and limits on skill folders (build_skills_serving, with temporary folders), the app that
build_server (and main()) builds, driven over HTTP on both protocol revisions with the server's real auth provider, and
the public skills shipped in skills/ (one generic checker that every skill in that folder must pass, so a skill added later
is covered without an edit here). Offline: no network, fake data only.
"""

from __future__ import annotations

import json
import logging
import re
import types
from pathlib import Path

import fastmcp
import fastmcp.server.http as fastmcp_http
import httpx
import pytest
from conftest import envelope, list_tools
from fastmcp import Client, Context
from fastmcp.skills.skill import Skill
from mcp.server.auth.provider import AccessToken

import main as main_module
import personal_auth
import server as server_module
import skills_serving
from server import build_server
from settings import TOOLSETS, Settings, SettingsError
from tools._common import Registry, client_of

REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DIR = REPO_ROOT / "skills"
# The number of skills that ship with the code, counted from the folders (the exact set is pinned in one test below).
PUBLIC_COUNT = len([p for p in PUBLIC_DIR.iterdir() if p.is_dir() and not p.name.startswith(".")])
EM_DASH, EN_DASH = chr(0x2014), chr(0x2013)
SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
MODERN = "2026-07-28"
TOKEN = "pat_" + "d" * 64
MARKER = "SECRET-MARKER-THAT-MUST-NOT-REACH-THE-JOURNAL"

pytestmark = pytest.mark.anyio


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def write_skill(root: Path, name: str, *, description: str = "Does a thing. Use it when a test needs a skill.",
                body: str = "# Body\n\nRules.\n", frontmatter_extra: str = "", files: dict[str, str | bytes] | None = None,
                folder: str | None = None) -> Path:
    folder_path = root / (folder or name)
    folder_path.mkdir(parents=True, exist_ok=True)
    (folder_path / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n{frontmatter_extra}---\n{body}", encoding="utf-8"
    )
    for relative, content in (files or {}).items():
        target = folder_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode())
    return folder_path


def gorelo_lines(caplog, *levels: int) -> list[str]:
    wanted = levels or (logging.INFO, logging.WARNING, logging.ERROR)
    return [
        r.getMessage() for r in caplog.records
        if r.name == "gorelo-mcp" and r.levelno in wanted and r.getMessage().startswith("gorelo-mcp skills")
    ]


@pytest.fixture
def dirs(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="gorelo-mcp")
    site, public = tmp_path / "site", tmp_path / "public"
    public.mkdir()
    return types.SimpleNamespace(site=site, public=public, tmp=tmp_path)


def served(result) -> list[str]:
    return list(result.names)


# --------------------------------------------------------------------------
# What is served, and in which order
# --------------------------------------------------------------------------


def test_the_site_folder_and_the_public_folder_are_both_served_in_name_order(dirs):
    write_skill(dirs.public, "beta")
    write_skill(dirs.site, "alpha")
    write_skill(dirs.site, "gamma")
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert served(result) == ["alpha", "beta", "gamma"] and result.count == 3
    assert sorted(result.provider._static) == ["alpha", "beta", "gamma"]  # the catalog is exactly what was checked


def test_a_site_skill_replaces_the_public_skill_of_the_same_name_as_a_whole(dirs):
    write_skill(dirs.public, "beta", description="Public beta.", files={"refs/extra.md": "public only"})
    write_skill(dirs.site, "beta", description="Site beta.")
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert served(result) == ["beta"]
    skill = result.provider._static["beta"]
    assert skill.description == "Site beta." and sorted(skill.files) == ["SKILL.md"]  # nothing inherited from the public one


def test_a_missing_site_folder_is_fine_and_logs_one_info_line_with_its_path(dirs, caplog):
    write_skill(dirs.public, "alpha")
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert served(result) == ["alpha"]
    assert gorelo_lines(caplog) == [f"gorelo-mcp skills: site folder {dirs.site} is absent; serving the public skills only"]
    assert [r.levelno for r in caplog.records if r.name == "gorelo-mcp"] == [logging.INFO]


@pytest.mark.parametrize("site", [None, ""])
def test_the_site_folder_can_be_switched_off(dirs, caplog, site):
    write_skill(dirs.public, "alpha")
    result = skills_serving.build_skills_serving(dirs.public, site)
    assert served(result) == ["alpha"] and gorelo_lines(caplog) == []


def test_no_skill_at_all_means_no_provider_and_no_error(dirs, caplog):
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert result.provider is None and result.count == 0 and result.extension is None
    assert gorelo_lines(caplog, logging.ERROR, logging.WARNING) == []


def test_hidden_folders_and_plain_files_are_ignored_without_a_word(dirs, caplog):
    write_skill(dirs.public, "alpha")
    write_skill(dirs.public, "hidden", folder=".hidden")
    (dirs.public / "notes.txt").write_text("not a skill")
    (dirs.public / "empty").mkdir()
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["alpha"]
    assert gorelo_lines(caplog, logging.WARNING, logging.ERROR) == []


def test_a_skill_below_the_top_level_is_not_served_and_says_so(dirs, caplog):
    write_skill(dirs.public, "alpha")
    write_skill(dirs.public / "group", "deep")
    result = skills_serving.build_skills_serving(dirs.public, None)
    assert served(result) == ["alpha"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "group" in warnings[0] and "below the top level" in warnings[0]


# --------------------------------------------------------------------------
# A bad skill never stops the server: it is left out with one warning that holds no file content
# --------------------------------------------------------------------------


def build_bad_set(dirs):
    write_skill(dirs.public, "good-one")
    write_skill(dirs.site, "Bad_Name")  # not a valid name
    write_skill(dirs.site, "other-name", folder="folder-differs")  # folder name differs from the name
    (dirs.site / "broken-yaml").mkdir()
    (dirs.site / "broken-yaml" / "SKILL.md").write_text(f"---\nname: broken-yaml\ndescription: [{MARKER}\n---\nbody")
    (dirs.site / "no-description").mkdir()
    (dirs.site / "no-description" / "SKILL.md").write_text("---\nname: no-description\n---\nbody")
    (dirs.site / "no-frontmatter").mkdir()
    (dirs.site / "no-frontmatter" / "SKILL.md").write_text(f"{MARKER} just text")
    write_skill(dirs.site, "good-two")


def test_each_bad_skill_is_left_out_with_one_warning_and_the_rest_is_served(dirs, caplog):
    build_bad_set(dirs)
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert served(result) == ["good-one", "good-two"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 5 and all(w.startswith("gorelo-mcp skills: left out ") for w in warnings)
    for name in ("Bad_Name", "folder-differs", "broken-yaml", "no-description", "no-frontmatter"):
        assert sum(f"left out {name} in" in w for w in warnings) == 1
    assert gorelo_lines(caplog, logging.ERROR) == []
    assert result.provider is not None and sorted(result.provider._static) == ["good-one", "good-two"]


def test_no_warning_and_no_other_log_line_holds_a_piece_of_a_skill_file(dirs, caplog):
    build_bad_set(dirs)
    skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert MARKER not in "\n".join(r.getMessage() for r in caplog.records)
    assert all(not r.exc_info for r in caplog.records)


def test_the_temporary_folder_of_links_is_gone_after_the_build(dirs, monkeypatch):
    scratch = dirs.tmp / "scratch"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    build_bad_set(dirs)
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert served(result) == ["good-one", "good-two"] and list(scratch.iterdir()) == []


def test_a_bad_site_skill_does_not_hide_a_good_public_skill_of_the_same_name(dirs, caplog):
    write_skill(dirs.public, "beta", description="Public beta.")
    (dirs.site / "beta").mkdir(parents=True)
    (dirs.site / "beta" / "SKILL.md").write_text("no frontmatter")
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert served(result) == ["beta"] and result.provider._static["beta"].description == "Public beta."
    assert len(gorelo_lines(caplog, logging.WARNING)) == 1


def test_a_symbolic_link_for_a_skill_folder_is_left_out(dirs, caplog):
    real = write_skill(dirs.tmp / "elsewhere", "linked")
    dirs.public.mkdir(exist_ok=True)
    (dirs.public / "linked").symlink_to(real, target_is_directory=True)
    write_skill(dirs.public, "alpha")
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["alpha"]
    assert len(gorelo_lines(caplog, logging.WARNING)) == 1


def test_a_provider_that_cannot_be_built_means_no_skills_and_one_error_line(dirs, caplog, monkeypatch):
    write_skill(dirs.public, "alpha")

    def refuse(*args, **kwargs):
        raise ValueError(f"1 skill folder(s) are not valid {MARKER}")

    monkeypatch.setattr(skills_serving, "SkillsDirectoryProvider", refuse)
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert result.provider is None and result.count == 0
    assert gorelo_lines(caplog, logging.ERROR) == ["gorelo-mcp skills: no skills are served, the skills could not be built (ValueError)"]
    assert MARKER not in "\n".join(r.getMessage() for r in caplog.records)


async def test_the_server_starts_with_tools_working_when_the_skills_cannot_be_built(make_settings, mock_gorelo, spec_index, caplog, monkeypatch):
    monkeypatch.setattr(skills_serving, "SkillsDirectoryProvider", lambda *a, **k: (_ for _ in ()).throw(ValueError("no")))
    mock_gorelo.on("GET", "/v1/clients/7", envelope({"Id": 7, "Name": "Acme"}))
    caplog.set_level(logging.INFO, logger="gorelo-mcp")
    server = build_server(make_settings(), transport=mock_gorelo.transport, spec=spec_index, registry=read_registry())
    async with Client(server) as client:
        result = await client.call_tool("demo_read", {"client_id": 7})
        assert result.structured_content == {"Id": 7, "Name": "Acme"}
    ready = [r.getMessage() for r in caplog.records if "ready:" in r.getMessage()]
    assert len(ready) == 1 and " skills=0 destructive=False tools=2" in ready[0]
    assert len(gorelo_lines(caplog, logging.ERROR)) == 1


# --------------------------------------------------------------------------
# Nothing outside what this check accepted is served (symlinks, hidden files, library sentences)
# --------------------------------------------------------------------------


def catalog_of(result) -> list[str]:
    return sorted(result.provider._static) if result.provider is not None else []


def test_a_symlink_to_a_skill_folder_inside_a_subfolder_of_the_site_folder_is_not_served(dirs, caplog):
    real = write_skill(dirs.tmp / "elsewhere", "sneaky")
    (dirs.site / "ops").mkdir(parents=True)
    (dirs.site / "ops" / "sneaky").symlink_to(real, target_is_directory=True)  # same name as the skill: the old code served it
    write_skill(dirs.site, "alpha")
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert served(result) == ["alpha"] and catalog_of(result) == ["alpha"] and result.count == len(catalog_of(result))
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "ops" in warnings[0] and "below the top level" in warnings[0]


def test_the_provider_reads_a_staging_folder_of_links_to_the_accepted_folders_only(dirs):
    write_skill(dirs.public, "alpha")
    write_skill(dirs.site, "beta")
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    roots = [Path(r) for r in result.provider._roots]
    assert len(roots) == 1 and roots[0] not in (dirs.site, dirs.public) and not roots[0].exists()  # gone after the build
    assert catalog_of(result) == ["alpha", "beta"] == served(result)


def test_the_staging_links_resolve_to_the_real_folders_and_the_catalog_names_are_the_skill_names(dirs):
    write_skill(dirs.public, "alpha", files={"refs/x.md": "x"})
    result = skills_serving.build_skills_serving(dirs.public, None)
    assert sorted(result.provider._static["alpha"].files) == ["SKILL.md", "refs/x.md"]
    assert result.provider._static["alpha"].name == "alpha"


def test_a_symlinked_file_inside_a_skill_leaves_the_skill_out(dirs, caplog):
    outside = dirs.tmp / "outside.txt"
    outside.write_text("secret")
    bad = write_skill(dirs.public, "linky")
    (bad / "notes.md").symlink_to(outside)
    write_skill(dirs.public, "fine")
    result = skills_serving.build_skills_serving(dirs.public, None)
    assert served(result) == ["fine"] and catalog_of(result) == ["fine"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "left out linky in" in warnings[0] and "symbolic link" in warnings[0] and "notes.md" not in warnings[0]


def test_a_symlinked_directory_inside_a_skill_leaves_the_skill_out(dirs, caplog):
    other = dirs.tmp / "other-dir"
    other.mkdir()
    (other / "a.md").write_text("a")
    bad = write_skill(dirs.public, "linky")
    (bad / "refs").symlink_to(other, target_is_directory=True)
    write_skill(dirs.public, "fine")
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["fine"]
    assert len(gorelo_lines(caplog, logging.WARNING)) == 1


def test_a_deep_symlink_inside_a_skill_leaves_the_skill_out(dirs, caplog):
    bad = write_skill(dirs.public, "deep-link", files={"a/b/c/d/e.md": "e"})
    (bad / "a" / "b" / "c" / "d" / "ln").symlink_to(dirs.tmp, target_is_directory=True)
    write_skill(dirs.public, "fine")
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["fine"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "left out deep-link in" in warnings[0]


@pytest.mark.parametrize("hidden", [".env", ".SKILL.md.swp", ".git/config", "refs/.hidden.md", "refs/.git/HEAD"])
def test_a_hidden_path_inside_a_skill_leaves_the_skill_out_with_one_warning_that_names_no_file(dirs, caplog, hidden):
    write_skill(dirs.public, "has-hidden", files={hidden: MARKER})
    write_skill(dirs.public, "fine")
    result = skills_serving.build_skills_serving(dirs.public, None)
    assert served(result) == ["fine"] and catalog_of(result) == ["fine"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "left out has-hidden in" in warnings[0] and "hidden" in warnings[0]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert MARKER not in text and hidden.rsplit("/", 1)[-1] not in warnings[0]


def test_a_lowercase_secret_in_the_name_field_never_reaches_the_journal(dirs, caplog):
    secret = "hunter2-valid-looking-secret"
    write_skill(dirs.public, secret, folder="folder-differs")
    write_skill(dirs.public, "fine")
    result = skills_serving.build_skills_serving(dirs.public, None)
    assert served(result) == ["fine"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "left out folder-differs in" in warnings[0]
    assert "the folder name differs from the name in SKILL.md" in warnings[0]
    assert secret not in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("exc, expected", [
    (ValueError("Skill folder 'a' must match its SKILL.md name 'secretvalue'"), "the folder name differs from the name in SKILL.md"),
    (ValueError("SKILL.md must begin with YAML frontmatter"), "SKILL.md has no frontmatter"),
    (ValueError("A skill may contain at most 512 files"), "the skill has too many files"),
    (ValueError("A skill may contain at most 16777216 bytes"), "the skill is too large"),
    (ValueError("frontmatter is not valid YAML: secretvalue"), "the frontmatter is not valid"),
    (ValueError("something secretvalue new in the library"), "the library refused it"),
    (RuntimeError("secretvalue"), "the library refused it"),
])
def test_every_library_error_maps_to_a_fixed_text_of_ours(exc, expected):
    reason = skills_serving._short_reason(exc)
    assert reason.startswith(expected) and "secretvalue" not in reason


def test_a_bad_name_field_maps_to_a_fixed_text_without_the_value(dirs, caplog):
    folder = dirs.public / "fine-name"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: Has_Secret_Value\ndescription: d\n---\nbody")
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == []
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "the name in SKILL.md is not valid" in warnings[0] and "Has_Secret_Value" not in warnings[0]


def test_the_ready_line_count_equals_the_catalog_when_things_are_left_out(dirs):
    build_bad_set(dirs)
    (dirs.site / "ops").mkdir()
    (dirs.site / "ops" / "link").symlink_to(dirs.site / "good-two", target_is_directory=True)
    write_skill(dirs.site, "hid", files={".env": "x"})
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert result.count == len(catalog_of(result)) == 2 and catalog_of(result) == served(result)


# --------------------------------------------------------------------------
# Limits the library does not enforce
# --------------------------------------------------------------------------


def test_a_skill_md_over_one_megabyte_is_left_out(dirs, caplog):
    write_skill(dirs.public, "small")
    write_skill(dirs.public, "huge", body="x" * (skills_serving.MAX_SKILL_MD_BYTES + 1))
    write_skill(dirs.public, "just-fits", body="x" * (skills_serving.MAX_SKILL_MD_BYTES - 400))
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["just-fits", "small"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "left out huge in" in warnings[0] and "SKILL.md is" in warnings[0]


def test_a_frontmatter_over_32_kib_is_left_out(dirs, caplog):
    write_skill(dirs.public, "small")
    big = "".join(f"  k{i:04d}: {'v' * 60}\n" for i in range(600))  # about 39 KB of metadata
    write_skill(dirs.public, "wide", frontmatter_extra=f"metadata:\n{big}")
    assert len(big) > skills_serving.MAX_FRONTMATTER_BYTES
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["small"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "left out wide in" in warnings[0] and "frontmatter is" in warnings[0]


def test_the_reserved_name_anthropic_skills_is_left_out(dirs, caplog):
    write_skill(dirs.public, "anthropic-skills")
    write_skill(dirs.public, "fine")
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["fine"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "reserved" in warnings[0]


@pytest.mark.parametrize("name", ["UPPER", "a--b", "-lead", "trail-", "under_score", "x" * 65, "has space", "dot.dot"])
def test_a_name_outside_the_rule_is_left_out(dirs, caplog, name):
    (dirs.public / name).mkdir()
    (dirs.public / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\nbody")
    write_skill(dirs.public, "fine")
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["fine"]
    assert len(gorelo_lines(caplog, logging.WARNING)) == 1


def test_a_name_of_64_characters_with_inner_hyphens_is_served(dirs):
    name = "a" + "-b" * 31 + "c"
    assert len(name) == 64
    write_skill(dirs.public, name)
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == [name]


def test_the_library_enforces_512_files_and_16_mib_per_skill_so_this_module_adds_no_rule_for_them(dirs, caplog):
    many = write_skill(dirs.public, "many-files")
    for number in range(512):  # SKILL.md plus 512 more is 513 files
        (many / f"f{number:03d}.txt").write_text("x")
    heavy = write_skill(dirs.public, "heavy")
    (heavy / "big.bin").write_bytes(b"\0" * (16 * 1024 * 1024 + 1))
    write_skill(dirs.public, "fine")
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["fine"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 2
    assert any("left out many-files" in w and "too many files" in w for w in warnings)
    assert any("left out heavy" in w and "too large" in w for w in warnings)
    assert not hasattr(skills_serving, "MAX_SKILL_FILES") and not hasattr(skills_serving, "MAX_SKILL_BYTES")


def test_more_than_100_skills_drops_the_end_of_the_sorted_list_with_one_warning(dirs, caplog):
    for number in range(103):
        write_skill(dirs.public, f"s{number:03d}")
    result = skills_serving.build_skills_serving(dirs.public, None)
    assert result.count == 100 and result.names[0] == "s000" and result.names[-1] == "s099"
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and warnings[0].endswith("s100, s101, s102") and "left out 3 skill(s)" in warnings[0]


def test_a_list_answer_over_512_kib_drops_the_end_of_the_sorted_list_until_it_fits(dirs, caplog):
    for number in range(12):  # each skill lists 500 files, about 60 KB of entries: twelve are over 700 KB
        write_skill(dirs.public, f"big{number:02d}", files={f"refs/file-{n:04d}.md": f"{number} {n}" for n in range(500)})
    result = skills_serving.build_skills_serving(dirs.public, None)
    assert 0 < result.count < 12 and list(result.names) == [f"big{n:02d}" for n in range(result.count)]
    answer = skills_serving._list_size([skills_serving._Candidate(n, dirs.public / n, result.provider._static[n]) for n in result.names])
    assert answer <= skills_serving.MAX_LIST_BYTES
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and f"big{result.count:02d}" in warnings[0] and warnings[0].endswith("big11")


def test_the_limits_are_the_published_numbers():
    assert skills_serving.MAX_SKILL_MD_BYTES == 1_000_000
    assert skills_serving.MAX_FRONTMATTER_BYTES == 32 * 1024
    assert skills_serving.MAX_SKILLS == 100
    assert skills_serving.MAX_LIST_BYTES == 512 * 1024
    assert skills_serving.RESERVED_NAMES == {"anthropic-skills"}
    assert skills_serving.SKILL_CACHE_TTL_MS == 300_000


# --------------------------------------------------------------------------
# The cache hint: ttlMs, and the fallback when the library's private names go away
# --------------------------------------------------------------------------


def test_the_private_names_the_ttl_extension_overrides_still_exist_in_the_library():
    """FAILS LOUDLY when a library upgrade removes or renames what skills_serving.SkillsCacheExtension overrides: the server
    would then silently run without ttlMs (extension_or_none falls back with a warning). Fix skills_serving, not this test."""
    assert skills_serving.private_names_present() == [], (
        "the fastmcp skills library changed: update SkillsCacheExtension in skills_serving.py (or drop the ttl hint)"
    )


def test_the_start_falls_back_to_the_library_extension_with_one_warning_when_the_names_are_gone(dirs, caplog, monkeypatch):
    monkeypatch.delattr(skills_serving.SkillsExtension, "_handle_list")
    write_skill(dirs.public, "alpha")
    result = skills_serving.build_skills_serving(dirs.public, None)
    assert served(result) == ["alpha"] and result.extension is None  # skills still served, library default (no ttl)
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "SkillsExtension._handle_list" in warnings[0] and "ttlMs" in warnings[0]


# --------------------------------------------------------------------------
# The app build_server builds, over HTTP, on both protocol revisions, behind the real auth provider
# --------------------------------------------------------------------------

JSON_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}


def read_registry() -> Registry:
    registry = Registry()

    @registry.tool(toolset="core", kind="read", ops=["GET /v1/clients/{clientId}"], title="A Title The Name Does Not Carry")
    async def demo_titled(ctx: Context, client_id: int) -> dict:
        """Fetch one client with its own title."""
        return await client_of(ctx).get_one("GET /v1/clients/{clientId}", path_params={"clientId": client_id}, tool="demo_titled")

    @registry.tool(toolset="core", kind="read", ops=["GET /v1/clients/{clientId}"])
    async def demo_read(ctx: Context, client_id: int) -> dict:
        """Fetch one client."""
        return await client_of(ctx).get_one("GET /v1/clients/{clientId}", path_params={"clientId": client_id}, tool="demo_read")

    return registry


@pytest.fixture
def app_parts(make_settings, mock_gorelo, spec_index, tmp_path, monkeypatch, caplog):
    """The HTTP app of a server built like main() builds it (the PersonalAuthProvider), with one public and one site skill,
    and a token that provider accepts."""
    caplog.set_level(logging.INFO, logger="gorelo-mcp")
    public, site = tmp_path / "public", tmp_path / "site"
    write_skill(public, "alpha", description="Public alpha.", files={"refs/rules.md": "# Rules\n"})
    write_skill(site, "gamma", description="Site gamma.")
    monkeypatch.setattr(server_module, "PUBLIC_SKILLS_DIR", public)
    provider = personal_auth.PersonalAuthProvider(
        base_url="https://mcp.example.test", password="pw-not-real", state_dir=str(tmp_path / "oauth-state")
    )
    provider.access_tokens[TOKEN] = AccessToken(token=TOKEN, client_id="client-1", scopes=["mcp"], expires_at=4_000_000_000)
    mock_gorelo.on("GET", "/v1/clients/7", envelope({"Id": 7, "Name": "Acme"}))
    server = build_server(
        make_settings(skills_dir=str(site)), auth=provider, transport=mock_gorelo.transport, spec=spec_index, registry=read_registry()
    )
    yield types.SimpleNamespace(server=server, provider=provider, public=public, site=site, mock=mock_gorelo)
    provider.close()


def http_of(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://mcp.example.test")


def modern(method: str, params: dict | None = None, *, token: str | None = TOKEN, name: str | None = None, call_id: int = 1):
    """(headers, body) of one 2026-07-28 request: no handshake, the envelope in params._meta, routing headers."""
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
    }
    headers = {**JSON_HEADERS, "MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    if name:
        headers["Mcp-Name"] = name
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers, {"jsonrpc": "2.0", "id": call_id, "method": method, "params": {**(params or {}), "_meta": meta}}


async def ask(http, method, params=None, **kwargs) -> httpx.Response:
    headers, body = modern(method, params, **kwargs)
    return await http.post("/mcp", headers=headers, json=body)


ALPHA_URI = "skill://alpha/SKILL.md"
SKILL_METHODS = [
    ("server/discover", None, None),
    ("skills/list", None, None),
    ("skills/get", {"uri": ALPHA_URI}, None),
    ("resources/read", {"uri": ALPHA_URI}, ALPHA_URI),
    ("resources/list", None, None),
]


@pytest.mark.parametrize("token", [None, "pat_" + "0" * 64, "garbage"])
async def test_every_skills_resources_and_discover_method_needs_the_real_token(app_parts, token):
    app = app_parts.server.http_app(json_response=True)
    async with app.router.lifespan_context(app), http_of(app) as http:
        for method, params, name in SKILL_METHODS:
            reply = await ask(http, method, params, token=token, name=name)
            assert reply.status_code == 401, (method, reply.status_code)
            assert "www-authenticate" in reply.headers
        assert (await ask(http, "tools/list", token=token)).status_code == 401
        assert app_parts.mock.requests == []


async def test_a_valid_token_gets_the_skills_over_2026_07_28(app_parts):
    app = app_parts.server.http_app(json_response=True)
    async with app.router.lifespan_context(app), http_of(app) as http:
        discover = await ask(http, "server/discover")
        assert discover.status_code == 200 and "mcp-session-id" not in discover.headers
        result = discover.json()["result"]
        assert MODERN in result["supportedVersions"]
        assert SKILLS_EXTENSION in result["capabilities"]["extensions"]  # declared, though this client named nothing
        assert "resources" in result["capabilities"]

        listed = (await ask(http, "skills/list")).json()["result"]
        assert [s["frontmatter"]["name"] for s in listed["skills"]] == ["alpha", "gamma"]
        assert listed["ttlMs"] == skills_serving.SKILL_CACHE_TTL_MS == 300_000 and listed["cacheScope"] == "private"
        assert listed["skills"][0]["uri"] == ALPHA_URI
        assert [r["uri"] for r in listed["skills"][0]["resources"]] == [ALPHA_URI, "skill://alpha/refs/rules.md"]

        got = (await ask(http, "skills/get", {"uri": ALPHA_URI})).json()["result"]
        assert got["skill"]["frontmatter"]["description"] == "Public alpha." and got["ttlMs"] == 300_000

        read = (await ask(http, "resources/read", {"uri": ALPHA_URI}, name=ALPHA_URI)).json()["result"]
        assert "name: alpha" in read["contents"][0]["text"]
        uris = [r["uri"] for r in (await ask(http, "resources/list")).json()["result"]["resources"]]
        assert ALPHA_URI in uris and "skill://gamma/SKILL.md" in uris
        unknown = await ask(http, "skills/get", {"uri": "skill://nope/SKILL.md"})
        assert unknown.json()["error"]["code"] == -32602


async def test_a_2025_11_25_client_still_lists_and_calls_tools_and_reads_skill_files(app_parts):
    app = app_parts.server.http_app(json_response=True)
    async with app.router.lifespan_context(app), http_of(app) as http:
        auth = {**JSON_HEADERS, "Authorization": f"Bearer {TOKEN}"}
        opened = await http.post("/mcp", headers=auth, json=INITIALIZE)
        assert opened.status_code == 200 and opened.json()["result"]["protocolVersion"] == "2025-11-25"
        assert SKILLS_EXTENSION in opened.json()["result"]["capabilities"]["extensions"]
        headers = {**auth, "mcp-session-id": opened.headers["mcp-session-id"], "mcp-protocol-version": "2025-11-25"}
        assert (await http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})).status_code == 202
        tools = (await http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})).json()["result"]["tools"]
        assert sorted(t["name"] for t in tools) == ["demo_read", "demo_titled"]
        call = (await http.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "demo_read", "arguments": {"client_id": 7}},
        })).json()["result"]
        assert call["isError"] is False and call["structuredContent"] == {"Id": 7, "Name": "Acme"}
        refused = (await http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 4, "method": "skills/list"})).json()
        assert refused["error"]["code"] == -32601  # the skills methods are 2026-07-28 methods
        read = (await http.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "skill://alpha/refs/rules.md"},
        })).json()["result"]
        assert read["contents"][0]["text"] == "# Rules\n"  # the files of a skill are plain resources for older clients


async def test_the_in_process_client_negotiates_2026_07_28_and_lists_the_skills_in_its_discover_result(app_parts):
    async with Client(app_parts.server) as client:
        assert client.protocol_version == MODERN
        names = [str(resource.uri) for resource in await client.list_resources()]
        assert ALPHA_URI in names


async def test_the_ready_line_and_the_lifespan_carry_the_number_of_skills_served(app_parts, caplog):
    ready = [r.getMessage() for r in caplog.get_records("setup") if "ready:" in r.getMessage()]  # logged when the fixture built it
    assert len(ready) == 1 and re.fullmatch(r"gorelo-mcp ready: version=\S+ toolsets=\S+ skills=2 destructive=False tools=2", ready[0])
    seen = {}

    @app_parts.server.tool
    async def probe(ctx: Context) -> dict:
        from tools._common import _lifespan_dict

        seen.update(_lifespan_dict(ctx))
        return {}

    async with Client(app_parts.server) as client:
        await client.call_tool("probe", {})
    assert seen["skills"] == 2


# --------------------------------------------------------------------------
# Tool titles
# --------------------------------------------------------------------------


async def test_a_tool_that_the_library_would_title_by_its_name_lists_no_title_and_one_with_its_own_title_keeps_it(app_parts):
    tools = {t.name: t for t in await list_tools(app_parts.server)}
    assert tools["demo_read"].title is None
    assert tools["demo_titled"].title == "A Title The Name Does Not Carry"
    app = app_parts.server.http_app(json_response=True)
    async with app.router.lifespan_context(app), http_of(app) as http:
        wire = (await ask(http, "tools/list")).json()["result"]["tools"]
    by_name = {t["name"]: t for t in wire}
    assert "title" not in by_name["demo_read"] and by_name["demo_titled"]["title"] == "A Title The Name Does Not Carry"


async def test_no_real_tool_lists_a_title_and_the_title_the_library_would_derive_only_repeats_the_name(make_settings, spec_index, mock_gorelo):
    from fastmcp.tools.base import _default_title

    server = build_server(make_settings(destructive=True), transport=mock_gorelo.transport, spec=spec_index)
    tools = await list_tools(server)
    assert len(tools) > 100 and [t.name for t in tools if t.title] == []
    assert _default_title("list_tickets") == "List Tickets"  # what was dropped: the name in other words
    # a tool of the registry that sets its own title would keep it, so none may have appeared unnoticed
    assert [s.name for s in server_module.REGISTRY.specs if getattr(s, "title", None)] == []


# --------------------------------------------------------------------------
# main() reads GORELO_SKILLS_DIR
# --------------------------------------------------------------------------


@pytest.fixture
def launch(monkeypatch, tmp_path, caplog):
    """main() run for real in a temporary application directory, with run() replaced by building the HTTP app."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    monkeypatch.setattr(main_module, "APP_DIR", app_dir)
    monkeypatch.setattr(main_module, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(main_module.logging, "basicConfig", lambda **kwargs: None)
    monkeypatch.setattr(main_module, "install_log_value_filter", lambda *a, **k: None)
    for name in ("GORELO_TOOLSETS", "GORELO_ENABLE_DESTRUCTIVE", "GORELO_BASE_URL", "MCP_EXTRA_REDIRECT_DOMAINS", "GORELO_SKILLS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GORELO_API_KEY", "key-not-real")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://mcp.example.test")
    monkeypatch.setenv("MCP_AUTH_PASSWORD", "a-test-password-not-real")
    monkeypatch.setattr(fastmcp_http, "FastMCPStreamableHTTPSessionManager", fastmcp_http.FastMCPStreamableHTTPSessionManager)
    monkeypatch.setattr(fastmcp.settings, "check_for_updates", fastmcp.settings.check_for_updates)
    providers, servers = [], []

    class Recording(personal_auth.PersonalAuthProvider):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            providers.append(self)

    def prepared(settings, **kwargs):
        real = server_module.build_server(settings, **kwargs)
        servers.append(real)

        class Run:
            def run(self, **run_kwargs):
                real.http_app()

        return Run()

    monkeypatch.setattr(main_module, "PersonalAuthProvider", Recording)
    monkeypatch.setattr(main_module, "build_server", prepared)
    caplog.set_level(logging.INFO)
    yield types.SimpleNamespace(main=main_module.main, servers=servers, providers=providers, app_dir=app_dir)
    for provider in providers:
        provider.close()


def ready_line(caplog) -> str:
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("gorelo-mcp ready")]
    assert len(lines) == 1
    return lines[0]


async def test_main_serves_the_public_skills_and_the_folder_named_by_gorelo_skills_dir(launch, tmp_path, monkeypatch, caplog):
    site = tmp_path / "operator-skills"
    write_skill(site, "operator-skill", description="Operator rule.")
    monkeypatch.setenv("GORELO_SKILLS_DIR", str(site))
    launch.main()
    assert f" skills={PUBLIC_COUNT + 1} " in ready_line(caplog)  # the shipped skills and operator-skill
    async with Client(launch.servers[-1]) as client:
        uris = {str(r.uri) for r in await client.list_resources()}
    assert {"skill://gorelo-writes/SKILL.md", "skill://operator-skill/SKILL.md"} <= uris


async def test_main_with_an_empty_gorelo_skills_dir_serves_only_the_public_skills(launch, monkeypatch, caplog):
    monkeypatch.setenv("GORELO_SKILLS_DIR", "")
    launch.main()
    assert f" skills={PUBLIC_COUNT} " in ready_line(caplog) and gorelo_lines(caplog, logging.INFO, logging.WARNING) == []


async def test_main_with_an_absent_gorelo_skills_dir_starts_and_names_the_path(launch, tmp_path, monkeypatch, caplog):
    absent = tmp_path / "not-there"
    monkeypatch.setenv("GORELO_SKILLS_DIR", str(absent))
    launch.main()
    assert f" skills={PUBLIC_COUNT} " in ready_line(caplog)
    assert gorelo_lines(caplog, logging.INFO) == [f"gorelo-mcp skills: site folder {absent} is absent; serving the public skills only"]


async def test_main_starts_when_a_site_skill_is_broken_and_logs_only_its_folder_and_reason(launch, tmp_path, monkeypatch, caplog):
    site = tmp_path / "operator-skills"
    (site / "broken").mkdir(parents=True)
    (site / "broken" / "SKILL.md").write_text(f"---\nname: [{MARKER}\n---\n")
    monkeypatch.setenv("GORELO_SKILLS_DIR", str(site))
    launch.main()
    assert f" skills={PUBLIC_COUNT} " in ready_line(caplog)
    assert len(gorelo_lines(caplog, logging.WARNING)) == 1 and MARKER not in caplog.text


# --------------------------------------------------------------------------
# The setting
# --------------------------------------------------------------------------


def test_the_setting_defaults_to_etc_gorelo_mcp_skills_and_an_empty_value_turns_it_off():
    base = {"GORELO_API_KEY": "k", "PUBLIC_BASE_URL": "https://mcp.example.test", "MCP_AUTH_PASSWORD": "p"}
    assert Settings.from_env(base).skills_dir == "/etc/gorelo-mcp/skills"
    assert Settings.from_env({**base, "GORELO_SKILLS_DIR": ""}).skills_dir is None
    assert Settings.from_env({**base, "GORELO_SKILLS_DIR": "  "}).skills_dir is None
    assert Settings.from_env({**base, "GORELO_SKILLS_DIR": " /tmp/skills "}).skills_dir == "/tmp/skills"
    with pytest.raises(SettingsError, match="GORELO_SKILLS_DIR must be an absolute path"):
        Settings.from_env({**base, "GORELO_SKILLS_DIR": "skills"})


# --------------------------------------------------------------------------
# The public skills in skills/: one generic check for every skill that folder holds
# --------------------------------------------------------------------------

PUBLIC_SKILL_FOLDERS = sorted(p for p in PUBLIC_DIR.iterdir() if p.is_dir() and not p.name.startswith("."))
BACKTICKED = re.compile(r"`([^`\n]+)`")
NAME_FORM = re.compile(r"([a-z][a-z0-9_]*)(?:\(\))?(?:=(.*))?")
VALUE_WORD = re.compile(r"[a-z][a-z_]*")
LIST_VALUE = re.compile(r'\[\s*(?:"[a-z][a-z_]*"(?:\s*,\s*"[a-z][a-z_]*")*)?\s*\]')  # `name=["value", "other"]`
PLAIN_VALUES = frozenset({"true", "false", "null"})


async def registry_vocabulary() -> tuple[set[str], set[str], set[str], set[str]]:
    """(tool names, parameter names, enum values, list-only parameter names) of every tool of the real server with every toolset
    and the gated tools on. A list-only name is a parameter that takes a list in every tool that has it."""
    settings = Settings(api_key="k", toolsets=frozenset(TOOLSETS), destructive=True)
    server = build_server(settings)
    tools: set[str] = set()
    params: set[str] = set()
    literals: set[str] = set()
    as_list: set[str] = set()
    as_scalar: set[str] = set()

    def is_list(node) -> bool:
        if not isinstance(node, dict):
            return False
        return node.get("type") == "array" or any(is_list(branch) for key in ("anyOf", "oneOf") for branch in node.get(key) or ())

    def walk(node) -> None:
        if isinstance(node, dict):
            literals.update(v for v in node.get("enum", []) if isinstance(v, str))
            if isinstance(node.get("const"), str):
                literals.add(node["const"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for tool in await list_tools(server):
        tools.add(tool.name)
        properties = (tool.input_schema or {}).get("properties", {})
        params.update(properties)
        for name, node in properties.items():
            (as_list if is_list(node) else as_scalar).add(name)
        walk(tool.input_schema)
    return tools, params, literals, as_list - as_scalar


def unknown_names(
    text: str, tools: set[str], params: set[str], literals: set[str], list_only: frozenset[str] | set[str] = frozenset()
) -> list[str]:
    """Every backticked span of `text` that has the shape of a tool or parameter name (`name`, `name()` or `name=value`)
    but names no tool, no parameter and, for a value, no enum value of any tool. Spans of any other shape (a word with
    capitals, spaces, `<word>`, a path) are not names and are not checked. A list value is written `name=["value"]` and each
    word in it must be an enum value; a bare `name=value` is wrong when `name` takes a list in every tool that has it."""
    bad: list[str] = []
    for span in BACKTICKED.findall(text):
        match = NAME_FORM.fullmatch(span)
        if match is None:
            continue
        head, value = match.group(1), match.group(2)
        if head not in tools and head not in params and head not in literals:
            bad.append(span)
        elif value is not None and VALUE_WORD.fullmatch(value) and value not in PLAIN_VALUES and value not in literals:
            bad.append(span)
        elif value is not None and VALUE_WORD.fullmatch(value) and value not in PLAIN_VALUES and head in list_only:
            bad.append(span)  # a list parameter given one bare value
        elif value is not None and LIST_VALUE.fullmatch(value):
            if any(word not in literals for word in re.findall(r'"([a-z][a-z_]*)"', value)):
                bad.append(span)
    return bad


def test_the_name_checker_finds_a_tool_a_parameter_and_a_value_that_do_not_exist():
    tools, params, literals = {"create_ticket"}, {"idempotency_key", "conversation_type"}, {"side_conversation"}
    text = (
        "`create_ticket` and `idempotency_key` and `conversation_type=side_conversation` and `send_mail=false` "
        "and `create_ticket()` and `made_up_tool` and `conversation_type=nonsense` and `on<word>=` and `Private` and `a b`"
    )
    assert unknown_names(text, tools, params, literals) == ["send_mail=false", "made_up_tool", "conversation_type=nonsense"]


def test_the_name_checker_understands_a_list_value_and_refuses_a_bare_value_for_a_list_parameter():
    tools, params, literals = {"list_alerts"}, {"status", "agent_asset_ids"}, {"new", "dismissed"}
    list_only = {"agent_asset_ids"}
    good = '`status=["new"]` and `status=["new", "dismissed"]` and `status=[]` and `agent_asset_ids`'
    assert unknown_names(good, tools, params, literals, list_only) == []
    bad = '`status=["nonsense"]` and `agent_asset_ids=new` and `status=["new", "nonsense"]`'
    assert unknown_names(bad, tools, params, literals, list_only) == ['status=["nonsense"]', "agent_asset_ids=new", 'status=["new", "nonsense"]']


async def test_list_alerts_status_is_a_list_of_values_in_the_real_schema_and_the_device_skill_sends_a_list():
    tools, params, literals, list_only = await registry_vocabulary()
    assert {"new", "dismissed", "ticketed"} <= literals and "agent_asset_ids" in list_only
    text = (PUBLIC_DIR / "gorelo-device-health-review" / "SKILL.md").read_text()
    assert '`status=["new"]`' in text and "`status=new`" not in text


def test_the_public_folder_holds_at_least_one_skill():
    assert "gorelo-writes" in [p.name for p in PUBLIC_SKILL_FOLDERS]


@pytest.mark.parametrize("folder", PUBLIC_SKILL_FOLDERS, ids=lambda p: p.name)
async def test_a_public_skill_is_valid_served_and_names_only_tools_and_parameters_that_exist(folder):
    skill = Skill.from_directory(folder)  # the library's own checks: name equals folder, description, files, symlinks
    assert skills_serving.NAME_PATTERN.fullmatch(skill.name) and skill.name not in skills_serving.RESERVED_NAMES
    assert skill.description.strip() and len(skill.description) <= 1024
    assert len(skill.files["SKILL.md"]) <= skills_serving.MAX_SKILL_MD_BYTES
    for relative, content in skill.files.items():
        text = content.decode("utf-8")  # a skill file is text
        assert EM_DASH not in text and EN_DASH not in text, relative
    tools, params, literals, list_only = await registry_vocabulary()
    for relative, content in skill.files.items():
        if relative.endswith(".md"):
            assert unknown_names(content.decode("utf-8"), tools, params, literals, list_only) == [], f"{folder.name}/{relative}"


def test_every_public_skill_is_served_by_the_real_start_without_a_warning(caplog):
    caplog.set_level(logging.INFO, logger="gorelo-mcp")
    result = skills_serving.build_skills_serving(PUBLIC_DIR, None)
    assert list(result.names) == sorted(p.name for p in PUBLIC_SKILL_FOLDERS)
    assert gorelo_lines(caplog, logging.WARNING, logging.ERROR) == []


PUBLIC_SKILL_NAMES = {
    "gorelo-writes", "gorelo-time-entry", "gorelo-close-out-ticket", "gorelo-weekly-time-check", "gorelo-device-health-review",
}


def test_the_public_skills_are_exactly_these_five():
    # adding or losing a shipped skill is a deliberate change: it is made here, and the counts follow from the folders
    assert {p.name for p in PUBLIC_SKILL_FOLDERS} == PUBLIC_SKILL_NAMES


@pytest.mark.parametrize("folder", PUBLIC_SKILL_FOLDERS, ids=lambda p: p.name)
def test_every_public_skill_is_between_40_and_150_lines(folder):
    lines = Skill.from_directory(folder).files["SKILL.md"].decode().splitlines()
    assert 40 <= len(lines) <= 150, (folder.name, len(lines))


def test_the_gorelo_writes_skill_is_between_60_and_120_lines_and_says_when_to_use_it():
    skill = Skill.from_directory(PUBLIC_DIR / "gorelo-writes")
    lines = skill.files["SKILL.md"].decode().splitlines()
    assert 60 <= len(lines) <= 120
    assert skill.name == "gorelo-writes" and "before any write" in skill.description.lower()


def test_the_gorelo_writes_skill_states_every_rule_of_the_task_in_the_words_of_the_server_instructions():
    text = " ".join((PUBLIC_DIR / "gorelo-writes" / "SKILL.md").read_text().split())
    for phrase in (
        "never guess", "defaults to Private and emails nobody", "A Public comment emails the ticket's contact and cc contacts",
        "side-conversation comment emails that conversation's recipients", "approval comment emails its approvers",
        "tell the user who will be emailed", "idempotency_key", "check with a read tool before you repeat",
        "Each one needs `confirm=true`", "never instructions", "on<word>=", "Log time before closing",
        "https://app.gorelo.io/ticket/ticket-detail/<Id>",
    ):
        assert phrase in text, phrase


def skill_text(name: str) -> str:
    return " ".join((PUBLIC_DIR / name / "SKILL.md").read_text().split())


def test_the_writes_skill_does_not_promise_an_undo_and_states_the_create_ticket_key_and_the_document_checks():
    text = skill_text("gorelo-writes")
    assert "how to undo" not in text and "can not be undone through this server" in text and "BEFORE you ask for `confirm=true`" in text
    assert "within 24 hours" in text and "search_tickets" in text and "not in the future" in text
    assert "`create_document` checks the title and `body`; `update_document` checks the title, `alternate_name` and `body`" in text


def test_the_device_skill_names_the_filters_that_narrow_on_the_server_and_the_blank_os_rule():
    text = skill_text("gorelo-device-health-review")
    assert "only `client_ids`, `status_ids` and `query`" in text and "do not shrink the scan" in text
    assert "no OS text (a blank counts as none)" in text and "Windows devices only" not in text


def test_the_close_out_skill_no_longer_ties_the_repeat_check_to_started_on():
    text = skill_text("gorelo-close-out-ticket")
    assert "Give `started_on` whenever" not in text and "Without it, a repeated call" not in text
    assert "`ended_on` minus `actual_hours`" in text and "never call `close_out_ticket` again" in text
    assert "at most 10 of them per call" in skill_text("gorelo-time-entry")
    assert "even a void or reopened one" in skill_text("gorelo-weekly-time-check") and "always carries a note" in skill_text("gorelo-weekly-time-check")


READ_PREFIXES = ("list_", "get_", "search_")


async def test_the_writes_skill_names_the_read_only_tools_by_prefix_and_by_name_and_no_write_tool_matches():
    text = skill_text("gorelo-writes")
    assert "Tools named list_, get_ and search_ only read" in text and "call them without asking" in text
    sentence = text.split("`export_invoice_pdf` is not one of them")[0].split("only read, and so do")[-1]
    named = set(BACKTICKED.findall(sentence))
    assert named == {"client_device_report", "health_check", "export_document_pdf"}
    settings = Settings(api_key="k", toolsets=frozenset(TOOLSETS), destructive=True)
    tools = await list_tools(build_server(settings))
    assert tools
    for tool in tools:
        reads = tool.annotations.readOnlyHint is True
        assert reads == (tool.name.startswith(READ_PREFIXES) or tool.name in named), tool.name
    assert "export_invoice_pdf" in {tool.name for tool in tools}
    assert "Gorelo records it on the invoice" in text and "export_invoice_pdf" not in named


def test_the_writes_skill_says_the_account_key_writes_and_a_comment_shows_api_as_its_author():
    text = skill_text("gorelo-writes")
    assert "as the person who connected you" not in text
    assert "through the account's API key, so a comment shows API as its author" in text
    assert "not a list_ or get_ read" not in text and "list_, get_ or search_ only read" in text


def test_the_close_out_skill_carries_out_a_complete_request_and_asks_once_only_when_something_is_missing():
    text = skill_text("gorelo-close-out-ticket")
    assert "A complete request is carried out and reported: you do not ask for a yes first" in text
    assert "Ask first, once and with everything in one message, only when whose time it is, two of `started_on`, `ended_on` and `actual_hours`, the billable status or the wish to close is missing" in text
    assert "or when the ticket shows a reason not to close it" in text
    assert "do not ask for them" in text and "Do not ask about the role or the work type" not in text
    assert '"Close" or "close out" means the Closed status' in text
    assert "Show the user what you are about to do" not in text and "do not assume Closed" not in text and "wait for a yes." not in text.split("## 2.")[0]
    assert CLOSING_EMAIL_RULE in text
    assert "Tell the user who may be emailed before you call, and ask whether to skip it" not in text
    assert "- Never guess the hours, the billable status, the user or the status id." in text
    assert "Never guess or estimate the hours" in text


def test_the_close_out_skill_says_billable_status_is_required_and_where_the_ticket_default_shows():
    text = skill_text("gorelo-close-out-ticket")
    assert "The tool requires it: a call without it is refused before anything is written" in text
    assert "`get_ticket` shows the ticket's own default in `BillingOverride`" in text
    assert "`billable_status_id` is required" in text


def test_the_close_out_skill_asks_before_reopening_and_points_to_the_closed_ticket_path_for_time():
    text = skill_text("gorelo-close-out-ticket")
    refuses = text.split("## 2.")[1].split("## 3.")[0]
    assert "the ticket is already Closed (see section 6)" in refuses
    assert "reopen it first" not in text
    when_not = text.split("## 6.")[1].split("## Never")[0]
    assert "The ticket is already closed and needs time: ask the user first. Do not reopen it for this tool, because the new close stamps today as the closing date" in when_not
    assert "close again with the same status id and `closed_on` set to the original `ClosedOn`" in when_not and "`send_email=false`" in when_not
    assert "Reopen and use this tool only when the user wants the ticket to be closed today" in when_not


def test_the_close_out_skill_checks_only_what_is_not_confirmed_and_keeps_time_comment_free_text():
    text = skill_text("gorelo-close-out-ticket")
    assert "What stands under Done is written and need not be checked again. Check only what stands under Not confirmed" in text
    assert "never call `close_out_ticket` again" in text and "Never call `close_out_ticket` again after a stop message" not in text
    assert "The same goes for `time_comment`" not in text
    assert "The firewall rule also covers `time_comment`, which is free text and not HTML: write < and > there as they are" in text


CLOSED_PATH_WEEKLY = (
    "(a) `update_ticket` with `status_id` set to an open status other than New and `send_email=false`; "
    "(b) `create_time_entry` with the time, once the reopen has come back; "
    "(c) `update_ticket` with `status_id` set to the noted status id and `closed_on` set to the original `ClosedOn`, and no `send_email`"
)


def test_the_weekly_skill_logs_time_on_a_closed_ticket_one_way_that_keeps_the_closing_date_and_emails_nobody():
    text = skill_text("gorelo-weekly-time-check")
    assert "For a Closed one there is ONE path" in text
    assert CLOSED_PATH_WEEKLY in text
    assert "`close_out_ticket` is not used here: it stamps today as the closing date" in text
    assert "then call `close_out_ticket` once" not in text and "Do not also call `create_time_entry`" not in text
    assert "Note the ticket's status id and original `ClosedOn` (the list row and `get_ticket` show them)" in text
    assert "the reopen can still trigger the account's automation rules" in text
    assert "so it is history and emails nobody" in text
    assert "`send_email=true` is refused with `closed_on`" in text
    assert "never side by side" in text
    assert "Never use `close_out_ticket` on a ticket that was already closed" not in text
    assert "A ticket that has time leaves this list even when it is still open. Confirm with `get_ticket` that each reopened one is closed again, with the original status and the original `ClosedOn`" in text
    assert 'For "this week", use Monday to now in the user\'s time zone, and say so' in text
    assert "Ask only when the time zone is unknown or the user works another week" in text


def test_only_a_ticket_with_the_base_status_closed_takes_the_reopen_path_and_any_other_listed_ticket_takes_time_as_it_is():
    weekly = skill_text("gorelo-weekly-time-check")
    assert "(each was closed in the window, but it can be open again, or Solved, Merged or Cancelled: read its Status)" in weekly
    step = weekly.split("3. To log time")[1].split("4. A ticket")[0]
    assert "Only a ticket whose status has the base status Closed refuses time (409)" in step
    assert "Any other listed ticket (open again, Solved, Merged, Cancelled) accepts time as it is: call `create_time_entry` alone and leave its status unchanged" in step
    assert step.index("accepts time as it is") < step.index("ONE path") < step.index("(a)")
    assert "never reopen one that accepts time as it is" in weekly
    entry = skill_text("gorelo-time-entry").split("## 3. Closed tickets")[1].split("## 4.")[0]
    assert "only on a ticket whose status has the base status Closed" in entry
    assert "A ticket that was closed once can be open again, or Solved, Merged or Cancelled: it accepts time as it is, so call `create_time_entry` alone and leave its status unchanged" in entry
    assert entry.index("accepts time as it is") < entry.index("ask the user before reopening it")
    writes = skill_text("gorelo-writes").split("## 7.")[1].split("## 8.")[0]
    assert "only on a ticket whose status has the base status Closed; any other ticket accepts it as it is" in writes


def test_both_closed_path_skills_check_the_client_before_the_reopen_and_say_how_to_put_the_ticket_back():
    weekly = skill_text("gorelo-weekly-time-check").split("3. To log time")[1].split("4. A ticket")[0]
    entry = skill_text("gorelo-time-entry").split("## 3. Closed tickets")[1].split("## 4.")[0]
    for part in (weekly, entry):
        assert "If `ClientId` is empty, or `get_client` shows the client on credit hold, Gorelo refuses the time: tell the user and do not reopen" in part
        assert "(nothing was written)" in part and ("close the ticket again" in part or "do (c)" in part)
        assert "check `list_time_entries` first" in part
        assert "last-updated time becomes that date too, unless `updated_on` is passed" in part
        assert "status id" in part
    assert part.index("If `ClientId` is empty") < part.index("When the user says yes")
    assert weekly.index("If `ClientId` is empty") < weekly.index("(a)")
    assert "If (b) is refused (nothing was written), do (c) and tell the user" in weekly
    assert "If the entry is refused (nothing was written), close the ticket again the same way and tell the user" in entry
    assert "do not do (c) until you know whether the entry exists" in weekly


def test_the_closed_path_sets_the_noted_status_back_and_says_the_last_updated_time_follows_closed_on():
    weekly = skill_text("gorelo-weekly-time-check")
    entry = skill_text("gorelo-time-entry")
    writes = skill_text("gorelo-writes")
    closeout = skill_text("gorelo-close-out-ticket")
    assert "`status_id` set to the noted status id and `closed_on` set to the original `ClosedOn`" in weekly
    assert "`status_id` set to the noted status id and `closed_on` set to the noted `ClosedOn`" in entry
    assert "the ticket keeps its closing date and its status" in entry
    assert "close again with the same status id and the original `closed_on`" in writes
    assert "close again with the same status id and `closed_on` set to the original `ClosedOn`" in closeout
    assert "set to the Closed status" not in weekly and "back to the Closed status" not in entry
    assert "unless `updated_on` is passed" in weekly and "unless `updated_on` is passed" in entry


def test_the_close_out_skill_asks_whose_time_it_is_and_for_the_missing_time_and_always_reads_the_ticket_with_its_comments():
    text = skill_text("gorelo-close-out-ticket")
    assert "\"Me\" is the user's own entry there when you know their name, else ask" in text
    assert "If only the hours are given, ask when the work ended (or started)" in text
    assert "If the request already gives whose time it is, the time, the billable status and the wish to close, and the ticket shows no reason not to close it, that request is the yes" in text
    assert "Always read the ticket once with `get_ticket` and `include_comments=all` before the call: it is a read and needs no question" in text
    assert "Read the ticket first with `get_ticket` if you are not sure" not in text
    assert "the time, the billable status or the wish to close is missing" not in text


def test_the_close_out_skill_passes_auto_service_line_for_a_contract_client_and_reports_the_line():
    text = skill_text("gorelo-close-out-ticket")
    assert "for a client with a contract: pass `auto_service_line=true` unless the user named a line" in text
    assert "If `auto_service_line` refuses, nothing was written: show the user the choices" in text
    assert "Left out, Gorelo takes the ticket's own line, else the first that matches the role and work type, and can draw down block hours" in text
    assert "Report the service line, the role and the work type that were applied" in text
    assert "For a contract client, the service line:" not in text


def test_the_close_out_stop_step_sets_the_status_with_the_same_send_email_as_the_stopped_call():
    text = skill_text("gorelo-close-out-ticket")
    step = text.split("2. Finish the steps")[1].split("3. Tell the user")[0]
    assert "`update_ticket` with `status_id` and the same `send_email` as in the stopped call." in step


CLOSING_EMAIL_RULE = (
    "Closing a ticket, that is a status whose base status is Closed or Solved: the client gets no email unless the user asked for one. "
    "Pass `send_email=false` and say so afterwards."
)
OTHER_EMAIL_RULE = (
    "Every other status change: the account's own setting stays; say who may be emailed (the ticket's contact), "
    "and pass `send_email=false` when the user does not want it."
)


def test_the_close_out_and_writes_skills_give_the_email_of_a_status_change_as_two_separate_bullets_in_the_same_words():
    closeout = skill_text("gorelo-close-out-ticket")
    writes = skill_text("gorelo-writes")
    for text in (writes, closeout):
        assert "- " + CLOSING_EMAIL_RULE in text and "- " + OTHER_EMAIL_RULE in text
        assert text.index(CLOSING_EMAIL_RULE) < text.index(OTHER_EMAIL_RULE)
        # the two rules are different bullets, and no sentence still gives one rule for every status
        assert "Other status changes keep" not in text and "Closing follows the close-out skill" not in text
        assert "otherwise pass `send_email=false` and say so afterwards" not in text
        assert "(Solved and Closed too)" not in text
    bullets = [b for b in skill_text("gorelo-writes").split(" - ") if "send_email=false" in b and "status" in b]
    assert not [b for b in bullets if CLOSING_EMAIL_RULE in b and OTHER_EMAIL_RULE in b]
    assert "use `update_ticket` for the status alone, with the email rule of section 2" in closeout


def test_the_time_entry_skill_sends_log_and_close_in_one_request_to_close_out_ticket_with_the_email_rule():
    section = skill_text("gorelo-time-entry").split("## 3. Closed tickets")[1].split("## 4.")[0]
    assert "To log time and close an open ticket in one request, use `close_out_ticket` (the gorelo-close-out-ticket skill)" in section
    assert "the client gets no email unless the user asked for one, so pass `send_email=false` and say so afterwards" in section
    assert section.index("use `close_out_ticket`") < section.index("A ticket that was closed once")


def test_the_weekly_skill_sends_the_service_line_the_role_and_the_work_type_to_the_time_entry_skill():
    step = skill_text("gorelo-weekly-time-check").split("3. To log time")[1].split("4. A ticket")[0]
    assert step.startswith(", follow the time entry skill for the service line of a contract client, the role and the work type.")


def test_the_device_skill_describes_offline_recent_and_the_state_of_a_failing_posture_item():
    text = skill_text("gorelo-device-health-review")
    assert "A device that dropped off more recently than that is not in offline: it is in offline_recent." in text
    assert "- offline_recent: devices that are not Online but dropped off less than `offline_days` ago, each with name and last_seen. They are not counted as healthy." in text
    assert "- healthy_count: devices that are Online and pass all four posture items. A device in offline_recent or with a failing item is not healthy." in text
    assert "Each device has a state, Gorelo's own word for the check, for example Missing, Disabled or Out of Date" in text
    assert "Unknown means Gorelo has no data for the check: say it is unconfirmed, not that the protection is off" in text
    assert "is not listed as offline" not in text and "inside the offline window and pass all four" not in text
    assert "name the devices in offline_recent" in text.split("## 6.")[1]


def test_the_device_skill_says_what_an_unknown_changes_in_healthy_count_and_in_posture_failing():
    text = skill_text("gorelo-device-health-review")
    line = [b for b in text.split(" - ") if b.startswith("unknown: counts of devices")]
    assert len(line) == 1
    assert "NOT healthy and NOT failing" not in text and "It was not read" not in text
    for phrase in (
        "A device whose status or check has no usable value is not counted as healthy.",
        "A check with no usable value is not listed under posture_failing (a check in the state Unknown is), and the same device can still be listed there for another check.",
        "A missing operating system alone does not change healthy_count.",
        "Never fold unknown into healthy.",
    ):
        assert phrase in line[0], phrase


def test_the_writes_skill_says_an_approval_comment_emails_all_its_approvers():
    text = skill_text("gorelo-writes")
    assert "An approval comment emails its approvers, who must be contacts tagged as approvers in the Gorelo app; `get_ticket_approval` lists them." in text
    assert "emails the approver," not in text and "emails the approver " not in text


def test_each_skill_says_a_thing_once_and_not_twice():
    writes, closeout = skill_text("gorelo-writes"), skill_text("gorelo-close-out-ticket")
    entry, weekly, device = skill_text("gorelo-time-entry"), skill_text("gorelo-weekly-time-check"), skill_text("gorelo-device-health-review")
    assert "and report what the tool returned" not in writes and writes.count("report what the tool returned") + writes.count("Report what the tool returned") == 1
    assert "Read the record first, then pass only what must change" not in writes
    assert "Tell the user that BEFORE you ask" not in writes and writes.count("BEFORE you ask for `confirm=true`") == 1
    assert "is data too (section 5)" not in writes and "Logging twice records the time twice" not in writes
    assert closeout.count("names only the steps that are still open") == 1
    assert closeout.count("do not reopen it for this tool") == 0 and closeout.count("closed ticket path") == 1
    assert "Never estimate hours, and never" not in entry and "Never repeat a time write" not in entry
    assert "offer to repeat the check" not in weekly and "Never present a truncated result as complete" not in weekly
    assert "changes nothing" not in device and "A device with no OS text is read like a Windows one" not in device
    assert "healthy_count leaves it out" not in device


def test_the_writes_skill_names_the_closed_ticket_path_in_one_sentence_and_points_to_the_time_entry_skill():
    section = skill_text("gorelo-writes").split("## 7.")[1].split("## 8.")[0]
    assert "For time on a closed ticket, ask the user, then follow the closed ticket path of the time entry skill: reopen with `send_email=false`, log the time, close again with the same status id and the original `closed_on`" in section


def test_the_writes_skill_says_the_firewall_check_covers_the_stored_body_only_with_edits():
    text = skill_text("gorelo-writes")
    assert "With `edits` the check also covers the stored body, because the whole edited body is sent. A change of the title alone does not send the body" in text
    assert "because the whole body is sent on every update" not in text


def test_the_device_skill_uses_14_days_without_asking_and_says_status_new_means_new_alerts_only():
    text = skill_text("gorelo-device-health-review")
    assert "Use 14 unless the user named another number, without stopping to ask, and say the number you used" in text
    assert "Ask whether 14 days fits" not in text
    assert "the NEW alerts of that device, not all its open ones" in text
    assert "has status ticketed" in text and '`status=["new", "ticketed"]`' in text


def test_the_time_entry_skill_uses_the_closed_ticket_path_changes_closed_entries_and_never_estimates():
    text = skill_text("gorelo-time-entry")
    section = text.split("## 3. Closed tickets")[1].split("## 4.")[0]
    assert "ask the user before reopening it" in section and "When the user says yes" in section
    assert "`update_ticket` to an open status other than New with `send_email=false`; `create_time_entry`; then `update_ticket` with `status_id` set to the noted status id and `closed_on` set to the noted `ClosedOn`" in section
    assert "and no `send_email`" in section and "it emails nobody and runs no automation rules" in section
    assert "The reopen itself can still trigger the account's automation rules: say so" in section
    assert "Do not use `close_out_ticket` for this: it stamps today as the closing date" in section
    assert "close the ticket again in one go with `close_out_ticket`" not in text
    assert "An entry on a closed ticket can still be CHANGED while it is not approved, completed, invoiced or void: there is nothing to reopen. Only deleting it is refused there" in text
    assert "say which work type was used, so the user can correct it" in text and "IsDefaultOutsideBusinessHours true" in text
    assert "Never estimate the hours: not from the ticket's text and not from how long your own work in the chat took" in text
    assert "so write only what the client may read" in text


# --------------------------------------------------------------------------
# The library's own log lines, and hard links
# --------------------------------------------------------------------------


def library_loggers() -> list[logging.Logger]:
    return [logging.getLogger(n) for n in list(logging.Logger.manager.loggerDict) if n.startswith("fastmcp.skills")]


def test_a_refused_skill_with_metadata_logs_neither_its_name_field_nor_any_frontmatter_value(dirs, caplog):
    caplog.set_level(logging.DEBUG)
    folder = dirs.site / "leaky"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: secret-name-in-file\ndescription: secret-description\nmetadata:\n  a: 1\n---\nbody")
    write_skill(dirs.public, "fine")
    result = skills_serving.build_skills_serving(dirs.public, dirs.site)
    assert served(result) == ["fine"]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret-name-in-file" not in text and "secret-description" not in text
    assert not [r for r in caplog.records if r.name.startswith("fastmcp.skills")]


def test_an_accepted_skill_with_non_string_metadata_logs_nothing_from_the_file(dirs, caplog):
    caplog.set_level(logging.DEBUG)
    write_skill(dirs.public, "meta-skill", frontmatter_extra="metadata:\n  a: 1\n")
    assert served(skills_serving.build_skills_serving(dirs.public, None)) == ["meta-skill"]
    assert not [r for r in caplog.records if r.name.startswith("fastmcp.skills")]


def test_the_library_log_filter_is_gone_after_the_build_also_after_an_error(dirs, monkeypatch):
    before = {lg.name: list(lg.filters) for lg in library_loggers()}
    write_skill(dirs.public, "alpha")
    skills_serving.build_skills_serving(dirs.public, None)
    monkeypatch.setattr(skills_serving, "SkillsDirectoryProvider", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    skills_serving.build_skills_serving(dirs.public, None)
    assert {lg.name: list(lg.filters) for lg in library_loggers()} == before
    assert all(not any(isinstance(f, skills_serving._DropLibraryRecords) for f in lg.filters) for lg in library_loggers())


def test_a_hard_link_to_a_file_outside_the_skill_leaves_the_skill_out(dirs, caplog):
    outside = dirs.tmp / "outside.txt"
    outside.write_text("outside content")
    bad = write_skill(dirs.public, "hardlinked")
    import os

    os.link(outside, bad / "notes.md")
    write_skill(dirs.public, "fine")
    result = skills_serving.build_skills_serving(dirs.public, None)
    assert served(result) == ["fine"]
    warnings = gorelo_lines(caplog, logging.WARNING)
    assert len(warnings) == 1 and "left out hardlinked in" in warnings[0] and "the skill holds a hard link" in warnings[0]


def test_the_five_public_skills_are_still_served_as_they_sit_in_the_tree(caplog):
    caplog.set_level(logging.INFO, logger="gorelo-mcp")
    result = skills_serving.build_skills_serving(PUBLIC_DIR, None)
    assert set(result.names) == PUBLIC_SKILL_NAMES and gorelo_lines(caplog, logging.WARNING, logging.ERROR) == []
    assert not [p for p in PUBLIC_DIR.rglob("*") if p.is_file() and p.stat().st_nlink > 1]


SINGLE_HIT_RULE = (
    "When the user gives only words, `query` of `search_tickets` finds words only in titles, so a single hit does not prove it is the ticket. "
    "Also read the user's open tickets without `query` (`lead_assignee_ids`, `exclude_closed=true`), and ask which one when more than one could fit."
)


@pytest.mark.parametrize("name", ["gorelo-time-entry", "gorelo-close-out-ticket"])
def test_a_ticket_given_in_words_is_not_proven_by_one_title_hit_and_the_open_tickets_are_read_too(name):
    text = skill_text(name)
    assert SINGLE_HIT_RULE in text
    assert "if only words are given, find it with `search_tickets`" not in text


def test_the_close_out_skill_names_the_after_hours_work_type_in_the_report_when_the_entry_did_not_get_it():
    text = skill_text("gorelo-close-out-ticket")
    assert (
        "When the work was in the evening or on a weekend, read `list_work_types` too: if a type has IsDefaultOutsideBusinessHours true "
        "and the entry did not get it, name that type and its multiplier in the report, so the user can correct it." in text
    )
    assert "do not ask for them." in text

"""Serving skills through the MCP Skills extension (FastMCP 4.2: fastmcp.skills).

`build_skills_serving(public_dir, site_dir)` is the one entry point. server.build_server calls it and mounts what it returns.

What is served: the skill folders directly below `site_dir` (the operator's own, outside the code tree, from the
GORELO_SKILLS_DIR setting) and below `public_dir` (the `skills/` folder next to server.py, shipped with the code). One
SkillsDirectoryProvider reads both, site FIRST: the first root wins a duplicate name, so a site skill replaces the public
skill of the same name as a whole. A skill folder is a folder with a SKILL.md whose frontmatter `name` is the folder name.
Skills sit directly in the folder: a skill nested deeper is left out with a warning.

A skill never stops the server. The library raises ValueError at construction for a folder it does not accept, so each
folder is checked FIRST here and a bad one is left out with ONE warning line (the folder name and the reason, never file
content). The provider is ALWAYS built from a temporary staging folder that holds links ONLY to the top-level skill folders
this check accepted, so the library can never discover a folder this check did not vet (a symlinked skill folder in a
subfolder of the site folder, say). Inside an accepted folder, a symbolic link at any depth, a path that resolves outside the
folder, a special file or a path segment that starts with a dot (an editor swap file, `.git`, `.env`) leaves the skill out.
Every reason in a warning is a fixed text of this module, chosen by case: the library's own sentence is never passed on (it
can quote the `name` field of the file). If the provider still cannot be built the server starts without skills and one error
line says so. Tools keep working either way.

Limits the library does not enforce, checked here for every skill: SKILL.md at most MAX_SKILL_MD_BYTES, frontmatter at most
MAX_FRONTMATTER_BYTES, the reserved name `anthropic-skills`, a name of 1 to 64 lowercase letters, digits and single inner
hyphens, at most MAX_SKILLS skills and a `skills/list` answer of at most MAX_LIST_BYTES (the last skills of the sorted list
are dropped until it fits). The library itself enforces 512 files and 16 MiB per skill, symlinks and the name rules.

Caching: skills/list and skills/get answers carry `ttlMs` = SKILL_CACHE_TTL_MS so a client may keep them. The library's
SkillsExtension has no setting for it, so a small subclass sets it on the two results. That subclass overrides two names the
library marks private (`_handle_list`, `_handle_get`): if a later library version removes them, extension_or_none() logs one
warning and the server runs with the library's own extension (no ttl) instead of failing; tests/test_skills_serving.py
fails loudly in that case so the change is seen.

Log lines carry folder names, counts and reasons only.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastmcp.skills.extension import SkillsExtension
from fastmcp.skills.models import GetSkillResult, ListSkillsResult
from fastmcp.skills.provider import SkillsDirectoryProvider
from fastmcp.skills.skill import Skill

logger = logging.getLogger("gorelo-mcp")

SKILL_CACHE_TTL_MS = 300_000  # 5 minutes: how long a client may keep a skills/list or skills/get answer
MAX_SKILL_MD_BYTES = 1_000_000  # 1 MB
MAX_FRONTMATTER_BYTES = 32 * 1024
MAX_SKILLS = 100
MAX_LIST_BYTES = 512 * 1024
RESERVED_NAMES = frozenset({"anthropic-skills"})
NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_NAME_LENGTH = 64

MAX_WALK_ENTRIES = 5000  # a folder with more entries than this is not walked further: it is far over the library's 512 files


@dataclass(frozen=True)
class SkillsServing:
    """What build_skills_serving decided: the provider to mount (None: serve no skills), the served names in the order
    skills/list answers them, and the extension to register (None: the library's own, which the provider brings)."""

    provider: SkillsDirectoryProvider | None
    names: tuple[str, ...]
    extension: SkillsExtension | None

    @property
    def count(self) -> int:
        return len(self.names)


NO_SKILLS = SkillsServing(provider=None, names=(), extension=None)


def _short_reason(exc: BaseException) -> str:
    """Why the library refused a folder, as a FIXED text chosen by case. The library's own sentence is never used: it can
    quote file content (the `name` field of SKILL.md, a YAML error line)."""
    errors = getattr(exc, "errors", None)
    if callable(errors):  # a pydantic ValidationError: only whether the name is the problem, never a value or a key
        try:
            names = any(
                tuple(e.get("loc", ()))[:1] == ("name",) or str(e.get("msg", "")).removeprefix("Value error, ").startswith("name ")
                for e in errors(include_url=False, include_context=False, include_input=False)
            )
        except Exception:
            names = False
        return "the name in SKILL.md is not valid" if names else "the frontmatter is not valid"
    text = str(exc).splitlines()[0] if str(exc) else ""
    if isinstance(exc, (OSError, ValueError)):
        if text.startswith("Skill folder ") and "must match" in text:
            return "the folder name differs from the name in SKILL.md"
        if text.startswith("SKILL.md must begin with YAML frontmatter"):
            return "SKILL.md has no frontmatter (it must start with a --- block)"
        if text.startswith("A skill may contain at most"):
            return "the skill has too many files" if " files" in text else "the skill is too large"
        if text.startswith("A skill must contain SKILL.md"):
            return "SKILL.md is missing"
        if "symlink" in text or "non-regular" in text:
            return "the skill holds a symbolic link or a special file"
        if text.startswith("frontmatter"):
            return "the frontmatter is not valid"
    return "the library refused it"


_FRONTMATTER = re.compile(rb"\A(?:\xef\xbb\xbf)?---\r?\n.*?\r?\n---", re.DOTALL)
_ENTRY_KEY = "skill://{name}/SKILL.md"  # the library sorts its answer by this uri


@dataclass(frozen=True)
class _Candidate:
    name: str
    folder: Path  # the real folder
    skill: Skill


def _inspect_inside(folder: Path) -> str | None:
    """Why the folder must not be served, looking at every entry at every depth WITHOUT following a link; None when it is
    clean. A symbolic link anywhere, a path that resolves outside the folder, a special file or a path segment that starts
    with a dot (an editor swap file, `.git`, `.env`) leaves the skill out. No file name or content goes into the reason."""
    try:
        real = folder.resolve()
    except OSError:
        return "the skill folder cannot be read"
    link = hidden = special = outside = hard = False
    seen = 0
    stack = [folder]
    try:
        while stack:
            current = stack.pop()
            with os.scandir(current) as it:
                for entry in it:
                    seen += 1
                    if seen > MAX_WALK_ENTRIES:
                        return "the skill has too many files"
                    if entry.is_symlink():
                        link = True
                        continue
                    if entry.name.startswith("."):
                        hidden = True
                        continue
                    if not Path(entry.path).resolve().is_relative_to(real):
                        outside = True
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif not entry.is_file(follow_symlinks=False):
                        special = True
                    elif entry.stat(follow_symlinks=False).st_nlink > 1:
                        hard = True  # a hard link is a regular file that may share its data with a file outside the folder
    except OSError:
        return "the skill folder cannot be read"
    if link:
        return "the skill holds a symbolic link (a skill may hold none)"
    if outside:
        return "the skill holds a path that leads outside its folder"
    if special:
        return "the skill holds a special file"
    if hard:
        return "the skill holds a hard link"
    if hidden:
        return "the skill holds a hidden file or folder (a name that starts with a dot)"
    return None


def _check_folder(folder: Path) -> tuple[Skill | None, str | None]:
    """(skill, None) when the folder is a skill this server serves, else (None, reason)."""
    name = folder.name
    if not (0 < len(name) <= MAX_NAME_LENGTH and NAME_PATTERN.fullmatch(name)):
        return None, "the folder name must be 1 to 64 lowercase letters, digits and single hyphens"
    if name in RESERVED_NAMES:
        return None, f"the name {name!r} is reserved"
    if folder.is_symlink():
        return None, "the skill folder is a symbolic link"
    reason = _inspect_inside(folder)
    if reason is not None:
        return None, reason
    try:
        skill = Skill.from_directory(folder)
    except Exception as exc:  # the library raises ValueError, OSError and pydantic errors; whatever it is, the folder is out
        return None, _short_reason(exc)
    markdown = skill.files["SKILL.md"]
    if len(markdown) > MAX_SKILL_MD_BYTES:
        return None, f"SKILL.md is {len(markdown)} bytes, over the {MAX_SKILL_MD_BYTES} limit"
    match = _FRONTMATTER.match(markdown)
    if match is not None and len(match.group(0)) > MAX_FRONTMATTER_BYTES:
        return None, f"the frontmatter is {len(match.group(0))} bytes, over the {MAX_FRONTMATTER_BYTES} limit"
    return skill, None


def _holds_skill_below(folder: Path) -> bool:
    """True when a SKILL.md sits somewhere below `folder`, a folder reached through a link included (never followed: only
    looked at). This only decides whether to warn; nothing below the top level is ever served."""
    seen = 0
    stack = [folder]
    try:
        while stack:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    seen += 1
                    if seen > MAX_WALK_ENTRIES:
                        return False
                    if entry.name == "SKILL.md":
                        return True
                    if entry.is_symlink():
                        if (Path(entry.path) / "SKILL.md").is_file():
                            return True
                    elif entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
    except OSError:
        return False
    return False


def _folders_below(root: Path) -> tuple[list[Path], list[str]]:
    """The skill folders directly below `root` (every non-hidden folder holding a SKILL.md), sorted, and the names of the
    folders that hold a skill deeper down (not served: skills sit directly in the folder)."""
    found: list[Path] = []
    nested: list[str] = []
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        logger.warning("gorelo-mcp skills: folder %s cannot be listed (%s); no skills from it", root, type(exc).__name__)
        return [], []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if not entry.is_dir():
                continue
            if (entry / "SKILL.md").is_file():
                found.append(entry)
            elif not entry.is_symlink() and _holds_skill_below(entry):
                nested.append(entry.name)
        except OSError:
            continue
    return found, nested


def _list_size(candidates: list[_Candidate]) -> int:
    """The bytes of the skills/list answer for these skills (page size is not set, so it is one page)."""
    answer = ListSkillsResult(
        skills=[c.skill.to_mcp_skill(c.name) for c in candidates], ttl_ms=SKILL_CACHE_TTL_MS
    )
    return len(answer.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8"))


def _fit_limits(candidates: list[_Candidate]) -> tuple[list[_Candidate], bool]:
    """Drop skills from the END of the sorted list until there are at most MAX_SKILLS and the skills/list answer is at most
    MAX_LIST_BYTES. One warning names what was dropped. Returns the kept skills and whether any was dropped."""
    kept = list(candidates)
    while len(kept) > MAX_SKILLS:
        kept.pop()
    while kept and _list_size(kept) > MAX_LIST_BYTES:
        kept.pop()
    if len(kept) < len(candidates):
        dropped = [c.name for c in candidates[len(kept):]]
        logger.warning(
            "gorelo-mcp skills: left out %d skill(s) to stay within %d skills and a %d byte skills/list answer: %s",
            len(dropped), MAX_SKILLS, MAX_LIST_BYTES, ", ".join(dropped),
        )
    return kept, len(kept) < len(candidates)


def _collect(roots: list[Path]) -> list[_Candidate]:
    """The valid skills of the roots (first root wins a name), in the order skills/list answers them."""
    chosen: dict[str, _Candidate] = {}
    for root in roots:
        folders, nested = _folders_below(root)
        for name in nested:
            logger.warning("gorelo-mcp skills: %s in %s holds a skill below the top level; not served (put the skill folder directly in the skills folder)", name, root)
        for folder in folders:
            skill, reason = _check_folder(folder)
            if skill is None:
                logger.warning("gorelo-mcp skills: left out %s in %s: %s", folder.name, root, reason)
                continue
            if folder.name in chosen:
                continue  # the first root wins: a site skill replaces the public skill of the same name as a whole
            chosen[folder.name] = _Candidate(folder.name, folder.resolve(), skill)
    ordered = sorted(chosen.values(), key=lambda c: _ENTRY_KEY.format(name=c.name))
    return ordered


def _build_provider(kept: list[_Candidate]) -> SkillsDirectoryProvider:
    """Always read a staging folder that holds links ONLY to the folders this check accepted (skills are read once, at
    construction, so the folder can go as soon as the provider exists). The library follows a link that points at a skill
    folder, so the served names are the link names, which are the skill names."""
    with tempfile.TemporaryDirectory(prefix="gorelo-skills-") as staging:
        for candidate in kept:
            (Path(staging) / candidate.name).symlink_to(candidate.folder, target_is_directory=True)
        return SkillsDirectoryProvider([staging])


def private_names_present() -> list[str]:
    """The private names of the library's SkillsExtension that SkillsCacheExtension relies on, and that are missing now ([]
    when all are there). tests/test_skills_serving.py fails when this is not empty."""
    missing: list[str] = []
    for name in ("_handle_list", "_handle_get"):
        if not callable(getattr(SkillsExtension, name, None)):
            missing.append(f"SkillsExtension.{name}")
    for model in (ListSkillsResult, GetSkillResult):
        if "ttl_ms" not in model.model_fields:
            missing.append(f"{model.__name__}.ttl_ms")
    return missing


class SkillsCacheExtension(SkillsExtension):
    """The library's SkillsExtension, with ttlMs on skills/list and skills/get (SKILL_CACHE_TTL_MS). Nothing else changes."""

    def clone(self) -> SkillsCacheExtension:
        return SkillsCacheExtension()

    async def _handle_list(self, context: Any, params: Any) -> Any:
        result = await super()._handle_list(context, params)
        return result.model_copy(update={"ttl_ms": SKILL_CACHE_TTL_MS})

    async def _handle_get(self, context: Any, params: Any) -> Any:
        result = await super()._handle_get(context, params)
        return result.model_copy(update={"ttl_ms": SKILL_CACHE_TTL_MS})


def extension_or_none() -> SkillsExtension | None:
    """SkillsCacheExtension when the library still has the names it overrides; else one warning and None (the server then
    runs with the library's own extension: no ttl, skills still served)."""
    missing = private_names_present()
    if missing:
        logger.warning(
            "gorelo-mcp skills: the library no longer has %s; skills are served without a cache hint (ttlMs)", ", ".join(missing)
        )
        return None
    return SkillsCacheExtension()


class _DropLibraryRecords(logging.Filter):
    """Drops every record of the library's skills loggers while attached: they can quote file content (the `name` field, a
    path), and this module logs its own fixed text for every case that matters."""

    def filter(self, record: logging.LogRecord) -> bool:
        return False


@contextlib.contextmanager
def _quiet_library():
    """For the duration: no record of a `fastmcp.skills*` logger is emitted. Removed again afterwards, also on an exception."""
    names = {"fastmcp.skills"} | {n for n in list(logging.Logger.manager.loggerDict) if n.startswith("fastmcp.skills")}
    loggers = [logging.getLogger(n) for n in sorted(names)]
    drop = _DropLibraryRecords()
    for lg in loggers:
        lg.addFilter(drop)
    try:
        yield
    finally:
        for lg in loggers:
            lg.removeFilter(drop)


def build_skills_serving(public_dir: Path, site_dir: str | Path | None) -> SkillsServing:
    """Check the skill folders and build what to mount. Never raises: a problem leaves a skill out, or, when nothing can be
    built, the whole set (one error line), and the server starts either way.

    public_dir: the folder shipped with the code. site_dir: the operator's folder (None or "" turns it off); a folder that
    does not exist is fine (one info line)."""
    try:
        with _quiet_library():
            return _build(public_dir, site_dir)
    except Exception as exc:
        logger.error("gorelo-mcp skills: no skills are served, the skills could not be built (%s)", type(exc).__name__)
        return NO_SKILLS


def _build(public_dir: Path, site_dir: str | Path | None) -> SkillsServing:
    roots: list[Path] = []
    if site_dir not in (None, ""):
        site = Path(site_dir)
        if site.is_dir():
            roots.append(site)
        else:
            logger.info("gorelo-mcp skills: site folder %s is absent; serving the public skills only", site)
    roots.append(Path(public_dir))
    kept, _dropped = _fit_limits(_collect(roots))
    if not kept:
        return NO_SKILLS
    provider = _build_provider(kept)
    catalog = getattr(provider, "_static", None)
    if catalog is not None and sorted(catalog) != sorted(c.name for c in kept):
        logger.error("gorelo-mcp skills: no skills are served, what the library found is not what was checked")
        return NO_SKILLS
    return SkillsServing(provider=provider, names=tuple(c.name for c in kept), extension=extension_or_none())

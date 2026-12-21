"""The README keeps every change: one "What's new in X" section per version, none dropped, none shortened.

The README is the owner's record of what each release changed (2.0.0 instruction: keep all the changes on the readme). These
tests fail when a later release leaves a version out, leaves the current section thin, or rewrites an earlier section.
"""

import hashlib
import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
CHANGELOG = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
FIRST_VERSION = (1, 7, 0)


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _readme_sections() -> dict[str, str]:
    """Version -> the text of its "What's new" section (heading excluded, stripped); keys in README order."""
    found: dict[str, str] = {}
    parts = re.split(r"^## ", README, flags=re.MULTILINE)
    for part in parts[1:]:
        heading, _, body = part.partition("\n")
        match = re.fullmatch(r"What's new in (\d+(?:\.\d+)+)", heading.strip())
        if match:
            found[match.group(1)] = body.strip()
    return found


def _current_version() -> str:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def test_every_changelog_version_has_a_readme_section_in_order() -> None:
    wanted = [
        version
        for version in re.findall(r"^## (\d+(?:\.\d+)+) \(", CHANGELOG, flags=re.MULTILINE)
        if FIRST_VERSION <= _key(version) <= _key(_current_version())
    ]
    assert wanted, "CHANGELOG.md lists no version from 1.7.0 up to the current one"
    sections = _readme_sections()
    assert list(sections) == wanted, "README.md must have a What's new section for every version, newest first, in CHANGELOG order"
    for version, body in sections.items():
        assert len(body) > 200, f"What's new in {version} is empty or a stub"
    assert "[CHANGELOG.md](CHANGELOG.md)" in README.split("## What it does not do")[0], "the What's new part must point to the changelog"


# Added in 2.0.0: the tools that were not in 1.7.5.1. A later release changes this list together with its README section.
NEW_TOOLS_2_0_0 = ("close_out_ticket", "list_tickets_without_time", "client_device_report")
SKILLS_2_0_0 = (
    "gorelo-writes",
    "gorelo-time-entry",
    "gorelo-close-out-ticket",
    "gorelo-weekly-time-check",
    "gorelo-device-health-review",
)
# Each row: the change a user or operator can notice, and a phrase that the 2.0.0 section must hold for it.
REQUIRED_PHRASES_2_0_0 = (
    ("framework fastmcp", "`fastmcp` 4.2.10"),
    ("framework mcp", "`mcp` 2.4.0"),
    ("new revision", "2026-07-28"),
    ("old revision", "2025-11-25"),
    ("update step", "uv sync --frozen"),
    ("refuses to start", "refuses to start"),
    ("rollback keeps sessions", "rollback keeps your sessions"),
    ("skills folder setting", "GORELO_SKILLS_DIR"),
    ("skills default path", "/etc/gorelo-mcp/skills"),
    ("site skill overrides", "replaces it"),
    ("symbolic link", "symbolic link"),
    ("hard link", "hard link"),
    ("hidden file", "hidden file"),
    ("ready line", "skills=N"),
    ("health_check", "health_check"),
    ("a day to list skills", "up to a day"),
    ("close_out_ticket private note", "always Private"),
    ("close_out_ticket repeat", "refuses a repeat"),
    ("close_out_ticket back to New", "a move back to New"),
    ("close_out_ticket firewall", "web firewall"),
    ("close_out_ticket never again", "must not be called again"),
    ("void entries count", "even a void one"),
    ("pending updates on request", "only when you ask for them"),
    ("get_ticket comments", "include_comments"),
    ("get_ticket limit", "comments_limit"),
    ("search_agents", "only `client_ids` or `query`"),
    ("list_time_entries display numbers", "display numbers in `ticket_ids`"),
    ("ten non-GUID references", "at most 10"),
    ("single id rename", "single `x_id`"),
    ("nearest name", "nearest name"),
    ("write never renamed", "never renamed by the general rule"),
    ("clock tolerance", "5 minutes ahead"),
    ("idempotency exact times", "sends times exactly as given"),
    ("unconfirmed create", "the exact values to repeat"),
    ("number cache", "remembered for 24 hours"),
    ("document edit diagnosis", "whitespace or HTML entities"),
    ("nothing fuzzy", "nothing fuzzy is ever written"),
    ("service line advice", "says what to pass"),
    ("auto service line", "`auto_service_line`"),
    ("tool count", "169 tools"),
    ("default toolsets", "106"),
    ("with gated tools", "120"),
    ("api description", "2026-12-20 (173 operations)"),
    ("alert id", "`POST /v1/alerts` answers with the new alert's id"),
    ("api keys", "API keys can be limited to IP addresses or ranges"),
    ("contacts without email", "`create_contact` is unchanged and still asks for `primary_email`"),
    ("watcher", "When the watcher reports an API change"),
)


def test_current_section_names_what_changed() -> None:
    assert _current_version() == "2.0.0", "move NEW_TOOLS_*, SKILLS_* and REQUIRED_PHRASES_* with the new release section"
    body = _readme_sections()["2.0.0"]
    for tool in NEW_TOOLS_2_0_0:
        assert f"`{tool}`" in body, f"What's new in 2.0.0 does not name the new tool {tool}"
        assert f"async def {tool}(" in "".join(path.read_text(encoding="utf-8") for path in (REPO_ROOT / "tools").glob("*.py")), tool
    for skill in SKILLS_2_0_0:
        assert f"`{skill}`" in body, f"What's new in 2.0.0 does not name the skill {skill}"
        assert (REPO_ROOT / "skills" / skill / "SKILL.md").is_file(), skill
    served = sorted(path.name for path in (REPO_ROOT / "skills").iterdir() if path.is_dir())
    assert served == sorted(SKILLS_2_0_0), "a skill folder was added or removed: name it in the README section"
    for label, phrase in REQUIRED_PHRASES_2_0_0:
        assert phrase in body, f"What's new in 2.0.0 lost its words for: {label} ({phrase!r})"


# sha256 of the text of each earlier section (heading excluded, stripped). A deliberate correction of an earlier section moves
# its pin in the same change; a release that drops or shortens a section without meaning to fails here.
EARLIER_SECTION_SHA256 = {
    "1.7.5.1": "fc357f9d8e643c8a47b2bab3ef02d3b9bbe06d0bf8a70d6e02f2ab1f9addb41f",
    "1.7.5": "53a84b41e2765c989cee3dc1b07c5e7d591ba519c073642cff8130f6e90b1be3",
    "1.7.4": "cf048e7b4f52784c62483d86ab7b10e6c83c592264968f7611b59c84d2d72e6a",
    "1.7.3": "2cb99a943eecd817f701eee9b873174e89d3e8e9c15505cebea6becf1356af44",
    "1.7.2": "c93f9b8f700a49bfa19895277fb6bbcfc7c1d8fc24c7dd50aac6352ee8a6bec3",
    # sha256 pins of the oldest sections, continued
    "1.7.1": "f7d194e7319347064406a7002c8bbcd1eda866a4de446f590838a82798d63976",
    "1.7.0": "df73a323a5c4f80ee0d491f747a89fce4c75d58e45c9fdd7889784166abfabd2",
}


def test_earlier_sections_are_unchanged() -> None:
    sections = _readme_sections()
    for version, pinned in EARLIER_SECTION_SHA256.items():
        digest = hashlib.sha256(sections[version].encode("utf-8")).hexdigest()
        assert digest == pinned, f"the What's new section of {version} changed; if on purpose, move its pin in this test"

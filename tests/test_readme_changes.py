"""The README keeps every change: one "What's new in X" section per version, none dropped, none shortened.

The README is the record of what each release changed. These tests fail when a later release leaves a version out, leaves the
current section thin, or rewrites an earlier section.
"""

import hashlib
import inspect
import re
import tomllib
from pathlib import Path

import tools  # noqa: F401  (registers every tool)
from tools._common import REGISTRY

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
    ("tool list changes", "tool list changes"),
    ("api callers pin the list", "pin the tool list or start a new conversation"),
    ("install step", "step 9.1"),
    ("single id from a chat", "works from a Claude chat"),
    ("text read as a number", "text that is exactly one whole number"),
    ("other text is refused", "gets one plain message that shows the list form"),
    ("declared name stays strict", "stays strict"),
    ("write converts nothing", "A write tool converts nothing"),
    ("plain wrong type message", "Call again with 'related_items' and a JSON list."),
    ("did you mean, other record", "never points to another kind of record"),
    ("did you mean, opposite action", "never to the opposite action"),
    ("replace warning", "whether the list replaces the stored list"),
    ("claude's own edit shape", "there is no replace all"),
    ("seventeen tools", "Seventeen tools"),
    ("one lock per record", "one lock per record"),
    ("second call waits", "a second call on the same record waits for the first"),
    ("lost change", "can no longer lose a change"),
    ("close-out twice", "log a close-out twice"),
    ("wait limit", "waits at most 120 seconds"),
    ("waiters stop after an unconfirmed write", "ended with a write that Gorelo did not confirm, or was cancelled"),
    ("lock covers one process", "covers this one server process"),
    ("not the Gorelo app", "a change made in the Gorelo app"),
    ("lists sent complete", "is still replaced as sent"),
    ("billable status required", "needs `billable_status_id`"),
    ("refused before a write", "refused before anything is written"),
    ("closing date kept on a closed ticket", "keeps the closing date"),
    ("role and work type defaults", "the ticket's own, else the user's, else the provider's first"),
    ("counts first", "come before the rows"),
    ("rows last", "the rows are the last key"),
    ("offline_recent", "`offline_recent`"),
    ("not healthy", "is not counted in `healthy_count`"),
    ("alerts note", "starts its answer with a note"),
    ("reopened ticket was left out", "Open tickets that were closed once"),
    ("reopened ticket is found by status", "drops nothing by close time"),
    ("close time check with a status id", "With a status id, with a Closed status"),
    ("unknown os and healthy_count", "an unknown operating system alone does not keep a device out"),
    ("hint never offers the other end", "never offers the other end of a date range"),
    ("remove names by record", "compared by the record they name"),
    ("approvers are listed", "`get_ticket_approval` lists them"),
    ("cc contacts in the short view", "`CcContactIds`"),
    ("corrected tool texts", "Corrected tool texts"),
    ("summary view", "`view=summary` is best for long lists"),
    ("comment on the invoice", "can show on the invoice"),
    ("open entry on a closed ticket", "can still be changed"),
    ("close-out skill", "carries out a complete close-out request"),
    ("no client email", "no client email unless the user asked for one"),
    ("one question", "asks one question only"),
    ("weekly check week", "Monday to now"),
    ("export_invoice_pdf is no read", "`export_invoice_pdf`"),
    ("state of a failing check", "`state`"),
    ("ticketed alerts", '"ticketed"'),
    ("offline days", "14 days for `offline_days`"),
)
# the seventeen tools that hold the record lock (tools/_locks.py): the section names each one, and exactly these call record_lock
LOCKED_TOOLS_2_0_0 = (
    "update_document", "restore_document_version", "update_contract", "update_item", "update_client", "update_client_location",
    "update_invoice", "approve_invoice", "delete_invoice", "update_ticket_comment", "update_project_comment", "update_task_comment",
    "update_ticket", "close_out_ticket", "update_uptime_check", "update_contact", "update_contact_tag",
)
# the tools that existed in 1.7.5.1 and whose text in the tool list changed: the section names each one in its "Corrected tool texts"
# bullet (close_out_ticket and client_device_report are new tools, so their texts are not "corrected" and are named under New tools)
CHANGED_TEXT_TOOLS_2_0_0 = (
    "create_invoice", "create_ticket_comment", "list_ticket_conversations", "create_custom_asset", "update_custom_asset",
    "list_uptime_checks", "create_time_entry", "update_time_entry", "list_tickets", "search_tickets",
    "get_ticket", "list_time_entries", "search_agents", "create_ticket", "health_check",
)
REQUIRED_PHRASES_2_0_0 += tuple((f"locked tool {tool}", f"`{tool}`") for tool in LOCKED_TOOLS_2_0_0)


def test_current_section_names_what_changed() -> None:
    assert _current_version() == "2.0.0", "move NEW_TOOLS_*, SKILLS_* and REQUIRED_PHRASES_* with the new release section"
    body = _readme_sections()["2.0.0"]
    sources = "".join(path.read_text(encoding="utf-8") for path in (REPO_ROOT / "tools").glob("*.py"))
    for tool in NEW_TOOLS_2_0_0:
        assert f"`{tool}`" in body, f"What's new in 2.0.0 does not name the new tool {tool}"
        assert f"async def {tool}(" in sources, tool
    for skill in SKILLS_2_0_0:
        assert f"`{skill}`" in body, f"What's new in 2.0.0 does not name the skill {skill}"
        assert (REPO_ROOT / "skills" / skill / "SKILL.md").is_file(), skill
    served = sorted(path.name for path in (REPO_ROOT / "skills").iterdir() if path.is_dir())
    assert served == sorted(SKILLS_2_0_0), "a skill folder was added or removed: name it in the README section"
    for label, phrase in REQUIRED_PHRASES_2_0_0:
        assert phrase in body, f"What's new in 2.0.0 lost its words for: {label} ({phrase!r})"
    specs = {spec.name: spec for spec in REGISTRY.specs}
    for tool in LOCKED_TOOLS_2_0_0:
        assert "record_lock(" in inspect.getsource(specs[tool].fn), f"{tool} is named as locked in the README but does not call record_lock"
    locking = {name for name, spec in specs.items() if "record_lock(" in inspect.getsource(spec.fn)}
    assert locking == set(LOCKED_TOOLS_2_0_0), f"the tools that take the record lock and the README differ: {sorted(locking ^ set(LOCKED_TOOLS_2_0_0))}"
    texts = body.split("**Corrected tool texts.**", 1)[1].split("\n", 1)[0]
    for tool in CHANGED_TEXT_TOOLS_2_0_0:
        assert tool in specs, tool
        assert f"`{tool}`" in texts, f"the Corrected tool texts bullet does not name {tool}"


# sha256 of the text of each earlier section (heading excluded, stripped). A deliberate correction of an earlier section moves
# its pin in the same change; a release that drops or shortens a section without meaning to fails here.
EARLIER_SECTION_SHA256 = {
    # sha256 pins of the newest earlier sections (each long hex value below is a digest, not a secret):
    "1.7.5.1": "fc357f9d8e643c8a47b2bab3ef02d3b9bbe06d0bf8a70d6e02f2ab1f9addb41f",
    "1.7.5": "53a84b41e2765c989cee3dc1b07c5e7d591ba519c073642cff8130f6e90b1be3",
    # sha256 pins, continued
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

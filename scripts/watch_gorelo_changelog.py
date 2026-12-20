"""Watch Gorelo for API changes and post ONE Gorelo alert per new change.

Background: on 2026-07-24 Gorelo converted most collection endpoints to a cursor-paginated envelope. It
was a breaking change, announced as a changelog post; status.gorelo.io does not list the Public API as a component. A list tool could
silently return only the first page of records. This script closes that gap. gorelo-changelog-watch.timer runs it daily (deploy/gorelo-changelog-watch.service).

Two checks run on every invocation:

1. Changelog. Polls the changelog JSON, remembers which entries it has seen and flags the new ones. A new
   entry whose text looks API-related (API_PATTERN) is an API change; any other new entry is only news.
2. Spec. Fetches the live OpenAPI spec, computes its contract hash exactly like scripts/spec_snapshot.py
   (spec_snapshot.contract_sha256: the sha256 of the spec without descriptions, summaries and examples)
   and compares it with contract_sha256 in spec/spec_index.json. A different hash is an API change: the
   new spec and a spec_diff report are saved under .state/.

The spec_diff report of an API change has three parts after the hashes. First the shape diff of the live spec against the
spec index (operations, parameters, bodies, schemas). Then "Description changes": every description and summary text that
changed on an operation, parameter, response, body or schema property present in both specs. Those texts state behavior (who
is emailed, which rules a header follows), yet the contract hash ignores them on purpose and the index keeps none, so this part
needs the RAW spec the index was built from. The watcher reads it from backups/swagger-latest.json under the app directory (a
symbolic link to backups/swagger-<UTC>.json; read only, never written) and uses it only when it exists, parses as a raw spec (an
object with `paths`) and has the sha256 that spec/spec_index.json records for its raw spec, so the file provably is the
baseline. When it cannot be used, the section is one plain line with the reason and how to compare by hand, the alert text says
"descriptions not compared", and nothing else changes: the alert goes out in every case, and so does the shape diff, whatever
fails in the description step. Last, "Not represented in the index" lists the warnings of the index builder for the live spec (a
part of it that the index cannot record, such as a cookie parameter), or says "None.". A change of descriptions alone leaves
the contract hash equal, so it raises no alert and no report: the texts are listed when a contract change is reported.

Every API change gets ONE alert through the Gorelo API (POST /v1/alerts) against the alert client of site.local.toml ([watcher] alert_client_id,
the only key of that file the watcher reads; the file is /opt/gorelo-mcp/app/site.local.toml, root:gorelo-mcp 0640),
Resource "gorelo-mcp", Severity 2, with a short summary and the path of its report. The key comes from
GORELO_API_KEY in the environment (the systemd unit loads /etc/gorelo-mcp/watcher.env) and is sent as
X-API-Key to the alert request only: the changelog fetch never carries it.
The alert goes to GORELO_BASE_URL (the same variable the server reads, here from watcher.env; optional, unset means the US host
https://api.usw.gorelo.io/v1; https and a host under gorelo.io only, or the run exits 3 before any request). The spec check
reads the US host (SPEC_URL).

Exit codes (a systemd timer or cron acts on them; the unit treats 0 and 2 as success):
    0  nothing new
    1  new API change (the alert was posted; if it could not be, stderr says so and the change stays
       pending, so the next run tries again)
    2  new changelog entries, none API-related
    3  a fetch, parse, state or configuration failure, and no new API change
A new API change wins over a failure (the failure is still printed), and a failure wins over plain news.

Everything this script remembers or writes lives under .state/ (gitignored; the unit's only writable path):
    .state/changelog-seen.json            {"seen": [...entry keys...], "last_checked": "..."}
    .state/alerts-sent.json               {"alerts": {"<key>": {...}}}: what was alerted, so the same change
                                          never alerts twice. Keys: "changelog:<entry key>", "spec:<contract hash>"
    .state/spec/swagger-<hash16>.json     the live spec whose contract hash differed from the baseline
    .state/reports/spec-diff-<hash16>.md  the spec_diff report for it (shape diff, description changes, index warnings)
    .state/reports/changelog-<slug>-<hash8>.md   one report per API-related changelog entry

The first run with no state records a baseline of the current feed and reports nothing, so it cannot spam
anybody with every historical entry. A changelog entry that looks API-related but could not be alerted is
not marked as seen, so it is found again (and its alert retried) by the next run.

Usage:
    runuser -u gorelo-mcp -- /opt/gorelo-mcp/app/.venv/bin/python scripts/watch_gorelo_changelog.py [--quiet] [--reset]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import traceback
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import spec_diff  # noqa: E402
import site_config  # noqa: E402
import spec_snapshot  # noqa: E402

sys.path.insert(1, str(Path(__file__).resolve().parent.parent))  # settings.py, the one parser of GORELO_BASE_URL, is at the repo root
from settings import DEFAULT_BASE_URL, SettingsError, parse_base_url  # noqa: E402

FEED = "https://feedback.gorelo.io/api/v1/changelog"
CHANGELOG_PAGE = "https://feedback.gorelo.io/changelog"
SPEC_URL = spec_snapshot.DEFAULT_SOURCE
ALERT_PATH = "/alerts"
ALERT_URL = DEFAULT_BASE_URL + ALERT_PATH  # the US default; the run uses alert_url(env)
API_KEY_ENV = "GORELO_API_KEY"
BASE_URL_ENV = "GORELO_BASE_URL"
ALERT_RESOURCE = "gorelo-mcp"
ALERT_SEVERITY = 2
TIMEOUT = 30.0
MAX_SEEN = 500
SUMMARY_LIMIT = 200  # the one-line summary of a spec change in the alert text; it is made of numbers, so the cut takes nothing real
MAX_INDEX_WARNINGS = 50  # index warnings a report lists; the rest are named in one line and left to scripts/spec_snapshot.py

APP_DIR = Path(__file__).resolve().parent.parent

EXIT_NOTHING_NEW = 0
EXIT_API_CHANGE = 1
EXIT_NEWS_ONLY = 2
EXIT_FAILURE = 3

# An entry matching any of these is worth waking up for. Deliberately broad: a false positive costs you
# 30 seconds of reading, a false negative means silently wrong data. Plurals and
# variants count (the first version missed "APIs" and "endpoints"): api(s), endpoint(s), webhook(s),
# enum(s), schema(s), payload(s), cursor(s), paginat*, query parameter(s), rate limit(s)/limiting,
# breaking, deprecat*, renam*, removed, plus swagger, openapi, v1 and v2.
API_PATTERN = re.compile(
    r"""\b(?:
        apis? | endpoints? | webhooks? | enums? | schemas? | payloads? | cursors? | swagger | openapi | v1 | v2
      | paginat\w* | deprecat\w* | renam\w*
      | query[\s_-]+param(?:eter)?s?
      | rate[\s_-]*limit\w*
      | breaking | removed
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)

_TEXT_FIELDS = ("title", "content", "body", "summary", "markdown")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class WatchError(Exception):
    """A failure the operator can act on: state, baseline or configuration."""


# Failures that mean "could not complete this check" (exit 3). Anything else is a bug and reaches main().
CHECK_ERRORS = (httpx.HTTPError, ValueError, OSError, WatchError, spec_snapshot.SnapshotError)


# --------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------


def clean(value: Any, limit: int) -> str:
    """One line of printable text from a third-party string: whitespace collapsed, control and format
    characters dropped, cut to `limit` characters (ending in "...")."""
    text = " ".join(str(value).split())
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf"))
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


def clean_block(value: Any, limit: int) -> str:
    """Like clean() but keeps the line structure (for the text inside a report)."""
    lines = [
        "".join(ch for ch in line.replace("\t", " ") if unicodedata.category(ch) not in ("Cc", "Cf")).rstrip()
        for line in str(value).splitlines()
    ]
    text = "\n".join(lines).strip()
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


# --------------------------------------------------------------------------
# Changelog entries
# --------------------------------------------------------------------------


def text_of(entry: dict) -> str:
    return " ".join(str(entry[k]) for k in _TEXT_FIELDS if entry.get(k) not in (None, ""))


def api_terms(entry: dict) -> list[str]:
    """The distinct API-related words found in an entry, lower case, in order of appearance. Empty means
    the entry does not look API-related."""
    found: list[str] = []
    for match in API_PATTERN.finditer(text_of(entry)):
        term = " ".join(match.group(0).lower().split())
        if term not in found:
            found.append(term)
    return found


def is_api_related(entry: dict) -> bool:
    return bool(API_PATTERN.search(text_of(entry)))


def entry_key(entry: dict) -> str:
    for k in ("id", "_id", "slug", "uuid"):
        if entry.get(k):
            return str(entry[k])
    return f"{entry.get('title', '')}|{entry.get('createdAt', entry.get('date', ''))}"


def entry_title(entry: dict) -> str:
    return clean(entry.get("title") or "<untitled>", 110)


def entry_date(entry: dict) -> str:
    return str(entry.get("createdAt") or entry.get("date") or "")[:10]


def fetch_entries(http: httpx.Client) -> list[dict]:
    r = http.get(FEED, params={"limit": 25, "page": 1})
    r.raise_for_status()
    data = r.json()
    # The API has wrapped its list under different keys over time; accept any.
    entries: Any = None
    for key in ("results", "data", "items", "changelogs", "entries"):
        v = data.get(key) if isinstance(data, dict) else None
        if isinstance(v, list):
            entries = v
            break
    if entries is None and isinstance(data, list):
        entries = data
    if entries is None:
        shape = sorted(data)[:8] if isinstance(data, dict) else type(data).__name__
        raise ValueError(f"unrecognised changelog payload shape: {shape}")
    if not entries:
        raise ValueError("the changelog feed returned no entries")  # an empty feed is an outage, not news
    if not all(isinstance(e, dict) for e in entries):
        raise ValueError("the changelog feed holds an entry that is not a JSON object")
    return entries


# --------------------------------------------------------------------------
# State under .state/
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Paths:
    """Where the watcher reads its baseline and keeps its state. Tests build one around a temp dir."""

    app_dir: Path
    index_path: Path

    @classmethod
    def default(cls) -> Paths:
        return cls(app_dir=APP_DIR, index_path=APP_DIR / "spec" / "spec_index.json")

    @property
    def raw_baseline_path(self) -> Path:
        """backups/swagger-latest.json under the app directory: a symbolic link to the dated raw spec that the index was built
        from. The watcher only reads it (the unit may write under .state/ alone)."""
        return self.app_dir / "backups" / spec_snapshot.LATEST_LINK_NAME

    @property
    def state_dir(self) -> Path:
        return self.app_dir / ".state"

    @property
    def seen_file(self) -> Path:
        return self.state_dir / "changelog-seen.json"

    @property
    def alerts_file(self) -> Path:
        return self.state_dir / "alerts-sent.json"

    @property
    def spec_dir(self) -> Path:
        return self.state_dir / "spec"

    @property
    def reports_dir(self) -> Path:
        return self.state_dir / "reports"


def write_atomic(paths: Paths, target: Path, data: bytes) -> None:
    """Write `data` to `target` (tmp file, then rename: a crash cannot leave half a file). Refuses any
    target outside .state/, the only place the systemd unit may write."""
    root = paths.state_dir.resolve()
    if root not in target.resolve().parents:
        raise WatchError(f"refusing to write outside {root}: {target}")
    if target.is_symlink():
        raise WatchError(f"refusing to replace a symbolic link: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    # A unique name made with O_EXCL and O_NOFOLLOW (mkstemp), never a fixed "<name>.tmp": a planted symlink of that name
    # would otherwise be written through, outside .state/.
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(tmp, 0o666 & ~umask)  # mkstemp makes 0600; the file keeps the mode a plain write would have given it
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def write_json(paths: Paths, target: Path, obj: Any) -> None:
    write_atomic(paths, target, (json.dumps(obj, indent=2) + "\n").encode("utf-8"))


def read_state(path: Path) -> dict | None:
    """The JSON object in a state file; None if the file does not exist. A file that exists but cannot be
    read as an object is an error, not an empty state: silently starting over would hide new entries or
    repeat alerts."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WatchError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise WatchError(f"{path} is not valid JSON ({exc}); fix it or delete it") from exc
    if not isinstance(data, dict):
        raise WatchError(f"{path} must hold a JSON object; fix it or delete it")
    return data


def load_seen(paths: Paths) -> list[str]:
    """The entry keys seen so far, oldest first. Empty when there is no state yet (the first run)."""
    data = read_state(paths.seen_file)
    seen = [] if data is None else data.get("seen", [])
    if not isinstance(seen, list) or not all(isinstance(k, str) for k in seen):
        raise WatchError(f"{paths.seen_file} has no valid 'seen' list; fix it or delete it (deleting re-baselines)")
    return seen


def load_alerts(paths: Paths) -> dict[str, Any]:
    """What was alerted, by dedupe key. Empty when nothing was alerted yet."""
    data = read_state(paths.alerts_file)
    alerts = {} if data is None else data.get("alerts", {})
    if not isinstance(alerts, dict):
        raise WatchError(f"{paths.alerts_file} has no valid 'alerts' object; fix it or delete it")
    return alerts


# --------------------------------------------------------------------------
# Spec check
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SpecDrift:
    live_hash: str
    baseline_hash: str
    saved: Path
    report: Path
    summary: str


def load_baseline_hash(index_path: Path) -> str:
    """contract_sha256 of the committed spec index: the contract this code was built against."""
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise WatchError(f"cannot read the spec baseline {index_path}: {exc}") from exc
    except ValueError as exc:
        raise WatchError(f"the spec baseline {index_path} is not valid JSON: {exc}") from exc
    value = index.get("contract_sha256") if isinstance(index, dict) else None
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise WatchError(
            f"the spec baseline {index_path} has no valid contract_sha256; regenerate it with scripts/spec_snapshot.py"
        )
    return value


def fetch_spec(http: httpx.Client) -> tuple[bytes, dict[str, Any]]:
    """The live spec: its raw bytes and the parsed document. No credentials: the spec is public."""
    r = http.get(SPEC_URL, headers={"Accept": "application/json", "User-Agent": spec_snapshot.USER_AGENT})
    r.raise_for_status()
    return r.content, spec_snapshot.parse_spec(r.content)


@dataclass(frozen=True)
class DescriptionOutcome:
    """What the description step of a drift report produced: `found` (the changed texts) and `source` (the raw baseline file they
    were compared against), or `why_not` (the one-line reason nothing was compared)."""

    found: spec_diff.DescriptionChanges | None = None
    source: Path | None = None
    why_not: str = ""


def load_raw_baseline(paths: Paths, index: Any) -> tuple[dict[str, Any], Path]:
    """(the raw spec the index was built from, the file it was read from). Only a file that provably is that spec comes back:
    backups/swagger-latest.json under the app directory must exist, parse as a raw spec (a JSON object with `paths`) and have the
    sha256 that the index records for the raw spec it was built from. Anything else raises WatchError, whose text is the one-line
    reason. Read only: the bytes that were hashed are the bytes that were parsed."""
    path = paths.raw_baseline_path
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise WatchError(f"there is no raw baseline at `{path}`") from None
    except OSError as exc:
        raise WatchError(f"the raw baseline `{path}` cannot be read ({exc.strerror or type(exc).__name__})") from exc
    try:
        document = json.loads(data)
    except ValueError as exc:
        raise WatchError(f"the raw baseline `{path}` is not valid JSON ({clean(exc, 120)})") from exc
    if not isinstance(document, dict) or not isinstance(document.get("paths"), dict):
        raise WatchError(f"the raw baseline `{path}` is not a raw OpenAPI spec (it has no `paths` object; a spec index is not one)")
    recorded = index.get("sha256") if isinstance(index, dict) else None
    if not isinstance(recorded, str) or not _SHA256.fullmatch(recorded):
        raise WatchError(
            "spec/spec_index.json records no valid sha256 of its raw spec, so the raw baseline cannot be proved to be the spec "
            "it was built from"
        )
    actual = hashlib.sha256(data).hexdigest()
    if actual != recorded:
        raise WatchError(
            f"the raw baseline `{path}` (sha256 {actual[:12]}) is not the spec that spec/spec_index.json was built from "
            f"(sha256 {recorded[:12]})"
        )
    return document, path.resolve()


def compare_descriptions(paths: Paths, index: Any, spec: dict[str, Any]) -> DescriptionOutcome:
    """The description step of a drift report: the description and summary texts that changed between the raw baseline and the
    live spec. It never raises. A baseline that cannot be used (load_raw_baseline) and any other failure become the reason the
    report prints, because the shape diff and the alert must go out whatever happens here."""
    try:
        baseline, source = load_raw_baseline(paths, index)
        return DescriptionOutcome(found=spec_diff.diff_descriptions(baseline, spec), source=source)
    except WatchError as exc:
        return DescriptionOutcome(why_not=str(exc))
    except Exception as exc:  # noqa: BLE001 - the description step must never cost the shape diff or the alert
        return DescriptionOutcome(why_not=f"the description comparison failed ({type(exc).__name__}: {clean(exc, 200)})")


def not_compared_section(why: str, saved: Path, index: Any) -> str:
    """The "Description changes" section of a report whose descriptions were not compared: one plain line with the reason and how
    to compare by hand (spec_diff.py lists the texts when both of its inputs are raw specs)."""
    recorded = index.get("sha256") if isinstance(index, dict) else None
    if isinstance(recorded, str) and _SHA256.fullmatch(recorded):
        old = (
            f"the raw spec that spec/spec_index.json was built from (sha256 {recorded}; find it with "
            "`sha256sum backups/swagger-*.json`)"
        )
    else:
        old = "the raw backups/swagger-<UTC>.json that spec/spec_index.json was built from"
    return (
        "\n## Description changes\n\n"
        f"Not compared: {clean(why, 400)}. To compare by hand, run `python scripts/spec_diff.py OLD {saved}`, where OLD is {old}.\n"
    )


def index_warnings_section(warnings: list[str], saved: Path) -> str:
    """The "Not represented in the index" section: the warnings of the index builder for the live spec (a part of it that the
    index cannot record), or None. A hostile or odd name in a warning stays on its one line (clean); at most MAX_INDEX_WARNINGS
    are listed."""
    lines = ["", "## Not represented in the index", ""]
    if not warnings:
        lines.append("None.")
        return "\n".join(lines) + "\n"
    lines += [
        "The index builder (scripts/spec_snapshot.py) could not represent these parts of the live spec in full. A change to them "
        "moves the contract hash but is not listed one by one in the diff above:",
        "",
    ]
    lines += [f"- {clean(warning, 300)}" for warning in warnings[:MAX_INDEX_WARNINGS]]
    left = len(warnings) - MAX_INDEX_WARNINGS
    if left > 0:
        lines.append(
            f"- ... and {left} more. List them all with `python scripts/spec_snapshot.py --source {saved} --no-save-raw "
            "--index /tmp/live-index.json` (it prints them to stderr)."
        )
    return "\n".join(lines) + "\n"


def diff_summary(result: Any, descriptions: spec_diff.DescriptionChanges | None = None) -> str:
    """The one line of the alert text: what differs in the shape, then how many description texts changed, or that they were not
    compared (`descriptions` is None). Never longer than SUMMARY_LIMIT characters."""
    if not result.recorded_differences:
        shape = "No operation or schema that the spec index records differs: something outside the index changed."
    else:
        shape = (
            f"Operations: {len(result.ops_added)} added, {len(result.ops_removed)} removed, "
            f"{len(result.ops_changed)} changed. Schemas: {len(result.schemas_added)} added, "
            f"{len(result.schemas_removed)} removed, {len(result.schemas_changed)} changed."
        )
    if descriptions is not None and descriptions.available:
        tail = f"Descriptions: {len(descriptions.changes)} changed."
    else:
        tail = "Note: descriptions not compared (see the report)."
    return clean(f"{shape} {tail}", SUMMARY_LIMIT)


def spec_report(
    paths: Paths, raw: bytes, spec: dict[str, Any], live: str, baseline: str, saved: Path, detected: datetime
) -> tuple[str, str]:
    """(report text, one-line summary). The report is the scripts/spec_diff.py report of the live spec against the spec index,
    with the description changes when the raw baseline is usable (compare_descriptions) and one line saying why not otherwise,
    then what the index builder could not represent in the live spec. If the diff cannot be built the report says so, because the
    alert must go out even then (the hash already proved a change); a failure of the description step is held apart from it and
    costs the report that section only."""
    source: Path | None = None
    try:
        old = json.loads(paths.index_path.read_text(encoding="utf-8"))
        new, warnings = spec_snapshot.build_index_with_warnings(spec, raw, SPEC_URL)
        result = spec_diff.diff_indexes(old, new)
        step = compare_descriptions(paths, old, spec)
        try:
            body = spec_diff.render_markdown(result, old, new, "spec/spec_index.json", str(saved), descriptions=step.found)
        except Exception as exc:  # noqa: BLE001 - the section of the description changes must not cost the shape diff
            if step.found is None:
                raise  # no description section was asked for, so this is the shape diff failing: the outer guard says so
            step = DescriptionOutcome(
                why_not=f"the description section could not be rendered ({type(exc).__name__}: {clean(exc, 200)})"
            )
            body = spec_diff.render_markdown(result, old, new, "spec/spec_index.json", str(saved))
        if step.found is None:
            body += not_compared_section(step.why_not, saved, old)
        body += index_warnings_section(warnings, saved)
        summary = diff_summary(result, step.found)
        source = step.source
    except Exception as exc:  # noqa: BLE001 - any failure of the diff must not stop the alert
        body = (
            f"spec_diff could not be run ({type(exc).__name__}: {exc}).\n\n"
            f"Run it by hand: python scripts/spec_diff.py spec/spec_index.json {saved}\n"
        )
        summary = "The spec_diff report could not be built; the saved spec can be diffed by hand."
    head = [
        "# Gorelo API contract changed",
        "",
        f"Detected by scripts/watch_gorelo_changelog.py at {detected.isoformat()}.",
        "",
        f"- Live contract sha256: `{live}`",
        f"- Baseline (spec/spec_index.json) contract sha256: `{baseline}`",
        f"- Saved live spec: `{saved}`",
        *(
            [f"- Description texts compared against: `{source}` (the raw spec of spec/spec_index.json: its sha256 equals the index's)"]
            if source is not None
            else []
        ),
        "",
        "Next: follow \"When the watcher reports an API change\" in docs/OPERATIONS.md "
        "(scripts/spec_snapshot.py, scripts/spec_diff.py, then the code).",
        "",
        "---",
        "",
    ]
    return "\n".join(head) + "\n" + body, summary


def check_spec(http: httpx.Client, paths: Paths, detected: datetime) -> tuple[str, SpecDrift | None]:
    """(live contract hash, drift). Drift is None when the live hash equals the baseline; otherwise the new
    spec and its spec_diff report have been saved under .state/."""
    baseline = load_baseline_hash(paths.index_path)
    raw, spec = fetch_spec(http)
    live = spec_snapshot.contract_sha256(spec)
    if live == baseline:
        return live, None
    saved = paths.spec_dir / f"swagger-{live[:16]}.json"
    write_atomic(paths, saved, raw)
    report_text, summary = spec_report(paths, raw, spec, live, baseline, saved, detected)
    report = paths.reports_dir / f"spec-diff-{live[:16]}.md"
    write_atomic(paths, report, report_text.encode("utf-8"))
    return live, SpecDrift(live, baseline, saved, report, summary)


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------


@dataclass
class Change:
    """One API change that needs an alert."""

    key: str  # dedupe key in alerts-sent.json
    label: str  # one line for the console
    name: str  # the alert's Name
    description: str  # the alert's Description
    report: Path
    entry: str | None = None  # the changelog entry key, or None for a spec change
    sent: bool = False
    detail: str = ""  # why the alert was not sent


def changelog_report(entry: dict, terms: list[str], detected: datetime) -> str:
    lines = [
        "# Gorelo changelog entry flagged as API-related",
        "",
        f"- Detected: {detected.isoformat()}",
        f"- Title: {entry_title(entry)}",
        f"- Date: {entry_date(entry) or 'unknown'}",
        f"- Matched: {', '.join(terms)}",
        f"- Entry key: `{clean(entry_key(entry), 200)}`",
        f"- Changelog: {CHANGELOG_PAGE}",
        "",
        "## Entry text",
        "",
    ]
    shown: list[str] = []
    for field in _TEXT_FIELDS[1:]:
        text = clean_block(entry.get(field) or "", 6000)
        if text and text not in shown:
            shown.append(text)
    lines.append("\n\n".join(shown) if shown else "(the entry has no text besides its title)")
    lines += [
        "",
        "## Next",
        "",
        "API changes have appeared in the published spec before they appeared in the changelog; compare the live spec "
        "before relying on the changelog text: follow \"When the watcher reports an API change\" in docs/OPERATIONS.md "
        "(scripts/spec_snapshot.py, then scripts/spec_diff.py).",
    ]
    return "\n".join(lines) + "\n"


def changelog_change(paths: Paths, entry: dict, terms: list[str], detected: datetime) -> Change:
    key = entry_key(entry)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", key).strip("-")[:40] or "entry"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    report = paths.reports_dir / f"changelog-{slug}-{digest}.md"
    write_atomic(paths, report, changelog_report(entry, terms, detected).encode("utf-8"))
    title = entry_title(entry)
    when = entry_date(entry)
    description = "\n".join(
        [
            "A new entry in Gorelo's changelog looks API-related.",
            f"Title: {title}",
            *([f"Date: {when}"] if when else []),
            f"Matched: {', '.join(terms[:6])}",
            f"Report: {report}",
            f"Changelog: {CHANGELOG_PAGE}",
            "Next: compare the live spec (scripts/spec_snapshot.py, scripts/spec_diff.py) before trusting the changelog text.",
        ]
    )
    return Change(
        key=f"changelog:{key}",
        label=f"changelog entry \"{title}\" (matched: {', '.join(terms[:6])})",
        name=f"Gorelo changelog (API): {title}",
        description=description,
        report=report,
        entry=key,
    )


def spec_change(drift: SpecDrift) -> Change:
    description = "\n".join(
        [
            "The live Gorelo OpenAPI contract differs from spec/spec_index.json.",
            f"Live contract sha256: {drift.live_hash}",
            f"spec_index.json contract sha256: {drift.baseline_hash}",
            drift.summary,
            f"Report: {drift.report}",
            f"Saved spec: {drift.saved}",
            "Next: follow \"When the watcher reports an API change\" in docs/OPERATIONS.md.",
        ]
    )
    return Change(
        key=f"spec:{drift.live_hash}",
        label=f"live spec contract {drift.live_hash[:12]} differs from spec/spec_index.json ({drift.baseline_hash[:12]})",
        name=f"Gorelo API spec changed (contract {drift.live_hash[:12]})",
        description=description,
        report=drift.report,
    )


def post_alert(
    http: httpx.Client, api_key: str, alert_client_id: int, name: str, description: str, *, url: str = ALERT_URL
) -> tuple[bool, str]:
    """POST one alert to `url`, the alert endpoint of the region (see alert_url). (True, "") only when Gorelo answers 2xx
    with IsSuccess true and Data either {"Id": <uuid>} (the answer since contract b20ea105cdf6, first seen 2026-12-18) or
    true (the answer before it); otherwise (False, why). Never raises for a network or Gorelo problem, and never
    repeats the request."""
    if not api_key:
        return False, f"{API_KEY_ENV} is not set in the environment"
    body = {
        "ClientId": alert_client_id,
        "Name": name,
        "Resource": ALERT_RESOURCE,
        "Severity": ALERT_SEVERITY,
        "Description": description,
    }
    try:
        # follow_redirects=False: a redirect must never carry the API key to another host
        response = http.post(
            url, json=body, headers={"X-API-Key": api_key, "Accept": "application/json"}, follow_redirects=False
        )
    except httpx.TimeoutException:
        return False, "the alert request timed out (the alert may or may not exist)"
    except httpx.HTTPError as exc:
        return False, f"the alert request failed ({type(exc).__name__})"
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not 200 <= response.status_code < 300:
        where = ""
        if response.status_code == 401:  # the key goes to this host only: name it and the two settings to check
            where = (
                f" from {urlsplit(url).hostname}; check {API_KEY_ENV} (the raw key, no Bearer prefix) and "
                f"{BASE_URL_ENV} in /etc/gorelo-mcp/watcher.env: the host must be the region your Gorelo account is "
                "hosted in (US api.usw.gorelo.io, Australia api.aue.gorelo.io)"
            )
        return False, f"Gorelo answered HTTP {response.status_code}{_notes(payload)}{where}"
    if not (isinstance(payload, dict) and payload.get("IsSuccess") is True and _alert_created(payload.get("Data"))):
        return False, (
            f"Gorelo answered HTTP {response.status_code} but not with IsSuccess true and the new alert's Id "
            f"(or Data true){_notes(payload)}"
        )
    return True, ""


_HYPHENATED_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _alert_created(data: Any) -> bool:
    """Data of a created alert: true (before contract b20ea105cdf6) or an object whose Id is a string that fully matches
    the 8-4-4-4-12 hexadecimal form, in either case (no braces, no urn prefix, no bare hex). Other keys are ignored."""
    if data is True:
        return True
    raw = data.get("Id") if isinstance(data, dict) else None
    return isinstance(raw, str) and _HYPHENATED_UUID.fullmatch(raw) is not None


def _notes(payload: Any) -> str:
    """Gorelo's own explanation (the first Notification messages and the trace id), if the body has any."""
    if not isinstance(payload, dict):
        return ""
    notes = payload.get("Notifications")
    messages = [
        clean(n["Message"], 120) for n in (notes if isinstance(notes, list) else [])[:3]
        if isinstance(n, dict) and n.get("Message")
    ]
    context = payload.get("DataContext")
    trace = context.get("TraceId") if isinstance(context, dict) else None
    parts = []
    if messages:
        parts.append("; ".join(messages))
    if trace:
        parts.append(f"trace {clean(trace, 80)}")
    return f" ({', '.join(parts)})" if parts else ""


def alert_url(env: Mapping[str, str]) -> str:
    """The alert endpoint of the region in `env`: GORELO_BASE_URL (the server's own setting, here read from watcher.env) or
    the US default, plus /alerts. Raises settings.SettingsError for a value the server would refuse: the API key goes to this
    address and to no other, and never to a host outside gorelo.io."""
    return parse_base_url(env.get(BASE_URL_ENV)) + ALERT_PATH


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------


def run(
    *,
    quiet: bool = False,
    reset: bool = False,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    paths: Paths | None = None,
    now: Callable[[], datetime] | None = None,
) -> int:
    """One full check. `env`, `transport`, `paths` and `now` exist for the tests; the CLI uses the real ones."""
    env = os.environ if env is None else env
    paths = paths or Paths.default()
    clock = now or (lambda: datetime.now(timezone.utc))

    def say(text: str) -> None:
        if not quiet:
            print(text)

    try:
        alert_client_id = site_config.watcher_alert_client()  # no site config, no run: the alert client must never be guessed
    except site_config.SiteConfigError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return EXIT_FAILURE

    try:
        url = alert_url(env)  # before any request or file: the key must not go to an address the server would refuse
    except SettingsError as exc:
        print(f"ERROR {exc} (the watcher reads it from its environment, /etc/gorelo-mcp/watcher.env)", file=sys.stderr)
        return EXIT_FAILURE

    try:
        paths.state_dir.mkdir(parents=True, exist_ok=True)
        if not os.access(paths.state_dir, os.W_OK | os.X_OK):
            raise WatchError(f"{paths.state_dir} is not writable (the unit needs ReadWritePaths for it)")
        seen = load_seen(paths)
        alerts = load_alerts(paths)
    except (OSError, WatchError) as exc:
        print(f"ERROR cannot use the watcher state: {exc}", file=sys.stderr)
        return EXIT_FAILURE

    failures: list[str] = []
    entries: list[dict] | None = None
    baseline = False
    new: list[tuple[dict, list[str]]] = []
    live_hash: str | None = None
    drift: SpecDrift | None = None
    changes: list[Change] = []

    with httpx.Client(timeout=TIMEOUT, follow_redirects=True, transport=transport) as http:
        # 1. The changelog.
        try:
            entries = fetch_entries(http)
        except CHECK_ERRORS as exc:
            failures.append(f"fetching Gorelo changelog: {type(exc).__name__}: {exc}")
        else:
            known = set(seen)
            baseline = reset or not seen
            if not baseline:
                # An entry that was alerted before is not new, whatever the seen list says, and an entry
                # listed twice in one feed counts once.
                for e in entries:
                    key = entry_key(e)
                    if key not in known and f"changelog:{key}" not in alerts:
                        known.add(key)
                        new.append((e, api_terms(e)))

        # 2. The spec.
        try:
            live_hash, drift = check_spec(http, paths, clock())
        except CHECK_ERRORS as exc:
            failures.append(f"checking the Gorelo spec: {type(exc).__name__}: {exc}")

        # 3. What needs an alert. A change that was alerted before never does. A failure to write a report
        # is not caught here on purpose: the run crashes (exit 3) before it alerts or remembers anything,
        # so the next run starts over with nothing lost.
        spec_already_reported = False
        for entry, terms in new:
            if terms:
                changes.append(changelog_change(paths, entry, terms, clock()))
        if drift is not None:
            if f"spec:{drift.live_hash}" in alerts:
                spec_already_reported = True
            else:
                changes.append(spec_change(drift))

        # 4. The alerts: one per change, each recorded as soon as Gorelo confirms it.
        api_key = (env.get(API_KEY_ENV) or "").strip()
        for change in changes:
            change.sent, change.detail = post_alert(
                http, api_key, alert_client_id, change.name, change.description, url=url
            )
            if change.sent:
                alerts[change.key] = {"alerted_at": clock().isoformat(), "name": change.name, "report": str(change.report)}
                write_json(paths, paths.alerts_file, {"alerts": alerts})

    # 5. Remember the feed. An API-related entry whose alert failed is held back, so the next run finds it again.
    if entries is not None:
        held_back = {c.entry for c in changes if c.entry is not None and not c.sent}
        recorded = [k for k in dict.fromkeys(entry_key(e) for e in entries) if k not in held_back]
        keep = [] if reset else [k for k in seen if k not in set(recorded)]
        write_json(
            paths,
            paths.seen_file,
            {"seen": (keep + recorded)[-MAX_SEEN:], "last_checked": clock().isoformat()},
        )

    # 6. Say what happened.
    for failure in failures:
        print(f"ERROR {failure}", file=sys.stderr)
    if entries is not None and baseline:
        print(f"baseline recorded: {len(entries)} entries known, nothing reported")
    elif entries is not None and not new:
        say(f"no new changelog entries ({len(entries)} known)")
    if new:
        flagged = sum(1 for _, terms in new if terms)
        print(
            f"{len(new)} NEW Gorelo changelog entr{'y' if len(new) == 1 else 'ies'}"
            f"{f', {flagged} API-RELATED' if flagged else ''}"
        )
        for entry, terms in new:
            print(f"{'  [API]' if terms else '       '} {entry_date(entry)}  {entry_title(entry)}")
    for change in changes:
        print(f"API CHANGE: {change.label}")
        if change.sent:
            print(f"  alert posted to Gorelo (client {alert_client_id}, resource {ALERT_RESOURCE}, severity {ALERT_SEVERITY})")
        else:
            print(
                f"ALERT NOT SENT for {change.label}: {change.detail}; the change stays pending, the next run tries again",
                file=sys.stderr,
            )
        print(f"  report: {change.report}")
    if live_hash is not None and drift is None:
        say(f"spec contract unchanged ({live_hash[:12]})")
    elif spec_already_reported and drift is not None:
        say(f"spec contract {drift.live_hash[:12]} still differs from spec/spec_index.json; already reported, no new alert")
    if changes:
        print()
        print(
            "An API change was found. API changes have appeared in the published spec before they appeared in the "
            "changelog; compare the live spec before relying on the changelog text: follow \"When the watcher reports "
            "an API change\" in docs/OPERATIONS.md (scripts/spec_snapshot.py, then scripts/spec_diff.py)."
        )
        print(f"Changelog: {CHANGELOG_PAGE}")

    if changes:
        return EXIT_API_CHANGE
    if failures:
        return EXIT_FAILURE
    if new:
        return EXIT_NEWS_ONLY
    return EXIT_NOTHING_NEW


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Watch Gorelo's changelog and live OpenAPI spec; post a Gorelo alert for each new API change.",
        epilog="Exit codes: 0 nothing new, 1 new API change, 2 new non-API changelog entries, 3 failure.",
    )
    ap.add_argument("--quiet", action="store_true", help="only print when something is new")
    ap.add_argument(
        "--reset",
        action="store_true",
        help="re-baseline the changelog against the current feed (nothing is reported for it); the spec check still runs",
    )
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run(quiet=args.quiet, reset=args.reset)
    except Exception:  # noqa: BLE001 - a crash must exit 3, never 1 (which means "API change")
        traceback.print_exc()
        print("ERROR the Gorelo watcher crashed (traceback above); this says nothing about the API", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")  # a title with an odd character must not crash the report
    sys.exit(main())

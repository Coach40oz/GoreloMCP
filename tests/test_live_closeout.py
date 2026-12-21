"""The closeout area of the live write matrix (release 2.0.0, --with-closeout): close_out_ticket on a ticket of the test client, run offline.

The REAL tools, the REAL LiveGuard (write mode, require_intents) and the REAL cleanup run in front of Fake150. Only the tests that need a
broken tool on purpose stand in for the tool. Nothing touches the network or the app's .env.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from site_helper import site_config_env  # noqa: F401  (autouse: points GORELO_SITE_CONFIG at invented values)
from test_live_areas_150 import (  # noqa: F401  (fixtures and helpers of the matrix tests)
    Fake150,
    _never_read_the_real_env,
    docstring_lists,
    lines,
    run,
    run_area,
)
from test_live_write_matrix import area_ops, results

from scripts.live import write_matrix
from scripts.live.manifest import Manifest
from scripts.live.smoke import GuardTripped, ToolFailed

pytestmark = pytest.mark.anyio

def listed() -> list[str]:
    return docstring_lists()["closeout"]


def posts(fake, path):
    return [r for r in fake.mock.requests if r.method == "POST" and r.path == path]


# --------------------------------------------------------------------------
# The area, step by step (step 3 replaced)
# --------------------------------------------------------------------------


async def test_the_closeout_area_is_off_by_default_and_opens_exactly_its_two_tools():
    area = write_matrix.OPT_IN_BY_KEY["closeout"]
    assert area.flag == "--with-closeout" and area.tools == {"close_out_ticket", "list_time_entries"}
    assert not area.tools & write_matrix.MATRIX_TOOLS and area.guard_area is None
    assert [a.key for a in write_matrix.AREAS][-3:] == ["closeout", "uptime", "projects"]


async def test_step_1_logs_time_posts_a_private_note_and_sets_the_status_without_an_email_and_reads_all_three_back(run):
    fake = Fake150()
    report = await run_area(run, fake, "closeout")
    found = results(report)["closeout"]
    assert found.status == "pass", found.detail
    entry = posts(fake, "/v1/time-entries")
    assert len(entry) == 1  # the refused calls (2, 2b, 3, 5, 4) wrote nothing
    body = entry[0].json
    assert body["UserId"] == write_matrix.SITE.operator_user
    assert body["ActualHours"] == 0.25 and body["BillableStatusId"] == write_matrix.NO_CHARGE and body["ServiceLineId"] is None
    comment = [r for r in fake.mock.requests if r.method == "POST" and r.path.endswith("/comments")]
    assert len(comment) == 1 and comment[0].json["ConversationTypeId"] == 2  # Private: nobody is emailed, nothing Public
    assert comment[0].json.get("SendEmail") is not True
    status = [r for r in fake.mock.requests if r.method == "PATCH" and r.path.startswith("/v1/tickets/")]
    assert len(status) == 1 and status[0].json["StatusId"] == 2 and status[0].json["SendEmail"] is False
    assert fake.emailed == []
    notes = found.notes
    assert any("time entry, Private note and status written and read back" in n for n in notes)
    assert any("(the same call again): refused by the tool before any write" in n and "names started_on" in n and "holds 1 time entries" in n for n in notes)
    assert any("(the same time said with ended_on and actual_hours): refused" in n and "names ended_on" in n and "holds 1 time entries" in n for n in notes)
    assert any("(the status New on a ticket that has left New): refused" in n and "names status_id" in n and "holds 1 time entries" in n for n in notes)
    assert any("(a note with firewall trigger text): refused" in n and "names note" in n and "holds 1 time entries" in n for n in notes)
    assert any("(a Closed ticket): refused by the tool before any write" in n and "names ticket_id" in n and "holds 0 time entries" in n for n in notes)
    # every refusal sent no write: the entry, the note and the status change of step 1 are the only ones; the status New never went out
    assert [r.json["StatusId"] for r in fake.mock.requests if r.method == "PATCH" and "StatusId" in (r.json or {})] == [2]
    # (5): the firewall text never left the process
    assert not any("onboot" in (r.content or b"").decode("utf-8", "ignore") for r in fake.mock.requests)


async def test_the_time_entry_and_the_note_are_in_the_manifest_and_the_cleanup_deletes_both_before_the_tickets(run):
    fake = Fake150()
    report = await run_area(run, fake, "closeout")
    assert results(report)["closeout"].status == "pass" and report.ok
    records = Manifest.load(report.manifest_path).all_created()
    assert [r.kind for r in records] == ["ticket", "time_entry", "comment", "ticket"]
    assert all(r.cleaned for r in records) and records[2].details["private"] is True
    assert fake.leftovers() == [] and report.summary["leftovers"] == 0 and report.summary["unresolved_intents"] == 0
    deletes = [(r.path.split("/")[2], r.path.split("/")[-1]) for r in fake.mock.requests if r.method == "DELETE"]
    assert [kind for kind, _ in deletes] == ["tickets", "tickets", "time-entries", "tickets"]  # the Closed ticket, the note, the entry, the ticket


async def test_the_requests_of_the_area_are_the_documented_ones_and_cost_37_live_requests(run):
    fake = Fake150()
    report = await run_area(run, fake, "closeout")
    assert results(report)["closeout"].status == "pass"
    assert area_ops(fake, report)["closeout"] == listed()
    assert len(listed()) == results(report)["closeout"].requests == 37  # the number the module docstring and the live-test docs name


async def test_the_calls_of_the_area_are_the_five_refusals_and_the_one_close_out_in_this_order(run, monkeypatch):
    calls = []
    real = write_matrix.Matrix.tool

    async def spy(self, name, /, **arguments):  # the real tool still answers: this only records what it was asked
        if name == "close_out_ticket":
            calls.append(arguments)
        return await real(self, name, **arguments)

    monkeypatch.setattr(write_matrix.Matrix, "tool", spy)
    fake = Fake150()
    report = await run_area(run, fake, "closeout")
    assert results(report)["closeout"].status == "pass"
    shapes = [("started_on" in c, "ended_on" in c, c["status_id"], "note" in c) for c in calls]
    new, work = 1, 2
    assert shapes == [
        (True, False, work, True),   # (1) the close-out itself
        (True, False, work, False),  # (2) the same call again
        (False, True, work, False),  # (2b) ended_on and actual_hours, no started_on
        (True, False, new, False),   # (3) the status New
        (True, False, work, True),   # (5) a note with firewall trigger text
        (True, False, work, False),  # (4) the Closed ticket
    ]
    assert calls[4]["note"] == "<p>onboot=1</p>" and calls[2]["actual_hours"] == 0.25 and all(c["send_email"] is False for c in calls)
    assert calls[0]["started_on"] == calls[1]["started_on"] != calls[3]["started_on"] != calls[4]["started_on"]


async def test_a_status_that_would_not_leave_new_or_would_close_the_ticket_skips_the_area_before_anything_is_created(run, monkeypatch, tmp_path):
    from site_helper import SITE_TOML

    for second, (wanted, why) in enumerate((("New", "is New"), ("Closed", "is a Closed status"))):
        path = tmp_path / f"site.{wanted}.toml"
        path.write_text(SITE_TOML + f'\n[harness]\nupdated_status = "{wanted}"\n', encoding="utf-8")
        monkeypatch.setenv("GORELO_SITE_CONFIG", str(path))
        fake = Fake150()
        report = await run_area(run, fake, "closeout", started=datetime(2099, 10, 3, 10, 15, second, tzinfo=timezone.utc))
        found = results(report)["closeout"]
        assert found.status == "skipped" and why in found.detail, (wanted, found.detail)
        assert not any(r.method != "GET" for r in fake.mock.requests)


# --------------------------------------------------------------------------
# What the matrix does when the tool misbehaves
# --------------------------------------------------------------------------


def stub(tool):
    """A Matrix stand-in for refuse_close_out: the guard counter, the pacer, the label, the note and the tool."""
    notes = []
    return SimpleNamespace(
        guard=SimpleNamespace(writes_allowed=0),
        pacer=SimpleNamespace(requests=0),
        manifest=SimpleNamespace(label=lambda text: f"MCPTEST-x {text}"),
        note=notes.append,
        tool=tool,
        notes=notes,
    )


def scripted(refusal, entries=1):
    async def tool(name, /, **arguments):
        if name == "list_time_entries":
            return {"items": [{"Id": n} for n in range(entries)], "has_more": False}
        if isinstance(refusal, Exception):
            raise refusal
        return refusal

    return tool


async def test_a_local_refusal_that_names_the_parameter_passes():
    m = stub(scripted(ToolFailed("close_out_ticket", "status_id: refused. Nothing was written", sent=False)))
    await write_matrix.refuse_close_out(m, "x", "t", 1, {"started_on": "2026-01-01T00:00:00Z"}, "status_id", entries=1)
    assert m.notes and "names status_id" in m.notes[0]


@pytest.mark.parametrize(
    "tool, said",
    [
        pytest.param(scripted({"completed": ["time_entry", "status"]}), "ACCEPTED the call", id="accepted"),
        pytest.param(
            scripted(ToolFailed("close_out_ticket", "Gorelo rejected close_out_ticket (HTTP 400, code 070101): boom", sent=True)),
            "not refused locally by the tool", id="gorelo-answered",
        ),
        pytest.param(scripted(ToolFailed("close_out_ticket", "ticket_id: something else", sent=False)), "naming status_id", id="wrong-parameter"),
        pytest.param(
            scripted(ToolFailed("close_out_ticket", "status_id: refused", sent=False), entries=2), "holds 2 time entries, expected 1",
            id="a-second-entry",
        ),
    ],
)
async def test_a_refusal_that_is_not_local_naming_the_parameter_with_the_count_unchanged_fails_the_check(tool, said):
    m = stub(tool)
    with pytest.raises(write_matrix.CheckFailed) as caught:
        await write_matrix.refuse_close_out(m, "x", "t", 1, {"started_on": "2026-01-01T00:00:00Z"}, "status_id", entries=1)
    assert said in str(caught.value)


async def test_a_silent_refusal_may_say_http_403_in_its_own_words_but_must_send_nothing():
    m = stub(scripted(ToolFailed("close_out_ticket", "note: holds text that the firewall blocks (HTTP 403) and saves nothing", sent=False)))
    await write_matrix.refuse_close_out(m, "x", "t", 1, {"started_on": "2026-01-01T00:00:00Z"}, "note", entries=1, note="onboot=1", silent=True)
    assert "names note" in m.notes[0]

    async def sends(name, /, **arguments):
        if name == "list_time_entries":
            return {"items": [{"Id": 0}], "has_more": False}
        m.pacer.requests += 1
        raise ToolFailed("close_out_ticket", "note: refused", sent=True)

    m.tool = sends
    with pytest.raises(write_matrix.CheckFailed, match="sent 1 request"):
        await write_matrix.refuse_close_out(m, "x", "t", 1, {"started_on": "2026-01-01T00:00:00Z"}, "note", entries=1, silent=True)


async def test_a_write_the_guard_let_through_while_the_call_was_refused_fails_the_check():
    m = stub(None)

    async def tool(name, /, **arguments):
        if name != "close_out_ticket":
            return {"items": [], "has_more": False}  # what the search for left-over records reads
        m.guard.writes_allowed += 1
        raise ToolFailed("close_out_ticket", "status_id: refused", sent=True)

    m.tool = tool
    with pytest.raises(write_matrix.CheckFailed, match="let a write through"):
        await write_matrix.refuse_close_out(m, "x", "t", 1, {"started_on": "2026-01-01T00:00:00Z"}, "status_id", entries=1)


async def test_a_close_out_that_fails_after_it_wrote_is_searched_and_everything_it_left_is_recorded_and_cleaned(run, monkeypatch):
    real = write_matrix.Matrix.tool

    async def tool(self, name, /, **arguments):
        answer = await real(self, name, **arguments)
        if name == "close_out_ticket" and arguments.get("note"):
            raise ToolFailed(name, "close_out_ticket stopped at step 3 of 3 (status change): boom", sent=True)  # written, but no ids came back
        return answer

    monkeypatch.setattr(write_matrix.Matrix, "tool", tool)
    fake = Fake150()
    report = await run_area(run, fake, "closeout")
    assert results(report)["closeout"].status == "FAIL"
    records = Manifest.load(report.manifest_path).all_created()
    assert [r.kind for r in records] == ["ticket", "time_entry", "comment"] and all(r.cleaned for r in records)
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and report.summary["leftovers"] == 0


async def test_a_close_out_that_failed_before_anything_was_sent_settles_both_intents_as_failed(run, monkeypatch):
    real = write_matrix.Matrix.tool

    async def tool(self, name, /, **arguments):
        if name == "close_out_ticket" and arguments.get("note"):
            raise ToolFailed(name, "ticket_id: refused", sent=False)
        return await real(self, name, **arguments)

    monkeypatch.setattr(write_matrix.Matrix, "tool", tool)
    fake = Fake150()
    report = await run_area(run, fake, "closeout")
    assert results(report)["closeout"].status == "FAIL"
    assert report.summary["unresolved_intents"] == 0 and fake.time_entries == {} and fake.leftovers() == []
    assert [r.kind for r in Manifest.load(report.manifest_path).all_created()] == ["ticket"]


async def test_a_guard_that_stops_the_call_after_the_time_entry_went_through_still_records_and_cleans_the_entry(run, monkeypatch):
    real = write_matrix.Matrix.tool

    async def tool(self, name, /, **arguments):
        answer = await real(self, name, **arguments)  # the entry, the note and the status are written; no ids reach the caller
        if name == "close_out_ticket" and arguments.get("note"):
            raise GuardTripped("blocked POST /v1/tickets/x/comments: not announced")
        return answer

    monkeypatch.setattr(write_matrix.Matrix, "tool", tool)
    fake = Fake150()
    report = await run_area(run, fake, "closeout")
    assert results(report)["closeout"].status == "FAIL"
    records = Manifest.load(report.manifest_path).all_created()
    assert [r.kind for r in records] == ["ticket", "time_entry", "comment"] and all(r.cleaned for r in records)
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


async def test_a_guard_that_stops_the_call_before_anything_was_sent_adopts_nothing_and_settles_both_intents(run, monkeypatch):
    real = write_matrix.Matrix.tool

    async def tool(self, name, /, **arguments):
        if name == "close_out_ticket" and arguments.get("note"):
            raise GuardTripped("blocked POST /v1/time-entries: not announced")
        return await real(self, name, **arguments)

    monkeypatch.setattr(write_matrix.Matrix, "tool", tool)
    fake = Fake150()
    report = await run_area(run, fake, "closeout")
    assert results(report)["closeout"].status == "FAIL"
    assert report.summary["unresolved_intents"] == 0 and fake.time_entries == {} and fake.leftovers() == []
    assert [r.kind for r in Manifest.load(report.manifest_path).all_created()] == ["ticket"]


async def test_a_guard_that_stops_a_refused_call_after_a_write_went_through_records_what_it_left():
    m = stub(None)
    adopted = []

    async def adopt(matrix, ticket, entry_label, note_label, entry_intent, note_intent):
        adopted.append((ticket, entry_intent, note_intent))

    async def tool(name, /, **arguments):
        m.guard.writes_allowed += 1
        raise GuardTripped("blocked")

    m.tool = tool
    original = write_matrix.adopt_what_a_failed_close_out_left
    write_matrix.adopt_what_a_failed_close_out_left = adopt
    try:
        with pytest.raises(GuardTripped):
            await write_matrix.refuse_close_out(m, "x", "t", 1, {"started_on": "2026-01-01T00:00:00Z"}, "status_id", entries=1)
    finally:
        write_matrix.adopt_what_a_failed_close_out_left = original
    assert adopted == [("t", None, None)]

"""The steps release 1.7.5 added to the live write matrix, run offline.

run_matrix is driven against FakeGorelo (tests/test_live_write_matrix.py), which now answers the 1.7.5 behaviour. MEASURED 2026-12-15
(contract 732a9fee8c84): the edit of a private ticket comment (the answer is {Id}, UpdatedOn is stamped), the edit of a PUBLIC comment
(HTTP 409, code 070206, the comment unchanged: that one case is all that was measured; the edit of a side-conversation or approval
comment is a 409 by the published text, whose code is not published and was not measured), SendEmail on a comment and on a ticket PATCH
(a private note reads EmailInfo null; a public comment posted with SendEmail false reads EmailInfo {Status: null, ErrorDetail: null};
what an emailed public comment reads was not measured, so the fake's Sent value is its own assumption; SendEmail alone is a 400), the
Idempotency-Key of POST /v1/tickets (the same key and body answer the first ticket with Idempotent-Replayed: true and create nothing; the
same key with another body is a 400, code 070101, PropertyName Idempotency-Key) and the 400 of a move back to New. PUBLISHED TEXT ONLY,
never measured: custom invoice numbers (the DisplayNumber field arrived with contract 359395fc669e; stored as given, no Number, a number
any invoice ever used is refused, a custom number moves no automatic one) and the SKU of an item (its Sku text was reworded by
contract 359395fc669e) and the sub-items of a bundle; what Gorelo answers to a taken number is the fake's own invention, and the refusal
of a delete of a sub-item of a live bundle is not modelled at all. The REAL tools, the REAL LiveGuard (write mode, require_intents) and the REAL cleanup run in
front of it.

Each new step has its own positive test and at least one negative test in the style of the existing "fails the area" tests:
the comment edit (M1: comments), the refused edit of a public comment, the second public comment without email, the status change without
email and the local refusal of send_email without a status (M2: email), the retry ticket (M3: tickets), the second Draft with a custom number
(M4: invoices) and the SKUs and the bundle (M5: items). Nothing touches the network or the app's .env.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import envelope, error_envelope, paged_envelope
from site_helper import site_config_env  # noqa: F401  (autouse: points GORELO_SITE_CONFIG at invented values)
from test_live_write_matrix import (  # noqa: F401  (fixtures and helpers of the matrix tests)
    CLOCK,
    CREATE_AND_READ_BACK,
    CUSTOM_LABEL,
    EMAIL_ALONE,
    GOLDEN,
    LABEL,
    LOOKUPS,
    RUN,
    TEST_CLIENT,
    FakeGorelo,
    _never_read_the_real_env,
    area_ops,
    custom_invoice,
    lines,
    now_text,
    results,
    run,
    the_invoice,
)

from scripts.live import write_matrix
from scripts.live.manifest import Manifest

pytestmark = pytest.mark.anyio

COMMENT_PATCH = "PATCH /v1/tickets/{ticketId}/comments/{commentId}"
TICKET_PATCH = "PATCH /v1/tickets/{ticketId}"
TICKET_POST = "POST /v1/tickets"
RETRY_LABEL = f"{RUN} retry ticket"
KEY = f"{RUN}-retry"


def manifest_of(report) -> Manifest:
    return Manifest.load(report.manifest_path)


def intents_of(report) -> list[dict]:
    """Every intent of the run as the manifest file holds it (open, created or failed), in the order they were announced."""
    return json.loads(Path(report.manifest_path).read_text(encoding="utf-8"))["intents"]


def records(report, kind: str) -> list:
    return [record for record in manifest_of(report).all_created() if record.kind == kind]


def plain_ticket_of(fake: FakeGorelo) -> dict:
    """The run's plain ticket (the tickets area renames it to '... (updated)', so it is found by the start of its title)."""
    return next(t for t in fake.tickets.values() if t["Title"].startswith(f"{RUN} plain ticket"))


def email_ticket_of(fake: FakeGorelo) -> dict:
    return next(t for t in fake.tickets.values() if t["Title"] == f"{RUN} email ticket")


# --------------------------------------------------------------------------
# M1: comments, update_ticket_comment on the private comment
# --------------------------------------------------------------------------


async def test_comments_the_private_comment_is_edited_between_the_read_and_the_delete(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["comments"])
    assert report.ok, results(report)["comments"].detail
    ticket = plain_ticket_of(fake)["Id"]
    private = next(iter(fake.comments[ticket].values()))
    patch = next(r for r in fake.mock.requests if r.method == "PATCH")
    # the same comment, the new run label as the whole body: nothing else is sent (no attachments, so the tool reads nothing first)
    assert patch.path == f"/v1/tickets/{ticket}/comments/{private['Id']}"
    assert patch.json == {"Body": f"<p>{RUN} edited private comment</p>"}
    ops = area_ops(fake, report)["comments"]
    assert ops == [*LOOKUPS, *CREATE_AND_READ_BACK, *GOLDEN["comments"]]
    edit = ops.index("PATCH /v1/tickets/{ticketId}/comments/{commentId}")
    assert ops[edit - 1] == "GET /v1/tickets/{ticketId}/comments/{commentId}" and ops[edit + 1] == ops[edit - 1]  # after the get, then read back
    assert ops[edit + 2] == "DELETE /v1/tickets/{ticketId}/comments/{commentId}"  # and before the delete
    assert private["BodyHtml"] == f"<p>{RUN} edited private comment</p>" and private["UpdatedOn"] is not None
    assert private["EmailInfo"] is None  # a private note reads null, before and after the edit (measured 2026-12-15)
    assert ("comment", private["Id"]) in fake.deleted
    assert any("the private comment was edited in place (UpdatedOn None before the edit, set after it)" in n for n in results(report)["comments"].notes)
    assert report.summary["unresolved_intents"] == 0 and fake.leftovers() == []


async def test_comments_an_edit_that_leaves_the_text_as_it_was_fails_the_area(run):
    fake = FakeGorelo()

    def accepts_and_changes_nothing(q):
        comment = fake.comments[fake.part(q, 3)][fake.part(q, 5)]
        comment["UpdatedOn"] = now_text()  # the stamp moves, the text does not
        return envelope({"Id": comment["Id"]})

    fake.handlers[COMMENT_PATCH] = accepts_and_changes_nothing
    report = await run(fake, areas=["comments"])
    found = results(report)["comments"]
    assert found.status == "FAIL" and "BodyHtml does not show the new text after the edit" in found.detail
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0  # the private comment goes with its ticket


async def test_comments_an_edit_that_does_not_stamp_updated_on_fails_the_area(run):
    fake = FakeGorelo()

    def changes_the_text_only(q):
        comment = fake.comments[fake.part(q, 3)][fake.part(q, 5)]
        comment["BodyHtml"] = comment["BodyText"] = q.json["Body"]
        return envelope({"Id": comment["Id"]})

    fake.handlers[COMMENT_PATCH] = changes_the_text_only
    report = await run(fake, areas=["comments"])
    found = results(report)["comments"]
    assert found.status == "FAIL" and "UpdatedOn is still empty after the edit" in found.detail
    assert fake.leftovers() == []


async def test_comments_a_refused_edit_of_the_private_comment_fails_the_area_and_the_comment_is_still_cleaned_up(run):
    fake = FakeGorelo()
    fake.fail(COMMENT_PATCH, error_envelope(409, [("070206", "Comment is not a private note and cannot be edited.")]))
    report = await run(fake, areas=["comments"])
    found = results(report)["comments"]
    assert found.status == "FAIL" and "update_ticket_comment" in found.detail and "HTTP 409" in found.detail
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and report.refused == 0


# --------------------------------------------------------------------------
# M2: email, the refused edit of a public comment, the comment and the status change without email
# --------------------------------------------------------------------------


async def test_email_a_public_comment_is_refused_its_edit_and_stays_as_it_was(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["tickets", "email"])
    assert report.ok, results(report)["email"].detail
    email = email_ticket_of(fake)
    public, quiet = list(fake.comments[email["Id"]].values())[:2]
    attempts = [r for r in fake.mock.requests if r.method == "PATCH" and r.path == f"/v1/tickets/{email['Id']}/comments/{public['Id']}"]
    assert len(attempts) == 1 and attempts[0].json == {"Body": f"<p>{RUN} edit of a public comment</p>"}
    assert public["BodyHtml"] == f"<p>{RUN} public comment</p>" and public["UpdatedOn"] is None  # Gorelo changed nothing
    # the refusal comes with no read-back: the next request after the PATCH is the next step's POST
    ops = area_ops(fake, report)["email"]
    assert ops == GOLDEN["email"]  # the plain ticket exists already (the tickets area ran): no POST for it
    assert ops[ops.index(COMMENT_PATCH) + 1] == "POST /v1/tickets/{ticketId}/comments"
    notes = results(report)["email"].notes
    assert any(
        n.startswith("update_ticket_comment on the public comment: refused as measured on 2026-12-15 (HTTP 409, code 070206)")
        for n in notes
    )
    assert not any("the code measured on 2026-12-15" in n for n in notes)  # the code is the measured one: nothing to compare
    assert quiet["ConversationType"]["Id"] == 1 and fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


async def test_email_a_second_public_comment_goes_with_send_email_false_and_reads_a_null_email_status(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["tickets", "email"])
    assert report.ok, results(report)["email"].detail
    email = email_ticket_of(fake)
    public, quiet = list(fake.comments[email["Id"]].values())[:2]
    posts = [r.json for r in fake.mock.requests if r.method == "POST" and r.path == f"/v1/tickets/{email['Id']}/comments"]
    assert "SendEmail" not in posts[0] and posts[0]["ConversationTypeId"] == 1  # the first one is sent as before
    assert posts[1]["SendEmail"] is False and posts[1]["ConversationTypeId"] == 1 and posts[1]["Body"] == f"<p>{RUN} public comment without email</p>"
    # what an EMAILED public comment reads was not measured: the Sent value is the fake's own assumption, not Gorelo's answer
    assert public["EmailInfo"] == {"Status": {"Id": 1, "Name": "Sent"}, "ErrorDetail": None}
    assert quiet["EmailInfo"] == {"Status": None, "ErrorDetail": None}  # an object with a null status (measured 2026-12-15)
    notes = results(report)["email"].notes
    # 'Sent' is what the FAKE gives an emailed public comment (its own assumption); the harness only notes what the read shows
    assert "public comment email status: 'Sent'" in notes
    assert "public comment with send_email=false: EmailInfo.Status None; the first public comment, which was emailed, shows 'Sent'" in notes
    # the guard still wants the operator audience for it: the manifest knows the email ticket's contact, and both comments are recorded public
    assert [r.details["private"] for r in records(report, "comment") if r.details["ticket_id"] == email["Id"]][:2] == [False, False]


async def test_email_a_status_change_with_send_email_false_goes_on_the_plain_ticket_and_the_status_is_read_back(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["tickets", "email"])
    assert report.ok, results(report)["email"].detail
    plain, email = plain_ticket_of(fake), email_ticket_of(fake)
    mine = [r for r in fake.mock.requests if r.method == "PATCH" and r.path == f"/v1/tickets/{plain['Id']}"]
    assert mine[-1].json == {"StatusId": 2, "SendEmail": False}  # the last PATCH of the plain ticket (the tickets area made the others)
    assert plain["Status"]["Id"] == 2 and "SendEmail" not in plain  # the flag is read when the status changes, never stored
    own = [r.json for r in fake.mock.requests if r.method == "PATCH" and r.path == f"/v1/tickets/{email['Id']}"]
    assert own == [{"StatusId": 2}]  # the email ticket's own status change is the old step, with no flag
    assert any("update_ticket status_id with send_email=false on the plain ticket" in n for n in results(report)["email"].notes)
    # the last step of the email ticket is not disturbed: the side conversation and the approval come after the plain ticket's change
    ops = area_ops(fake, report)["email"]
    assert ops.index("POST /v1/tickets/{ticketId}/conversations/side-conversation") > ops.index(TICKET_PATCH, ops.index(TICKET_PATCH) + 1)


async def test_the_fake_refuses_a_ticket_that_has_left_new_a_move_back_to_new_like_gorelo_does(run):
    """Measured 2026-12-15: 400, code 070101, PropertyName StatusId, "A ticket that has left New cannot be moved back to New."."""
    fake = FakeGorelo()
    ticket = fake.add_ticket({"Title": "t", "ClientId": TEST_CLIENT, "StatusId": 1, "TypeId": 7101, "GroupId": 7201})

    def patch(body):
        sent = httpx.Request("PATCH", f"https://api.usw.gorelo.io/v1/tickets/{ticket['Id']}", json=body)
        return httpx.Client(transport=fake.mock.transport).send(sent)

    assert patch({"StatusId": 1}).status_code == 200  # New to New is no move
    assert patch({"StatusId": 2}).status_code == 200
    back = patch({"StatusId": 1})
    assert back.status_code == 400 and back.json()["Notifications"][0]["PropertyName"] == "StatusId"
    assert "cannot be moved back to New" in back.text and ticket["Status"]["Id"] == 2  # unchanged
    assert patch({"StatusId": 3}).status_code == 200  # any other move is fine


async def test_email_when_the_configured_updated_status_is_new_the_status_change_without_email_is_a_note_and_nothing_goes_back_to_new(
    run, monkeypatch, tmp_path
):
    from site_helper import SITE_TOML

    path = tmp_path / "site.new.toml"
    path.write_text(SITE_TOML + '\n[harness]\nupdated_status = "New"\n', encoding="utf-8")
    monkeypatch.setenv("GORELO_SITE_CONFIG", str(path))
    fake = FakeGorelo()
    report = await run(fake, areas=["tickets", "email"])
    assert report.ok, results(report)["email"].detail
    assert write_matrix.SITE.updated_status == "New"
    plain = plain_ticket_of(fake)
    # the plain ticket was never asked to move: no PATCH of it carries StatusId (the tickets area changes other fields only)
    assert not any(r.method == "PATCH" and r.path == f"/v1/tickets/{plain['Id']}" and "StatusId" in r.json for r in fake.mock.requests)
    assert plain["Status"]["Id"] == 1
    notes = results(report)["email"].notes
    assert "update_ticket with send_email=false skipped: the configured updated status is New, and a ticket cannot be moved back to it" in notes
    # the local check of send_email without a status still ran, and sent nothing
    assert "update_ticket with send_email and no status_id: refused by the tool before any request, nothing was sent" in notes
    assert fake.leftovers() == []


async def test_email_the_flag_without_a_status_is_refused_by_the_tool_before_any_request(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["tickets", "email"])
    assert report.ok
    # nothing was sent for it: no PATCH of any ticket carries SendEmail alone, and the area's list holds no request for the check
    assert not any(r.method == "PATCH" and r.json and set(r.json) == {"SendEmail"} for r in fake.mock.requests)
    assert area_ops(fake, report)["email"] == GOLDEN["email"]
    assert "update_ticket with send_email and no status_id: refused by the tool before any request, nothing was sent" in results(report)["email"].notes
    assert report.refused == 0


async def test_email_run_alone_makes_the_plain_ticket_for_the_status_change_and_still_passes(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["email"])
    assert report.ok, results(report)["email"].detail
    assert area_ops(fake, report)["email"] == [*LOOKUPS, *EMAIL_ALONE]  # a POST and its read-back for the plain ticket, right before its PATCH
    plain = plain_ticket_of(fake)
    assert plain["Status"]["Id"] == 2
    assert [t.label for t in records(report, "ticket")] == [f"{RUN} email ticket", f"{RUN} plain ticket"]
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


async def test_email_a_public_comment_edit_that_gorelo_accepts_fails_the_area(run):
    fake = FakeGorelo()

    def accepts_everything(q):
        comment = fake.comments[fake.part(q, 3)][fake.part(q, 5)]
        comment["BodyHtml"] = comment["BodyText"] = q.json["Body"]
        comment["UpdatedOn"] = now_text()
        return envelope({"Id": comment["Id"]})

    fake.handlers[COMMENT_PATCH] = accepts_everything
    report = await run(fake, areas=["email"])
    found = results(report)["email"]
    assert found.status == "FAIL" and "update_ticket_comment ACCEPTED an edit of a PUBLIC comment" in found.detail
    assert "look at comment" in found.detail and "in the Gorelo app" in found.detail
    # the area stops at once: no second public comment, no status change, no side conversation, no approval
    email = email_ticket_of(fake)
    assert len(fake.comments[email["Id"]]) == 1 and email["Status"]["Id"] == 1
    assert not any(r.path.endswith("/side-conversation") or r.path.endswith("/approval") for r in fake.mock.requests)
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and not report.ok


@pytest.mark.parametrize("code, shown", [("070409", "code 070409"), (None, "no code in the answer")])
async def test_email_a_public_comment_edit_refused_with_another_409_code_passes_and_does_not_say_as_measured(run, code, shown):
    """Only the code 070206 was measured (2026-12-15, a public comment, one case). The published text lists several causes of a 409
    and gives no code, so another 409 passes the area, with a note that names the code and the one measured and no "as measured"."""
    fake = FakeGorelo()
    fake.fail(COMMENT_PATCH, error_envelope(409, [(code, "The comment cannot be edited.")]))
    report = await run(fake, areas=["email"])
    assert report.ok, results(report)["email"].detail
    notes = results(report)["email"].notes
    refusal = [n for n in notes if n.startswith("update_ticket_comment on the public comment:")]
    assert len(refusal) == 1
    assert refusal[0].startswith(
        f"update_ticket_comment on the public comment: refused with HTTP 409, {shown} (the code measured on 2026-12-15 was 070206): "
    )
    assert "as measured" not in refusal[0] and "The comment cannot be edited." in refusal[0]
    email = email_ticket_of(fake)
    public = list(fake.comments[email["Id"]].values())[0]
    assert public["BodyHtml"] == f"<p>{RUN} public comment</p>" and public["UpdatedOn"] is None  # nothing was changed
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


@pytest.mark.parametrize("status, said", [(400, "HTTP 400"), (403, "HTTP 403"), (500, "HTTP 500")])
async def test_email_a_public_comment_edit_refused_with_another_status_fails_the_area(run, status, said):
    fake = FakeGorelo()
    fake.fail(COMMENT_PATCH, error_envelope(status, [("070101", "no way")]))
    report = await run(fake, areas=["email"])
    found = results(report)["email"]
    assert found.status == "FAIL" and "was not refused with HTTP 409" in found.detail and said in found.detail
    assert len(fake.comments[email_ticket_of(fake)["Id"]]) == 1  # nothing else was posted
    assert fake.leftovers() == []


async def test_email_a_second_comment_that_still_reads_an_email_status_fails_the_area(run, monkeypatch):
    fake = FakeGorelo()
    sent = {"Status": {"Id": 1, "Name": "Sent"}, "ErrorDetail": None}
    monkeypatch.setattr(FakeGorelo, "email_info", staticmethod(lambda kind, send_email: sent))  # the flag changes nothing
    report = await run(fake, areas=["email"])
    found = results(report)["email"]
    assert found.status == "FAIL" and "public comment with send_email=false: EmailInfo.Status is {'Id': 1, 'Name': 'Sent'}, expected null" in found.detail
    email = email_ticket_of(fake)
    assert len(fake.comments[email["Id"]]) == 2 and email["Status"]["Id"] == 1  # it stops there: no status change
    assert fake.leftovers() == []


async def test_email_a_status_change_with_send_email_false_that_leaves_the_status_alone_fails_the_area(run):
    fake = FakeGorelo()
    original = fake.handlers[TICKET_PATCH]

    def ignores_the_status_of_the_quiet_change(q):
        if q.json.get("SendEmail") is False:
            return envelope({"Id": fake.part(q, 3)})  # accepted, nothing applied
        return original(q)

    fake.handlers[TICKET_PATCH] = ignores_the_status_of_the_quiet_change
    report = await run(fake, areas=["tickets", "email"])
    found = results(report)["email"]
    assert found.status == "FAIL" and "update_ticket (send_email=false) Status.Id: expected 2, got 1" in found.detail
    assert plain_ticket_of(fake)["Status"]["Id"] == 1
    assert fake.leftovers() == []


async def test_email_a_plain_ticket_that_could_not_be_made_turns_the_status_change_into_a_note_and_the_area_goes_on(run):
    fake = FakeGorelo()
    fake.fail(TICKET_POST, error_envelope(400, [("070101", "Title is too long", "Title")]))  # the tickets area's plain ticket
    report = await run(fake, areas=["tickets", "email"])
    found = results(report)
    assert found["tickets"].status == "FAIL"
    assert found["email"].status == "pass"
    assert any(n.startswith("update_ticket with send_email=false skipped: no run ticket: ") for n in found["email"].notes)
    assert "update_ticket with send_email and no status_id: refused by the tool before any request, nothing was sent" in found["email"].notes
    assert fake.leftovers() == []


class StubMatrix:
    """The part of Matrix that the email checks use: a tool that is a function of (stub, name, arguments), the two counters the house
    way of asserting "nothing was sent" compares, the notes and a manifest that only makes labels."""

    def __init__(self, tool, plain=None, plain_error=None, updated: int = 2, new: int = 1):
        self._tool, self._plain, self._plain_error = tool, plain, plain_error
        self.pacer = SimpleNamespace(requests=0)
        self.guard = SimpleNamespace(writes_allowed=0)
        self.manifest = SimpleNamespace(label=lambda text: f"{RUN} {text}")
        self.notes: list[str] = []
        self.calls: list[tuple[str, dict]] = []
        self._statuses = {"New": new, "In Progress": updated}

    async def tool(self, name, **arguments):
        self.calls.append((name, arguments))
        return await self._tool(self, name, arguments)

    async def lookups(self):
        return SimpleNamespace(status=lambda name: self._statuses[name])

    async def plain_ticket(self):
        if self._plain_error is not None:
            raise write_matrix.Skipped(self._plain_error)
        return self._plain

    def note(self, text: str) -> None:
        self.notes.append(text)


LOCAL_REFUSAL = (
    "send_email: Gorelo reads it only when status_id changes the status, and it is no update on its own; "
    "give status_id as well or omit send_email"
)


async def refuses_locally(stub, name, arguments):
    raise write_matrix.ToolFailed(name, LOCAL_REFUSAL, sent=False)


async def test_the_local_refusal_check_passes_only_on_a_tool_error_with_no_status_and_no_request():
    stub = StubMatrix(refuses_locally)
    await write_matrix.refuse_send_email_without_status(stub, "ticket-id")
    assert stub.calls == [("update_ticket", {"ticket_id": "ticket-id", "send_email": False})]
    assert stub.notes == ["update_ticket with send_email and no status_id: refused by the tool before any request, nothing was sent"]


@pytest.mark.parametrize(
    "how, said",
    [
        ("accepted", "ACCEPTED send_email with no status_id"),
        ("gorelo_400", "was not refused locally before any request"),
        ("a_request_left", "was not refused locally before any request"),
        ("a_write_got_through", "let 1 write request(s) through to Gorelo"),
        ("another_text", "was not refused locally before any request"),
    ],
)
async def test_the_local_refusal_check_fails_in_every_other_case(how, said):
    async def tool(stub, name, arguments):
        if how == "accepted":
            return {"Id": "x"}
        if how == "gorelo_400":
            stub.pacer.requests += 1
            raise write_matrix.ToolFailed(name, "Gorelo rejected update_ticket (HTTP 400, code 070101): nothing to update", sent=True)
        if how == "a_request_left":  # no HTTP status, but a GET went out first: the refusal was not before any request
            stub.pacer.requests += 1
            raise write_matrix.ToolFailed(name, LOCAL_REFUSAL, sent=True)
        if how == "a_write_got_through":
            stub.pacer.requests += 1
            stub.guard.writes_allowed += 1
            raise write_matrix.ToolFailed(name, LOCAL_REFUSAL, sent=True)
        raise write_matrix.ToolFailed(name, "title: must not be empty", sent=False)  # a local error about something else

    stub = StubMatrix(tool)
    with pytest.raises(write_matrix.CheckFailed, match=re.escape(said)):
        await write_matrix.refuse_send_email_without_status(stub, "ticket-id")
    assert stub.notes == []


async def test_the_status_change_helper_sends_the_flag_with_the_status_on_the_plain_ticket_then_runs_the_local_check():
    async def tool(stub, name, arguments):
        if arguments.get("send_email") is False and "status_id" not in arguments:
            raise write_matrix.ToolFailed(name, LOCAL_REFUSAL, sent=False)
        return {"Id": arguments["ticket_id"], "Status": {"Id": arguments["status_id"], "Name": "In Progress"}}

    stub = StubMatrix(tool, plain={"Id": "plain-id"})
    await write_matrix.status_change_without_email(stub, "email-id", 2)
    assert stub.calls == [
        ("update_ticket", {"ticket_id": "plain-id", "status_id": 2, "send_email": False}),
        ("update_ticket", {"ticket_id": "email-id", "send_email": False}),
    ]
    assert len(stub.notes) == 2 and stub.notes[0].startswith("update_ticket status_id with send_email=false on the plain ticket")


async def test_the_status_change_helper_never_asks_for_a_move_back_to_new():
    stub = StubMatrix(refuses_locally, plain={"Id": "plain-id"}, updated=1, new=1)  # the configured status IS New
    await write_matrix.status_change_without_email(stub, "email-id", 1)
    assert [call[1].get("status_id") for call in stub.calls] == [None]  # only the local check was made: no PATCH asked for status 1
    assert stub.notes[0] == "update_ticket with send_email=false skipped: the configured updated status is New, and a ticket cannot be moved back to it"


async def test_the_status_change_helper_is_a_note_without_a_plain_ticket():
    stub = StubMatrix(refuses_locally, plain_error="no run ticket: Title is too long")
    await write_matrix.status_change_without_email(stub, "email-id", 2)
    assert stub.notes[0] == "update_ticket with send_email=false skipped: no run ticket: Title is too long"
    assert [call[1].get("status_id") for call in stub.calls] == [None]


async def test_the_status_change_helper_fails_when_the_answer_shows_another_status():
    async def tool(stub, name, arguments):
        return {"Id": arguments["ticket_id"], "Status": {"Id": 1, "Name": "New"}}

    stub = StubMatrix(tool, plain={"Id": "plain-id"})
    with pytest.raises(write_matrix.CheckFailed, match=r"update_ticket \(send_email=false\) Status.Id: expected 2, got 1"):
        await write_matrix.status_change_without_email(stub, "email-id", 2)


# --------------------------------------------------------------------------
# M3: tickets, the retry ticket (an idempotency key, the same call again, the same key with another title)
# --------------------------------------------------------------------------


def the_retry_posts(fake: FakeGorelo) -> list:
    return [r for r in fake.mock.requests if r.method == "POST" and r.path == "/v1/tickets" and r.json["Title"].startswith(RETRY_LABEL)]


async def test_tickets_the_retry_ticket_is_made_once_and_the_repeat_answers_the_same_ticket_with_the_replay_note(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["tickets"])
    assert report.ok, results(report)["tickets"].detail
    first, repeat, clash = the_retry_posts(fake)
    # the key is built from the run id: visible ASCII, no spaces, at most 255 characters; the same one on all three calls
    assert first.headers["Idempotency-Key"] == repeat.headers["Idempotency-Key"] == clash.headers["Idempotency-Key"] == KEY
    assert re.fullmatch(r"[\x21-\x7e]{1,255}", KEY)
    assert first.json == repeat.json and first.json["Title"] == RETRY_LABEL  # the SAME arguments
    assert clash.json == {**first.json, "Title": f"{RETRY_LABEL} with another title"}
    # the other creates of the area keep the fresh key of every plain call: never the run's key
    others = [r for r in fake.mock.requests if r.method == "POST" and r.path == "/v1/tickets" and r not in (first, repeat, clash)]
    assert len(others) == 2 and all(r.headers["Idempotency-Key"] != KEY for r in others)
    # exactly one ticket has the label, and the one that was refused made none
    assert [t["Title"] for t in fake.tickets.values()].count(RETRY_LABEL) == 1
    assert not any(t["Title"].endswith("with another title") for t in fake.tickets.values())
    assert list(fake.idempotent[KEY][1]["Data"]) == ["Id"]  # one answer is remembered for the key
    notes = results(report)["tickets"].notes
    assert "create_ticket repeated with the same idempotency_key and arguments: the same ticket and the replay note, nothing new was created" in notes
    assert f"search_tickets lists exactly one ticket titled {RETRY_LABEL!r}" in notes
    assert any(
        n.startswith("create_ticket with the same idempotency_key and another title: refused as measured on 2026-12-15 (HTTP 400, code 070101)")
        and n.endswith("naming idempotency_key")
        for n in notes
    )
    assert "retry ticket: stored audience verified (ContactId None, CcContactIds [])" in notes
    assert area_ops(fake, report)["tickets"] == GOLDEN["tickets"]


async def test_tickets_the_repeat_and_the_refused_twin_are_announced_and_settled_as_failed_so_nothing_is_orphaned(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["tickets"])
    assert report.ok
    retry = [i for i in intents_of(report) if i["label"].startswith(RETRY_LABEL)]
    assert [(i["label"], i["status"]) for i in retry] == [
        (RETRY_LABEL, "created"),  # the first call
        (RETRY_LABEL, "failed"),  # the repeat: Gorelo answered the first ticket, nothing was created
        (f"{RETRY_LABEL} with another title", "failed"),  # the refused twin
    ]
    assert "nothing was created" in retry[1]["reason"] and "idempotency_key" in retry[2]["reason"]
    assert [r.label for r in records(report, "ticket")] == [f"{RUN} plain ticket", f"{RUN} backdated ticket", RETRY_LABEL]
    assert report.summary["unresolved_intents"] == 0 and fake.leftovers() == []
    # the cleanup removed the retry ticket like the other two
    assert len([k for k in area_ops(fake, report)["cleanup"] if k == "DELETE /v1/tickets/{ticketId}"]) == 3


async def test_tickets_a_search_that_lags_behind_the_retry_ticket_is_asked_again(run):
    fake = FakeGorelo()
    original = fake.handlers["GET /v1/tickets"]
    left = [1]

    def lags_once(q):
        if q.query.get("Query") == RETRY_LABEL and left[0] > 0:
            left[0] -= 1
            return paged_envelope([])
        return original(q)

    fake.handlers["GET /v1/tickets"] = lags_once
    report = await run(fake, areas=["tickets"])
    assert report.ok, results(report)["tickets"].detail
    assert f"search_tickets listed the ticket titled {RETRY_LABEL!r} on attempt 2" in results(report)["tickets"].notes
    searches = [r for r in fake.mock.requests if r.method == "GET" and r.path == "/v1/tickets" and r.query.get("Query") == RETRY_LABEL]
    assert len(searches) == 3  # the empty one, the one that found it, and the one after the refused twin


async def test_tickets_a_search_that_never_finds_the_retry_ticket_fails_the_area_after_three_tries(run):
    fake = FakeGorelo()
    original = fake.handlers["GET /v1/tickets"]
    fake.handlers["GET /v1/tickets"] = lambda q: paged_envelope([]) if q.query.get("Query") == RETRY_LABEL else original(q)
    report = await run(fake, areas=["tickets"])
    found = results(report)["tickets"]
    assert found.status == "FAIL" and f"search_tickets lists 0 ticket(s) titled {RETRY_LABEL!r} after the repeated create_ticket" in found.detail
    searches = [r for r in fake.mock.requests if r.method == "GET" and r.path == "/v1/tickets" and r.query.get("Query") == RETRY_LABEL]
    assert len(searches) == 3
    assert len(the_retry_posts(fake)) == 2  # the refused twin is never sent: the check came first
    assert fake.leftovers() == []


async def test_tickets_a_repeat_that_creates_a_second_ticket_is_recorded_first_and_then_fails_the_area(run):
    fake = FakeGorelo()

    def ignores_the_key(q):  # a Gorelo that does not know idempotency keys
        ticket = fake.add_ticket(q.json)
        for hook in fake.ticket_hooks:
            hook(ticket)
        return envelope({"Id": ticket["Id"]})

    fake.handlers[TICKET_POST] = ignores_the_key
    report = await run(fake, areas=["tickets"])
    found = results(report)["tickets"]
    assert found.status == "FAIL" and "made a SECOND ticket" in found.detail and "both are in the manifest" in found.detail
    # both are recorded (announced first, created right after), so the cleanup removed the two of them
    retry = [r for r in records(report, "ticket") if r.label == RETRY_LABEL]
    assert len(retry) == 2 and retry[0].id != retry[1].id
    assert [i["status"] for i in intents_of(report) if i["label"] == RETRY_LABEL] == ["created", "created"]
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and report.summary["leftovers"] == 0
    # the area stopped at once: no search, no third call
    assert len(the_retry_posts(fake)) == 2 and not any(r.query.get("Query") == RETRY_LABEL for r in fake.mock.requests)
    assert not report.ok and report.exit_code == 1


async def test_tickets_a_repeat_that_answers_the_same_ticket_without_the_replay_header_fails_the_area(run):
    fake = FakeGorelo()
    original = fake.handlers[TICKET_POST]

    def replays_without_saying_so(q):
        answer = original(q)
        return envelope(answer.json()["Data"]) if isinstance(answer, httpx.Response) else answer

    fake.handlers[TICKET_POST] = replays_without_saying_so
    report = await run(fake, areas=["tickets"])
    found = results(report)["tickets"]
    assert found.status == "FAIL" and "answered the same ticket but not with the replay note (note: None)" in found.detail
    assert [t["Title"] for t in fake.tickets.values()].count(RETRY_LABEL) == 1  # nothing was created: it is the first ticket again
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


async def test_tickets_a_search_that_lists_a_second_ticket_with_the_label_fails_the_area_and_the_stray_is_cleaned_up(run):
    fake = FakeGorelo()
    original = fake.handlers[TICKET_POST]

    def replays_and_makes_another(q):
        answer = original(q)
        if isinstance(answer, httpx.Response):  # the replay: it also made a duplicate that the answer does not show
            fake.add_ticket(q.json)
        return answer

    fake.handlers[TICKET_POST] = replays_and_makes_another
    report = await run(fake, areas=["tickets"])
    found = results(report)["tickets"]
    assert found.status == "FAIL" and f"search_tickets lists 2 ticket(s) titled {RETRY_LABEL!r} after the repeated create_ticket" in found.detail
    assert "the 1 other(s) are in the manifest and the cleanup removes them" in found.detail
    assert len([r for r in records(report, "ticket") if r.label == RETRY_LABEL]) == 2  # the stray was recorded by the search
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and report.summary["leftovers"] == 0


async def test_tickets_the_same_key_with_another_title_that_gorelo_accepts_fails_the_area(run):
    fake = FakeGorelo()
    original = fake.handlers[TICKET_POST]

    def accepts_the_other_title(q):
        answer = original(q)
        if isinstance(answer, dict) and answer.get("StatusCode") == 400:  # Gorelo's refusal becomes an acceptance
            return envelope({"Id": fake.add_ticket(q.json)["Id"]})
        return answer

    fake.handlers[TICKET_POST] = accepts_the_other_title
    report = await run(fake, areas=["tickets"])
    found = results(report)["tickets"]
    assert found.status == "FAIL" and "ANOTHER title was accepted" in found.detail and "should refuse it with a 400" in found.detail
    other = [r for r in records(report, "ticket") if r.label == f"{RETRY_LABEL} with another title"]
    assert len(other) == 1  # recorded, so the cleanup removes it
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and not report.ok


@pytest.mark.parametrize(
    "refusal, said",
    [
        (error_envelope(409, [("070205", "The first request with this key is still running.")]), "HTTP 409"),
        (error_envelope(400, [("070101", "Title is too long", "Title")]), "not refused with a 400 that names idempotency_key"),
        (error_envelope(502, [("070502", "The key store is down.")]), "HTTP 502"),
    ],
)
async def test_tickets_the_same_key_refused_for_another_reason_fails_the_area(run, refusal, said):
    fake = FakeGorelo()
    original = fake.handlers[TICKET_POST]

    def refuses_otherwise(q):
        answer = original(q)
        if isinstance(answer, dict) and answer.get("StatusCode") == 400:
            return refusal
        return answer

    fake.handlers[TICKET_POST] = refuses_otherwise
    report = await run(fake, areas=["tickets"])
    found = results(report)["tickets"]
    assert found.status == "FAIL" and "was not refused with a 400 that names idempotency_key" in found.detail and said in found.detail
    assert [t["Title"] for t in fake.tickets.values()].count(RETRY_LABEL) == 1
    assert fake.leftovers() == []


async def test_create_with_repeat_of_settles_an_answer_that_repeats_the_ticket_and_records_any_other_id(run, monkeypatch):
    """Matrix.create(repeat_of=...): the same Id again is no create (the intent is settled as failed, nothing is recorded twice); any
    other Id is recorded like every create."""
    fake = FakeGorelo()
    seen: list = []

    async def area(m):
        label, arguments = await m.ticket_arguments("repeat probe", idempotency_key=f"{RUN}-probe")
        first = await m.create("ticket", label, {"client_id": TEST_CLIENT}, "create_ticket", dict(arguments))
        again = await m.create("ticket", label, {"client_id": TEST_CLIENT}, "create_ticket", dict(arguments), repeat_of=first["Id"])
        other = await m.create(
            "ticket", label, {"client_id": TEST_CLIENT}, "create_ticket", {**arguments, "idempotency_key": f"{RUN}-probe-2"}, repeat_of=first["Id"]
        )
        seen.extend([first["Id"], again["Id"], other["Id"]])

    monkeypatch.setattr(write_matrix, "AREAS", (write_matrix.Area("tickets", area),))
    report = await run(fake)
    assert results(report)["tickets"].status == "pass", results(report)["tickets"].detail
    assert seen[0] == seen[1] and seen[2] != seen[0]
    ledger = [(i["status"]) for i in intents_of(report)]
    assert ledger == ["created", "failed", "created"]
    assert [r.id for r in records(report, "ticket")] == [seen[0], seen[2]]
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


# --------------------------------------------------------------------------
# M4: invoices, a second Draft with a custom number (display_number), renamed and deleted by its Id
# --------------------------------------------------------------------------

FIRST_NUMBER, SECOND_NUMBER = f"{RUN}-A", f"{RUN}-B"


async def test_invoices_the_second_draft_takes_a_custom_number_moves_no_automatic_one_and_is_gone_at_the_end(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    assert report.ok, results(report)["invoices"].detail
    first, second = the_invoice(fake), custom_invoice(fake)
    assert first["Number"] == 1042 and first["DisplayNumber"] == "INV-1042"
    assert second["Number"] is None and second["DisplayNumber"] == SECOND_NUMBER  # renamed: it has no Number, as the update_invoice text says
    assert fake.used_numbers == {"inv-1042", FIRST_NUMBER.casefold(), SECOND_NUMBER.casefold()}  # both custom numbers stay taken for good
    assert next(fake._invoice_numbers) == 1043  # the automatic sequence was not moved by the custom number
    assert ("invoice", first["Id"]) in fake.deleted and ("invoice", second["Id"]) in fake.deleted
    created = next(r for r in fake.mock.requests if r.method == "POST" and r.json.get("DisplayNumber"))
    assert created.json["DisplayNumber"] == FIRST_NUMBER and created.json["StatusId"] == 1 and "RecipientEmails" not in created.json
    assert [r.json for r in fake.mock.requests if r.method == "PATCH"] == [{"DisplayNumber": SECOND_NUMBER}]
    deletes = [r for r in fake.mock.requests if r.method == "DELETE"]
    assert [r.path for r in deletes] == [f"/v1/invoices/{first['Id']}", f"/v1/invoices/{second['Id']}"]
    assert not any(r.query.get("Number") for r in fake.mock.requests[-3:])  # the second delete is by Id: no lookup by Number
    # the second Draft was announced first, recorded the moment create_invoice answered, and its rename is in the record
    record = next(r for r in records(report, "invoice") if r.label == CUSTOM_LABEL)
    assert record.details == {"status_id": 1, "number": None, "display_number": SECOND_NUMBER}
    assert record.cleaned and record.outcome == "deleted by the write matrix (delete_invoice by invoice_id, Draft)"
    assert [i["status"] for i in intents_of(report) if i["kind"] == "invoice"] == ["created", "created"]
    notes = results(report)["invoices"].notes
    assert f"custom invoice number: DisplayNumber {FIRST_NUMBER!r}, Number None (published: a custom number has no Number, not measured); the automatic sequence is not moved by it (published)" in notes
    assert report.summary == {"created": 2, "cleaned": 2, "leftovers": 0, "undeletable": 0, "unresolved_intents": 0}


async def test_invoices_the_second_draft_is_listed_by_its_custom_number(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    assert report.ok
    searches = [r.query["Query"] for r in fake.mock.requests if r.path == "/v1/invoices" and r.method == "GET" and "Query" in r.query]
    assert searches == [LABEL, LABEL, FIRST_NUMBER]  # the first Draft by the label (twice), the second by its custom number


async def test_invoices_a_custom_number_that_the_list_shows_late_is_asked_for_again_and_the_note_says_by_what(run):
    fake = FakeGorelo()
    original = fake.handlers["GET /v1/invoices"]
    left = [1]

    def lags_for_the_custom_number(q):
        if q.query.get("Query") == FIRST_NUMBER and left[0] > 0:
            left[0] -= 1
            return paged_envelope([])
        return original(q)

    fake.handlers["GET /v1/invoices"] = lags_for_the_custom_number
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    assert report.ok, results(report)["invoices"].detail
    assert "list_invoices listed the new invoice (query: the custom display number) on attempt 2" in results(report)["invoices"].notes


async def test_invoices_a_display_number_that_is_not_the_one_sent_fails_the_area_and_the_cleanup_removes_the_invoice(run):
    fake = FakeGorelo()

    def stores_another_number(invoice):
        if invoice["DisplayNumber"] == FIRST_NUMBER:
            invoice["DisplayNumber"] = "INV-9999"

    fake.on_invoice_created(stores_another_number)
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    found = results(report)["invoices"]
    assert found.status == "FAIL" and f"create_invoice DisplayNumber (custom number): expected '{FIRST_NUMBER}', got 'INV-9999'" in found.detail
    # recorded before any check, so the cleanup deleted it (it has no Number: the raw DELETE backstop)
    assert fake.leftovers() == [] and report.summary["leftovers"] == 0 and report.summary["unresolved_intents"] == 0
    assert not any(r.method == "PATCH" for r in fake.mock.requests)  # the area stopped before the rename
    assert report.refused == 0 and not report.ok


async def test_invoices_a_custom_number_that_was_used_before_is_refused_and_nothing_is_left_announced(run):
    fake = FakeGorelo()
    fake.used_numbers.add(FIRST_NUMBER.casefold())  # an earlier invoice of the account took it (deleted ones count too)
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    found = results(report)["invoices"]
    # the fake's status and code for a taken number are its own words (nothing published or measured gives them): any 4xx will do
    assert found.status == "FAIL" and "create_invoice" in found.detail and re.search(r"HTTP 4\d\d", found.detail) and "display_number" in found.detail
    assert len(records(report, "invoice")) == 1  # only the first Draft: the refused create made nothing
    assert [i["status"] for i in intents_of(report) if i["kind"] == "invoice"] == ["created", "failed"]
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and report.refused == 0


async def test_invoices_a_rename_that_does_not_show_in_the_read_back_fails_the_area_and_the_invoice_is_removed(run):
    fake = FakeGorelo()
    original = fake.handlers["PATCH /v1/invoices/{invoiceId}"]

    def accepts_and_changes_nothing(q):
        invoice = fake.live_invoice(q)
        return envelope(fake.served(invoice))  # the number stays what it was

    fake.handlers["PATCH /v1/invoices/{invoiceId}"] = accepts_and_changes_nothing
    assert original is not accepts_and_changes_nothing
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    found = results(report)["invoices"]
    assert found.status == "FAIL" and "update_invoice" in found.detail
    assert custom_invoice(fake)["DisplayNumber"] == FIRST_NUMBER
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and not report.ok


async def test_invoices_a_delete_by_id_that_answers_another_status_fails_the_area(run):
    fake = FakeGorelo()
    original = fake.handlers["DELETE /v1/invoices/{invoiceId}"]
    answered = []

    def says_void(q):
        answer = original(q)
        if not answered and fake.invoices[fake.part(q, 3)]["Reference"] == CUSTOM_LABEL:
            answered.append(1)
            answer = envelope({"Id": fake.part(q, 3), "StatusId": 4})  # deleted for real, but the answer says Void
        return answer

    fake.handlers["DELETE /v1/invoices/{invoiceId}"] = says_void
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    found = results(report)["invoices"]
    assert found.status == "FAIL" and "delete_invoice (by invoice_id) StatusId (Deleted): expected 6, got 4" in found.detail
    # the invoice is gone in the fake, was not marked cleaned by the area, and the cleanup settled it
    assert ("invoice", custom_invoice(fake)["Id"]) in fake.deleted
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


async def test_invoices_a_delete_by_id_that_answers_another_invoice_fails_the_area(run):
    fake = FakeGorelo()
    original = fake.handlers["DELETE /v1/invoices/{invoiceId}"]
    answered = []

    def answers_for_another(q):
        answer = original(q)
        if not answered and fake.invoices[fake.part(q, 3)]["Reference"] == CUSTOM_LABEL:
            answered.append(1)
            return envelope({"Id": "00000000-0000-4000-8000-000000000001", "StatusId": 6})  # deleted for real, the answer names another
        return answer

    fake.handlers["DELETE /v1/invoices/{invoiceId}"] = answers_for_another
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    found = results(report)["invoices"]
    assert found.status == "FAIL" and "delete_invoice (by invoice_id) answered with another invoice's Id" in found.detail, found.detail
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


async def test_invoices_without_the_first_drafts_number_the_area_ends_before_the_second_draft(run):
    fake = FakeGorelo()
    fake.on_invoice_created(lambda invoice: invoice.update(Number=None))  # no Number: delete_invoice cannot find it
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    assert report.ok, results(report)["invoices"].detail
    assert area_ops(fake, report)["invoices"] == GOLDEN["invoices"][:7]  # as before: the cleanup removes it with its raw DELETE
    assert len(fake.invoices) == 1 and not any(r.method == "PATCH" for r in fake.mock.requests)


async def test_invoices_the_rename_needs_the_guard_area_and_a_run_without_it_stops_at_the_guard(run, monkeypatch):
    fake = FakeGorelo()
    monkeypatch.setattr(write_matrix, "INVOICES_GUARD_AREAS", ())  # as if --with-invoices opened nothing
    report = await run(fake, areas=["invoices"], with_invoices=True, clock=lambda: CLOCK)
    found = results(report)["invoices"]
    assert found.status == "FAIL" and report.refused == 1 and "invoice_update" in found.detail
    assert not any(r.method == "PATCH" for r in fake.mock.requests)  # the guard refused it: nothing was sent
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0  # the second Draft is removed by the cleanup


@pytest.mark.parametrize(
    "options, opened",
    [
        ({"with_invoices": True}, ["invoice_update"]),
        ({"with_invoices": True, "with_invoice_update": True}, ["invoice_update"]),  # not twice
        ({"with_items": True}, []),
        ({}, []),
    ],
)
async def test_a_run_opens_the_invoice_update_guard_area_only_for_the_invoices_flag(run, monkeypatch, options, opened):
    captured: list = []
    real = write_matrix.LiveGuard

    class Spy(real):
        def __init__(self, *args, **kwargs):
            captured.append(kwargs.get("allow_areas"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(write_matrix, "LiveGuard", Spy)
    await run(FakeGorelo(), areas=["clients"], **options)
    assert captured == [opened]


def test_the_invoice_tools_include_update_invoice_and_a_plain_run_does_not_offer_it():
    assert "update_invoice" in write_matrix.INVOICE_TOOLS and "update_invoice" in write_matrix.MATRIX_TOOLS
    assert "update_invoice" not in write_matrix.tools_for(False, False)  # no flag, no invoice tool
    assert "update_invoice" in write_matrix.tools_for(False, True)
    assert "update_invoice" in write_matrix.tools_for(False, False, opt_in=["invoice_update"])  # its own area still opens it
    assert "update_invoice" not in write_matrix.tools_for(False, False, True)  # the approved invoice run has a tool set of its own
    assert "update_ticket_comment" in write_matrix.tools_for(False, False)  # the comment edit is always on


# --------------------------------------------------------------------------
# M5: items, SKUs and a bundle
# --------------------------------------------------------------------------


async def test_items_the_product_takes_a_sku_then_another_and_the_bundle_holds_it_and_goes_first(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["items"], with_items=True)
    assert report.ok, results(report)["items"].detail
    assert area_ops(fake, report)["items"] == GOLDEN["items"]
    posts = [r.json for r in fake.mock.requests if r.method == "POST"]
    product, bundle = posts
    assert product["Sku"] == f"{RUN}-P" and product["TypeId"] == 1 and bundle["Sku"] == f"{RUN}-B" and bundle["TypeId"] == 2
    assert bundle["ClientId"] == TEST_CLIENT and bundle["Name"] == f"{RUN} item bundle"
    held = fake.items  # both are deleted: the dict keeps them
    product_id, bundle_id = list(held)
    assert bundle["SubItems"] == [{"ItemId": product_id, "Quantity": 1.0}]  # the product is the only sub-item
    assert held[product_id]["Sku"] == f"{RUN}-Q"  # renamed by the update
    assert held[bundle_id]["Sku"] == f"{RUN}-B" and held[bundle_id]["Number"] is None and held[product_id]["Number"] is None
    patches = [r.json for r in fake.mock.requests if r.method == "PATCH"]
    assert patches == [{"Description": f"{RUN} item: updated", "UnitPrice": 2.0}, {"Sku": f"{RUN}-Q"}]
    # the bundle is deleted BEFORE the product that it holds
    assert [r.path for r in fake.mock.requests if r.method == "DELETE"] == [f"/v1/items/{bundle_id}", f"/v1/items/{product_id}"]
    # the manufacturer is never sent, by the update or by either create (Gorelo would add the name to its list for good)
    assert not any("Manufacturer" in (r.json or {}) for r in fake.mock.requests)
    notes = results(report)["items"].notes
    assert any(n.startswith("create_item Number: None (published: a new item has none") for n in notes)
    assert any(n.startswith("create_item bundle: SubItems holds the product as its only sub-item; Number None") for n in notes)
    assert [r.details for r in records(report, "item")] == [{"client_id": TEST_CLIENT}] * 2
    assert all(r.cleaned and r.outcome.startswith("deleted by the write matrix (delete_item") for r in records(report, "item"))
    assert report.summary == {"created": 2, "cleaned": 2, "leftovers": 0, "undeletable": 0, "unresolved_intents": 0}


async def test_items_when_the_area_stops_after_the_bundle_the_cleanup_deletes_the_bundle_before_the_product(run):
    """Gorelo may refuse to delete a product that a live bundle holds (what it answers is not published or measured, and the fake does
    not invent it), so the ORDER is what is pinned: the cleanup deletes in reverse creation order, the bundle first."""
    fake = FakeGorelo()
    original = fake.handlers["POST /v1/items"]

    def stores_no_sku_on_the_bundle(q):
        answer = original(q)
        if q.json["TypeId"] == 2:
            fake.items[answer["Data"]["Id"]]["Sku"] = None
        return answer

    fake.handlers["POST /v1/items"] = stores_no_sku_on_the_bundle
    report = await run(fake, areas=["items"], with_items=True)
    found = results(report)["items"]
    assert found.status == "FAIL" and not any(r.method == "DELETE" for r in fake.mock.requests[: found.requests])  # the area deleted nothing
    product_id, bundle_id = list(fake.items)
    assert [r.path for r in fake.mock.requests if r.method == "DELETE"] == [f"/v1/items/{bundle_id}", f"/v1/items/{product_id}"]
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and report.summary["leftovers"] == 0


async def test_items_a_refused_bundle_fails_the_area_quoting_status_code_and_field_and_the_product_is_cleaned_up(run):
    fake = FakeGorelo()
    original = fake.handlers["POST /v1/items"]
    posts = []

    def refuses_the_bundle(q):
        posts.append(q.json["TypeId"])
        if q.json["TypeId"] == 2:
            return error_envelope(400, [("070101", "SubItems must hold products only.", "SubItems")])
        return original(q)

    fake.handlers["POST /v1/items"] = refuses_the_bundle
    report = await run(fake, areas=["items"], with_items=True)
    found = results(report)["items"]
    assert found.status == "FAIL" and posts == [1, 2]
    assert "Gorelo refused create_item for the bundle (HTTP 400, code 070101, field sub_items: " in found.detail
    assert "the bundle was not tested and the product is left to the cleanup" in found.detail
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0 and report.refused == 0  # the cleanup deleted the product
    assert [i["status"] for i in intents_of(report) if i["kind"] == "item"] == ["created", "failed"]
    assert len(records(report, "item")) == 1 and not any(r.method == "DELETE" and "/items/" in r.path for r in fake.mock.requests[: found.requests])


async def test_items_a_refusal_that_is_not_a_clean_4xx_is_not_turned_into_a_bundle_note(run):
    fake = FakeGorelo()
    original = fake.handlers["POST /v1/items"]

    def breaks_on_the_bundle(q):
        if q.json["TypeId"] == 2:
            return error_envelope(500, [("070500", "boom")])
        return original(q)

    fake.handlers["POST /v1/items"] = breaks_on_the_bundle
    report = await run(fake, areas=["items"], with_items=True)
    found = results(report)["items"]
    assert found.status == "FAIL" and "Gorelo refused create_item for the bundle" not in found.detail and "HTTP 500" in found.detail
    # a 500 may have created the bundle: its intent stays open, for the cleanup to look for by its label
    assert [i["status"] for i in intents_of(report) if i["kind"] == "item"] == ["created", "open"]
    assert report.summary["unresolved_intents"] == 1


@pytest.mark.parametrize("which", ["product", "bundle"])
async def test_items_a_sku_that_is_not_the_one_sent_fails_the_area(run, which):
    fake = FakeGorelo()
    if which == "product":
        original = fake.handlers["POST /v1/items"]

        def stores_another_sku(q):
            answer = original(q)
            fake.items[answer["Data"]["Id"]]["Sku"] = "OTHER" if q.json["TypeId"] == 1 else q.json["Sku"]
            return answer

        fake.handlers["POST /v1/items"] = stores_another_sku
        said = f"create_item Sku: expected '{RUN}-P', got 'OTHER'"
    else:
        original = fake.handlers["POST /v1/items"]

        def stores_another_bundle_sku(q):
            answer = original(q)
            if q.json["TypeId"] == 2:
                fake.items[answer["Data"]["Id"]]["Sku"] = None
            return answer

        fake.handlers["POST /v1/items"] = stores_another_bundle_sku
        said = f"create_item Sku (bundle): expected '{RUN}-B', got None"
    report = await run(fake, areas=["items"], with_items=True)
    found = results(report)["items"]
    assert found.status == "FAIL" and said in found.detail, found.detail
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


async def test_items_a_new_sku_that_the_update_does_not_apply_fails_the_area(run):
    fake = FakeGorelo()
    original = fake.handlers["PATCH /v1/items/{itemId}"]

    def drops_the_sku(q):
        return original(SimpleNamespace(**{**vars(q), "json": {k: v for k, v in q.json.items() if k != "Sku"}}))

    fake.handlers["PATCH /v1/items/{itemId}"] = drops_the_sku
    report = await run(fake, areas=["items"], with_items=True)
    found = results(report)["items"]
    assert found.status == "FAIL" and f"update_item Sku: expected '{RUN}-Q', got '{RUN}-P'" in found.detail
    assert fake.leftovers() == [] and report.summary["unresolved_intents"] == 0


async def test_items_the_manufacturer_is_never_sent_whatever_the_area_does(run):
    fake = FakeGorelo()
    report = await run(fake, areas=["items", "invoices"], with_items=True, with_invoices=True, clock=lambda: CLOCK)
    assert report.ok
    assert not any("Manufacturer" in (r.json or {}) for r in fake.mock.requests) and report.refused == 0


# --------------------------------------------------------------------------
# The texts the operator reads
# --------------------------------------------------------------------------


def test_the_help_and_the_skip_reasons_say_what_the_flags_now_do(capsys):
    with pytest.raises(SystemExit):
        write_matrix.main(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "creates and deletes two Draft invoices on the test client: the first uses up one invoice number, the second takes a custom number that stays taken and moves no automatic one" in text
    assert "creates, updates and deletes a catalog product on the test client, and creates and deletes a bundle that holds it" in text
    # the wording other tests and documents pin: a Draft uses up an invoice number, and an item is a catalog product (and, since 1.7.5, a bundle that holds it)
    assert "uses up one invoice number" in write_matrix.INVOICES_SKIP_REASON
    assert write_matrix.ITEMS_SKIP_REASON == "not live-tested by default: creates and deletes a catalog product and a bundle that holds it on the test client"


def test_the_docstring_names_the_new_steps_and_the_request_lists_hold_them():
    doc = " ".join(write_matrix.__doc__.split())
    for text in (
        "update_ticket_comment on it (the new label as body: the same Id comes back, the body shows the new text and UpdatedOn is set)",
        "update_ticket_comment on that PUBLIC comment (Gorelo must refuse it with HTTP 409",
        "a second public comment with send_email=false (EmailInfo.Status must read null",
        "update_ticket(send_email=...) WITHOUT status_id is refused by the tool before any request",
        "a retry ticket (always on): create_ticket with an idempotency_key built from the run id",
        "the same key with another title, which must be refused with a 400 that names idempotency_key",
        "create_invoice with display_number `<run id>-A`",
        "update_invoice display_number `<run id>-B`",
        "delete_invoice by invoice_id (expected status Draft, confirm=true; the answer says StatusId 6)",
        "create_item (product scoped to the test client, with sku `<run id>-P`",
        "delete_item of the bundle FIRST, then of the product (confirm=true)",
        "INVOICES_GUARD_AREAS",
    ):
        assert text in doc, text
    assert "the invoice numbers used up by invoice_update (two Drafts), by the invoices area (one automatic number, and two custom ones that stay taken for good)" in doc

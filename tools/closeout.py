"""close_out_ticket: log the time, post a private note and set the status of one ticket in one call (toolset "time").

    close_out_ticket    write    POST /v1/time-entries, then (optional) POST /v1/tickets/{ticketId}/comments with a PRIVATE
                                 comment, then PATCH /v1/tickets/{ticketId} with the new status; every write is read back

Why one tool: the owner's production journal shows "log time, add a private note, set the status" as three or more separate calls
about 35 times in 30 days, and Gorelo refuses time on a closed ticket (409), so the order matters: the time first, the status last.

Ops (each exists in spec/spec_index.json, none is forbidden; keep the list in step with ops=[...] below):

    reads before any write
      GET /v1/tickets                      a ticket number or display number (tools/_ticket_ref.py); never for a GUID
      GET /v1/tickets/{ticketId}           the ticket's status, and auto_service_line (its ClientId, LocationId, own service line)
      GET /v1/tickets/statuses             once: the status list (the ticket's base status, and an unknown status_id)
      GET /v1/time-entries                 the entries of this ticket and user, to refuse a repeat (always: the start is started_on, or
                                           ended_on minus actual_hours)
      GET /v1/contracts                    auto_service_line (not read when the ticket has its own service line)
    writes, in this fixed order, each read back
      POST /v1/time-entries                      + GET /v1/time-entries/{timeEntryId}
      POST /v1/tickets/{ticketId}/comments       + GET /v1/tickets/{ticketId}/comments/{commentId}   (only with note)
      PATCH /v1/tickets/{ticketId}               + GET /v1/tickets/{ticketId}

Rules that shape the code:

* Every input is checked BEFORE the first write, with the functions of the single tools (`_plan_entry` and the service line and
  write functions of tools/time_entries.py): the time fields, the ticket reference, status_id, the note. Then the ticket is resolved
  and read, a ticket whose status already has the Closed base status (4) is refused (Gorelo refuses time on a closed ticket;
  the refusal gives the path that keeps the closing date, and no path when the ticket has no client), the status list is read
  once and an unknown status_id is refused, and a target whose base status is New is refused
  when the ticket has already left New (Gorelo: "A ticket that has left New cannot be moved back to New", measured 2026-12-15;
  the same status as the current one is allowed, no published or measured rule refuses it). The entries of that ticket and user
  are then read and a repeat (same user, same start, compared to the second) is refused, because a repeat of this tool would log
  the time twice. The start is always known: started_on, else ended_on minus actual_hours (Gorelo derives the third value of
  the three the same way; the tool needs at least two).
* note and time_comment are scanned, before any request, with the known triggers of Gorelo's web firewall (the patterns and the
  quoting of tools/documents.py): a block of the note POST would come AFTER the time entry was written.
* The note is ALWAYS a Private comment: ConversationTypeId is the constant of the private type, there is no conversation_type,
  conversation_id, send_email or created_on parameter for it, so this tool has no way to post a Public, side conversation or approval
  comment and the note emails nobody.
* send_email goes to the status change exactly as update_ticket sends it: only when given (None sends nothing, so Gorelo's own
  default applies: the contact is emailed when the account emails that status).
* The whole run, from the first read to the last read-back, holds the one lock of the ticket (tools/_locks.py, taken after the
  ticket is resolved to its GUID, so TCK-1234 and the GUID share it, and shared with update_ticket). A second call on the same
  ticket waits, then meets the refusals above (a repeat, an already Closed ticket) instead of writing the time, the note and the
  status a second time. The lock covers this server process only. billable_status_id is required here (a call without it was
  billed by Gorelo's own default, which the tool text says is never guessed): it is refused before any request.
* A step that fails, or that Gorelo does not confirm (the client's write-unconfirmed error), stops the run at once. No step is ever
  retried and no earlier step is undone. The error says which step stopped and why (Gorelo's message kept), what was done (with
  ids), what was not done, and that close_out_ticket must not be called again (a repeat would log the time twice). The error never
  tells the caller to "repeat the call" or to retry: a firewall block (HTTP 403 HTML page) says what was blocked, that nothing of
  that step was saved, and the fixed next step (the note: reword it, post it with create_ticket_comment; the status: update_ticket).
* With the tickets toolset off this tool still works: it declares the ticket operations it needs itself, so it does not depend on
  list_ticket_statuses, create_ticket_comment or update_ticket being registered. The ids it needs (status_id) then have to come from
  the user, and the next-step advice in an error names tools that are not there; with the toolset on the advice is right.
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastmcp import Context
from fastmcp.exceptions import ToolError
from pydantic import Field, Strict

from gorelo_client import GoreloAPIError, GoreloClient
from spec import SpecViolation
from tools._common import (
    StrictBool,
    StrictId,
    build_body,
    client_of,
    created_id,
    describe_value,
    expect_object,
    format_gorelo_error,
    gorelo_tool,
    non_empty,
    positive_id,
    reread_after_write,
)
from tools._locks import record_lock
from tools._ticket_ref import TICKET_LIST_OP, check_ticket_reference, resolve_ticket_id
from tools.conversations import COMMENT_FIELDS, CONVERSATION_TYPE_IDS, CREATE_COMMENT, GET_COMMENT
from tools.documents import FirewallTriggerInBody, _refuse_firewall_triggers
from tools.tickets import BASE_STATUS_CLOSED, BASE_STATUS_NEW, OP_GET, OP_STATUSES, OP_UPDATE, UPDATE_FIELDS
from tools.time_entries import (
    CREATE_FIELDS,
    CREATE_OP,
    CONTRACTS_OP,
    GET_OP as ENTRY_GET_OP,
    LIST_OP as ENTRY_LIST_OP,
    _choose_service_line,
    _plan_entry,
    _post_time_entry,
    _service_line_advice,
    _with_advice,
)

TOOL = "close_out_ticket"
PRIVATE_TYPE_ID = CONVERSATION_TYPE_IDS["private"]  # the only type this tool can post
ENTRY_PAGE_SIZE = 200

# The parameter of close_out_ticket for each body field it can send, so a Gorelo 400 names the parameter to fix. time_comment is
# the invoice-visible text of the time entry (Comment); note is the Body of the private comment.
FIELD_MAP = {
    "ticket_id": "TicketId",
    "user_id": CREATE_FIELDS["user_id"],
    "started_on": CREATE_FIELDS["started_on"],
    "ended_on": CREATE_FIELDS["ended_on"],
    "actual_hours": CREATE_FIELDS["actual_hours"],
    "billable_status_id": CREATE_FIELDS["billable_status_id"],
    "billing_role_id": CREATE_FIELDS["billing_role_id"],
    "work_type_id": CREATE_FIELDS["work_type_id"],
    "service_line_id": CREATE_FIELDS["service_line_id"],
    "time_comment": CREATE_FIELDS["comment"],
    "note": COMMENT_FIELDS["body"],
    "status_id": UPDATE_FIELDS["status_id"],
    "send_email": UPDATE_FIELDS["send_email"],
}

STEP_LABELS = {"time_entry": "time entry", "note": "private note", "status": "status change"}


def _shape(op: str, detail: str) -> GoreloAPIError:
    """A successful READ whose answer cannot be used. Nothing has been written yet when it is raised."""
    return GoreloAPIError(
        f"{op}: {detail}; refusing to guess, so nothing was written", status=200, op_key=op, kind="shape"
    )


def _moment(text: Any) -> datetime | None:
    """A Gorelo date-time as an aware UTC datetime without fractions (a naive one counts as UTC), None when it is not one."""
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).replace(microsecond=0)


async def _ticket_status_id(client: GoreloClient, ticket: str) -> tuple[int, str, str | None, bool]:
    """The ticket's current status as (Id, label, ClosedOn, has_client) from GET /v1/tickets/{ticketId}: a shape error for
    anything unusable. ClosedOn is the text Gorelo sent, None when it sent none; has_client is False when ClientId is null."""
    data = await client.get_one(OP_GET, path_params={"ticketId": ticket}, tool=TOOL)
    if not isinstance(data, dict):
        raise _shape(OP_GET, f"Data is {describe_value(data)}, not the ticket")
    status = data.get("Status")
    status_id = status.get("Id") if isinstance(status, dict) else None
    if not isinstance(status_id, int) or isinstance(status_id, bool):
        raise _shape(OP_GET, f"the ticket's Status is {describe_value(status)}, not an object with a whole number Id")
    name = status.get("Name")
    label = data.get("DisplayNumber") or data.get("Number") or ticket
    closed_on = data.get("ClosedOn")
    return (
        status_id,
        f"{label} (status {name.strip() if isinstance(name, str) and name.strip() else status_id})",
        closed_on.strip() if isinstance(closed_on, str) and closed_on.strip() else None,
        data.get("ClientId") is not None,
    )


def _already_closed_text(ticket_label: str, status_id: int, closed_on: str | None, has_client: bool = True) -> str:
    """The refusal for a Closed ticket: nothing left to do after a close-out, else the path that keeps the closing date. A ticket
    with no client gets no path: Gorelo refuses time on it, open or closed."""
    if not has_client:
        return (
            f"ticket_id: ticket {ticket_label} is already Closed and has no client, and Gorelo refuses time on a ticket without a "
            "client, so no time can be logged on it. Do not reopen it for that: ask the user. Nothing was written"
        )
    date = f"closed_on={closed_on}" if closed_on else "closed_on set to the ticket's ClosedOn (get_ticket)"
    return (
        f"ticket_id: ticket {ticket_label} is already Closed. If this close-out was just done, nothing is left to do: check "
        "list_time_entries. If the ticket only needs time, do not call close_out_ticket: ask the user, then update_ticket to an "
        "open status other than New with send_email=false, create_time_entry (Gorelo refuses time on a closed ticket), then "
        f"update_ticket back to status_id={status_id} with {date} (that keeps the closing date and emails nobody). Reopen it and "
        "call close_out_ticket only when it should count as closed today. Nothing was written"
    )


def _status_row(rows: list[Any], status_id: int) -> dict[str, Any] | None:
    for row in rows:
        if isinstance(row, dict) and row.get("Id") == status_id and not isinstance(row.get("Id"), bool):
            return row
    return None


def _check_status_list(rows: Any) -> list[Any]:
    if not isinstance(rows, list):
        raise _shape(OP_STATUSES, f"Data is {describe_value(rows)}, not a list of statuses")
    return rows


def _base_id(row: dict[str, Any]) -> int:
    base = row.get("BaseStatus")
    base_id = base.get("Id") if isinstance(base, dict) else None
    if not isinstance(base_id, int) or isinstance(base_id, bool):
        raise _shape(OP_STATUSES, f"status {row.get('Id')} has no readable BaseStatus.Id")
    return base_id


def _is_closed(row: dict[str, Any]) -> bool:
    return _base_id(row) == BASE_STATUS_CLOSED


def _status_name(row: dict[str, Any]) -> str:
    name = row.get("Name")
    return f"{row.get('Id')} {name.strip()}" if isinstance(name, str) and name.strip() else str(row.get("Id"))


def _status_choices(rows: list[Any]) -> str:
    return ", ".join(
        f"{row['Id']} {row.get('Name')}" for row in rows if isinstance(row, dict) and isinstance(row.get("Id"), int)
    )


def _instant(text: Any) -> datetime | None:
    """A Gorelo date-time as an aware UTC datetime, fractions kept (a naive one counts as UTC), None when it is not one."""
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _entry_start(plan: Any) -> tuple[datetime, bool]:
    """The start of the entry this call would log, and whether it was derived: started_on, else ended_on minus actual_hours (the
    tool needs two of the three, and Gorelo derives the third from them the same way). Local, zero requests."""
    if plan.started is not None:
        return _instant(plan.started), False
    if plan.ended is None or plan.hours is None:
        raise ValueError("started_on, ended_on and actual_hours: cannot find the start without started_on or both of the others")
    try:
        return _instant(plan.ended) - timedelta(hours=plan.hours), True
    except OverflowError:
        raise ValueError(
            f"actual_hours: {plan.hours!r} is too large: ended_on minus actual_hours falls outside the dates that can be represented"
        ) from None


def _shown(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


async def _refuse_a_repeat(
    client: GoreloClient,
    ticket: str,
    user: int,
    wanted: datetime,
    derived: bool,
    status_id: int | None = None,
    send_email: bool | None = None,
) -> None:
    """Refuse when this user already has a time entry on this ticket with the same start (to the second): a repeat would log the
    time twice. `wanted` is started_on, or ended_on minus actual_hours when started_on was not given (`derived`). The advice to
    set the status by hand carries the status_id and send_email of this call."""
    scan = await client.get_all(
        ENTRY_LIST_OP,
        query={"TicketIds": ticket, "UserIds": str(user)},
        page_size=ENTRY_PAGE_SIZE,
        tool=TOOL,
    )
    if not scan.complete or scan.count_mismatch:
        raise _shape(ENTRY_LIST_OP, f"the time entries of this ticket and user were not read completely ({len(scan.items)} rows)")
    for row in scan.items:
        if not isinstance(row, dict):
            raise _shape(ENTRY_LIST_OP, f"a time entry row is {describe_value(row)}, not an object")
        owner = row.get("User")
        owner_id = owner.get("Id") if isinstance(owner, dict) else row.get("UserId")
        if isinstance(owner_id, int) and not isinstance(owner_id, bool) and owner_id != user:
            continue  # another user's entry. A row whose owner cannot be read is the queried user's: the read is filtered by UserIds
        found = _instant(row.get("StartedOn"))
        if found is None:
            raise _shape(
                ENTRY_LIST_OP,
                f"time entry {row.get('Id')} of this ticket and user has a StartedOn that cannot be read, so the check for a repeat "
                "could not be made. Check list_time_entries by hand, then use create_time_entry, create_ticket_comment and "
                "update_ticket one by one",
            )
        if abs(found - wanted) < timedelta(seconds=1):
            hours = row.get("ActualHours")
            shown = f", {float(hours)} h" if isinstance(hours, (int, float)) and not isinstance(hours, bool) else ""
            where = (
                f"ended_on minus actual_hours puts the start of this entry at {_shown(wanted)}, and user {user}"
                if derived else f"started_on: user {user}"
            )
            raise ValueError(
                f"{where} already has time entry {row.get('Id')} on this ticket that starts at {_shown(found)}{shown}, "
                "and a repeat of this tool would log the time twice. Nothing was written. If it is the same work, check "
                "list_ticket_comments and get_ticket first and do only what is missing (create_ticket_comment for the "
                f"note, update_ticket for the status{_status_call(status_id, send_email)}); if it is other work, give a different start (started_on)"
            )


def _hours_text(record: dict[str, Any], fallback: float | None) -> str:
    hours = record.get("ActualHours")
    if isinstance(hours, bool) or not isinstance(hours, (int, float)):
        hours = fallback
    return f", {float(hours)} h" if isinstance(hours, (int, float)) and not isinstance(hours, bool) else ""


# Words that invite calling the tool again. A stop text must not hold them: a repeat of close_out_ticket logs the priced time twice.
# The client's texts for some errors end in such advice ("repeat the call", ", then retry", "Retry later.", "repeating it is
# safe"): _stopped builds its own sentence for those kinds and strips what is left.
_INVITATIONS = (
    re.compile(r",? then retry\b", re.IGNORECASE),
    re.compile(r"\s*Retry later\.", re.IGNORECASE),
    re.compile(r"\s*Verify with a read before retrying\.", re.IGNORECASE),
    re.compile(r"\s*This was a read, so retrying is safe\.", re.IGNORECASE),
)
# the shape errors of created_id and expect_object end in "verify it with a read before repeating it": see Next for the check
_VERIFY_FIRST = re.compile(r"verify it with a read before repeating it", re.IGNORECASE)

FIREWALL_TRIGGER_TEXT = "text shaped like an HTML event handler, on<word>= (for example onboot=1)"


def _why(err: Exception, step: str, label: str, advice: str | None, time_comment_sent: bool) -> tuple[str, bool]:
    """(why, unconfirmed) for the stop message: Gorelo's message kept where it carries no invitation to repeat the call."""
    if isinstance(err, GoreloAPIError):
        trace = f" [trace {err.trace_id}]" if err.trace_id else ""
        if err.kind == "firewall":
            what = (
                f"Gorelo's web firewall blocked the {label} (HTTP {err.status}, a block page, not an answer of Gorelo): the "
                f"{label} was not saved. The known trigger ({FIREWALL_TRIGGER_TEXT}) was checked before anything was sent and is "
                "not in the text, so the cause is not known"
            )
            named = {"time_entry": "time_comment" if time_comment_sent else None, "note": "note", "status": None}[step]
            what += (
                f"; tell the user which part of {named} the firewall may object to" if named else "; tell the user, there is no text of "
                "this step to reword"
            )
            return what + "." + trace, False
        if err.kind == "rate_limit":
            return f"Gorelo rate limited the request (HTTP 429) and did not process it: the {label} was not saved{trace}", False
        if err.kind == "transport" and not err.write_unconfirmed:
            return f"the connection to Gorelo was never established, so nothing of the {label} was sent{trace}", False
        text = _with_advice(err, TOOL, FIELD_MAP, advice) if advice else format_gorelo_error(err, TOOL, FIELD_MAP)
        for pattern in _INVITATIONS:
            text = pattern.sub("", text)
        text = _VERIFY_FIRST.sub("check it with a read first (see Next)", text)
        return text, err.write_unconfirmed
    if isinstance(err, (ValueError, SpecViolation)):
        return str(err), False  # refused locally before the request left: nothing was applied
    return f"{type(err).__name__}: {err}", True  # unexpected: whether Gorelo applied it is unknown


# For each step: the read tool that shows whether it was applied, and the single tool that does it by hand.
STEP_CHECK = {"time_entry": "list_time_entries", "note": "list_ticket_comments", "status": "get_ticket"}
STEP_DO = {
    "time_entry": "log the time with create_time_entry",
    "note": "post the note with create_ticket_comment",
    "status": "set the status with update_ticket",
}


def _status_call(status_id: int | None, send_email: bool | None) -> str:
    """The values of the stopped call for the by-hand status change: status_id, and send_email only when it was given."""
    given = [] if status_id is None else [f"status_id={status_id}"]
    if send_email is not None:
        given.append(f"send_email={'true' if send_email else 'false'}")
    return f" ({', '.join(given)})" if given else ""


def _next(
    step: str,
    steps: list[str],
    position: int,
    *,
    unconfirmed: bool,
    firewall: bool,
    time_comment_sent: bool,
    status_id: int | None = None,
    send_email: bool | None = None,
    fixable: bool = True,
) -> str:
    """Next: built from the steps of THIS call that are not done, in order. The stopped step comes first (after a check when it
    is unconfirmed), then the later ones; a note is named only when one was given (it is then in `steps`)."""
    todo = []
    for name in steps[position - 1 :]:
        action = STEP_DO[name]
        if name == "status":
            action += _status_call(status_id, send_email)
        if name == step and firewall and name != "status":
            if name == "note":
                action = "post the note, reworded if the user agrees, with create_ticket_comment"
            elif time_comment_sent:
                action = "log the time, with time_comment reworded if the user agrees, with create_time_entry"
        if name == step == "time_entry" and not firewall and not unconfirmed and fixable:
            action += " (fix what is named above)"
        if name == step and unconfirmed:
            action = (
                f"first check with {STEP_CHECK[name]} whether the {STEP_LABELS[name]} was applied, and only if it was not, "
                f"{action}"
            )
        todo.append(action)
    return "Next: do not call close_out_ticket again; " + ", then ".join(todo) + "."


def _stopped(
    err: Exception,
    *,
    position: int,
    total: int,
    step: str,
    steps: list[str],
    done: list[str],
    advice: str | None,
    time_comment_sent: bool = True,
    status_id: int | None = None,
    send_email: bool | None = None,
    entry: dict[str, Any] | None = None,
) -> ToolError:
    """The one error of a run that stopped at `step`: why (Gorelo's message kept), what was done, what was not, what to do next.
    It never invites a repeat of close_out_ticket. "Done: nothing was written." is said only when nothing was sent or Gorelo
    refused it; with an unconfirmed step and nothing done it says "Done: nothing confirmed." (the step may have been applied)."""
    label = STEP_LABELS[step]
    why, unconfirmed = _why(err, step, label, advice, time_comment_sent)
    firewall = isinstance(err, GoreloAPIError) and err.kind == "firewall"
    # a rate limit or a connection that was never made names no input or state to fix: the same values go in again
    fixable = not (isinstance(err, GoreloAPIError) and err.kind in ("rate_limit", "transport"))
    later = [STEP_LABELS[name] for name in steps[position:]]
    parts = [f"{TOOL} stopped at step {position} of {total} ({label}): {why.rstrip()}"]
    if done:
        parts.append(f"Done: {', '.join(done)}.")
        # the warning and the note of the time entry that was logged are for the user, so a stop must not drop them
        parts.extend(f"Time entry {key}: {entry[key]}" for key in ("warning", "note") if entry and entry.get(key))
    else:
        parts.append("Done: nothing confirmed." if unconfirmed else "Done: nothing was written.")
    if unconfirmed:
        parts.append(f"Not confirmed: the {label} (Gorelo did not confirm it, so it may or may not have been applied).")
        if later:
            parts.append(f"Not done: {', '.join(later)}.")
    else:
        parts.append(f"Not done: {', '.join([label] + later)}.")
    parts.append(
        _next(
            step, steps, position, unconfirmed=unconfirmed, firewall=firewall, time_comment_sent=time_comment_sent,
            status_id=status_id, send_email=send_email, fixable=fixable,
        )
    )
    return ToolError(" ".join(parts))


@gorelo_tool(
    toolset="time",
    kind="write",
    ops=[
        TICKET_LIST_OP,
        OP_GET,
        OP_STATUSES,
        ENTRY_LIST_OP,
        CONTRACTS_OP,
        CREATE_OP,
        ENTRY_GET_OP,
        CREATE_COMMENT,
        GET_COMMENT,
        OP_UPDATE,
    ],
    field_map=FIELD_MAP,
)
async def close_out_ticket(
    ctx: Context,
    ticket_id: Annotated[str | StrictId, Field(description="Ticket GUID, display number (TCK-1234) or number (1234).")],
    status_id: Annotated[StrictId, Field(description="Status to set last (list_ticket_statuses).")],
    user_id: Annotated[StrictId, Field(description="User whose time it is (list_org_users).")],
    started_on: Annotated[
        str | None,
        Field(description="Start (ISO 8601 with UTC offset). Else ended_on minus actual_hours; same user and start as an entry: refused."),
    ] = None,
    ended_on: Annotated[str | None, Field(description="End, later than started_on.")] = None,
    actual_hours: Annotated[float | None, Strict(), Field(gt=0, description="Decimal hours worked, above 0.")] = None,
    billable_status_id: Annotated[
        StrictId | None, Field(description="Required. 1 Billable, 2 No charge, 3 Non-billable. Never guessed: ask the user.")
    ] = None,
    billing_role_id: Annotated[
        StrictId | None,
        Field(description="Billing role (list_billing_roles). Default: ticket's, else user's, else the provider's first."),
    ] = None,
    work_type_id: Annotated[
        StrictId | None,
        Field(description="Work type (list_work_types). Default: ticket's, else user's, else the provider's first."),
    ] = None,
    service_line_id: Annotated[StrictId | None, Field(description="Service line Id (get_contract). Not with no_service_line.")] = None,
    no_service_line: Annotated[bool, Field(description="true bills no contract. Not with service_line_id.")] = False,
    auto_service_line: Annotated[
        StrictBool, Field(description="true: the ticket's own service line, else the one Hourly line that covers it.")
    ] = False,
    time_comment: Annotated[str | None, Field(description="Text of the time entry; it can show on the invoice.")] = None,
    note: Annotated[str | None, Field(description="Private note, HTML, not empty. Always Private: emails nobody.")] = None,
    send_email: Annotated[
        StrictBool | None, Field(description="false skips the status email to the contact; omit to leave Gorelo's default.")
    ] = None,
) -> dict:
    """Close out ONE ticket: log time, add a private note (optional), set the status, in that order.

    Order matters: Gorelo refuses time on a closed ticket, so the status comes last. Give at least two of started_on, ended_on, actual_hours. billable_status_id is never guessed. Refused up front: no billable_status_id, a Closed ticket, an unknown status_id, New once the ticket left New, the same user and start as an entry, on<word>= text (onboot=1) in note or time_comment.
    Side effects: logs priced time; the note is always Private and emails nobody; the status change may email the ticket's contact when the account emails that status (send_email=false skips it; automation may still email).
    A step that fails or is unconfirmed stops the run, and nothing is retried or undone: the error lists what was done. Do NOT call close_out_ticket again; finish with create_ticket_comment and update_ticket.
    """
    check_ticket_reference("ticket_id", ticket_id)
    plan = _plan_entry(
        has_ticket=True,
        task_id=None,
        user_id=user_id,
        started_on=started_on,
        ended_on=ended_on,
        actual_hours=actual_hours,
        billable_status_id=billable_status_id,
        billing_role_id=billing_role_id,
        work_type_id=work_type_id,
        service_line_id=service_line_id,
        no_service_line=no_service_line,
        auto_service_line=auto_service_line,
        comment=time_comment,
        distance=None,
        attachments=None,
        comment_param="time_comment",
    )
    status = positive_id("status_id", status_id)
    if note is not None:
        if not isinstance(note, str):
            raise ValueError("note: must be text")
        non_empty("note", note)
    if send_email is not None and not isinstance(send_email, bool):
        raise ValueError(f"send_email: must be true or false, got {describe_value(send_email)}")
    # Gorelo's web firewall would block the POST of text such as onboot=1 (HTTP 403, nothing saved). The note POST comes AFTER the
    # time entry was written, so the texts are scanned here, before any request, with the patterns the document tools use.
    for param, text in (("time_comment", plan.values["comment"]), ("note", note)):
        if text is not None:
            try:
                _refuse_firewall_triggers(text, tool=TOOL, param=param)
            except FirewallTriggerInBody as refused:
                raise FirewallTriggerInBody(f"{refused} Nothing was written.", refused.log_summary) from None
    if billable_status_id is None:
        raise ValueError(
            "billable_status_id: required here, 1 Billable, 2 No charge or 3 Non-billable; ask the user which (a default "
            "set on the ticket, if any, is in get_ticket, BillingOverride). Nothing was written"
        )
    wanted_start, derived = _entry_start(plan)

    # Every read, then the refusals, all before the first write.
    client = client_of(ctx)
    ticket = await resolve_ticket_id(client, ticket_id, tool=TOOL)
    async with record_lock("ticket", ticket):
        current_id, ticket_label, ticket_closed_on, ticket_has_client = await _ticket_status_id(client, ticket)
        rows = _check_status_list(await client.get_list(OP_STATUSES, tool=TOOL))
        current = _status_row(rows, current_id)
        if current is None:
            raise _shape(OP_STATUSES, f"the ticket's status {current_id} is not in the status list")
        if _is_closed(current):
            raise ValueError(_already_closed_text(ticket_label, current_id, ticket_closed_on, ticket_has_client))
        if _status_row(rows, status) is None:
            raise ValueError(
                f"status_id: {status} is not a status of this account (list_ticket_statuses); valid: {_status_choices(rows)}. "
                "Nothing was written"
            )
        target_base = _base_id(_status_row(rows, status))
        if target_base == BASE_STATUS_NEW and _base_id(current) != BASE_STATUS_NEW:
            raise ValueError(
                f"status_id: status {_status_name(_status_row(rows, status))} has the base status New, and a ticket that has left "
                f"New cannot be moved back to New (Gorelo refuses it with a 400). Ticket {ticket_label} is past New. Nothing was "
                "written. Pick a status whose base status is not New (list_ticket_statuses)"
            )
        await _refuse_a_repeat(client, ticket, plan.values["user_id"], wanted_start, derived, status, send_email)
        values, pick = await _choose_service_line(client, plan, ticket, tool=TOOL)

        steps = ["time_entry"] + (["note"] if note is not None else []) + ["status"]
        done: list[str] = []
        completed: list[str] = []

        # 1. the time entry
        try:
            entry = await _post_time_entry(ctx, client, plan, values, pick, ticket, tool=TOOL)
        except Exception as err:
            advice = (
                _service_line_advice(err, can_auto=not auto_service_line, update=False, from_auto=auto_service_line)
                if isinstance(err, GoreloAPIError)
                else None
            )
            raise _stopped(
                err, position=1, total=len(steps), step="time_entry", steps=steps, done=done, advice=advice,
                time_comment_sent=plan.values["comment"] is not None, status_id=status, send_email=send_email,
            ) from err
        completed.append("time_entry")
        done.append(f"time entry {entry.get('Id')}{_hours_text(entry, plan.hours)}")

        # 2. the private note
        comment_record: dict[str, Any] | None = None
        if note is not None:
            try:
                request = build_body({"body": note, "conversation_type": PRIVATE_TYPE_ID}, COMMENT_FIELDS)
                written = await client.post(
                    CREATE_COMMENT, path_params={"ticketId": ticket}, json_body=request, tool=TOOL
                )
                comment_id = created_id(written, CREATE_COMMENT, tool=TOOL)
                comment_record = await reread_after_write(
                    ctx, GET_COMMENT, path_params={"ticketId": ticket, "commentId": comment_id}, tool=TOOL, written_id=comment_id
                )
            except Exception as err:
                raise _stopped(
                    err, position=2, total=len(steps), step="note", steps=steps, done=done, advice=None,
                    status_id=status, send_email=send_email, entry=entry,
                ) from err
            completed.append("note")
            done.append(f"private note {comment_record.get('Id')}")

        # 3. the status
        try:
            body = build_body({"status_id": status, "send_email": send_email}, UPDATE_FIELDS)
            changed = await client.patch(OP_UPDATE, path_params={"ticketId": ticket}, json_body=body, tool=TOOL)
            expect_object(changed, OP_UPDATE, tool=TOOL)
            ticket_record = await reread_after_write(ctx, OP_GET, path_params={"ticketId": ticket}, tool=TOOL, written_id=ticket)
        except Exception as err:
            raise _stopped(
                err, position=len(steps), total=len(steps), step="status", steps=steps, done=done, advice=None,
                status_id=status, send_email=send_email, entry=entry,
            ) from err
        completed.append("status")

        result: dict[str, Any] = {"completed": completed, "time_entry": entry}
        if comment_record is not None:
            result["note"] = comment_record
        shown = ticket_record.get("Status")
        shown_id = shown.get("Id") if isinstance(shown, dict) else None
        if isinstance(shown_id, int) and not isinstance(shown_id, bool) and shown_id != status:
            ticket_record = dict(ticket_record)
            ticket_record["warning"] = (
                f"the ticket reads back with status {shown_id} and not the requested {status}: check it with "
                "get_ticket (an automation rule may have changed it); the status change was sent once and is not "
                "repeated"
            )
        result["ticket"] = ticket_record
        return result

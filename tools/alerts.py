"""Alerts: post an alert, list and read alerts, set the status of alerts (toolset "core").

Tools:

    post_alert        write  POST /v1/alerts (the new alert is then read back with GET /v1/alerts/{alertId})
    list_alerts       read   GET /v1/alerts
    get_alert         read   GET /v1/alerts/{alertId}
    set_alert_status  write  PATCH /v1/alerts (a ticket number or display number is first looked up with GET /v1/tickets)

Ops owned by this module:

    POST /v1/alerts
    GET /v1/alerts
    GET /v1/alerts/{alertId}
    PATCH /v1/alerts
    GET /v1/tickets

POST /v1/alerts (no trailing slash; the legacy tool used /alerts/) answers 200 with Data {"Id": <uuid>} (CreateAlertResult)
since contract b20ea105cdf6 (first seen 2026-12-18; Gorelo's release notes say to use the Id with GET /v1/alerts/{alertId}). Before it
the answer was Data true, a boolean. post_alert returns the alert read back with GET /v1/alerts/{alertId} (the record as
Gorelo sends it, or {"Id", "warning"} when that read fails, which never raises: the alert exists and the POST is never sent
again). Keys next to Id are ignored. The Id is read back in its canonical lowercase form. Data true (the old answer) still
gives {"ok": true} with no read, so that Gorelo going back to it cannot make a created alert look failed (the bare boolean
used to break the MCP serialization). Every other value of Data (false, null, a number, a string, a list, {} or an Id that
is not a UUID) is the alert-specific "did not confirm" error: the POST was answered 2xx, so the alert may exist. Measured
2026-12-18 to 2026-12-20: production answered 200 and the alerts existed, so the old check for Data true reported a
created alert as unconfirmed. Resource is required here as in the spec (the legacy tool made it optional), and so is
Severity: the spec only requires ClientId, Name and Resource, but a severity nobody chose would be an
invented default, so the tool asks for one. Severity is a STRICT integer: JSON true or "2" is refused
instead of becoming a level, because an alert cannot be taken back.

Severity is Gorelo's AlertSeverity (contract e15cb5a18ec2, 2026-10-02): 1 Critical, 2 Error, 3 Warning,
4 Information. It used to be an AlertLevel enum of the same four numbers without names. Alerts cannot be
deleted through the API, so a mistaken alert can only be dealt with in the Gorelo app.

GET /v1/alerts (new in the same contract, paged like the other 18) lists the alerts of the provider, including
the ones post_alert raised, so a post whose outcome is unknown CAN now be checked by a read. Until 2026-10-02 it
could not, which is why every such outcome (timeout, connection failure, 5xx, an unusable answer, Data that is neither
the new alert's Id nor true) is still reported with alert-specific text instead of the generic "verify with a read" advice: the alert may
already exist, so it must not be posted again until list_alerts has been looked at, and the text says how to look.
One trap is named in that text: a check for an alert that post_alert raised must not filter by client. The spec
says an alert type that carries no client id (Uptime, External and Script alerts) never matches the ClientIds
filter. Production disagrees (live, 2026-10-04): a Script alert whose ClientId was null matched through its device's
client. Nothing was observed for Uptime or External alerts, and an alert raised by post_alert is sent with no device
id, so the advice stays as it is. The client_ids text of list_alerts gives the model both facts: Uptime and External
alerts have no ClientId, so the filter may leave them out (a hedge, not a promise: nothing was observed), and a Script
alert without one matched through its device (the spec text is only pinned in the tests as a fact about the spec).
The filters are StatusIds (new, dismissed, ticketed: the spec of 2026-10-17 names status 2 Dismissed, where the
spec of 2026-10-14 said Ignored, and answers 400 for any other id), TypeIds (the scale published in the parameter
text of the spec, 0 (N/A) for an alert it cannot name, 400 outside 0-20), ClientIds, DeviceIds, CreatedSince (at or
after), CreatedBefore (strictly before) and SortOrder (desc, newest first, is the default). DismissedOn and
DismissedBy are set only while an alert is dismissed.

Contract 05200951c89e (2026-10-22) adds the subject of an alert: POST takes AgentAssetId, CustomAssetId and UptimeId (GUIDs,
"at most one of" them, the asset must belong to ClientId; checked by Gorelo, the tool refuses two at once before any
request) and GET takes AgentAssetIds, CustomAssetIds and UptimeIds. DeviceId and UptimeCheckId on an alert row are
deprecated (AgentAssetId and UptimeId replace them, same values); DeviceIds stays as the deprecated alias of
AgentAssetIds, which Gorelo ignores when AgentAssetIds is sent. PostAlertRequest never had a device or uptime-check
field, so post_alert has no old counterpart to guard.

Contract 6c30770dffc0 (2026-10-29) adds GET /v1/alerts/{alertId} (the same fields as a list row, 404 for an unknown id) and
the bulk PATCH /v1/alerts (UpdateAlertStatusesCommand: AlertIds 1 to 100, StatusId 1 New, 2 Dismissed or 3 Ticketed, TicketId
required with 3 and accepted with nothing else). set_alert_status is that bulk operation (it serves one alert too); the
single-alert PATCH /v1/alerts/{alertId} is deliberately not declared. Each alert's whole stack (the repeats grouped with it in
the alert list) changes with it. A Ticketed alert cannot change status or ticket and a Dismissed alert cannot become Ticketed
(409); one refused alert changes nothing, and an id that is no alert of the account is a 400 that changes nothing. An alert that
already has the status is left alone and is not in UpdatedIds, so a retried request is safe. The status words are the ones
list_alerts takes (ALERT_STATUS_IDS). ticket_id is checked locally before any request: required with ticketed, refused with any
other status. It is a GUID, a number (1234) or a display number (TCK-1234): resolve_ticket_id (tools/_ticket_ref.py) looks a
number up with GET /v1/tickets after the local checks and before the PATCH (a GUID costs no request), and the resolved GUID
is the TicketId of the body. The answer is Gorelo's {UpdatedIds}; an answer without that list is an unconfirmed write.
"""

import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastmcp import Context
from fastmcp.exceptions import ToolError
from pydantic import Field, Strict

from gorelo_client import GoreloAPIError
from tools._common import (
    StrictId,
    build_body,
    clamp_page_size,
    client_of,
    csv_ids,
    describe_value,
    expect_object,
    gorelo_tool,
    guid,
    guids,
    non_empty,
    ok_result,
    paged_result,
    positive_id,
    positive_ids,
    reread_after_write,
    utc_iso,
)
from tools._ticket_ref import TICKET_LIST_OP, resolve_ticket_id

POST_OP = "POST /v1/alerts"
LIST_OP = "GET /v1/alerts"
GET_OP = "GET /v1/alerts/{alertId}"
SET_STATUS_OP = "PATCH /v1/alerts"

# snake_case tool parameter -> PostAlertRequest field.
FIELD_MAP = {
    "name": "Name",
    "client_id": "ClientId",
    "resource": "Resource",
    "severity": "Severity",
    "description": "Description",
    "agent_asset_id": "AgentAssetId",
    "custom_asset_id": "CustomAssetId",
    "uptime_id": "UptimeId",
}

# The three optional subjects of an alert: "at most one of AgentAssetId, CustomAssetId and UptimeId may be sent" (the
# spec text of PostAlertRequest.AgentAssetId); the agent or custom asset "must belong to ClientId" (checked by Gorelo).
SUBJECT_PARAMS = ("agent_asset_id", "custom_asset_id", "uptime_id")

# AlertSeverity: the four values Gorelo accepts, with the names it publishes.
SEVERITY_NAMES = {1: "Critical", 2: "Error", 3: "Warning", 4: "Information"}
SEVERITIES = tuple(SEVERITY_NAMES)
SEVERITY_HELP = "1 Critical, 2 Error, 3 Warning, 4 Information"

# GET /v1/alerts StatusIds: "New=1, Dismissed=2, Ticketed=3. Any other id is a 400." The tool offers the three named statuses as
# words; 0 (the old "Unknown" match-all) is not accepted by Gorelo any more and was never offered.
ALERT_STATUS_IDS = {"new": 1, "dismissed": 2, "ticketed": 3}
STATUS_NAMES = ", ".join(repr(name) for name in ALERT_STATUS_IDS)
# GET /v1/alerts TypeIds, as the spec text of that parameter lists them. "7-17 are device-check alerts, identified by
# their check type rather than by how the alert was raised. 18-20 carry no device or check; Contract and Domain carry a
# subject id, Warranty does not. 0 (N/A) matches an alert this scale cannot name. Any id outside 0-20 is a 400."
ALERT_TYPES = {
    0: "N/A",
    1: "Uptime",
    2: "API",
    3: "Script",
    4: "External",
    5: "Slide",
    6: "Huntress",
    7: "Error Event Log",
    8: "Disk Usage",
    9: "Connectivity",
    10: "Process",
    11: "Service",
    12: "Antivirus",
    13: "Redfish",
    14: "CPU",
    15: "Memory",
    16: "Ping",
    17: "Windows Updates",
    18: "Warranty Expiration",
    19: "Domain Expiration",
    20: "Contract Expiration",
}
TYPE_HELP = ", ".join(f"{name}={key}" for key, name in ALERT_TYPES.items() if key)

# {tool param: Gorelo query name} for every filter of GET /v1/alerts, plus the paging names. The map also turns the
# PropertyName of a Gorelo 400 back into the snake_case param in error messages.
FILTER_FIELDS = {
    "status": "StatusIds",
    "type_ids": "TypeIds",
    "client_ids": "ClientIds",
    "device_ids": "DeviceIds",
    "agent_asset_ids": "AgentAssetIds",
    "custom_asset_ids": "CustomAssetIds",
    "uptime_ids": "UptimeIds",
    "created_since": "CreatedSince",
    "created_before": "CreatedBefore",
    "sort_order": "SortOrder",
}
LIST_FIELD_MAP = {**FILTER_FIELDS, "page_size": "PageSize", "cursor": "Cursor"}
# The path placeholder of get_alert, so that a Gorelo error about the id names alert_id.
GET_FIELD_MAP = {"alert_id": "alertId"}
# snake_case tool parameter -> UpdateAlertStatusesCommand field of set_alert_status.
SET_STATUS_FIELD_MAP = {"alert_ids": "AlertIds", "status": "StatusId", "ticket_id": "TicketId"}
# AlertIds: "At least one, at most 100; a repeated id counts once."
ALERT_IDS_MAX = 100


@gorelo_tool(toolset="core", kind="write", ops=[POST_OP, GET_OP], field_map=FIELD_MAP)
async def post_alert(
    ctx: Context,
    name: Annotated[str, Field(description="Alert title.")],
    client_id: Annotated[StrictId, Field(description="Client id (list_clients).")],
    resource: Annotated[str, Field(description="What the alert is about, e.g. a host name.")],
    severity: Annotated[int, Strict(), Field(description=f"{SEVERITY_HELP}.")],
    description: Annotated[str | None, Field(description="Free-text details.")] = None,
    agent_asset_id: Annotated[
        str | None, Field(description="Agent asset GUID (list_agents) the alert is about; must belong to client_id. At most one of the three subjects.")
    ] = None,
    custom_asset_id: Annotated[
        str | None, Field(description="Custom asset GUID (list_custom_assets) the alert is about; must belong to client_id. At most one subject.")
    ] = None,
    uptime_id: Annotated[str | None, Field(description="Uptime GUID (list_uptime_checks) the alert is about. At most one subject.")] = None,
) -> dict:
    """Post an external alert for a client's resource; returns the new alert, read back by its Id.
    Severity: 1 Critical, 2 Error, 3 Warning, 4 Information. Optionally link it to one agent asset, custom asset or uptime (not more than one). Side effects: per the tenant's alert rules it may open a ticket or notify technicians; posting twice may notify twice. Alerts cannot be deleted through the API, so a mistake is fixed in the Gorelo app. If a call fails or times out, do not post it again until list_alerts (newest first, no client_ids filter: external alerts carry no client id) shows whether it arrived; ask the user first.
    """
    non_empty("name", name)
    non_empty("resource", resource)
    cid = positive_id("client_id", client_id)
    level = _severity(severity)
    subjects = {
        param: None if value is None else guid(param, value)
        for param, value in zip(SUBJECT_PARAMS, (agent_asset_id, custom_asset_id, uptime_id), strict=True)
    }
    given = [param for param, value in subjects.items() if value is not None]
    if len(given) > 1:
        raise ValueError(f"{given[1]}: at most one of {', '.join(SUBJECT_PARAMS)} may be sent, got {' and '.join(given)}")
    body = build_body(
        {
            "name": name,
            "client_id": cid,
            "resource": resource,
            "severity": level,
            "description": description,
            **subjects,
        },
        FIELD_MAP,
    )
    try:
        data = await client_of(ctx).post(POST_OP, json_body=body, tool="post_alert")
    except GoreloAPIError as err:
        if err.write_unconfirmed:
            raise _not_confirmed(_how_it_failed(err), err.trace_id) from err
        raise
    if data is True:  # the answer before contract b20ea105cdf6
        return ok_result(True)
    alert_id = _new_alert_id(data)
    if alert_id is None:
        raise _not_confirmed(
            f"Gorelo answered success but its Data was {describe_value(data)}, neither the new alert's Id nor true", None
        )
    return await reread_after_write(ctx, GET_OP, path_params={"alertId": alert_id}, tool="post_alert", written_id=alert_id)


_HYPHENATED_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _new_alert_id(data: Any) -> str | None:
    """The Id of CreateAlertResult as canonical lowercase hyphenated text, or None when Data is not such an object.
    Strict: the Id must be a string that fully matches the 8-4-4-4-12 hexadecimal form, in either case (no braces, no
    urn prefix, no bare hex, no hyphens elsewhere). Other keys are ignored."""
    if not isinstance(data, dict):
        return None
    raw = data.get("Id")
    if not isinstance(raw, str) or not _HYPHENATED_UUID.fullmatch(raw):
        return None
    return str(uuid.UUID(raw))


def _severity(value: Any) -> int:
    """The alert severity: 1 Critical, 2 Error, 3 Warning or 4 Information (AlertSeverity)."""
    if isinstance(value, bool) or value not in SEVERITIES:
        shown = value if isinstance(value, int) and not isinstance(value, bool) else describe_value(value)
        raise ValueError(f"severity: must be a whole number from 1 to 4 ({SEVERITY_HELP}), got {shown}")
    return value


def _how_it_failed(err: GoreloAPIError) -> str:
    """One phrase for what happened to a post whose outcome is unknown (never quotes the request)."""
    if err.kind == "timeout":
        return "the request timed out"
    if err.kind == "transport":
        return "the connection failed"
    if err.status is not None and err.status >= 500:
        notes = [str(note["message"]) for note in err.notifications[:3] if note.get("message")]
        return f"Gorelo answered HTTP {err.status}" + (f": {'; '.join(notes)}" if notes else "")
    return "its answer could not be used"


def _not_confirmed(how: str, trace_id: str | None) -> ToolError:
    """The alert-specific error for a post that may or may not have been applied.

    The generic text says "verify with a read before retrying" and names no read. Here the read is list_alerts, and
    it has a trap the generic text cannot warn about: an external alert carries no client id, and the spec says the
    client_ids filter never matches such an alert (live, a Script alert without a ClientId did match through its
    device's client on 2026-10-04, but an alert raised by post_alert is sent with no device id, and nothing was
    observed for External alerts). So the text says the alert may already be posted, which read to use and how (newest
    first, no client filter), and that the user is asked before the post is repeated.
    """
    trace = f" [trace {trace_id}]" if trace_id else ""
    return ToolError(
        f"Gorelo did not confirm post_alert ({how}). The alert may already be posted. Before posting it again, check "
        "list_alerts (newest first, created_since a few minutes before this call, no client_ids filter: external "
        f"alerts carry no client id) and ask the user first.{trace}"
    )


# --------------------------------------------------------------------------
# list_alerts
# --------------------------------------------------------------------------


def _status_filter(values: Any) -> list[str] | None:
    """status as a list of distinct names in the caller's order, or None when not given."""
    if values is None:
        return None
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise ValueError(
            f"status: expected a list such as ['new', 'ticketed'], got {describe_value(values)}; statuses are {STATUS_NAMES}"
        )
    if not values:
        raise ValueError(f"status: must contain at least one of {STATUS_NAMES} (omit it for no status filter)")
    for item in values:
        if not isinstance(item, str) or item not in ALERT_STATUS_IDS:
            raise ValueError(f"status: expected one of {STATUS_NAMES}, got {describe_value(item)}")
    return list(dict.fromkeys(values))


def _type_filter(values: Any) -> list[int] | None:
    """type_ids on the published scale (0 to 20), distinct, in the caller's order. An id outside 0-20 is a 400 at Gorelo,
    so it is refused here, naming the scale."""
    if values is None:
        return None
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise ValueError(f"type_ids: expected a list of ids such as [1, 4], got {describe_value(values)}")
    if not values:
        raise ValueError("type_ids: expected at least one id, got an empty list (omit type_ids if you have none to give)")
    for position, item in enumerate(values):
        if isinstance(item, bool) or not isinstance(item, int) or item not in ALERT_TYPES:
            shown = item if isinstance(item, int) and not isinstance(item, bool) else describe_value(item)
            raise ValueError(
                f"type_ids[{position}]: {shown} is not an alert type id; valid ids: "
                + ", ".join(f"{key} {name}" for key, name in ALERT_TYPES.items())
            )
    return list(dict.fromkeys(values))


def _sort_order(value: Any) -> str:
    if value not in ("desc", "asc"):
        raise ValueError(f"sort_order: must be 'desc' (newest first) or 'asc' (oldest first), got {describe_value(value)}")
    return value


def _instant(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


CLIENT_FILTER_NOTE = (
    "Uptime and External alerts carry no ClientId, so client_ids may leave them out here: before saying that a client has no other "
    "alerts, call list_alerts with type_ids [1, 4] and no client_ids, and match UptimeId with list_uptime_checks."
)


@gorelo_tool(toolset="core", kind="read", ops=[LIST_OP], field_map=LIST_FIELD_MAP)
async def list_alerts(
    ctx: Context,
    status: Annotated[
        list[Literal["new", "dismissed", "ticketed"]] | None,
        Field(description="new=1, dismissed=2, ticketed=3. Omit for no status filter."),
    ] = None,
    type_ids: Annotated[
        list[StrictId] | None,
        Field(description="Alert type ids, named in the tool text. 0 (N/A) matches an alert this scale cannot name; outside 0-20 is refused."),
    ] = None,
    client_ids: Annotated[
        list[StrictId] | None,
        Field(
            description="From list_clients. Uptime and External alerts have no ClientId, so this filter may leave them out; "
            "a Script alert without one matched through its device."
        ),
    ] = None,
    device_ids: Annotated[
        list[str] | None, Field(description="Deprecated alias of agent_asset_ids (list_agents); Gorelo ignores it when agent_asset_ids is given.")
    ] = None,
    agent_asset_ids: Annotated[list[str] | None, Field(description="Agent asset GUIDs (list_agents).")] = None,
    custom_asset_ids: Annotated[
        list[str] | None, Field(description="Custom asset GUIDs (list_custom_assets): Warranty Expiration alerts and API alerts posted for one.")
    ] = None,
    uptime_ids: Annotated[list[str] | None, Field(description="Uptime GUIDs (list_uptime_checks).")] = None,
    created_since: Annotated[str | None, Field(description="At or after this instant (UTC offset required).")] = None,
    created_before: Annotated[str | None, Field(description="Strictly before this instant (UTC offset required).")] = None,
    sort_order: Annotated[Literal["desc", "asc"], Field(description="desc: newest first. asc: oldest first.")] = "desc",
    page_size: Annotated[int, Field(description="1-200, clamped.")] = 50,
    cursor: Annotated[
        str | None, Field(description="next_cursor from the previous call; same filters and sort; repeat until has_more is false.")
    ] = None,
) -> dict:
    """List alerts raised in Gorelo, including those sent with post_alert, one page at a time: newest first unless sort_order is asc.
    Row fields DeviceId and UptimeCheckId are deprecated (use AgentAssetId, UptimeId). Alerts cannot be deleted. DismissedOn and DismissedBy are set only while an alert is dismissed.
    type_ids: Uptime=1, API=2, Script=3, External=4, Slide=5, Huntress=6, Error Event Log=7, Disk Usage=8, Connectivity=9, Process=10, Service=11, Antivirus=12, Redfish=13, CPU=14, Memory=15, Ping=16, Windows Updates=17, Warranty Expiration=18, Domain Expiration=19, Contract Expiration=20 (7-17 are device checks; 0 (N/A) matches an alert this scale cannot name; an id outside 0-20 is refused).
    """
    names = _status_filter(status)
    types = _type_filter(type_ids)
    since = utc_iso("created_since", created_since)
    before = utc_iso("created_before", created_before)
    if since is not None and before is not None and _instant(since) >= _instant(before):
        raise ValueError(
            "created_since: must be earlier than created_before (created_since is inclusive, created_before is "
            "exclusive), so no alert could match"
        )
    filters = {
        "status": names,
        "type_ids": types,
        "client_ids": positive_ids("client_ids", client_ids),
        "device_ids": guids("device_ids", device_ids),
        "agent_asset_ids": guids("agent_asset_ids", agent_asset_ids),
        "custom_asset_ids": guids("custom_asset_ids", custom_asset_ids),
        "uptime_ids": guids("uptime_ids", uptime_ids),
        "created_since": since,
        "created_before": before,
        "sort_order": _sort_order(sort_order),
    }
    wire = {
        "StatusIds": None if names is None else csv_ids("status", [ALERT_STATUS_IDS[name] for name in names]),
        "TypeIds": csv_ids("type_ids", types),
        "ClientIds": csv_ids("client_ids", filters["client_ids"]),
        "DeviceIds": csv_ids("device_ids", filters["device_ids"]),
        "AgentAssetIds": csv_ids("agent_asset_ids", filters["agent_asset_ids"]),
        "CustomAssetIds": csv_ids("custom_asset_ids", filters["custom_asset_ids"]),
        "UptimeIds": csv_ids("uptime_ids", filters["uptime_ids"]),
        "CreatedSince": since,
        "CreatedBefore": before,
        "SortOrder": filters["sort_order"],
    }
    page = await client_of(ctx).get_page(
        LIST_OP,
        query=wire,
        page_size=clamp_page_size(page_size),
        cursor=non_empty("cursor", cursor),
        tool="list_alerts",
    )
    result = paged_result(page, filters)
    subject_given = filters["device_ids"] or filters["agent_asset_ids"] or filters["custom_asset_ids"]
    if filters["client_ids"] and not subject_given and (types is None or 1 in types or 4 in types):
        return {"note": CLIENT_FILTER_NOTE, **result}
    return result


# --------------------------------------------------------------------------
# get_alert
# --------------------------------------------------------------------------


@gorelo_tool(toolset="core", kind="read", ops=[GET_OP], field_map=GET_FIELD_MAP)
async def get_alert(
    ctx: Context,
    alert_id: Annotated[str, Field(description="Alert UUID: the Id of a list_alerts row.")],
) -> dict:
    """Get one alert by UUID; returns the same fields as a list_alerts row.
    Row fields DeviceId and UptimeCheckId are deprecated (use AgentAssetId, UptimeId). DismissedOn and DismissedBy are set only while an alert is dismissed. An unknown id is a 404. Use it to see an alert's Status and TicketId before set_alert_status, and to check one after it.
    Resolve ids first: alert_id -> list_alerts.
    Side effects: None (read-only).
    """
    aid = guid("alert_id", alert_id)
    record = await client_of(ctx).get_one(GET_OP, path_params={"alertId": aid}, tool="get_alert")
    return expect_object(record, GET_OP, tool="get_alert")


# --------------------------------------------------------------------------
# set_alert_status
# --------------------------------------------------------------------------


def _alert_ids(values: Any) -> list[str]:
    """alert_ids: 1 to 100 distinct GUIDs in the caller's order (a repeated id counts once, as Gorelo counts it)."""
    checked = guids("alert_ids", values)
    if checked is None:
        raise ValueError("alert_ids: required; give 1 to 100 alert ids (list_alerts)")
    distinct = list(dict.fromkeys(checked))
    if len(distinct) > ALERT_IDS_MAX:
        raise ValueError(f"alert_ids: at most {ALERT_IDS_MAX} alerts per call, got {len(distinct)}; split them into several calls")
    return distinct


def _target_status(value: Any) -> str:
    if not isinstance(value, str) or value not in ALERT_STATUS_IDS:
        raise ValueError(f"status: expected one of {STATUS_NAMES}, got {describe_value(value)}")
    return value


def _check_ticket_for(status: str, ticket_id: Any) -> None:
    """ticket_id: required with ticketed ("Required with StatusId 3"), refused with any other status ("accepted with nothing else")."""
    if status == "ticketed":
        if ticket_id is None:
            raise ValueError("ticket_id: required when status is 'ticketed' (the open ticket to link the alerts to, from list_tickets)")
    elif ticket_id is not None:
        raise ValueError(f"ticket_id: only for status 'ticketed', not for {status!r}; leave it out")


def _alerts_unconfirmed(detail: str) -> GoreloAPIError:
    return GoreloAPIError(
        f"{SET_STATUS_OP}: {detail}; the change may have been applied, so verify it with a read before repeating it",
        status=200,
        op_key=SET_STATUS_OP,
        kind="shape",
        write_unconfirmed=True,
    )


@gorelo_tool(
    toolset="core", kind="write", ops=[SET_STATUS_OP, TICKET_LIST_OP], field_map=SET_STATUS_FIELD_MAP, destructive_hint=True
)
async def set_alert_status(
    ctx: Context,
    alert_ids: Annotated[list[str], Field(description="1 to 100 alert UUIDs (list_alerts); a repeated id counts once.")],
    status: Annotated[
        Literal["new", "dismissed", "ticketed"],
        Field(description="new=1 restores a dismissed alert, dismissed=2, ticketed=3 (needs ticket_id; final)."),
    ],
    ticket_id: Annotated[
        str | StrictId | None,
        Field(description="Open ticket of the alerts' client: GUID, number (1234) or display number (TCK-1234). Required with ticketed, refused otherwise."),
    ] = None,
) -> dict:
    """Set the status of 1 to 100 alerts at once (also one alert); returns Gorelo's {UpdatedIds}: the alerts named, in order, then the rest of their stacks.
    Each alert's whole stack (the repeats grouped with it in the alert list) changes with it. ticketed links every alert to ticket_id and cannot be undone: a ticketed alert never changes status or ticket again, and a dismissed alert cannot become ticketed (409). A new alert can be dismissed or ticketed, a dismissed one restored to new. One refused alert changes nothing; an id that is no alert of the account is a 400 and changes nothing. An alert that already has the status is left out of UpdatedIds, so a retry is safe.
    Resolve ids first: alert_ids -> list_alerts, ticket_id -> list_tickets.
    Side effects: overwrites the status (a dismissal sets DismissedOn and DismissedBy). Ask the user before ticketing.
    """
    ids = _alert_ids(alert_ids)
    word = _target_status(status)
    _check_ticket_for(word, ticket_id)
    client = client_of(ctx)
    ticket = await resolve_ticket_id(client, ticket_id, tool="set_alert_status") if ticket_id is not None else None
    body = build_body(
        {"alert_ids": ids, "status": ALERT_STATUS_IDS[word], "ticket_id": ticket}, SET_STATUS_FIELD_MAP
    )
    data = await client.patch(SET_STATUS_OP, json_body=body, tool="set_alert_status")
    result = expect_object(data, SET_STATUS_OP, tool="set_alert_status")
    updated = result.get("UpdatedIds")
    if not isinstance(updated, list):
        raise _alerts_unconfirmed(f"Gorelo reported success but Data has no UpdatedIds list (it was {describe_value(updated)})")
    return result

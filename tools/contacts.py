"""Contacts: list, read, create, update, delete and the contact tags (toolset "core").

Tools: list_contacts, get_contact, create_contact, update_contact, delete_contact (gated), list_contact_tags,
create_contact_tag, update_contact_tag.

Ops owned by this module:

    GET /v1/contacts
    GET /v1/contacts/tags
    POST /v1/contacts/tags
    PATCH /v1/contacts/tags/{tagId}
    GET /v1/contacts/{contactId}
    POST /v1/contacts
    PATCH /v1/contacts/{contactId}
    DELETE /v1/contacts/{contactId}

Contract notes (observed on 2026-10-01 and 2026-10-24, see docs/API-OBSERVED-BEHAVIOR.md):

* Contact tags (contract 533e6ec8e09e, 2026-12-08; PUBLISHED TEXT ONLY, nothing here was probed live): POST /v1/contacts/tags
  (Name required, max 250; Description max 250; RaiseTicketPriorityId 1 Urgent, 2 High, 3 Normal, 4 Low, none when omitted)
  answers ContactTagResult {Id}; a name used by another tag or a built-in one is a 409 ResourceAlreadyExists with the existing
  tag's id in DataContext.ExistingId (GoreloAPIError keeps no DataContext, so create_contact_tag finds that tag in the list by
  name, like create_asset_type). PATCH /v1/contacts/tags/{tagId} is partial: Name cannot be cleared (null keeps it), Description
  and RaiseTicketPriorityId clear with null, a name used by another tag is a 400 on Name, a built-in tag is a 409
  ResourceUpdateBlocked, an unknown id a 404. There is no GET of one tag and NO DELETE: a created tag stays. Both write tools
  read the tag back from GET /v1/contacts/tags (unpaged, found by Id) and compare it with what was sent.

* GET /v1/contacts has both a legacy ClientId and ClientIds. list_contacts only ever sends ClientIds. It also takes LocationIds
  (contract 6c30770dffc0: client location ids, up to 100, keeps contacts based at any of them).
* Tags (contract 6c30770dffc0): CreateContactCommand and UpdateContactCommand take TagIds (ids from GET /v1/contacts/tags, active
  tags only), at most 100, and every id must be an active contact tag or the whole request is a 400 on TagIds. On update the text
  says "Replaces the set; [] clears it; omit to leave it unchanged"; ContactResponse carries TagIds (ascending, [] when none).
  update_contact follows the omit text: it sends TagIds ONLY when the caller gives tag_ids and never re-sends the stored tags
  (a stored tag that has become inactive would make the whole request a 400 on TagIds). tag_ids=[] clears all tags (the same shape
  as secondary_email=[]). create_contact refuses [] (omit it). When tag_ids is given the answer's TagIds is compared with it as a
  set; a difference is a write-unconfirmed shape error, and so, on update_contact, is an answer whose TagIds is not a list.
* GET /v1/contacts StatusIds is 1 Active, 3 Temporary, 4 Archived (contract a7954b24844b, 2026-10-17; 2 Inactive is gone):
  the default leaves Archived out, a supplied list returns only those statuses, deleted contacts are never listed,
  up to 100 values, any other value is a 400. list_contacts checks every item against that scale, and the count,
  before any request. No other contacts tool takes or sets a status.
* POST /v1/contacts accepts the four required fields (ClientId, FirstName, LastName, PrimaryEmail) and
  leaves everything else null, so create_contact infers nothing and defaults nothing.
* The contact id travels in the PATH only. The published UpdateContactCommand has no ContactId field, so
  update_contact sends none. The update used to be published with the id in the body and no id in the path; that form
  answered 405 live on 2026-10-02 and a live override swapped the path form in until Gorelo published it (the history is
  in spec/live_overrides.json, section retired).
* PATCH /v1/contacts/{contactId} is a PARTIAL update (contract 46a5742d3069; probed live on 2026-12-04 on a throwaway
  contact). Until that date it was a full-body command that cleared the
  phones, region codes, job title, department, time zone and description it was not sent. Now: a body with no
  field is a 400; a field left out keeps its value; null (and "") clears JobTitle, Department, TimeZone and Description;
  null FirstName, PrimaryEmail and ClientId are ignored, a blank FirstName or PrimaryEmail is a 400; LastName "" blanks
  the last name; LocationId null keeps the location; TagIds and SecondaryEmail null keep, [] clears; the answer equals a
  following GET. A phone and its region code: null MobilePhone alone answers 200 and LEAVES the region code behind; a
  null region while the phone stays is a 400; a phone without a region when none is stored is a 400; a region without a
  phone when none is stored is a 400; a phone alone with a stored region is accepted.
* update_contact therefore sends ONLY what the caller changes, and never ClientId (the same ClientId keeps the contact,
  but a DIFFERENT one, per the spec and never probed, deactivates the contact and creates a new one with a new Id, so
  there is no client_id parameter). It still reads the contact first: for a clear not-found error, to decide the phone and
  region rules and to check the answer against. clear_fields sends an explicit null; clearing a phone also sends null for
  its region code, and the result's `note` names a stored code that went that way. Refused locally, after the read and
  before any write, naming the parameter: clearing a region code while the phone stays, ending with a phone that has no
  region code, and a region code for a contact that would have no such phone. A pair this call does not touch is never
  looked at, whatever it holds. A region code cleared on a contact that holds no such phone is sent alone (that exact
  form was not probed: Gorelo refuses loudly if it does not accept it).
* The answer of the PATCH is checked (update_contact): its Id must be contact_id (else a write-unconfirmed shape error
  that names the new Id); every cleared field is empty; a sent name, job title, department, time zone or description is
  shown as sent (surrounding whitespace aside), a sent primary_email likewise whatever its case, and a sent location_id
  equal; TagIds as for the tags above; secondary_email matches Alias; and what the caller did not change equals what the
  read showed: every one of KEPT_PARAMS (a null and a blank are the same), the TagIds as a set and the Alias addresses
  (case and order aside). A field the read did not show is not compared. Phones and region codes have a relaxed rule: one
  that was sent only has to be filled, and when the caller changes one half of a phone pair, the other half only has to
  stay filled (Gorelo may rewrite a number or a code). A difference is a ContactChangeError, a write-unconfirmed shape error that lists the PREVIOUS values so that
  they can be put back. Those values must not reach the server journal, so the error carries `log_summary` (the
  operation, the contact id and the parameter names, no value), which server.LogValueFilter logs instead.
* If Gorelo answers a 400 that says ClientId, FirstName, LastName or PrimaryEmail is required although it was not sent,
  the old full-update contract is back: the error says so and that nothing was written. Not for a contact whose read
  showed ClientId null (a temporary contact): there Gorelo's own error is passed on, with the fact that the contact has
  no client.
* The contact record's Alias is the secondary emails, comma-separated (the web's Aliases; null when there are none).
  The record has no SecondaryEmail key. secondary_email REPLACES all of them ([] erases them), so to add one, read
  get_contact and send the complete list. (Until the 2026-12-04 contract the server's texts said that the API could not
  show them.)
* Gorelo's write endpoints answer with the full contact record (ContactResponse). create_contact and
  update_contact return it as it is (update_contact may add `note`). An answer that is not that record (null, {}, false,
  a list, or on create a record without an Id) is refused through created_id / expect_object (kind "shape",
  write_unconfirmed): the write may have been applied, so it must be verified with a read, never repeated.
  There is no read-back fallback: re-reading after a `false` would show the OLD record and look like success.
* Gorelo refuses a region code without its phone number (HTTP 400, code 070101, PropertyName OfficePhone, "OfficePhone is
  required when OfficePhoneCountryCode is provided"; seen live on 2026-10-24), and the same for MobilePhone.
  create_contact refuses a region code passed without its phone, before any request. A phone still needs its region code
  in both tools.

* DELETE /v1/contacts/{contactId}. Measured (live, 2026-10-31, on a throwaway contact): 200 with Data holding only the
  contact's Id (DeleteContactResult); afterwards GET of the contact answered 404 and the client's contact list no longer held
  it. A second DELETE of the same id ALSO answered 200 with the same Id, so the answer cannot tell "deleted now" from
  "already gone". The published text (contract 6c30770dffc0) says: "The contact is marked inactive, not removed, so its
  history on tickets and conversations stays intact while it disappears from every list", and "A contact still attached to
  an unclosed ticket, as its primary contact or in its secondary contacts, cannot be deleted, and the 409 message says how
  many tickets are holding it. [...] this endpoint will not edit a caller's tickets as a side effect, so it refuses and leaves
  the reassignment to the caller. Deleting an already-deleted contact succeeds". So the texts say only what was measured
  (a get answers 404 right after the delete) and what the published text says (marked inactive, history kept), and neither
  "removed for good" nor "not set inactive". delete_contact (gated since 1.5.2, kind destructive, always confirm=true)
  reads the contact first (a missing one is a clear not-found error, nothing is sent), then deletes, requires the answer's Id
  to equal the contact_id (else a write-unconfirmed shape error) and returns what the read showed, with deleted true. A 409
  is worded the way the contract words it: the contact is the primary or a secondary contact of a ticket that is not closed;
  reassign it on those tickets (or close them) and retry. The tool does NOT claim that Gorelo refuses to delete a client's
  primary or billing contact: that was never measured. Deleting clients, tickets, agent assets, custom assets and contracts
  stays in FORBIDDEN_OPS.
"""

import json
from collections.abc import Callable
from typing import Annotated, Any, Literal, get_args

from fastmcp import Context
from fastmcp.exceptions import ToolError
from pydantic import Field

from gorelo_client import GoreloAPIError
from spec import SpecViolation
from tools._common import (
    MAX_ID,
    StrictBool,
    StrictId,
    build_body,
    clamp_page_size,
    client_of,
    created_id,
    csv_ids,
    describe_value,
    expect_object,
    format_gorelo_error,
    gorelo_tool,
    list_result,
    non_empty,
    paged_result,
    positive_id,
    positive_ids,
    region_code,
    require_confirm,
    utc_iso,
)
from tools._locks import record_lock

LIST_OP = "GET /v1/contacts"
TAGS_OP = "GET /v1/contacts/tags"
GET_OP = "GET /v1/contacts/{contactId}"
CREATE_OP = "POST /v1/contacts"
UPDATE_OP = "PATCH /v1/contacts/{contactId}"
DELETE_OP = "DELETE /v1/contacts/{contactId}"
CREATE_TAG_OP = "POST /v1/contacts/tags"
UPDATE_TAG_OP = "PATCH /v1/contacts/tags/{tagId}"
HTTP_BAD_REQUEST = 400
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409

SINCE_HELP = "ISO 8601 with UTC offset, e.g. 2026-10-01T00:00:00Z."

# snake_case tool parameter -> Gorelo query name, used to name the parameter in Gorelo's errors.
# client_id and client_ids are both sent as ClientIds (never the legacy ClientId).
LIST_FIELD_MAP = {
    "client_id": "ClientIds",
    "client_ids": "ClientIds",
    "location_ids": "LocationIds",
    "status_ids": "StatusIds",
    "query": "Query",
    "created_since": "CreatedSince",
    "created_before": "CreatedBefore",
    "updated_since": "UpdatedSince",
    "updated_before": "UpdatedBefore",
    "page_size": "PageSize",
    "cursor": "Cursor",
}

# The path placeholder of get_contact, so that a Gorelo error about the id names contact_id.
GET_FIELD_MAP = {"contact_id": "contactId"}

# snake_case tool parameter -> CreateContactCommand field.
CREATE_FIELD_MAP = {
    "client_id": "ClientId",
    "first_name": "FirstName",
    "last_name": "LastName",
    "primary_email": "PrimaryEmail",
    "location_id": "LocationId",
    "secondary_email": "SecondaryEmail",
    "mobile_phone": "MobilePhone",
    "mobile_phone_country_code": "MobilePhoneCountryCode",
    "office_phone": "OfficePhone",
    "office_phone_country_code": "OfficePhoneCountryCode",
    "job_title": "JobTitle",
    "department": "Department",
    "time_zone": "TimeZone",
    "description": "Description",
    "tag_ids": "TagIds",
}

# snake_case tool parameter -> UpdateContactCommand field. Body fields only: the contact id travels in the path and
# the command has no ContactId. There is deliberately no client_id: ClientId is never sent (a different client would
# deactivate the contact and create a new one with a new Id).
UPDATE_FIELD_MAP = {
    "first_name": "FirstName",
    "last_name": "LastName",
    "primary_email": "PrimaryEmail",
    "location_id": "LocationId",
    "secondary_email": "SecondaryEmail",
    "mobile_phone": "MobilePhone",
    "mobile_phone_country_code": "MobilePhoneCountryCode",
    "office_phone": "OfficePhone",
    "office_phone_country_code": "OfficePhoneCountryCode",
    "job_title": "JobTitle",
    "department": "Department",
    "time_zone": "TimeZone",
    "description": "Description",
    "tag_ids": "TagIds",
}

# What update_contact declares as its field_map: the body fields plus the path placeholder, so that a Gorelo error
# about the id names contact_id (build_body is never given contact_id).
UPDATE_TOOL_FIELD_MAP = {**UPDATE_FIELD_MAP, "contact_id": "contactId"}

# Fields update_contact may clear through clear_fields (each is sent as an explicit null), and the three it never blanks:
# Gorelo ignores a null first_name or primary_email and refuses a blank one, and although a blank last_name would be
# accepted this tool never blanks it. location_id is not here: Gorelo keeps a LocationId that is left out or sent as null
# (live, 2026-10-24 and 2026-12-04), so a location cannot be cleared. The Literal puts the allowed names in the
# advertised schema, like update_item's clear_fields.
ClearableField = Literal[
    "mobile_phone",
    "mobile_phone_country_code",
    "office_phone",
    "office_phone_country_code",
    "job_title",
    "department",
    "time_zone",
    "description",
]
CLEARABLE_FIELDS = get_args(ClearableField)
REQUIRED_FIELDS = ("first_name", "last_name", "primary_email")

# The UpdateContactCommand fields that a 400 would call required only under the old full-update contract (see
# _full_contract_back). update_contact never sends ClientId and sends the others only when the caller changes them.
FORMER_REQUIRED = ("ClientId", "FirstName", "LastName", "PrimaryEmail")

PHONE_PAIRS = (
    ("mobile_phone", "mobile_phone_country_code"),
    ("office_phone", "office_phone_country_code"),
)
PHONE_PARTNER = {a: b for pair in PHONE_PAIRS for a, b in (pair, pair[::-1])}

# The parameters whose value, when update_contact did not change it, the answer must still show as the read before did.
KEPT_PARAMS = (
    "first_name",
    "last_name",
    "primary_email",
    "location_id",
    "mobile_phone",
    "mobile_phone_country_code",
    "office_phone",
    "office_phone_country_code",
    "job_title",
    "department",
    "time_zone",
    "description",
)

# The contact status scale of the GET /v1/contacts StatusIds filter (contract a7954b24844b, 2026-10-17): "1 Active, 3
# Temporary, 4 Archived", any other value is a 400. 2 (Inactive) is gone. No other contacts tool takes or sets a status.
CONTACT_STATUS_LABELS = {1: "Active", 3: "Temporary", 4: "Archived"}
CONTACT_STATUS_SCALE = ", ".join(f"{status} {label}" for status, label in CONTACT_STATUS_LABELS.items())
STATUS_IDS_MAX = 100  # "Up to 100 values"
TAG_IDS_MAX = 100  # "At most 100" (the TagIds text of both commands)


def _status(param: str, value: Any) -> int:
    """One contact status: 1 Active, 3 Temporary or 4 Archived (same rules as tools/clients.py _status)."""
    if isinstance(value, int) and not isinstance(value, bool) and -MAX_ID <= value < 1:
        status = int(value)
    else:
        status = positive_id(param, value)
    if status not in CONTACT_STATUS_LABELS:
        raise ValueError(f"{param}: expected {CONTACT_STATUS_SCALE}, got {status}")
    return status


def _statuses(param: str, values: Any) -> list[int] | None:
    """The status_ids filter of list_contacts: at most STATUS_IDS_MAX items, each on the scale, a bad one named by its index."""
    if isinstance(values, (list, tuple)) and values:
        if len(values) > STATUS_IDS_MAX:
            raise ValueError(f"{param}: at most {STATUS_IDS_MAX} values, got {len(values)}")
        return [_status(f"{param}[{index}]", item) for index, item in enumerate(values)]
    return positive_ids(param, values)


def _tags(param: str, values: Any, *, allow_empty: bool) -> list[int] | None:
    """tag_ids: None stays None, at most TAG_IDS_MAX positive ids (a bad one named by its index), [] only if allowed
    (update_contact: it clears every tag; create_contact: omit the parameter)."""
    if values is None:
        return None
    if isinstance(values, (list, tuple)):
        if not values:
            if allow_empty:
                return []
            raise ValueError(f"{param}: must not be an empty list; omit it to create the contact without tags")
        if len(values) > TAG_IDS_MAX:
            raise ValueError(f"{param}: at most {TAG_IDS_MAX} values, got {len(values)}")
    return positive_ids(param, values)


def _tags_answered(answer: dict[str, Any], sent: list[int], op_key: str, tool: str) -> None:
    """Gorelo's answer must show the tags that were sent (as a set; the answer lists them ascending). A TagIds that
    differs is a write-unconfirmed shape error: the write was answered 2xx, so it may have been applied. An answer
    that has no TagIds list is not checked (nothing to compare)."""
    shown = answer.get("TagIds")
    if isinstance(shown, list) and {str(item) for item in shown} != {str(item) for item in sent}:
        raise GoreloAPIError(
            f"{op_key}: Gorelo answered the write but its TagIds differ from the tag_ids that were sent; the write "
            "may have been applied, so verify it with get_contact before repeating it",
            status=200, op_key=op_key, kind="shape", write_unconfirmed=True,
        )


def _filled(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _empty(value: Any) -> bool:
    """A value that is not there: null, or text that is blank."""
    return value is None or (isinstance(value, str) and not value.strip())


def _addresses(param: str, values: list[str] | None, *, allow_empty: bool) -> list[str] | None:
    """A list of email addresses: None stays None, items must be non-blank text, [] only if allowed."""
    if values is None:
        return None
    if not values:
        if allow_empty:
            return []
        raise ValueError(f"{param}: must not be an empty list; omit it to create the contact without secondary emails")
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{param}: every address must be non-empty text, got {describe_value(item)}")
    return list(values)


def _phone_needs_region(phone_param: str, region_param: str, phone: str | None, region: str | None) -> None:
    """create_contact: a phone number without its ISO region code is a local error naming the region."""
    if phone is not None and region is None:
        raise ValueError(
            f"{region_param}: required when {phone_param} is given. Gorelo needs the ISO region code of "
            "the number (for example US or CA) and this tool assumes none"
        )


def _region_without_phone(phone_param: str, region_param: str, detail: str = "") -> ValueError:
    """The refusal of a region code that would reach Gorelo without its phone number. create_contact and update_contact
    use the same words; update_contact adds `detail`, which says why the contact would have no such phone."""
    return ValueError(
        f"{region_param}: Gorelo refuses a region code without its phone number; pass {phone_param} too, or leave "
        f"{region_param} out{detail}"
    )


def _region_needs_phone(phone_param: str, region_param: str, phone: str | None, region: str | None) -> None:
    """create_contact: a region code passed without its phone number is a local error naming the region."""
    if region is not None and phone is None:
        raise _region_without_phone(phone_param, region_param)


@gorelo_tool(toolset="core", kind="read", ops=[LIST_OP], field_map=LIST_FIELD_MAP)
async def list_contacts(
    ctx: Context,
    client_id: Annotated[
        StrictId | None, Field(description="Only this client's contacts (list_clients). Not with client_ids.")
    ] = None,
    client_ids: Annotated[
        list[StrictId] | None, Field(description="Only these clients' contacts (list_clients). Not with client_id.")
    ] = None,
    location_ids: Annotated[
        list[StrictId] | None,
        Field(description="Contacts based at any of these locations (list_client_locations), up to 100."),
    ] = None,
    status_ids: Annotated[
        list[StrictId] | None,
        Field(
            description="1 Active, 3 Temporary, 4 Archived, up to 100. Omit it and Archived contacts are left out; give it and only those are returned."
        ),
    ] = None,
    query: Annotated[
        str | None,
        Field(description="Matches email addresses, first name, last name and, with 8+ digits, phone numbers (last 8 digits)."),
    ] = None,
    created_since: Annotated[str | None, Field(description=f"Created at or after; {SINCE_HELP}")] = None,
    created_before: Annotated[str | None, Field(description="Created before.")] = None,
    updated_since: Annotated[str | None, Field(description="Updated at or after.")] = None,
    updated_before: Annotated[str | None, Field(description="Updated before.")] = None,
    page_size: Annotated[int, Field(description="Rows per page, 1 to 200.")] = 200,
    cursor: Annotated[str | None, Field(description="next_cursor from the previous call.")] = None,
) -> dict:
    """List contacts one page per call; returns {items, has_more, next_cursor, total_count, ...}.
    Filter by client_id (one) or client_ids (several), not both; location_ids keeps contacts based at those locations. Archived contacts are left out unless status_ids asks for status 4; deleted contacts are never listed. Rows can be temporary contacts (IsTemporaryContact true, ClientId null) that belong to no client (Gorelo's release notes of 2026-10-09). A row's Alias holds the secondary emails, comma-separated (null when none). Paging: pass next_cursor as cursor, same filters, until has_more is false.
    """
    if client_id is not None and client_ids is not None:
        raise ValueError(
            "client_id or client_ids: give only one of them (client_id for a single client, client_ids for several)"
        )
    if client_id is not None:
        clients = csv_ids("client_id", [positive_id("client_id", client_id)])
    else:
        clients = csv_ids("client_ids", positive_ids("client_ids", client_ids))
    locations = csv_ids("location_ids", positive_ids("location_ids", location_ids))
    ids = csv_ids("status_ids", _statuses("status_ids", status_ids))
    keyword = non_empty("query", query)
    created_after = utc_iso("created_since", created_since)
    created_until = utc_iso("created_before", created_before)
    updated_after = utc_iso("updated_since", updated_since)
    updated_until = utc_iso("updated_before", updated_before)
    token = non_empty("cursor", cursor)
    size = clamp_page_size(page_size)
    page = await client_of(ctx).get_page(
        LIST_OP,
        query={
            "ClientIds": clients,
            "LocationIds": locations,
            "StatusIds": ids,
            "Query": keyword,
            "CreatedSince": created_after,
            "CreatedBefore": created_until,
            "UpdatedSince": updated_after,
            "UpdatedBefore": updated_until,
        },
        page_size=size,
        cursor=token,
        tool="list_contacts",
    )
    return paged_result(
        page,
        {
            "client_id": client_id,
            "client_ids": client_ids,
            "location_ids": location_ids,
            "status_ids": status_ids,
            "query": keyword,
            "created_since": created_after,
            "created_before": created_until,
            "updated_since": updated_after,
            "updated_before": updated_until,
        },
    )


@gorelo_tool(toolset="core", kind="read", ops=[GET_OP], field_map=GET_FIELD_MAP)
async def get_contact(
    ctx: Context,
    contact_id: Annotated[StrictId, Field(description="Contact id (list_contacts).")],
) -> dict:
    """Get one contact by id; returns Gorelo's contact record. Alias holds the secondary emails, comma-separated (null when none)."""
    cid = positive_id("contact_id", contact_id)
    record = await client_of(ctx).get_one(GET_OP, path_params={"contactId": cid}, tool="get_contact")
    return expect_object(record, GET_OP, tool="get_contact")


@gorelo_tool(toolset="core", kind="write", ops=[CREATE_OP], field_map=CREATE_FIELD_MAP)
async def create_contact(
    ctx: Context,
    client_id: Annotated[StrictId, Field(description="Client id (list_clients).")],
    first_name: Annotated[str, Field(description="First name.")],
    last_name: Annotated[str, Field(description="Last name.")],
    primary_email: Annotated[str, Field(description="Primary email address.")],
    location_id: Annotated[StrictId | None, Field(description="A location of that client (list_client_locations).")] = None,
    secondary_email: Annotated[list[str] | None, Field(description="Additional email addresses; the record shows them as Alias.")] = None,
    mobile_phone: Annotated[str | None, Field(description="National number, no country code.")] = None,
    mobile_phone_country_code: Annotated[
        str | None,
        Field(
            description="ISO region code in capitals (US, CA), not a dial code. Required with mobile_phone."
        ),
    ] = None,
    office_phone: Annotated[str | None, Field(description="National number, no country code.")] = None,
    office_phone_country_code: Annotated[
        str | None,
        Field(
            description="ISO region code in capitals (US, CA), not a dial code. Required with office_phone."
        ),
    ] = None,
    job_title: Annotated[str | None, Field(description="Job title.")] = None,
    department: Annotated[str | None, Field(description="Department.")] = None,
    time_zone: Annotated[str | None, Field(description="IANA time zone, e.g. America/New_York.")] = None,
    description: Annotated[str | None, Field(description="Free-text notes.")] = None,
    tag_ids: Annotated[
        list[StrictId] | None,
        Field(description="Tag ids (list_contact_tags), at most 100, active tags only."),
    ] = None,
) -> dict:
    """Create a contact under a client; returns the created contact record.
    This tool always creates a contact for a client, never a client-less temporary one. Only client_id, first_name, last_name and primary_email are required; nothing else is inferred or defaulted. Check list_contacts first for a duplicate. Side effects: creates a real contact at once; a mistaken one is removed with delete_contact, when deletes are enabled, or in the Gorelo app.
    """
    cid = positive_id("client_id", client_id)
    non_empty("first_name", first_name)
    non_empty("last_name", last_name)
    non_empty("primary_email", primary_email)
    lid = None if location_id is None else positive_id("location_id", location_id)
    emails = _addresses("secondary_email", secondary_email, allow_empty=False)
    tags = _tags("tag_ids", tag_ids, allow_empty=False)
    mobile_region = region_code("mobile_phone_country_code", mobile_phone_country_code)
    office_region = region_code("office_phone_country_code", office_phone_country_code)
    _phone_needs_region("mobile_phone", "mobile_phone_country_code", mobile_phone, mobile_region)
    _region_needs_phone("mobile_phone", "mobile_phone_country_code", mobile_phone, mobile_region)
    _phone_needs_region("office_phone", "office_phone_country_code", office_phone, office_region)
    _region_needs_phone("office_phone", "office_phone_country_code", office_phone, office_region)
    body = build_body(
        {
            "client_id": cid,
            "first_name": first_name,
            "last_name": last_name,
            "primary_email": primary_email,
            "location_id": lid,
            "secondary_email": emails,
            "mobile_phone": mobile_phone,
            "mobile_phone_country_code": mobile_region,
            "office_phone": office_phone,
            "office_phone_country_code": office_region,
            "job_title": job_title,
            "department": department,
            "time_zone": time_zone,
            "description": description,
            "tag_ids": tags,
        },
        CREATE_FIELD_MAP,
    )
    data = await client_of(ctx).post(CREATE_OP, json_body=body, tool="create_contact")
    created_id(data, CREATE_OP, tool="create_contact")  # raises (write_unconfirmed) unless Data carries an Id
    if tags is not None:
        _tags_answered(data, tags, CREATE_OP, "create_contact")
    return data


def _clear_list(clear_fields: list[str] | None) -> list[str]:
    """clear_fields as a list of distinct, accepted parameter names (a local error otherwise)."""
    if clear_fields is None:
        return []
    if not clear_fields:
        raise ValueError("clear_fields: must not be an empty list; omit it when nothing should be cleared")
    names: list[str] = []
    for name in clear_fields:
        if name == "last_name":
            raise ValueError("clear_fields: this tool never blanks a last name; pass a new value in last_name instead")
        if name in REQUIRED_FIELDS:
            raise ValueError(
                f"clear_fields: {name} cannot be cleared (Gorelo ignores null and refuses a blank); pass a new value in "
                f"{name} instead"
            )
        if name == "secondary_email":
            raise ValueError(
                "clear_fields: secondary_email is not cleared through clear_fields; pass secondary_email=[] "
                "to erase the secondary emails"
            )
        if name == "location_id":
            raise ValueError(
                "clear_fields: Gorelo cannot clear a contact's location through the API (leaving it out or sending "
                "null keeps it; verified 2026-12-04); pass location_id to move the contact to another location of its "
                "client, or clear it in the Gorelo app"
            )
        if name not in CLEARABLE_FIELDS:
            raise ValueError(f"clear_fields: unknown field {name!r}; accepted: {', '.join(CLEARABLE_FIELDS)}")
        if name not in names:
            names.append(name)
    return names


def _changes(values: dict[str, Any], clear: list[str]) -> dict[str, Any]:
    """The caller's changes as {PascalField: value}, which is the request body: a cleared field is None here and is
    sent as an explicit null. Local errors name the parameter."""
    checked = dict(values)
    for param, value in values.items():
        if value is None:
            continue
        if param in clear:
            if isinstance(value, str) and not value.strip():
                continue  # a blank value next to clear_fields is only a second way of saying "clear it"
            raise ValueError(f"{param}: cannot be given a value and listed in clear_fields in the same call")
        if param == "location_id":
            checked[param] = positive_id(param, value)
        elif param.endswith("_country_code"):
            checked[param] = region_code(param, value)
        elif isinstance(value, str) and not value.strip():
            if param == "last_name":
                raise ValueError("last_name: must not be empty; this tool never blanks a last name, omit it to keep it")
            if param in REQUIRED_FIELDS:
                raise ValueError(f"{param}: must not be empty; Gorelo refuses a blank {param}, omit it to keep it")
            raise ValueError(
                f"{param}: must not be empty or whitespace only; to remove the stored value pass "
                f'clear_fields=["{param}"]'
            )
    return build_body(checked, UPDATE_FIELD_MAP, clear=clear, clear_values={param: None for param in CLEARABLE_FIELDS})


def _check_read(contact_id: int, record: Any) -> dict[str, Any]:
    """The read before the update: it must be a record, and the record of the contact that was asked for."""
    record = expect_object(record, GET_OP, tool="update_contact")
    shown = record.get("Id")
    if shown is None or str(shown) != str(contact_id):
        found = "no Id" if shown is None else f"contact {shown}"
        raise GoreloAPIError(
            f"{GET_OP}: asked for contact {contact_id} but Gorelo returned {found}; refusing to update",
            status=200, op_key=GET_OP, kind="shape",
        )
    return record


def _settle_phones(contact_id: int, record: dict[str, Any], body: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Apply the phone and region code rules to the body, for the pairs this call touches only (local errors name the
    parameter, nothing has been written yet). Clearing a phone adds a null for its region code, because Gorelo keeps the
    code otherwise. Returns (phone parameter, region parameter, previous code) of the stored codes that were cleared
    that way without the caller asking for it.
    """
    cleared: list[tuple[str, str, str]] = []
    for phone, region in PHONE_PAIRS:
        phone_key, region_key = UPDATE_FIELD_MAP[phone], UPDATE_FIELD_MAP[region]
        if phone_key not in body and region_key not in body:
            continue
        missing = [key for key in (phone_key, region_key) if key not in body and key not in record]
        if missing:
            raise GoreloAPIError(
                f"{GET_OP}: the contact record has no {', '.join(missing)}, so the phone and region code rules cannot be "
                "checked; nothing was written",
                status=200, op_key=GET_OP, kind="shape",
            )
        gone = f" (contact {contact_id} would have no {phone} after this update)"
        if phone_key in body and body[phone_key] is None:
            if body.get(region_key) is not None:
                raise _region_without_phone(phone, region, gone)
            if region_key not in body:
                body[region_key] = None
                if _filled(record[region_key]):
                    cleared.append((phone, region, record[region_key].strip()))
            continue
        new_phone = body[phone_key] if phone_key in body else record[phone_key]
        new_region = body[region_key] if region_key in body else record[region_key]
        if _empty(new_phone):
            if body.get(region_key) is not None:
                raise _region_without_phone(phone, region, gone)
            continue  # clearing the code of a contact that holds no such phone
        if _empty(new_region):
            way_out = (
                f"clear {phone} as well, or keep {region}"
                if region_key in body
                else f'pass {region}, for example "US" (no default is assumed)'
            )
            raise ValueError(
                f"{region}: {phone} needs an ISO region code (for example US or CA) and contact "
                f"{contact_id} would have none after this update; {way_out}"
            )
    return cleared


def _cleared_note(cleared: list[tuple[str, str, str]]) -> str:
    """The `note` of an update that cleared stored region codes together with their phones. It is added only after the
    answer was checked, so it says what the answer shows."""
    names = " and ".join(f"{region} (was {code})" for _phone, region, code in cleared)
    phones = " and ".join(phone for phone, _region, _code in cleared)
    return (
        f"{names} {'was' if len(cleared) == 1 else 'were'} cleared together with {phones}, because Gorelo would "
        "otherwise keep a region code with no phone number."
    )


class ContactChangeError(GoreloAPIError):
    """The write-unconfirmed shape error whose text for the model lists what the contact held before the update.

    That is the user's own data, needed to put the values back, and personal data. So the error also carries
    `log_summary`, the text for the server log (the operation, the contact id and the parameter names, no value):
    server.LogValueFilter logs a record whose exception, or any exception in its cause or context chain, has that
    attribute (server.PRIVATE_LOG_ATTRIBUTE, and a test pins that the two agree) with that text and without the
    traceback. The pattern of tools.clients.CollateralChangeError.
    """

    def __init__(self, message: str, log_summary: str) -> None:
        super().__init__(message, status=200, op_key=UPDATE_OP, kind="shape", write_unconfirmed=True)
        self.log_summary = log_summary

    def __reduce__(self) -> tuple[Any, ...]:
        # GoreloAPIError.__reduce__ rebuilds a plain GoreloAPIError: a copy would lose log_summary and be logged whole
        return (type(self), (self.message, self.log_summary), dict(self.__dict__))


def _check_answer_id(contact_id: int, answer: dict[str, Any]) -> None:
    """The answer of the update must be the contact that was updated. Gorelo creates a new contact with a new Id when a
    contact moves to another client; this tool never sends ClientId, so another Id is unexpected and loud."""
    shown = answer.get("Id")
    if not isinstance(shown, bool) and shown is not None and str(shown) == str(contact_id):
        return
    if isinstance(shown, int) and not isinstance(shown, bool):
        found = (
            f"is the record of contact {shown}, not of contact {contact_id}: Gorelo may have deactivated contact "
            f"{contact_id} and created contact {shown} (it does that when a contact moves to another client)"
        )
    else:
        found = f"does not carry the Id {contact_id}"
    raise GoreloAPIError(
        f"{UPDATE_OP}: the update was sent, but Gorelo's answer {found}. Tell the user and check with get_contact before "
        "doing anything else; the write may have been applied, so verify it with a read before repeating it",
        status=200, op_key=UPDATE_OP, kind="shape", write_unconfirmed=True,
    )


def _addresses_of(text: Any) -> set[str] | None:
    """The addresses of a contact record's Alias (comma-separated), case-folded; None for a value that is not text."""
    if text is None:
        return set()
    if not isinstance(text, str):
        return None
    return {part.strip().casefold() for part in text.split(",") if part.strip()}


def _previous(param: str, record: dict[str, Any], key: str) -> str:
    """One previous value in words, from the read before the update."""
    if key not in record:
        return f"{param}: not shown by the read"
    value = record[key]
    return f"{param}: empty" if _empty(value) else f"{param}: {json.dumps(value, ensure_ascii=False)}"


def _tags_of(value: Any) -> set[str] | None:
    """A contact's TagIds as a set (null is the empty set); None for a value that is not a list."""
    if value is None:
        return set()
    return {str(item) for item in value} if isinstance(value, list) else None


def _same_set(read: Callable[[Any], set[str] | None], before: Any, after: Any) -> bool:
    """Two values of a record that hold a set (TagIds, Alias): equal sets, or equal as they are when one is not readable."""
    one, other = read(before), read(after)
    return before == after if one is None or other is None else one == other


def _shown_as_sent(param: str, sent: Any, shown: Any) -> bool:
    """A sent value that is no phone or region code: location_id equal; text equal once surrounding whitespace is
    stripped, and for primary_email whatever the case."""
    if param == "location_id":
        return not isinstance(shown, bool) and str(shown) == str(sent)
    if not isinstance(shown, str):
        return False
    if param == "primary_email":
        return shown.strip().casefold() == sent.strip().casefold()
    return shown.replace("\r\n", "\n").strip() == sent.replace("\r\n", "\n").strip()


def _check_answer(contact_id: int, record: dict[str, Any], body: dict[str, Any], answer: dict[str, Any]) -> None:
    """Gorelo's answer must show the update as sent and nothing else changed; every difference is listed in one
    ContactChangeError with the previous values. A sent phone or region code is not compared (Gorelo may rewrite it),
    it only must not come back empty. What the read before did not show is not compared."""
    problems: list[tuple[str, str, str]] = []  # (parameter, record key, what is wrong)
    for param in KEPT_PARAMS:
        key = UPDATE_FIELD_MAP[param]
        partner = PHONE_PARTNER.get(param)
        if key in body:
            if body[key] is None:
                if key not in answer:
                    problems.append((param, key, f"{param} was to be cleared but the answer does not show it"))
                elif not _empty(answer[key]):
                    problems.append((param, key, f"{param} was to be cleared but is not empty"))
            elif partner is not None:
                if _empty(answer.get(key)):
                    problems.append((param, key, f"{param} was sent but the answer shows it empty"))
            elif not _shown_as_sent(param, body[key], answer.get(key)):
                problems.append((param, key, f"{param} was sent but the answer does not show it as sent"))
            continue
        if key not in record:
            continue
        before, after = record[key], answer.get(key)
        if _empty(before) and _empty(after):
            continue
        if partner is not None and body.get(UPDATE_FIELD_MAP[partner]) is not None and not _empty(after):
            continue  # the other half of the pair was changed: this half only has to stay filled
        if before != after:
            problems.append((param, key, f"{param} was not in this call but differs from the value read before it"))
    if "TagIds" in body:
        shown = answer.get("TagIds")
        if not isinstance(shown, list) or _tags_of(shown) != _tags_of(body["TagIds"]):
            problems.append(("tag_ids", "TagIds", "TagIds differ from the tag_ids that were sent"))
    elif "TagIds" in record and not _same_set(_tags_of, record["TagIds"], answer.get("TagIds")):
        problems.append(("tag_ids", "TagIds", "tag_ids was not in this call but TagIds differ from the ones read before it"))
    if "SecondaryEmail" in body:
        wanted = {address.strip().casefold() for address in body["SecondaryEmail"]}
        if "Alias" not in answer or _addresses_of(answer["Alias"]) != wanted:
            problems.append(("secondary_email", "Alias", "Alias does not match the secondary_email list that was sent"))
    elif "Alias" in record and not _same_set(_addresses_of, record["Alias"], answer.get("Alias")):
        problems.append(
            ("secondary_email", "Alias", "secondary_email was not in this call but Alias differs from the one read before it")
        )
    if not problems:
        return
    names = ", ".join(param for param, _key, _text in problems)
    raise ContactChangeError(
        f"{UPDATE_OP}: the update was sent, but Gorelo's answer does not confirm it: "
        f"{'; '.join(text for _param, _key, text in problems)}. Before this update the contact had "
        f"{'; '.join(_previous(param, record, key) for param, key, _text in problems)}. Check with "
        f"get_contact(contact_id={contact_id}) and tell the user before putting anything back (someone else may have "
        "edited the contact meanwhile). The write may have been applied, so verify it with a read before repeating it",
        f"{UPDATE_OP} on contact {contact_id}: the answer does not confirm {names}; previous values withheld from the log",
    )


def _full_contract_back(err: GoreloAPIError, body: dict[str, Any]) -> bool:
    """True for a 400 that says a field of the old full-update contract, one this call did not send, is required."""
    if err.kind != "http" or err.status != HTTP_BAD_REQUEST or err.write_unconfirmed:
        return False
    for note in err.notifications:
        name, text = note.get("property"), str(note.get("message") or "").lower()
        if name in FORMER_REQUIRED and name not in body and ("required" in text or "must not be empty" in text):
            return True
    return False


def _no_client_error(err: GoreloAPIError, contact_id: int) -> ToolError:
    """The same 400 for a temporary contact (the read showed ClientId null): Gorelo's own error, and that fact. It is no
    sign of the old contract."""
    text = format_gorelo_error(err, "update_contact", UPDATE_TOOL_FIELD_MAP)
    suffix = f" [trace {err.trace_id}]" if err.trace_id else ""
    head = text[: -len(suffix)] if suffix and text.endswith(suffix) else text
    return ToolError(
        f"{head.rstrip('. ')}. Contact {contact_id} has no client in Gorelo (ClientId is null: a temporary contact). "
        f"Nothing was written.{suffix}"
    )


def _full_contract_error(err: GoreloAPIError) -> ToolError:
    text = format_gorelo_error(err, "update_contact", UPDATE_TOOL_FIELD_MAP)
    suffix = f" [trace {err.trace_id}]" if err.trace_id else ""
    head = text[: -len(suffix)] if suffix and text.endswith(suffix) else text
    return ToolError(
        f"{head.rstrip('. ')}. Gorelo requires a field that a partial update does not send, so it seems to expect the "
        "whole contact again (its contract before 2026-12-04). Nothing was written. Do not retry; tell the operator that "
        f"this server needs an update.{suffix}"
    )


@gorelo_tool(toolset="core", kind="write", ops=[GET_OP, UPDATE_OP], field_map=UPDATE_TOOL_FIELD_MAP, destructive_hint=True)
async def update_contact(
    ctx: Context,
    contact_id: Annotated[StrictId, Field(description="Contact id (list_contacts).")],
    first_name: Annotated[str | None, Field(description="New first name.")] = None,
    last_name: Annotated[str | None, Field(description="New last name.")] = None,
    primary_email: Annotated[str | None, Field(description="New primary email address.")] = None,
    location_id: Annotated[
        StrictId | None, Field(description="New location of the contact's own client (list_client_locations).")
    ] = None,
    mobile_phone: Annotated[str | None, Field(description="New national number, no country code.")] = None,
    mobile_phone_country_code: Annotated[
        str | None,
        Field(
            description="New ISO region code in capitals (US, CA), not a dial code. Needed with mobile_phone "
            "when none is stored."
        ),
    ] = None,
    office_phone: Annotated[str | None, Field(description="New national number, no country code.")] = None,
    office_phone_country_code: Annotated[
        str | None,
        Field(
            description="New ISO region code in capitals (US, CA), not a dial code. Needed with office_phone "
            "when none is stored."
        ),
    ] = None,
    job_title: Annotated[str | None, Field(description="New job title.")] = None,
    department: Annotated[str | None, Field(description="New department.")] = None,
    time_zone: Annotated[str | None, Field(description="New IANA time zone, e.g. America/New_York.")] = None,
    description: Annotated[str | None, Field(description="New free-text notes.")] = None,
    clear_fields: Annotated[
        list[ClearableField] | None,
        Field(description="Fields to empty. Clearing a phone also clears its region code. Not with a value for the same field."),
    ] = None,
    secondary_email: Annotated[
        list[str] | None,
        Field(
            description="COMPLETE list; replaces ALL secondary emails ([] erases them). The current ones are get_contact's "
            "Alias (comma-separated): to add one, send them all. Omit it to keep them."
        ),
    ] = None,
    tag_ids: Annotated[
        list[StrictId] | None,
        Field(
            description="COMPLETE tag list (list_contact_tags ids, at most 100); replaces ALL tags, [] removes them all. Omit it to keep them."
        ),
    ] = None,
) -> dict:
    """Update a contact; returns the updated contact record. Pass only the fields to change.
    Only what you pass is sent; Gorelo keeps the rest. The contact is read first. clear_fields empties a field; clearing a phone also clears its region code (see the result's `note`). A phone needs a region code. get_contact's Alias holds the secondary emails; secondary_email REPLACES all ([] erases), so to add one send the complete list. The location can be moved, not cleared; the contact cannot move to another client. The answer is checked: on a mismatch the error gives the previous values. Side effects: overwrites the contact; old values are not kept.
    """
    cid = positive_id("contact_id", contact_id)
    clear = _clear_list(clear_fields)
    body = _changes(
        {
            "first_name": first_name,
            "last_name": last_name,
            "primary_email": primary_email,
            "location_id": location_id,
            "mobile_phone": mobile_phone,
            "mobile_phone_country_code": mobile_phone_country_code,
            "office_phone": office_phone,
            "office_phone_country_code": office_phone_country_code,
            "job_title": job_title,
            "department": department,
            "time_zone": time_zone,
            "description": description,
        },
        clear,
    )
    addresses = _addresses("secondary_email", secondary_email, allow_empty=True)
    tags = _tags("tag_ids", tag_ids, allow_empty=True)
    if addresses is not None:
        body["SecondaryEmail"] = addresses
    if tags is not None:
        body["TagIds"] = tags
    if not body:
        raise ValueError(
            "nothing to update: pass at least one of first_name, last_name, primary_email, location_id, "
            "mobile_phone, mobile_phone_country_code, office_phone, office_phone_country_code, job_title, "
            "department, time_zone, description, secondary_email, tag_ids or clear_fields"
        )
    client = client_of(ctx)
    async with record_lock("contact", cid):
        record = _check_read(cid, await client.get_one(GET_OP, path_params={"contactId": cid}, tool="update_contact"))
        cleared = _settle_phones(cid, record, body)
        try:
            data = await client.patch(UPDATE_OP, path_params={"contactId": cid}, json_body=body, tool="update_contact")
        except GoreloAPIError as err:
            if _full_contract_back(err, body):
                if "ClientId" in record and record["ClientId"] is None:
                    raise _no_client_error(err, cid) from err
                raise _full_contract_error(err) from err
            raise
        result = expect_object(data, UPDATE_OP, tool="update_contact")  # raises first when the answer is not a record
        _check_answer_id(cid, result)
        _check_answer(cid, record, body, result)
        return {**result, "note": _cleared_note(cleared)} if cleared else result


# The contact fields delete_contact reports back: what the read showed, because the DELETE answers only the Id.
DELETED_FIELDS = ("Id", "FirstName", "LastName", "PrimaryEmail", "ClientId")


def _delete_unconfirmed(detail: str) -> GoreloAPIError:
    """The answer of the DELETE cannot be used: the delete was sent and answered 2xx, so it may have been applied and must not
    be repeated blindly (the write-unconfirmed shape error of the house)."""
    return GoreloAPIError(
        f"{DELETE_OP}: {detail}; the delete may have been applied, so verify it with a read before repeating it "
        "(get_contact: a 404 means the contact is gone)",
        status=200,
        op_key=DELETE_OP,
        kind="shape",
        write_unconfirmed=True,
    )


def _not_found_error(err: GoreloAPIError, contact_id: int) -> ToolError:
    """The read before the delete answered 404: nothing was sent to delete (Gorelo's DELETE would have answered 200 anyway)."""
    suffix = f" [trace {err.trace_id}]" if err.trace_id else ""
    return ToolError(
        f"contact_id: no contact has the id {contact_id} (Gorelo answered HTTP 404), so nothing was deleted; it may be "
        f"deleted already. Find the contact with list_contacts.{suffix}"
    )


def _in_use_error(err: GoreloAPIError, contact_id: int) -> ToolError:
    """The DELETE answered 409: Gorelo refused and nothing was deleted. Gorelo's own text is kept; the cause and the fix are
    the published contract's (a ticket that is not closed holds the contact as its primary or a secondary contact)."""
    text = format_gorelo_error(err, "delete_contact", GET_FIELD_MAP)
    suffix = f" [trace {err.trace_id}]" if err.trace_id else ""
    head = text[: -len(suffix)] if suffix and text.endswith(suffix) else text
    return ToolError(
        f"{head.rstrip('. ')}. Gorelo refused to delete contact {contact_id}: it is still the primary contact, or one of "
        "the secondary contacts, of a ticket that is not closed (Gorelo's message says how many tickets). Nothing was "
        "deleted. Reassign the contact on those tickets, or close them, then try again."
        f"{suffix}"
    )


@gorelo_tool(toolset="core", kind="destructive", ops=[GET_OP, DELETE_OP], field_map=GET_FIELD_MAP)
async def delete_contact(
    ctx: Context,
    contact_id: Annotated[StrictId, Field(description="Contact id (list_contacts).")],
    confirm: Annotated[StrictBool, Field(description="Must be true to delete; ask the user first.")] = False,
) -> dict:
    """Delete one contact; returns {deleted: true, Id, FirstName, LastName, PrimaryEmail, ClientId} of the contact removed.
    The contact is read first, so an unknown id is a clear not-found error. Gorelo refuses (409) while the contact is the primary or a secondary contact of a ticket that is not closed (its message counts them): reassign it on those tickets or close them, then retry.
    Resolve ids first: contact_id -> list_contacts.
    Side effects: Gorelo marks the contact inactive and keeps its ticket and conversation history; it leaves every list and a get answers 404. This server cannot undo it. Name the contact (its name and client) to the user before asking.
    Ask the user first; needs confirm=true.
    """
    cid = positive_id("contact_id", contact_id)
    require_confirm(
        confirm,
        action=f"delete contact {cid}",
        effect=(
            "Gorelo marks the contact inactive (its ticket and conversation history stays) and it leaves every list and read "
            "at once; this server cannot undo it. Gorelo refuses (409) while the contact is the primary or a secondary "
            "contact of a ticket that is not closed. Nothing has been sent to Gorelo."
        ),
    )
    client = client_of(ctx)
    try:
        record = await client.get_one(GET_OP, path_params={"contactId": cid}, tool="delete_contact")
    except GoreloAPIError as err:
        if err.status == HTTP_NOT_FOUND and err.kind == "http":
            raise _not_found_error(err, cid) from err
        raise
    record = expect_object(record, GET_OP, tool="delete_contact")
    if record.get("Id") != cid or isinstance(record.get("Id"), bool):
        raise GoreloAPIError(
            f"{GET_OP}: the record does not carry the Id {cid}, so nothing was deleted",
            status=200,
            op_key=GET_OP,
            kind="shape",
        )
    deleted = {key: record.get(key) for key in DELETED_FIELDS}
    try:
        data = await client.delete(DELETE_OP, path_params={"contactId": cid}, tool="delete_contact")
    except GoreloAPIError as err:
        if err.status == HTTP_CONFLICT and not err.write_unconfirmed:
            raise _in_use_error(err, cid) from err
        raise
    answer = expect_object(data, DELETE_OP, tool="delete_contact")  # write-unconfirmed unless Data is a record
    answered = answer.get("Id")
    if isinstance(answered, bool) or answered != cid:
        if "Id" not in answer:
            shown = "missing"
        else:
            shown = str(answered) if isinstance(answered, int) and not isinstance(answered, bool) else describe_value(answered)
        raise _delete_unconfirmed(f"the answer's Id is {shown}, expected {cid}")
    return {**deleted, "deleted": True}


@gorelo_tool(toolset="core", kind="read", ops=[TAGS_OP])
async def list_contact_tags(ctx: Context) -> dict:
    """List the tags a contact can be given (not paged; active tags only); returns {items, count}.
    A row's Id is a tag_ids value of create_contact and update_contact; a contact's TagIds (get_contact) lists the tags it has. Rows hold Id, Name, Description, CreatedOn, UpdatedOn and RaiseTicketPriorityId (1 Urgent to 4 Low, null when the tag raises no priority). create_contact_tag adds a tag, update_contact_tag changes one.
    Resolve ids first: none.
    Side effects: None (read-only).
    """
    items = await client_of(ctx).get_list(TAGS_OP, tool="list_contact_tags")
    return list_result(items)


# --------------------------------------------------------------------------
# Contact tags: create and update (contract 533e6ec8e09e)
# --------------------------------------------------------------------------

TAG_TEXT_MAX = 250  # "max 250 characters" (Name and Description of both commands)
TAG_PRIORITY_LABELS = {1: "Urgent", 2: "High", 3: "Normal", 4: "Low"}
TAG_PRIORITY_SCALE = ", ".join(f"{number} {label}" for number, label in TAG_PRIORITY_LABELS.items())

CREATE_TAG_MAP = {"name": "Name", "description": "Description", "raise_ticket_priority_id": "RaiseTicketPriorityId"}
UPDATE_TAG_MAP = {**CREATE_TAG_MAP, "tag_id": "tagId"}  # the placeholder too, so an error about the id names tag_id

TagClearable = Literal["description", "raise_ticket_priority_id"]
TAG_CLEARABLE = get_args(TagClearable)
TAG_CLEAR_VALUES = {param: None for param in TAG_CLEARABLE}  # both clear with an explicit null
TAG_FIELDS = ("Name", "Description", "RaiseTicketPriorityId")

TAG_PRIORITY_HELP = (
    "Lowest priority a ticket starts at when its main contact has this tag: 1 Urgent, 2 High, 3 Normal, 4 Low. "
    "Omit for none."
)


def _tag_text(param: str, value: Any) -> Any:
    """Text of 1 to 250 characters that is not blank; None passes (not given)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{param}: expected text, got {describe_value(value)}")
    if not value.strip():
        raise ValueError(f"{param}: must not be empty or whitespace only")
    if len(value) > TAG_TEXT_MAX:
        raise ValueError(f"{param}: at most {TAG_TEXT_MAX} characters, got {len(value)}")
    return value


def _tag_priority(param: str, value: Any) -> Any:
    """A ticket priority of 1 to 4 (Urgent to Low); None passes (not given)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{param}: expected a whole number, {TAG_PRIORITY_SCALE}; got {describe_value(value)}")
    if value not in TAG_PRIORITY_LABELS:
        raise ValueError(f"{param}: expected {TAG_PRIORITY_SCALE}, got {value}")
    return value


def _tag_text_of(value: Any) -> str | None:
    """A tag text as compared: surrounding whitespace aside, a null and a blank are the same."""
    if isinstance(value, str):
        return value.strip() or None
    return None if value is None else describe_value(value)


def _tag_unconfirmed(op_key: str, detail: str) -> GoreloAPIError:
    """Gorelo answered 2xx but the answer or the re-read does not show the write: it may have been applied (the house
    write-unconfirmed shape error), so it must be checked with list_contact_tags before it is repeated."""
    return GoreloAPIError(
        f"{op_key}: {detail}; the write may have been applied, so verify it with a read before repeating it "
        "(list_contact_tags)",
        status=200,
        op_key=op_key,
        kind="shape",
        write_unconfirmed=True,
    )


def _tag_read_failure(err: Exception) -> str:
    """Why the read of the tag list failed, worded about the READ (the write it follows has already succeeded)."""
    if isinstance(err, GoreloAPIError):
        if err.kind == "timeout":
            return f"{TAGS_OP} timed out"
        if err.kind == "transport":
            return f"the connection to Gorelo failed during {TAGS_OP}"
        if err.status is not None:
            return f"{TAGS_OP} answered HTTP {err.status}"
    return str(err)


def _tag_warning(tag_id: Any, reason: str) -> dict[str, Any]:
    return {
        "Id": tag_id,
        "warning": f"the write succeeded; {reason}. Do not repeat the write; check with list_contact_tags.",
    }


def _tag_row(rows: Any, tag_id: Any) -> dict[str, Any] | None:
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and row.get("Id") == tag_id:
            return row
    return None


def _tag_answer_id(data: Any, op_key: str, tool: str, expected: int | None = None) -> int:
    """The Id of a tag write's answer ({Id}); when `expected` is given the answer must carry that same Id."""
    answered = created_id(data, op_key, tool=tool)
    if expected is not None and answered != expected:
        raise _tag_unconfirmed(op_key, f"Gorelo reported success for tag {expected} but answered with Id {answered}")
    return answered


def _tag_mismatch(row: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    """The fields of the re-read row that differ from what the write should have left (texts are not quoted)."""
    problems = []
    for key, want in expected.items():
        shown = row.get(key)
        if key == "RaiseTicketPriorityId":
            if shown != want or isinstance(shown, bool):
                problems.append(f"RaiseTicketPriorityId is {shown!r}, expected {want!r}")
        elif _tag_text_of(shown) != _tag_text_of(want):
            problems.append(f"{key} is not what was sent")
    return problems


async def _tag_list(ctx: Context, tool: str) -> list[Any]:
    return await client_of(ctx).get_list(TAGS_OP, tool=tool)


async def _tag_taken_error(ctx: Context, err: GoreloAPIError, name: str) -> ToolError:
    """The error of a create that answered 409: Gorelo's own text plus the Id of the tag that already has the name.

    Gorelo puts that Id in DataContext.ExistingId, which GoreloAPIError does not keep, so the tag list is read instead."""
    text = format_gorelo_error(err, "create_contact_tag", CREATE_TAG_MAP)
    trace = f" [trace {err.trace_id}]" if err.trace_id else ""
    head = text[: -len(trace)] if trace and text.endswith(trace) else text
    try:
        rows = await _tag_list(ctx, "create_contact_tag")
    except (GoreloAPIError, SpecViolation):
        extra = "A tag with this name exists already; find its Id with list_contact_tags"
    else:
        wanted = name.strip().casefold()
        same = [
            row for row in rows
            if isinstance(row, dict) and isinstance(row.get("Name"), str) and row["Name"].strip().casefold() == wanted
            and isinstance(row.get("Id"), int)
        ]
        if len(same) == 1:
            extra = (
                f"The contact tag with this name already exists: Id {same[0]['Id']} ({same[0]['Name']}); use that id in "
                "tag_ids, or choose another name"
            )
        elif same:
            ids = ", ".join(f"Id {row['Id']} ({row['Name']})" for row in same)
            extra = (
                f"Several contact tags match this name ignoring case: {ids}; the one Gorelo means is among them (see "
                "list_contact_tags), or choose another name"
            )
        else:
            extra = "No listed contact tag has exactly this name; look for it with list_contact_tags"
    return ToolError(f"{head.rstrip('. ')}. {extra}.{trace}")


@gorelo_tool(toolset="core", kind="write", ops=[CREATE_TAG_OP, TAGS_OP], field_map=CREATE_TAG_MAP)
async def create_contact_tag(
    ctx: Context,
    name: Annotated[str, Field(description=f"Tag name, at most {TAG_TEXT_MAX} characters; not the name of another tag or a built-in one.")],
    description: Annotated[str | None, Field(description=f"What the tag is for, at most {TAG_TEXT_MAX} characters.")] = None,
    raise_ticket_priority_id: Annotated[StrictId | None, Field(description=TAG_PRIORITY_HELP)] = None,
) -> dict:
    """Create a contact tag; returns its row {Id, Name, Description, ...} (read back from the tag list), or {Id, warning} if the read-back fails: then do not repeat the create.
    Give the Id to contacts as tag_ids. With raise_ticket_priority_id the tag lifts a ticket's priority when it is created and when its main contact changes to a contact with the tag; it never lowers one; open tickets are otherwise unchanged. A name already used is a 409 naming the existing Id.
    The tag CANNOT be deleted through this server or the API (there is no delete), so do not create test tags casually. update_contact_tag changes one.
    Side effects: adds a tag to the account's contact tags for good.
    """
    label = _tag_text("name", name)
    if label is None:
        raise ValueError("name: required")
    text = _tag_text("description", description)
    priority = _tag_priority("raise_ticket_priority_id", raise_ticket_priority_id)
    body = build_body({"name": label, "description": text, "raise_ticket_priority_id": priority}, CREATE_TAG_MAP)
    try:
        data = await client_of(ctx).post(CREATE_TAG_OP, json_body=body, tool="create_contact_tag")
    except GoreloAPIError as err:
        if err.status == HTTP_CONFLICT and not err.write_unconfirmed:
            raise await _tag_taken_error(ctx, err, label) from err
        raise
    new_id = _tag_answer_id(data, CREATE_TAG_OP, "create_contact_tag")
    try:
        rows = await _tag_list(ctx, "create_contact_tag")
    except (GoreloAPIError, SpecViolation) as err:
        return _tag_warning(new_id, f"re-reading it failed: {_tag_read_failure(err)}")
    row = _tag_row(rows, new_id)
    if row is None:
        return _tag_warning(new_id, f"the list of contact tags does not show tag {new_id}")
    problems = _tag_mismatch(row, {"Name": label, "Description": text, "RaiseTicketPriorityId": priority})
    if problems:
        raise _tag_unconfirmed(
            CREATE_TAG_OP, f"tag {new_id} was created but the tag list shows it differently ({'; '.join(problems)})"
        )
    return row


def _tag_clear_list(clear_fields: list[str] | None) -> list[str]:
    """clear_fields as a list of distinct, accepted parameter names (a local error otherwise)."""
    if clear_fields is None:
        return []
    if not clear_fields:
        raise ValueError("clear_fields: must not be an empty list; omit it when nothing should be cleared")
    names: list[str] = []
    for name in clear_fields:
        if name == "name":
            raise ValueError("clear_fields: the name of a tag cannot be cleared; pass a new name in name instead")
        if name not in TAG_CLEARABLE:
            raise ValueError(f"clear_fields: unknown field {name!r}; accepted: {', '.join(TAG_CLEARABLE)}")
        if name not in names:
            names.append(name)
    return names


@gorelo_tool(
    toolset="core", kind="write", ops=[UPDATE_TAG_OP, TAGS_OP], field_map=UPDATE_TAG_MAP, destructive_hint=True
)
async def update_contact_tag(
    ctx: Context,
    tag_id: Annotated[StrictId, Field(description="Contact tag id (list_contact_tags).")],
    name: Annotated[str | None, Field(description=f"New name, at most {TAG_TEXT_MAX} characters; cannot be cleared; not another tag's name.")] = None,
    description: Annotated[str | None, Field(description=f"New description, at most {TAG_TEXT_MAX} characters. To empty it use clear_fields.")] = None,
    raise_ticket_priority_id: Annotated[StrictId | None, Field(description="New lowest ticket priority: 1 Urgent, 2 High, 3 Normal, 4 Low. To stop raising priority use clear_fields.")] = None,
    clear_fields: Annotated[
        list[TagClearable] | None,
        Field(description="Fields to empty (sent as null): description, raise_ticket_priority_id. Not with a value for the same field."),
    ] = None,
) -> dict:
    """Change a contact tag; returns its row (read back from the tag list), or {Id, warning} if the read-back fails. Pass only what changes.
    An omitted field keeps its value. The name cannot be cleared; a name used by another tag is a 400 on name. Gorelo's built-in tags cannot be changed (409). An unknown id is a 404. A new raise_ticket_priority_id applies when a ticket is created or its main contact changes to a contact with the tag; it never lowers a priority and open tickets are otherwise unchanged. The answer is checked against the tag list.
    Resolve ids first: tag_id -> list_contact_tags.
    Side effects: overwrites the tag's name, description or priority; old values are not kept.
    """
    tid = positive_id("tag_id", tag_id)
    clear = _tag_clear_list(clear_fields)
    values = {
        "name": _tag_text("name", name),
        "description": _tag_text("description", description),
        "raise_ticket_priority_id": _tag_priority("raise_ticket_priority_id", raise_ticket_priority_id),
    }
    for param in clear:
        if values[param] is not None:
            raise ValueError(f"{param}: cannot be given a value and listed in clear_fields in the same call")
    body = build_body(values, CREATE_TAG_MAP, clear=clear, clear_values=TAG_CLEAR_VALUES)
    if not body:
        raise ValueError(
            "nothing to update: pass at least one of name, description, raise_ticket_priority_id or clear_fields"
        )
    client = client_of(ctx)
    async with record_lock("contact_tag", tid):
        # nothing is written yet, so a failure is plain
        before = _tag_row(await _tag_list(ctx, "update_contact_tag"), tid)
        data = await client.patch(UPDATE_TAG_OP, path_params={"tagId": tid}, json_body=body, tool="update_contact_tag")
        _tag_answer_id(data, UPDATE_TAG_OP, "update_contact_tag", expected=tid)
        try:
            rows = await _tag_list(ctx, "update_contact_tag")
        except (GoreloAPIError, SpecViolation) as err:
            return _tag_warning(tid, f"re-reading it failed: {_tag_read_failure(err)}")
        row = _tag_row(rows, tid)
        if row is None:
            return _tag_warning(tid, f"the list of contact tags does not show tag {tid}")
        expected = {key: body[key] for key in TAG_FIELDS if key in body}
        if before is not None:  # what the caller did not change must be as it was
            expected.update({key: before[key] for key in TAG_FIELDS if key not in expected and key in before})
        problems = _tag_mismatch(row, expected)
        if problems:
            previous = ""
            if before is not None:
                previous = (
                    f"; before the write the tag was Name {before.get('Name')!r}, Description {before.get('Description')!r}, "
                    f"RaiseTicketPriorityId {before.get('RaiseTicketPriorityId')!r}"
                )
            raise _tag_unconfirmed(
                UPDATE_TAG_OP, f"tag {tid} was updated but the tag list shows it differently ({'; '.join(problems)}){previous}"
            )
        return row

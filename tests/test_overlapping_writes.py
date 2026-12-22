"""Two calls on the SAME Gorelo record at the same time, through the real tool functions and a stateful fake Gorelo.

A chat can send several calls in one turn, writes included. A tool that reads a record and then writes from what it read (it
resends a list, lets a check pass, or compares the record after the write with the one before it) would lose a change when
a second call changed the record in between, and both calls would say OK. So each such tool holds the one lock of its
record (tools/_locks.py) from its first read to its last one.

The fake applies every write to the stored record at one instant, half of its latency after the request came in, so a loss
comes from the tool and never from the fake. The second call starts a short time after the first: its first read lands
before the first call has written. Every test here fails when `record_lock` does nothing.
"""

import asyncio
import copy
import gc
import json

import httpx
import pytest
import test_tools_catalog as catalog
import test_tools_clients as clients
import test_tools_contacts as contacts
import test_tools_contracts as contracts
import test_tools_conversations as conversations
import test_tools_documents as documents
import test_tools_invoices as invoices
import test_tools_projects as projects
import test_tools_tickets as tickets
import test_tools_uptime as uptime
from conftest import call_tool_outcome, make_ctx, uid
from fastmcp import Client
from fastmcp.exceptions import ToolError

import tools  # noqa: F401  (importing the package registers every tool)
import tools._locks as _locks
from tools.closeout import close_out_ticket

pytestmark = pytest.mark.anyio

LATENCY = 0.04  # seconds per request; a write is applied halfway
GAP = 0.012  # the second call starts this long after the first, so its first read lands before the first write

TICKET, TICKET_2 = uid(1), uid(3)
COMMENT, PROJECT, TASK = uid(2), uid(61), uid(62)
STATUSES = [
    {"Id": i, "Name": name, "BaseStatus": {"Id": i, "Name": name}}
    for i, name in ((1, "New"), (2, "Open"), (3, "Solved"), (4, "Closed"))
]
BILLING = {
    "ServiceLine": {"Id": 11, "Name": "a"},
    "BillingRole": {"Id": 22, "Name": "b"},
    "WorkType": {"Id": 33, "Name": "c"},
    "BillableStatus": {"Id": 1, "Name": "Billable"},
}


def file_row(name):
    return {"Name": name, "Url": f"https://files.example.test/x/{name}?sig=T"}


class Refused(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.args = (status, code, message)


class Store(httpx.AsyncBaseTransport):
    """A fake Gorelo holding records by path. It answers after LATENCY and applies each write at one instant."""

    def __init__(self, records):
        self.records = copy.deepcopy(records)
        self.time_entries: list[dict] = []
        self.notes: list[dict] = []
        self.patches: list[tuple[str, dict]] = []
        self.status_changes = 0
        self.versions_current: str | None = None
        self.in_flight = 0
        self.most_in_flight = 0

    async def handle_async_request(self, request):
        raw = await request.aread()
        body = json.loads(raw) if raw else None
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            await asyncio.sleep(LATENCY / 2)
            context = None
            try:
                code, data = 200, copy.deepcopy(self.answer(request.method, request.url.path, body, dict(request.url.params)))
            except Refused as refusal:
                code, notice, message = refusal.args
                data = None
            if isinstance(data, tuple):
                data, context = data
            await asyncio.sleep(LATENCY / 2)
        finally:
            self.in_flight -= 1
        envelope = {"StatusCode": code, "IsSuccess": code < 400, "Data": data, "DataContext": context, "Notifications": []}
        if code >= 400:
            envelope["Notifications"] = [
                {"Code": notice, "Message": message, "PropertyName": None, "ActionHint": None, "DocUrl": None}
            ]
            envelope["DataContext"] = {"TraceId": "00-ab-cd-01"}
        return httpx.Response(code, json=envelope)

    @staticmethod
    def page(rows):
        pagination = {"NextCursor": None, "PreviousCursor": None, "HasMore": False, "HasPrevious": False, "TotalCount": len(rows)}
        return rows, {"Pagination": pagination}

    def answer(self, method, path, body, query):
        records = self.records
        if method == "GET":
            return self.read(path, query)
        if method == "POST":
            return self.create(path, body)
        assert method == "PATCH", (method, path)
        record = records[path]
        self.patches.append((path, copy.deepcopy(body)))
        body = dict(body)
        if "/invoices/" in path:
            return self.change_invoice(record, body)
        if "/contracts/" in path:
            return self.change_contract(record, body)
        if "/items/" in path:
            if "SubItems" in body:
                record["SubItems"] = [
                    {"ItemId": x["ItemId"], "Name": "P", "Quantity": x["Quantity"], "UnitCost": 1.0, "UnitPrice": 2.0}
                    for x in body.pop("SubItems")
                ]
            record.update(body)
            return record
        if "/contacts/tags/" in path:
            record.update(body)
            return {"Id": 9}
        if "/contacts/" in path:
            records[path] = contacts.applied(record, body)
            return records[path]
        if "/locations/" in path:
            if "BillingContactIds" in body:
                record["BillingContactIds"] = ",".join(map(str, body.pop("BillingContactIds")))
            record.update(body)
            return record
        if "/clients/" in path:
            for given in body.pop("CustomProperties", []):
                row = next(x for x in record["CustomProperties"] if x["Id"] == given["Id"])
                row.update(Value=given["Value"], IsSet=given["Value"] is not None)
            record.update(body)
            return record
        if "/comments/" in path:
            if "Body" in body:
                record["BodyHtml"] = body.pop("Body")
            if "Attachments" in body:
                record["Attachments"] = [x if "Url" in x else file_row(f"upload-{x['Id'][:8]}") for x in body["Attachments"]]
            return record
        if "/tickets/" in path:
            for key, value in body.pop("BillingOverride", {}).items():
                record["BillingOverride"][key[:-2]] = {"Id": value, "Name": f"n{value}"}  # a part left out is kept
            if "StatusId" in body:
                record["Status"] = {"Id": body.pop("StatusId"), "Name": STATUSES[record["Status"]["Id"] - 1]["Name"]}
                self.status_changes += 1
            record.update(body)
            return record
        if "/documents/" in path:
            if "Attachments" in body:
                body["Attachments"] = [x if "Url" in x else file_row(f"upload-{x['Id'][:8]}") for x in body["Attachments"]]
            record.update(body)
            return record
        if "/uptime/" in path:
            if "Target" in body:
                record["Target"] = {"Ip": None, "Port": None, "Url": None, **body.pop("Target")}
            record.update(body)
            return record
        raise AssertionError((method, path))

    def read(self, path, query):
        records = self.records
        if path == "/v1/tickets/statuses":
            return STATUSES
        if path == "/v1/tickets":
            wanted = query.get("Query", "").lower()
            return self.page(
                [
                    row
                    for key, row in records.items()
                    if key.startswith("/v1/tickets/") and key.count("/") == 3
                    and wanted in (str(row["Number"]).lower(), row["DisplayNumber"].lower())
                ]
            )
        if path == "/v1/time-entries":
            rows = [x for x in self.time_entries if x["Ticket"]["Id"] in query.get("TicketIds", x["Ticket"]["Id"]).split(",")]
            return self.page(rows)
        if path.startswith("/v1/time-entries/"):
            return next(x for x in self.time_entries if x["Id"] == int(path.rsplit("/", 1)[1]))
        if path == "/v1/contacts/tags":
            return [records["/v1/contacts/tags/9"]]
        if path == "/v1/invoices":
            return self.page([records[f"/v1/invoices/{invoices.INVOICE_ID}"]])
        if path == "/v1/documents":
            return self.page([])
        if path.endswith("/versions"):
            versions = (uid(12), uid(13), uid(14))
            return self.page([documents.version_row(v, current=v == self.versions_current) for v in versions])
        if path not in records:
            raise Refused(404, "070202", "The requested resource was not found.")
        return records[path]

    def create(self, path, body):
        records = self.records
        if path.endswith("/restore"):
            version = path.split("/")[-2]
            self.versions_current = version
            record = records[f"/v1/documents/{documents.DOC}"]
            record["Body"] = {uid(12): "<p>VERSION-1 body</p>", uid(13): "<p>VERSION-2 body</p>"}[version]
            return record
        if path == "/v1/time-entries":
            if records[f"/v1/tickets/{body['TicketId']}"]["Status"]["Id"] == 4:
                raise Refused(409, "070203", "The ticket is closed.")
            entry = {
                "Id": 1000 + len(self.time_entries),
                "Ticket": {"Id": body["TicketId"], "Number": 1, "Title": "t"},
                "Task": None,
                "User": {"Id": body["UserId"], "Name": "Alex Example"},
                "StartedOn": body.get("StartedOn"),
                "EndedOn": body.get("EndedOn"),
                "ActualHours": body.get("ActualHours", 1.0),
                "ServiceLine": None,
                "BillableStatus": {"Id": 1, "Name": "x"},
                "Comment": body.get("Comment"),
            }
            self.time_entries.append(entry)
            return {"Id": entry["Id"]}
        if path.endswith("/comments"):
            note_id = uid(800 + len(self.notes))
            self.notes.append(body)
            records[f"{path}/{note_id}"] = conversations.comment(800 + len(self.notes) - 1, body=body["Body"])
            return {"Id": note_id}
        raise AssertionError(("POST", path))

    def change_invoice(self, record, body):
        if "StatusId" in body:
            record["Status"] = {"Id": body.pop("StatusId"), "Name": "Approved"}
        elif record["Status"]["Id"] in (3, 4, 6):
            raise Refused(409, "070201", "The invoice cannot be changed in this status.")
        if "LineItems" in body:
            have = {x["Id"]: x for x in record["LineItems"]}
            out = []
            for given in body.pop("LineItems"):
                if "Id" in given:
                    out.append({**have[given["Id"]], **{k: v for k, v in given.items() if k != "Id"}})
                else:
                    number = 900 + len(record["LineItems"]) + len(out)
                    description = given.get("Description")
                    out.append(
                        invoices.line_row(
                            given["ItemId"], Id=uid(number), Name=description or "New", Description=description, Quantity=given["Quantity"]
                        )
                    )
            record["LineItems"] = out
        record.update(body)
        return record

    def change_contract(self, record, body):
        if "ServiceLines" in body:
            have = {x["Id"]: x for x in record["ServiceLines"]}
            out = []
            for given in body.pop("ServiceLines"):
                if "Id" in given:
                    out.append({**have[given["Id"]], **{k: v for k, v in given.items() if k in ("Name", "AutoApproveTime")}})
                else:
                    out.append(contracts.line_record(900 + len(out), given["Name"], given["LaborTermsId"]))
            record["ServiceLines"] = out
        record.update(body)
        return record


def open_ticket(guid=TICKET, number=1, **extra):
    detail = tickets.ticket_detail(1, Id=guid, ClientId=42, BillingOverride=copy.deepcopy(BILLING))
    detail.update(Number=number, DisplayNumber=f"TCK-{number}", Status={"Id": 2, "Name": "Open"})
    detail.update(extra)
    return detail


def records_of_ticket():
    return {f"/v1/tickets/{TICKET}": open_ticket()}


CLOSE = {
    "ticket_id": TICKET,
    "status_id": 3,
    "user_id": 7,
    "started_on": "2026-12-18T14:00:00Z",
    "actual_hours": 1.0,
    "billable_status_id": 1,
    "note": "<p>Done</p>",
}


@pytest.fixture(autouse=True)
def the_lock_table_is_empty_before_and_after():
    gc.collect()
    assert len(_locks._LOCKS) == 0
    yield
    gc.collect()
    assert len(_locks._LOCKS) == 0, "a lock was left behind"


@pytest.fixture
def server(server_factory):
    return lambda store: server_factory(store, destructive=True)


async def overlap(server, store, first, second, gap=GAP):
    """Both calls through one in-process session: the second starts `gap` seconds after the first."""
    async with Client(server(store)) as client:

        async def later():
            await asyncio.sleep(gap)
            return await call_tool_outcome(client, *second)

        return await asyncio.gather(call_tool_outcome(client, *first), later())


def names(rows):
    return [x["Name"] for x in rows]


def both_ok(results):
    assert [r.is_error for r in results] == [False, False], [r.error for r in results]


# --------------------------------------------------------------------------
# One overlapping pair per tool that reads a record and then writes from the read
# --------------------------------------------------------------------------


async def test_update_document_two_edits_are_both_stored(server):
    path = f"/v1/documents/{documents.DOC}"
    store = Store({path: documents.detail(Body="<p>Owner: Ana</p><p>Port: 22</p>")})
    first = ("update_document", {"document_id": documents.DOC, "edits": [{"find": "Ana", "replace": "Ben"}]})
    second = ("update_document", {"document_id": documents.DOC.upper(), "edits": [{"find": "22", "replace": "2222"}]})
    both_ok(await overlap(server, store, first, second))
    assert store.records[path]["Body"] == "<p>Owner: Ben</p><p>Port: 2222</p>"


async def test_update_document_two_attachments_are_not_dropped_silently(server):
    path = f"/v1/documents/{documents.DOC}"
    store = Store({path: documents.detail()})
    first = ("update_document", {"document_id": documents.DOC, "attachments": [{"id": uid(71)}]})
    second = ("update_document", {"document_id": documents.DOC, "attachments": [{"id": uid(72)}]})
    one, two = await overlap(server, store, first, second)
    # the second list would drop the file the first call added: the tool's own check refuses it, nobody loses a file silently
    assert not one.is_error and two.is_error and "upload-00000071" in two.error
    assert "upload-00000071" in names(store.records[path]["Attachments"])


async def test_restore_document_version_is_not_overwritten_by_an_edit_read_before_it(server):
    path = f"/v1/documents/{documents.DOC}"
    store = Store({path: documents.detail()})
    edit = ("update_document", {"document_id": documents.DOC, "edits": [{"find": "nightly", "replace": "weekly"}]})
    restore = ("restore_document_version", {"document_id": documents.DOC, "version_id": uid(12)})
    both_ok(await overlap(server, store, edit, restore))
    assert store.records[path]["Body"] == "<p>VERSION-1 body</p>"  # the restore came last and stays


async def test_update_contract_two_added_lines_are_both_stored(server):
    path = "/v1/contracts/9"
    store = Store({path: contracts.three_lines()})
    first = ("update_contract", {"contract_id": 9, "confirm": True, "service_lines": [{"name": "Backup", "labor_terms_id": 4}]})
    second = ("update_contract", {"contract_id": 9, "confirm": True, "service_lines": [{"name": "Phones", "labor_terms_id": 4}]})
    both_ok(await overlap(server, store, first, second))
    assert {"Backup", "Phones"} <= set(names(store.records[path]["ServiceLines"]))


async def test_update_item_second_sub_item_list_may_not_drop_the_first_ones_item(server):
    store = Store({catalog.ITEM_PATH: catalog.bundle_with(catalog.PRODUCT_A)})

    def sub(*ids):
        return [{"item_id": x, "quantity": 1} for x in ids]

    first = ("update_item", {"item_id": catalog.ITEM_ID, "sub_items": sub(catalog.PRODUCT_A, catalog.PRODUCT_B)})
    second = ("update_item", {"item_id": catalog.ITEM_ID, "sub_items": sub(catalog.PRODUCT_A, catalog.PRODUCT_C)})
    one, two = await overlap(server, store, first, second)
    assert not one.is_error and two.is_error and catalog.PRODUCT_B in two.error
    assert [x["ItemId"] for x in store.records[catalog.ITEM_PATH]["SubItems"]] == [catalog.PRODUCT_A, catalog.PRODUCT_B]


async def test_update_client_location_second_billing_list_may_not_drop_the_first_ones_contact(server):
    path = "/v1/clients/9101/locations/9001"
    store = Store({path: clients.with_billing("41")})
    first = ("update_client_location", {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [41, 42]})
    second = ("update_client_location", {"client_id": 9101, "location_id": 9001, "billing_contact_ids": [41, 43]})
    one, two = await overlap(server, store, first, second)
    assert not one.is_error and two.is_error and "42" in two.error
    assert store.records[path]["BillingContactIds"] == "41,42"


async def test_update_invoice_two_added_lines_are_both_stored(server):
    path = f"/v1/invoices/{invoices.INVOICE_ID}"
    store = Store({path: invoices.open_invoice()})

    def add(item, text):
        return ("update_invoice", {"invoice_id": invoices.INVOICE_ID, "add_lines": [{"item_id": item, "quantity": 1, "description": text}]})

    both_ok(await overlap(server, store, add(invoices.ITEM_A, "Cable"), add(invoices.ITEM_B, "Router")))
    assert {"Cable", "Router"} <= set(names(store.records[path]["LineItems"]))


async def test_approve_invoice_twice_approves_once(server):
    path = f"/v1/invoices/{invoices.INVOICE_ID}"
    store = Store({path: invoices.open_invoice()})
    call = ("approve_invoice", {"invoice_id": invoices.INVOICE_ID, "confirm": True})
    one, two = await overlap(server, store, call, call)
    assert not one.is_error and two.is_error
    assert len([body for _, body in store.patches if "StatusId" in body]) == 1


async def test_update_invoice_after_an_approval_is_refused_not_pushed_late(server):
    path = f"/v1/invoices/{invoices.INVOICE_ID}"
    store = Store({path: invoices.open_invoice()})
    approve = ("approve_invoice", {"invoice_id": invoices.INVOICE_ID, "confirm": True})
    change = ("update_invoice", {"invoice_id": invoices.INVOICE_ID, "reference": "PO-1"})
    one, two = await overlap(server, store, approve, change)
    assert not one.is_error and two.is_error
    assert store.records[path]["Status"]["Name"] == "Approved" and store.records[path].get("Reference") != "PO-1"
    assert [("Reference" in body) for _, body in store.patches] == [False]


@pytest.mark.parametrize(
    "name, path, arguments",
    [
        (
            "update_ticket_comment",
            f"/v1/tickets/{TICKET}/comments/{COMMENT}",
            {"ticket_id": TICKET, "comment_id": COMMENT},
        ),
        (
            "update_project_comment",
            f"/v1/projects/{PROJECT}/comments/{COMMENT}",
            {"project_id": PROJECT, "comment_id": COMMENT},
        ),
        (
            "update_task_comment",
            f"/v1/projects/{PROJECT}/tasks/{TASK}/comments/{COMMENT}",
            {"project_id": PROJECT, "task_id": TASK, "comment_id": COMMENT},
        ),
    ],
)
async def test_comment_edits_with_a_file_each_do_not_drop_a_file_silently(server, name, path, arguments):
    record = conversations.comment(2) if name == "update_ticket_comment" else projects.comment_record(COMMENT)
    store = Store({path: record})
    first = (name, {**arguments, "attachments": [{"id": uid(71)}]})
    second = (name, {**arguments, "attachments": [{"id": uid(72)}]})
    one, two = await overlap(server, store, first, second)
    assert not one.is_error and two.is_error and "upload-00000071" in two.error
    assert names(store.records[path]["Attachments"]) == ["upload-00000071"]


async def test_update_ticket_billing_parts_of_two_calls_are_both_stored(server):
    path = f"/v1/tickets/{TICKET}"
    store = Store(records_of_ticket())
    first = ("update_ticket", {"ticket_id": TICKET, "billing_service_line_id": 111})
    second = ("update_ticket", {"ticket_id": TICKET, "billing_work_type_id": 333})
    both_ok(await overlap(server, store, first, second))
    assert {k: v["Id"] for k, v in store.records[path]["BillingOverride"].items()} == {
        "ServiceLine": 111,
        "BillingRole": 22,
        "WorkType": 333,
        "BillableStatus": 1,
    }


async def test_update_uptime_check_ip_and_port_of_two_calls_are_both_stored(server):
    store = Store({uptime.CHECK_PATH: uptime.tcp_check()})
    first = ("update_uptime_check", {"check_id": uptime.CHECK_ID, "ip": "203.0.113.99"})
    second = ("update_uptime_check", {"check_id": uptime.CHECK_ID, "port": 443})
    both_ok(await overlap(server, store, first, second))
    target = store.records[uptime.CHECK_PATH]["Target"]
    assert (target["Ip"], target["Port"]) == ("203.0.113.99", 443)


async def test_update_client_two_custom_fields_are_stored_and_neither_call_reports_a_false_change(server):
    path = "/v1/clients/9101"
    store = Store({path: clients.client_with_custom_properties(saved=(5, 9))})
    first = ("update_client", {"client_id": 9101, "custom_properties": [{"id": 5, "value": "a"}]})
    second = ("update_client", {"client_id": 9101, "custom_properties": [{"id": 9, "value": "b"}]})
    both_ok(await overlap(server, store, first, second))
    assert {x["Id"]: x["Value"] for x in store.records[path]["CustomProperties"] if x["Id"] in (5, 9)} == {5: "a", 9: "b"}


async def test_update_contact_two_fields_are_stored_and_neither_call_reports_a_false_change(server):
    path = "/v1/contacts/5"
    store = Store({path: contacts.contact_record()})
    first = ("update_contact", {"contact_id": 5, "job_title": "CTO"})
    second = ("update_contact", {"contact_id": 5, "department": "Board"})
    both_ok(await overlap(server, store, first, second))
    assert (store.records[path]["JobTitle"], store.records[path]["Department"]) == ("CTO", "Board")


async def test_update_contact_clearing_a_phone_beside_a_new_region_code_is_refused_by_the_existing_check(server):
    path = "/v1/contacts/5"
    store = Store({path: contacts.contact_record()})
    first = ("update_contact", {"contact_id": 5, "clear_fields": ["mobile_phone"]})
    second = ("update_contact", {"contact_id": 5, "mobile_phone_country_code": "CA"})
    one, two = await overlap(server, store, first, second)
    # the region code alone, on a contact that now has no phone, is the state the tool refuses: it is never stored
    assert not one.is_error and two.is_error
    assert store.records[path]["MobilePhone"] in (None, "") and store.records[path]["MobilePhoneCountryCode"] != "CA"


async def test_update_contact_tag_two_fields_are_stored_and_neither_call_reports_a_false_change(server):
    path = "/v1/contacts/tags/9"
    store = Store({path: contacts.tag_row()})
    first = ("update_contact_tag", {"tag_id": 9, "name": "VIP"})
    second = ("update_contact_tag", {"tag_id": 9, "description": "New text"})
    both_ok(await overlap(server, store, first, second))
    assert (store.records[path]["Name"], store.records[path]["Description"]) == ("VIP", "New text")


# --------------------------------------------------------------------------
# close_out_ticket: the second of two calls changes nothing
# --------------------------------------------------------------------------


def written(store):
    return len(store.time_entries), len(store.notes), store.status_changes


@pytest.mark.parametrize("target", [3, 4], ids=["target Solved", "target Closed"])
async def test_two_identical_close_outs_write_one_entry_one_note_and_one_status_change(server, target):
    store = Store(records_of_ticket())
    call = ("close_out_ticket", {**CLOSE, "status_id": target})
    one, two = await overlap(server, store, call, call)
    assert not one.is_error and two.is_error
    assert written(store) == (1, 1, 1)
    if target == 4:
        assert "already Closed" in two.error and "nothing is left to do: check list_time_entries" in two.error
    else:
        assert "would log the time twice" in two.error and "check list_ticket_comments and get_ticket first" in two.error
    assert "Nothing was written" in two.error


async def test_a_guid_and_a_display_number_share_the_lock(server):
    store = Store(records_of_ticket())
    first = ("close_out_ticket", CLOSE)
    second = ("close_out_ticket", {**CLOSE, "ticket_id": "TCK-1"})
    one, two = await overlap(server, store, first, second)
    assert not one.is_error and two.is_error and written(store) == (1, 1, 1)
    again = await overlap(server, Store(records_of_ticket()), second, first)  # and the other way round
    assert [r.is_error for r in again] == [False, True]


async def test_two_close_outs_with_only_the_note_different_still_write_once(server):
    store = Store(records_of_ticket())
    first = ("close_out_ticket", CLOSE)
    second = ("close_out_ticket", {**CLOSE, "note": "<p>Another note</p>"})
    one, two = await overlap(server, store, first, second)
    assert not one.is_error and two.is_error and written(store) == (1, 1, 1)
    assert store.notes[0]["Body"] == "<p>Done</p>"


async def test_an_update_ticket_to_closed_waits_for_a_running_close_out_on_the_same_ticket(server):
    store = Store(records_of_ticket())
    close_it = ("update_ticket", {"ticket_id": TICKET, "status_id": 4})
    both_ok(await overlap(server, store, ("close_out_ticket", CLOSE), close_it))
    # without the shared lock the status change lands first and Gorelo refuses the time entry (409)
    assert written(store) == (1, 1, 2)
    assert store.records[f"/v1/tickets/{TICKET}"]["Status"]["Id"] == 4


async def test_close_outs_of_two_different_tickets_do_not_wait_for_each_other(server):
    records = {**records_of_ticket(), f"/v1/tickets/{TICKET_2}": open_ticket(TICKET_2, 2)}
    store = Store(records)
    one, two = await overlap(server, store, ("close_out_ticket", CLOSE), ("close_out_ticket", {**CLOSE, "ticket_id": TICKET_2}))
    both_ok((one, two))
    assert written(store) == (2, 2, 2)
    assert store.most_in_flight == 2  # the two calls ran side by side


async def test_close_outs_of_one_ticket_never_have_two_requests_in_flight(server):
    store = Store(records_of_ticket())
    await overlap(server, store, ("close_out_ticket", CLOSE), ("close_out_ticket", CLOSE))
    assert store.most_in_flight == 1  # the second call sent nothing before the first one was done


# --------------------------------------------------------------------------
# A call that is cancelled frees the lock, whether it holds it or waits for it. A cancelled holder may have a write on its way:
# the calls already waiting stop with the plain error, and a call that arrives later runs
# --------------------------------------------------------------------------


def direct(client, **override):
    return asyncio.ensure_future(close_out_ticket(make_ctx(client), **{**CLOSE, **override}))


async def test_a_cancelled_holder_stops_the_waiting_call_and_frees_the_lock_for_a_later_one(client_factory):
    store = Store(records_of_ticket())
    async with client_factory(store) as client:
        holder = direct(client)
        await asyncio.sleep(LATENCY * 1.5)  # inside the first reads: the lock is held, nothing is written yet
        waiter = direct(client, started_on="2026-12-18T16:00:00Z", note="<p>Waiter</p>")
        await asyncio.sleep(LATENCY / 2)
        holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder
        with pytest.raises(ToolError) as stopped:
            await asyncio.wait_for(waiter, 5)
        assert str(stopped.value) == _locks.UNCONFIRMED_WAITER_TEXT
        assert written(store) == (0, 0, 0) and store.most_in_flight == 1  # the waiter sent nothing while the holder was running
        later = await asyncio.wait_for(direct(client, started_on="2026-12-18T16:00:00Z", note="<p>Later</p>"), 5)
        assert later["completed"] == ["time_entry", "note", "status"]
        assert written(store) == (1, 1, 1) and store.notes[0]["Body"] == "<p>Later</p>"


class HangingStore(Store):
    """The first time entry POST never answers, and Gorelo applies it LATE seconds after it came in (the client was cancelled)."""

    def __init__(self, records):
        super().__init__(records)
        self.hung = False
        self.late_writes = []

    async def handle_async_request(self, request):
        if request.method == "POST" and request.url.path == "/v1/time-entries" and not self.hung:
            self.hung = True
            body = json.loads(await request.aread())
            self.late_writes.append(asyncio.get_running_loop().call_later(LATE, self.create, request.url.path, body))
            await asyncio.sleep(30)
        return await super().handle_async_request(request)


async def test_a_close_out_cancelled_during_its_time_entry_does_not_let_the_waiting_one_log_the_time_again(client_factory):
    store = HangingStore(records_of_ticket())
    async with client_factory(store) as client:
        holder = direct(client)
        await asyncio.sleep(LATENCY / 2)
        waiter = direct(client)  # the same close-out: it would read the entries before the late write lands
        await asyncio.sleep(LATENCY * 3.5)  # the holder has sent its time entry POST and waits for the answer
        assert store.hung
        holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder
        with pytest.raises(ToolError) as stopped:
            await asyncio.wait_for(waiter, 5)
        assert str(stopped.value) == _locks.UNCONFIRMED_WAITER_TEXT
        await asyncio.sleep(LATE + LATENCY)  # the late write lands
        assert written(store) == (1, 0, 0)  # one entry in all, from the cancelled call


async def test_a_cancelled_waiter_leaves_the_queue_and_the_holder_finishes(client_factory):
    store = Store(records_of_ticket())
    async with client_factory(store) as client:
        holder = direct(client)
        await asyncio.sleep(LATENCY / 2)
        waiter = direct(client, started_on="2026-12-18T16:00:00Z", note="<p>Waiter</p>")
        await asyncio.sleep(LATENCY / 2)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert (await asyncio.wait_for(holder, 5))["completed"] == ["time_entry", "note", "status"]
        assert written(store) == (1, 1, 1) and store.notes[0]["Body"] == "<p>Done</p>"
        assert store.most_in_flight == 1  # the waiter sent nothing, not even before it was cancelled
        third = await asyncio.wait_for(direct(client, started_on="2026-12-18T18:00:00Z", note="<p>Third</p>"), 5)
        assert third["completed"] == ["time_entry", "note", "status"] and written(store) == (2, 2, 2)


# --------------------------------------------------------------------------
# A holder whose write was not confirmed (the answer timed out): the calls already waiting do not run
# --------------------------------------------------------------------------

LATE = LATENCY * 12  # Gorelo applies the timed out write this long after the client gave up


class LateStore(Store):
    """The first time entry POST gets a read timeout, and Gorelo applies it LATE seconds later (a slow answer, then the commit)."""

    def __init__(self, records):
        super().__init__(records)
        self.timed_out = False
        self.late_writes = []

    async def handle_async_request(self, request):
        if request.method == "POST" and request.url.path == "/v1/time-entries" and not self.timed_out:
            self.timed_out = True
            body = json.loads(await request.aread())
            await asyncio.sleep(LATENCY / 2)
            self.late_writes.append(asyncio.get_running_loop().call_later(LATE, self.create, request.url.path, body))
            raise httpx.ReadTimeout("slow")
        return await super().handle_async_request(request)


async def test_a_waiting_close_out_does_not_run_after_the_first_one_timed_out_and_a_later_one_does(server):
    store = LateStore(records_of_ticket())
    call = ("close_out_ticket", CLOSE)
    one, two = await overlap(server, store, call, call)
    assert one.is_error and two.is_error
    assert "stopped at step 1 of 3 (time entry)" in one.error and "Not confirmed" in one.error
    assert two.error == (
        "An earlier call on this record was not confirmed by Gorelo, so it may still be applied. Nothing was written by this "
        "call. First check the record with a read tool, then do only what is still missing."
    )
    await asyncio.sleep(LATE + LATENCY)  # the late write lands
    assert written(store) == (1, 0, 0)  # one entry in all, from the first call; the second one wrote nothing
    # a call that arrives after it runs normally (here for another start, because the same start is a known entry now)
    later = ("close_out_ticket", {**CLOSE, "started_on": "2026-12-18T16:00:00Z"})
    async with Client(server(store)) as client:
        result = await call_tool_outcome(client, *later)
    assert not result.is_error and written(store) == (2, 1, 1)


async def test_a_waiting_update_document_does_not_run_after_the_first_edit_timed_out(server):
    class LateDocuments(Store):
        timed_out = False

        async def handle_async_request(self, request):
            if request.method == "PATCH" and not self.timed_out:
                self.timed_out = True
                body = json.loads(await request.aread())
                await asyncio.sleep(LATENCY / 2)
                path = request.url.path
                asyncio.get_running_loop().call_later(LATE, lambda: self.answer("PATCH", path, body, {}))
                raise httpx.ReadTimeout("slow")
            return await super().handle_async_request(request)

    path = f"/v1/documents/{documents.DOC}"
    store = LateDocuments({path: documents.detail(Body="<p>Owner: Ana</p><p>Port: 22</p>")})
    first = ("update_document", {"document_id": documents.DOC, "edits": [{"find": "Ana", "replace": "Ben"}]})
    second = ("update_document", {"document_id": documents.DOC, "edits": [{"find": "22", "replace": "2222"}]})
    one, two = await overlap(server, store, first, second)
    assert one.is_error and two.is_error
    assert "not confirmed by Gorelo" in two.error and "Nothing was written by this call" in two.error
    await asyncio.sleep(LATE + LATENCY)
    assert len(store.patches) == 1  # the second edit never sent its PATCH


# --------------------------------------------------------------------------
# The wait for the record ends; the work of the holder does not
# --------------------------------------------------------------------------


async def test_a_call_that_waits_too_long_gets_a_plain_error_and_the_holder_finishes(server, monkeypatch):
    monkeypatch.setattr(_locks, "LOCK_WAIT_SECONDS", LATENCY)  # the holder needs several requests, so it is still running
    store = Store(records_of_ticket())
    call = ("close_out_ticket", CLOSE)
    one, two = await overlap(server, store, call, call, gap=LATENCY / 4)
    assert not one.is_error  # only the wait is limited, never the work inside the lock
    assert two.error == "Another call on this record is still running. Nothing was written by this call. Try again later."
    assert written(store) == (1, 1, 1) and store.most_in_flight == 1

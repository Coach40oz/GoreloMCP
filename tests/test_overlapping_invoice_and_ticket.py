"""Two calls on the same invoice or ticket at the same moment: delete_invoice against approve_invoice, and update_ticket.

delete_invoice reads the status and then deletes, so it holds the one lock of the invoice (tools/_locks.py) around both, like
approve_invoice. update_ticket holds the lock of the ticket until its answer is checked and the ticket is read back. The fake
Gorelo of test_overlapping_writes applies every write at one instant, half of its latency after the request came in.
"""

import asyncio
import gc

import httpx
import pytest
import test_tools_invoices as invoices
from test_overlapping_writes import LATENCY, TICKET, Store, both_ok, overlap, records_of_ticket

import tools  # noqa: F401  (importing the package registers every tool)
import tools._locks as _locks

pytestmark = pytest.mark.anyio

INVOICE_PATH = f"/v1/invoices/{invoices.INVOICE_ID}"


class InvoiceStore(Store):
    """The shared fake, plus DELETE: a Draft is deleted (StatusId 6), an Approved invoice is voided (StatusId 4)."""

    def __init__(self, records):
        super().__init__(records)
        self.deletes: list[str] = []

    async def handle_async_request(self, request):
        if request.method != "DELETE":
            return await super().handle_async_request(request)
        await request.aread()
        await asyncio.sleep(LATENCY / 2)
        record = self.records[request.url.path]
        self.deletes.append(request.url.path)
        status = 6 if record["Status"]["Id"] == 1 else 4
        record["Status"] = {"Id": status, "Name": "Deleted" if status == 6 else "Void"}
        await asyncio.sleep(LATENCY / 2)
        return httpx.Response(
            200, json={"StatusCode": 200, "IsSuccess": True, "Data": {"Id": record["Id"], "StatusId": status}, "DataContext": None, "Notifications": []}
        )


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


@pytest.mark.parametrize(
    "which",
    [{"invoice_id": invoices.INVOICE_ID}, {"invoice_number": 1042}],
    ids=["by-invoice-id", "by-invoice-number"],
)
async def test_delete_invoice_after_an_approval_in_flight_is_refused_and_nothing_is_voided(server, which):
    store = InvoiceStore({INVOICE_PATH: invoices.open_invoice()})
    approve = ("approve_invoice", {"invoice_id": invoices.INVOICE_ID, "confirm": True})
    delete = ("delete_invoice", {**which, "expected_status": "Draft", "confirm": True})
    one, two = await overlap(server, store, approve, delete)
    assert not one.is_error
    assert two.is_error and "expected_status" in two.error and "Approved" in two.error
    assert store.deletes == []  # the DELETE was never sent
    assert store.records[INVOICE_PATH]["Status"]["Name"] == "Approved"  # not voided


async def test_delete_invoice_waits_for_a_running_delete_of_the_same_invoice(server):
    store = InvoiceStore({INVOICE_PATH: invoices.open_invoice()})
    delete = ("delete_invoice", {"invoice_id": invoices.INVOICE_ID, "expected_status": "Draft", "confirm": True})
    one, two = await overlap(server, store, delete, delete)
    assert not one.is_error and two.is_error and "expected_status" in two.error
    assert store.deletes == [INVOICE_PATH]  # one DELETE: the second call read Deleted and was refused
    assert store.most_in_flight == 1


class NoStatusAnswerStore(InvoiceStore):
    """The DELETE is answered 200 with an Id and no StatusId (the invoice is left as it was): a write that Gorelo did not confirm."""

    async def handle_async_request(self, request):
        if request.method != "DELETE":
            return await super().handle_async_request(request)
        await request.aread()
        await asyncio.sleep(LATENCY)
        self.deletes.append(request.url.path)
        return httpx.Response(
            200,
            json={"StatusCode": 200, "IsSuccess": True, "Data": {"Id": self.records[request.url.path]["Id"]}, "DataContext": None, "Notifications": []},
        )


async def test_delete_invoice_stops_a_waiting_approval_when_its_answer_has_no_status(server):
    store = NoStatusAnswerStore({INVOICE_PATH: invoices.open_invoice()})
    delete = ("delete_invoice", {"invoice_id": invoices.INVOICE_ID, "expected_status": "Draft", "confirm": True})
    approve = ("approve_invoice", {"invoice_id": invoices.INVOICE_ID, "confirm": True})
    one, two = await overlap(server, store, delete, approve)
    assert one.is_error and "may have been" in one.error
    assert two.error == _locks.UNCONFIRMED_WAITER_TEXT
    assert store.patches == []  # the approval never sent its PATCH


class NullAnswerStore(Store):
    """The first PATCH of a ticket is applied and answered 200 with Data null: a write that Gorelo did not confirm."""

    nulled = False

    def answer(self, method, path, body, query):
        data = super().answer(method, path, body, query)
        if method == "PATCH" and not self.nulled:
            self.nulled = True
            return None
        return data


async def test_update_ticket_stops_a_waiting_call_when_the_answer_of_the_first_write_is_empty(server):
    store = NullAnswerStore(records_of_ticket())
    first = ("update_ticket", {"ticket_id": TICKET, "title": "First"})
    second = ("update_ticket", {"ticket_id": TICKET, "title": "Second"})
    one, two = await overlap(server, store, first, second)
    assert one.is_error and "may have been applied" in one.error
    assert two.error == _locks.UNCONFIRMED_WAITER_TEXT
    assert len(store.patches) == 1  # the second call never sent its PATCH


async def test_update_ticket_reads_the_ticket_back_before_the_next_call_writes(server):
    store = Store(records_of_ticket())
    first = ("update_ticket", {"ticket_id": TICKET, "title": "First"})
    second = ("update_ticket", {"ticket_id": TICKET, "title": "Second"})
    one, two = await overlap(server, store, first, second)
    both_ok((one, two))
    assert store.most_in_flight == 1  # the read-back of the first call is done before the second call's PATCH goes out
    assert one.data["Title"] == "First" and two.data["Title"] == "Second"

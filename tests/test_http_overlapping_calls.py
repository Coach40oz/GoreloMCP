"""Tool calls through the HTTP app the way production builds it, with the same record on two connections at once.

No other test sends a tool call through the HTTP app that main() serves: the others use an in-process client or an app with
json_response=True. The service does not set json_response, so the framework streams the answer of every call as events, and it
cancels the running tool when the client goes away. This file builds that app (LimitedFastMCP, the personal login provider with a
made-up token, no json_response), drives it through ASGI with no sockets, and puts a fake Gorelo behind it.

A tool that reads a record and then writes from what it read holds the one lock of that record (tools/_locks.py).
Three things are pinned here, each on two calls that arrive on two connections:
* two close_out_ticket calls on one ticket (one by id, one by display number) write one time entry, one note, one status change;
* a client that goes away while the time entry is being written: that call sends nothing more, the call waiting behind it is
  refused with the plain text about an unconfirmed earlier call, and no lock is left behind;
* a waiting client that goes away writes nothing, and the first call finishes its work.

Nothing here waits for luck: every step waits for an event the fake Gorelo or the lock sets (the fake holds the time entry
until the test lets it go), with a time limit of a few seconds so that a failure ends the test instead of hanging it.
"""

import asyncio
import gc
import json

import mcp.server._streamable_http_modern as streaming
import pytest
import test_overlapping_writes as ow
from fastmcp.server.auth import AccessToken
from server import build_server

import oauth_guard
import personal_auth
import tools._locks as _locks

pytestmark = pytest.mark.anyio

TOKEN = "pat_" + "e" * 64  # made up; the provider below knows it
MODERN = "2026-07-28"
JSON_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
LIMIT = 5  # seconds any one wait may take before the test fails instead of hanging
LAST_STEP = ["time_entry", "note", "status"]


# --------------------------------------------------------------------------
# The app, a request and the answer
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def the_lock_table_is_empty_before_and_after():
    gc.collect()
    assert len(_locks._LOCKS) == 0
    yield
    gc.collect()
    assert len(_locks._LOCKS) == 0, "a lock was left behind"


@pytest.fixture
def make_app(make_settings, spec_index, tmp_path, monkeypatch):
    """A function that builds the HTTP app of a server whose Gorelo is the given fake; every provider it made is closed after.

    The framework commits to a stream when a call has been silent for _SSE_PING_INTERVAL (15 seconds in production; a call that
    answers sooner gets a plain JSON body). It is lowered here so that a call held by the test is streaming in a fraction of a second."""
    monkeypatch.setattr(streaming, "_SSE_PING_INTERVAL", 0.05)
    providers = []

    def build(store):
        provider = personal_auth.PersonalAuthProvider(base_url="https://mcp.example.test", password="pw-not-real", state_dir=str(tmp_path / "state"))
        provider.access_tokens[TOKEN] = AccessToken(token=TOKEN, client_id="client-1", scopes=["mcp"], expires_at=4_000_000_000)
        providers.append(provider)
        server = build_server(make_settings(destructive=True), auth=provider, transport=store, spec=spec_index, server_class=oauth_guard.LimitedFastMCP)
        return server.http_app(host_origin_protection=False)  # no json_response: the answer is streamed, as in main()

    yield build
    for provider in providers:
        provider.close()


def tool_call(name, arguments, call_id):
    """(headers, body) of one tools/call on the 2026-07-28 revision: no handshake, the envelope in params._meta."""
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
    }
    headers = {**JSON_HEADERS, "MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/call", "Mcp-Name": name, "Authorization": f"Bearer {TOKEN}"}
    body = {"jsonrpc": "2.0", "id": call_id, "method": "tools/call", "params": {"name": name, "arguments": arguments, "_meta": meta}}
    return headers, body


async def post(app, request, gone=None, started=None):
    """One POST /mcp on its own connection, through ASGI. When `gone` is set the client disconnects; `started` is set when the
    answer begins (the stream is committed). Returns (status, headers, body)."""
    headers, body = request
    raw = json.dumps(body).encode()
    finished = asyncio.Event()
    sent = []
    first = True

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": raw, "more_body": False}
        waits = [asyncio.ensure_future(finished.wait())]
        if gone is not None:
            waits.append(asyncio.ensure_future(gone.wait()))
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if started is not None and message["type"] == "http.response.start":
            started.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/mcp", "raw_path": b"/mcp", "query_string": b"", "root_path": "", "client": ("203.0.113.5", 40000),
        "server": ("mcp.example.test", 443),
        "headers": [(k.lower().encode(), v.encode()) for k, v in {**headers, "Host": "mcp.example.test"}.items()],
    }
    try:
        await app(scope, receive, send)
    finally:
        finished.set()
    start = next((m for m in sent if m["type"] == "http.response.start"), {})
    reply_headers = {k.decode().lower(): v.decode() for k, v in start.get("headers", [])}
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode()
    return start.get("status"), reply_headers, text


def answer(reply, streamed=False):
    """(is_error, text of the first content block, structured content) of the tool result in one reply (events or one JSON body)."""
    status, headers, text = reply
    assert status == 200, reply
    if streamed:
        assert headers["content-type"].startswith("text/event-stream"), headers  # a stream of events, not one JSON body
    if text.startswith("{"):  # a call that answered before the stream was committed gets one JSON body
        events = [json.loads(text)]
    else:
        events = [json.loads(line[len("data:"):]) for line in text.splitlines() if line.startswith("data:")]
    results = [event["result"] for event in events if "result" in event]
    assert len(results) == 1, text
    result = results[0]
    return result["isError"], result["content"][0]["text"], result.get("structuredContent")


async def until(condition):
    async with asyncio.timeout(LIMIT):
        while not condition():
            await asyncio.sleep(0.002)


def one_call_waits():
    """True when some call waits in the queue of a record lock."""
    return any(lock._waiters for lock in list(_locks._LOCKS.values()))


# --------------------------------------------------------------------------
# A fake Gorelo that holds the first time entry until the test lets it go
# --------------------------------------------------------------------------


class HoldingStore(ow.Store):
    """The stateful fake Gorelo of test_overlapping_writes, plus a log of every request and one hold: the first time entry POST
    is received (`reached` is set) but applied only after `release` is set, and it is applied even when the caller is gone,
    as a real Gorelo does with a write it already took in."""

    def __init__(self, records):
        super().__init__(records)
        self.sent = []  # (method, path) of every request, in the order they came in
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.held = None

    async def handle_async_request(self, request):
        self.sent.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/v1/time-entries" and self.held is None:
            self.held = asyncio.ensure_future(self.apply_after_release(request))
            self.reached.set()
            return await asyncio.shield(self.held)  # a cancelled caller does not cancel the write
        return await super().handle_async_request(request)

    async def apply_after_release(self, request):
        await self.release.wait()
        return await super().handle_async_request(request)

    def writes(self):
        return [(m, p) for m, p in self.sent if m != "GET"]

    def written(self):
        return len(self.time_entries), len(self.notes), self.status_changes

    async def settle(self):
        """Let the write that was held land, and wait until it has."""
        self.release.set()
        if self.held is not None:
            async with asyncio.timeout(LIMIT):
                await asyncio.gather(self.held, return_exceptions=True)


@pytest.fixture
def store():
    store = HoldingStore(ow.records_of_ticket())
    yield store
    store.release.set()  # a failed test must not leave the held write waiting
    if store.held is not None:
        store.held.cancel()


BY_ID = ow.CLOSE
BY_DISPLAY_NUMBER = {**ow.CLOSE, "ticket_id": "TCK-1"}


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------


async def test_two_close_outs_on_two_connections_write_one_entry_one_note_and_one_status_change(make_app, store):
    app = make_app(store)
    first_started, second_started = asyncio.Event(), asyncio.Event()
    async with app.router.lifespan_context(app):
        first = asyncio.ensure_future(post(app, tool_call("close_out_ticket", BY_ID, 1), started=first_started))
        await asyncio.wait_for(store.reached.wait(), LIMIT)  # the first call is inside its time entry, so it holds the lock
        second = asyncio.ensure_future(post(app, tool_call("close_out_ticket", BY_DISPLAY_NUMBER, 2), started=second_started))
        await until(one_call_waits)
        async with asyncio.timeout(LIMIT):  # both answers are streams by now: let the write go only then
            await asyncio.gather(first_started.wait(), second_started.wait())
        await store.settle()
        async with asyncio.timeout(LIMIT * 4):
            first, second = answer(await first, streamed=True), answer(await second, streamed=True)
    assert first[:1] == (False,) and first[2]["completed"] == LAST_STEP
    assert second[0] is True and "Nothing was written" in second[1] and "would log the time twice" in second[1]
    assert store.written() == (1, 1, 1)
    assert store.most_in_flight == 1  # the second call sent no request while the first one was running


async def test_a_client_that_goes_away_during_the_time_entry_stops_that_call_and_the_waiting_call_is_refused(make_app, store):
    app = make_app(store)
    holder_gone, holder_started = asyncio.Event(), asyncio.Event()
    async with app.router.lifespan_context(app):
        holder = asyncio.ensure_future(post(app, tool_call("close_out_ticket", BY_ID, 1), gone=holder_gone, started=holder_started))
        await asyncio.wait_for(store.reached.wait(), LIMIT)  # the time entry is on its way and its answer has not come
        waiter = asyncio.ensure_future(post(app, tool_call("close_out_ticket", BY_DISPLAY_NUMBER, 2)))
        await until(one_call_waits)  # the second call stands in the queue of the ticket
        await asyncio.wait_for(holder_started.wait(), LIMIT)  # the answer is a stream already, as it is in production after 15 seconds
        holder_gone.set()
        async with asyncio.timeout(LIMIT):
            await holder
            refused = answer(await waiter)
        assert refused == (True, _locks.UNCONFIRMED_WAITER_TEXT, None)
        assert store.writes() == [("POST", "/v1/time-entries")]  # the call that went away sent nothing after the entry, the waiter nothing at all
        await store.settle()
        await asyncio.sleep(0.05)  # nothing else may follow the late write
    assert store.written() == (1, 0, 0)  # the one entry of the call that went away, applied late by Gorelo; no note, no status
    assert store.writes() == [("POST", "/v1/time-entries")]
    assert store.most_in_flight == 1


async def test_a_waiting_client_that_goes_away_writes_nothing_and_the_first_call_finishes(make_app, store):
    app = make_app(store)
    waiter_gone = asyncio.Event()
    async with app.router.lifespan_context(app):
        holder = asyncio.ensure_future(post(app, tool_call("close_out_ticket", BY_ID, 1)))
        await asyncio.wait_for(store.reached.wait(), LIMIT)
        waiter = asyncio.ensure_future(post(app, tool_call("close_out_ticket", BY_DISPLAY_NUMBER, 2), gone=waiter_gone))
        await until(one_call_waits)
        waiter_gone.set()
        async with asyncio.timeout(LIMIT):
            await waiter
        await until(lambda: not one_call_waits())  # it left the queue
        assert store.writes() == [("POST", "/v1/time-entries")] and not holder.done()  # the first call still waits for its entry
        await store.settle()
        async with asyncio.timeout(LIMIT):
            finished = answer(await holder)
    assert finished[0] is False and finished[2]["completed"] == LAST_STEP
    assert store.written() == (1, 1, 1) and store.notes[0]["Body"] == BY_ID["note"]
    assert [p for m, p in store.writes()].count("/v1/time-entries") == 1
    assert store.most_in_flight == 1

"""GoreloClient.post_idempotent: the one call that sends the request header Idempotency-Key (offline, MockTransport).

The contract is the text of POST /v1/tickets (contract 732a9fee8c84). Measured 2026-12-15: the same key with the same body returns
the first response with the response header Idempotent-Replayed: true; the same key with another body is a 400 on Idempotency-Key.
Published text only, not measured: the 24 hours a key is remembered; the same key while the first request still runs is a 409
(code 070205, Retry-After); a key store that is down is a 502 and nothing is created. The client sends the key, reads the replay
header and changes no retry rule.
"""

import dataclasses
import inspect
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import TEST_API_KEY, envelope, error_envelope, in_order

import gorelo_client
from gorelo_client import CURRENT_TOOL, GoreloAPIError, GoreloClient, IdempotentResult
from spec import SpecIndex, SpecViolation

pytestmark = pytest.mark.anyio


@pytest.fixture
def client_factory(client_factory):
    """conftest's factory with a FROZEN clock, so the waits of the token bucket and of a 429 are exact (as in tests/test_client.py)."""

    def factory(*args, **kwargs):
        kwargs.setdefault("clock", lambda: 1000.0)
        return client_factory(*args, **kwargs)

    return factory

REPO_ROOT = Path(__file__).resolve().parent.parent
TICKETS = "POST /v1/tickets"
KEY = "KEY-SECRET-0123456789"
BODY = {"Title": "Printer is down", "ClientId": 1}
CREATED = {"Id": "00000001-aaaa-4bbb-8ccc-000000000001", "Number": 1234, "DisplayNumber": "TCK-1234"}


def the_key_lines(caplog):
    return [r for r in caplog.records if r.name == "gorelo_client" and r.levelno == logging.INFO]


def everything_logged(caplog):
    return " ".join(
        record.getMessage() + " " + " ".join(str(a) for a in (record.args if isinstance(record.args, tuple) else ()))
        + " " + (str(record.exc_info[1]) if record.exc_info else "")
        for record in caplog.records
    )


def too_many(seconds=1):
    return httpx.Response(429, json={"Message": "slow down"}, headers={"Retry-After": str(seconds)})


async def create(client, key=KEY, body=None, tool="create_ticket"):
    return await client.post_idempotent(TICKETS, json_body=dict(BODY if body is None else body), idempotency_key=key, tool=tool)


async def test_a_403_block_page_to_the_idempotent_create_is_a_firewall_error_sent_once_with_nothing_saved(client_factory, mock_gorelo, fake_sleep):
    # Fails if a non-JSON 4xx goes down the 502 branch of post_idempotent (write_unconfirmed True, or a second send with
    # the same key after a wait), or if the firewall error loses its kind or its "Nothing was saved." sentence.
    page = "<html><head><title>403 Forbidden</title></head><body><p>Forbidden</p></body></html>"
    mock_gorelo.on("POST", "/v1/tickets", httpx.Response(403, text=page, headers={"content-type": "text/html"}))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    err = info.value
    assert (err.kind, err.status, err.write_unconfirmed) == ("firewall", 403, False)
    assert "Nothing was saved." in str(err)
    assert len(mock_gorelo.requests) == 1  # no second send with the same key
    assert fake_sleep.delays == []


# --------------------------------------------------------------------------
# What goes on the wire, and what comes back
# --------------------------------------------------------------------------


async def test_the_header_goes_on_the_wire_with_exactly_this_name_and_value(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    async with client_factory() as client:
        result = await create(client)
    request = mock_gorelo.last
    assert request.method == "POST" and request.path == "/v1/tickets" and request.json == BODY
    assert request.headers["Idempotency-Key"] == KEY
    assert (b"Idempotency-Key", KEY.encode()) in request.headers.raw  # the name keeps this exact spelling
    assert request.headers["X-API-Key"] == TEST_API_KEY and request.headers["Accept"] == "application/json"
    assert result == IdempotentResult(data=CREATED, replayed=False)


async def test_a_plain_post_and_every_other_helper_send_no_such_header(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    mock_gorelo.on("GET", "/v1/clients/7", envelope({"Id": 7}))
    async with client_factory() as client:
        assert await client.post(TICKETS, json_body=dict(BODY), tool="create_ticket") == CREATED
        await client.get_one("GET /v1/clients/{clientId}", path_params={"clientId": 7}, tool="get_client")
    assert len(mock_gorelo.requests) == 2
    for request in mock_gorelo.requests:
        assert "idempotency-key" not in request.headers


def test_no_public_helper_takes_a_general_headers_argument():
    for name in ("request", "get_one", "get_list", "get_page", "get_all", "get_binary", "post", "patch", "delete", "post_multipart"):
        parameters = inspect.signature(getattr(GoreloClient, name)).parameters
        assert not [p for p in parameters if "header" in p.lower()], name
    assert list(inspect.signature(GoreloClient.post_idempotent).parameters) == [
        "self", "op_key", "path_params", "json_body", "idempotency_key", "tool",
    ]
    assert all(
        p.kind is inspect.Parameter.KEYWORD_ONLY
        for name, p in inspect.signature(GoreloClient.post_idempotent).parameters.items()
        if name not in ("self", "op_key")
    )


@pytest.mark.parametrize("value", ["true", "True", "TRUE", "tRuE"])
async def test_replayed_is_true_exactly_for_the_header_value_true_in_any_letter_case(client_factory, mock_gorelo, value):
    mock_gorelo.on("POST", "/v1/tickets", httpx.Response(200, json=envelope(CREATED), headers={"Idempotent-Replayed": value}))
    async with client_factory() as client:
        result = await create(client)
    assert result.replayed is True and result.data == CREATED


@pytest.mark.parametrize("name", ["idempotent-replayed", "IDEMPOTENT-REPLAYED"])
async def test_the_replay_header_name_is_read_without_case(client_factory, mock_gorelo, name):
    mock_gorelo.on("POST", "/v1/tickets", httpx.Response(200, json=envelope(CREATED), headers={name: "true"}))
    async with client_factory() as client:
        assert (await create(client)).replayed is True


@pytest.mark.parametrize("value", ["false", "False", "", "1", "yes", "truee", "tru", "0"])
async def test_replayed_is_false_for_any_other_value(client_factory, mock_gorelo, value):
    mock_gorelo.on("POST", "/v1/tickets", httpx.Response(200, json=envelope(CREATED), headers={"Idempotent-Replayed": value}))
    async with client_factory() as client:
        result = await create(client)
    assert result.replayed is False and result.data == CREATED


async def test_replayed_is_false_when_the_header_is_absent(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    async with client_factory() as client:
        assert (await create(client)).replayed is False


async def test_the_result_is_a_frozen_pair_of_the_data_and_the_replay_flag(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    async with client_factory() as client:
        result = await create(client)
    assert dataclasses.is_dataclass(result) and [f.name for f in dataclasses.fields(result)] == ["data", "replayed"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.replayed = True
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.data = {}


async def test_the_data_is_what_post_returns_for_the_same_answer(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    async with client_factory() as client:
        assert (await create(client)).data == await client.post(TICKETS, json_body=dict(BODY), tool="create_ticket")


# --------------------------------------------------------------------------
# Refused before any HTTP call
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "op_key, path_params",
    [
        ("POST /v1/clients", None),
        ("POST /v1/alerts", None),
        ("POST /v1/tickets/{ticketId}/comments", {"ticketId": "00000001-aaaa-4bbb-8ccc-000000000001"}),
    ],
)
async def test_an_operation_that_declares_no_such_header_is_refused_with_zero_http_calls(client_factory, mock_gorelo, caplog, op_key, path_params):
    caplog.set_level(logging.DEBUG)
    async with client_factory() as client:
        with pytest.raises(SpecViolation) as info:
            await client.post_idempotent(op_key, path_params=path_params, json_body={}, idempotency_key=KEY, tool="t")
    assert mock_gorelo.requests == [] and info.value.op_key == op_key and info.value.field == "Idempotency-Key"
    assert "does not declare an Idempotency-Key header" in str(info.value) and KEY not in str(info.value)
    assert KEY not in everything_logged(caplog)


def test_today_only_the_ticket_create_declares_the_header(spec_index):
    assert [key for key, op in spec_index.ops.items() if "idempotency-key" in {n.lower() for n in op.header_params}] == [TICKETS]


async def test_a_spec_index_without_the_header_refuses_even_the_ticket_create(mock_gorelo, client_factory):
    data = json.loads((REPO_ROOT / "spec" / "spec_index.json").read_text(encoding="utf-8"))
    del data["ops"][TICKETS]["header_params"]
    async with client_factory(spec=SpecIndex(data)) as client:
        with pytest.raises(SpecViolation, match="does not declare an Idempotency-Key header"):
            await create(client)
    assert mock_gorelo.requests == []


async def test_the_header_name_sent_is_the_constant_whatever_case_the_spec_spells(mock_gorelo, client_factory):
    data = json.loads((REPO_ROOT / "spec" / "spec_index.json").read_text(encoding="utf-8"))
    data["ops"][TICKETS]["header_params"] = {"idempotency-key": {"type": "string", "required": False}}
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    async with client_factory(spec=SpecIndex(data)) as client:
        await create(client)
    assert (b"Idempotency-Key", KEY.encode()) in mock_gorelo.last.headers.raw


BAD_KEYS = {
    "empty": "",
    "a space": "a b",
    "only a space": " ",
    "a leading space": " abc",
    "a trailing space": "abc ",
    "a tab": "a\tb",
    "a line feed": "abc\n",
    "a carriage return and a line feed (header injection)": "abc\r\nX-Evil: 1",
    "a NUL": "ab\x00c",
    "DEL": "ab\x7fc",
    "a no-break space": "ab c",
    "a non-ASCII letter": "clé-123",
    "non-ASCII text": "ключ",
    "256 characters": "k" * 256,
    "a number": 12345,
    "bytes": b"abc",
    "None": None,
    "a list": ["abc"],
}


@pytest.mark.parametrize("key", list(BAD_KEYS.values()), ids=list(BAD_KEYS))
async def test_a_bad_key_is_refused_with_zero_http_calls_and_the_message_never_holds_it(client_factory, mock_gorelo, caplog, key):
    caplog.set_level(logging.DEBUG)
    async with client_factory() as client:
        with pytest.raises(SpecViolation) as info:
            await create(client, key=key)
    assert mock_gorelo.requests == []
    message = str(info.value)
    assert info.value.op_key == TICKETS and info.value.field == "Idempotency-Key"
    assert message.startswith("POST /v1/tickets: idempotency_key must be 1 to 255 visible ASCII characters")
    assert "no space, control character or non-ASCII character" in message
    if isinstance(key, str) and len(key) > 3:
        assert key not in message and key.strip() not in message
    assert not the_key_lines(caplog)  # never sent, never logged as a request


async def test_the_refusal_of_a_text_key_says_how_long_it_was(client_factory):
    async with client_factory() as client:
        with pytest.raises(SpecViolation, match=r"got a text of 256 character\(s\)"):
            await create(client, key="k" * 256)
        with pytest.raises(SpecViolation, match=r"got a text of 0 character\(s\)"):
            await create(client, key="")
        with pytest.raises(SpecViolation, match="got a number"):
            await create(client, key=7)


@pytest.mark.parametrize(
    "key",
    ["k", "k" * 255, "!", "~", "0", "a-b_c.d:e/f=g+h", "00000001-aaaa-4bbb-8ccc-000000000001", "".join(chr(c) for c in range(0x21, 0x7F))],
    ids=["one character", "255 characters", "bang", "tilde", "zero", "punctuation", "a uuid", "every visible ASCII character"],
)
async def test_every_visible_ascii_key_of_1_to_255_characters_is_sent_as_it_is(client_factory, mock_gorelo, key):
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    async with client_factory() as client:
        await create(client, key=key)
    assert mock_gorelo.last.headers["Idempotency-Key"] == key


async def test_a_body_or_path_problem_is_still_refused_before_any_call(client_factory, mock_gorelo):
    async with client_factory() as client:
        with pytest.raises(SpecViolation):
            await create(client, body={"NotAField": 1})
    assert mock_gorelo.requests == []


# --------------------------------------------------------------------------
# The same request path as every call
# --------------------------------------------------------------------------


async def test_a_tool_that_did_not_declare_the_operation_is_refused_as_for_post(client_factory, mock_gorelo):
    token = CURRENT_TOOL.set(SimpleNamespace(name="other_tool", ops=["GET /v1/clients/{clientId}"]))
    try:
        async with client_factory() as client:
            with pytest.raises(GoreloAPIError) as plain:
                await client.post(TICKETS, json_body=dict(BODY), tool="other_tool")
            with pytest.raises(GoreloAPIError) as idempotent:
                await create(client, tool="other_tool")
    finally:
        CURRENT_TOOL.reset(token)
    assert (idempotent.value.kind, idempotent.value.op_key) == (plain.value.kind, plain.value.op_key) == ("spec", TICKETS)
    assert str(idempotent.value) == str(plain.value) and KEY not in str(idempotent.value)
    assert mock_gorelo.requests == []


async def test_a_tool_that_declared_the_operation_may_send_it(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    token = CURRENT_TOOL.set(SimpleNamespace(name="create_ticket", ops=[TICKETS]))
    try:
        async with client_factory() as client:
            assert (await create(client)).data == CREATED
    finally:
        CURRENT_TOOL.reset(token)
    assert mock_gorelo.last.headers["Idempotency-Key"] == KEY


async def test_a_forbidden_operation_stays_forbidden(client_factory, mock_gorelo):
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.post_idempotent("POST /v1/api-keys", json_body={}, idempotency_key=KEY, tool="t")
    assert info.value.kind == "forbidden" and mock_gorelo.requests == []


async def test_a_get_operation_is_refused_by_the_helper(client_factory, mock_gorelo):
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.post_idempotent("GET /v1/tickets", idempotency_key=KEY, tool="t")
    assert info.value.kind == "spec" and "this helper is for POST" in str(info.value) and mock_gorelo.requests == []


async def test_the_tool_name_is_required_like_everywhere(client_factory):
    async with client_factory() as client:
        with pytest.raises(ValueError, match="tool="):
            await client.post_idempotent(TICKETS, json_body=dict(BODY), idempotency_key=KEY, tool=" ")


async def test_a_closed_client_fails_at_once_without_sending(client_factory, mock_gorelo):
    client = client_factory()
    with pytest.raises(RuntimeError, match="not started"):
        await create(client)
    assert mock_gorelo.requests == []


async def test_it_takes_a_token_of_the_shared_bucket_like_every_call(client_factory, mock_gorelo, fake_sleep):
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    async with client_factory(burst=1, rate_per_second=1.0) as client:
        await create(client)
        await create(client)
    assert len(mock_gorelo.requests) == 2 and fake_sleep.delays == [1.0]  # the second call waited for a token


# --------------------------------------------------------------------------
# Retry rules: nothing changes
# --------------------------------------------------------------------------


async def test_a_429_is_retried_with_the_same_key_and_the_same_body(client_factory, mock_gorelo, fake_sleep):
    mock_gorelo.on("POST", "/v1/tickets", in_order(too_many(2), too_many(1), httpx.Response(200, json=envelope(CREATED), headers={"Idempotent-Replayed": "true"})))
    async with client_factory() as client:
        result = await create(client)
    assert result == IdempotentResult(data=CREATED, replayed=True)
    assert len(mock_gorelo.requests) == 3 and fake_sleep.delays == [2.0, 1.0]
    assert {r.headers["Idempotency-Key"] for r in mock_gorelo.requests} == {KEY}
    assert all(r.json == BODY for r in mock_gorelo.requests)


async def test_a_429_that_never_ends_gives_up_as_for_every_call_and_the_error_holds_no_key(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/tickets", too_many(1))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    assert info.value.kind == "rate_limit" and info.value.write_unconfirmed is False
    assert len(mock_gorelo.requests) == 6 and KEY not in str(info.value)


@pytest.mark.parametrize(
    "failure, kind",
    [(httpx.ReadTimeout("slow"), "timeout"), (httpx.ConnectTimeout("slow"), "timeout"), (httpx.ReadError("reset"), "transport")],
    ids=["read timeout", "connect timeout", "read error"],
)
async def test_a_timeout_or_a_lost_connection_is_not_retried_and_is_write_unconfirmed(client_factory, mock_gorelo, fake_sleep, failure, kind):
    mock_gorelo.on("POST", "/v1/tickets", failure)
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    err = info.value
    assert (err.kind, err.write_unconfirmed, err.status) == (kind, True, None)
    assert len(mock_gorelo.requests) == 1 and fake_sleep.delays == []
    assert KEY not in str(err) and "may or may not have been applied" in str(err)


async def test_a_connection_that_was_never_established_is_not_retried_and_says_nothing_was_sent(client_factory, mock_gorelo, fake_sleep):
    mock_gorelo.on("POST", "/v1/tickets", httpx.ConnectError("refused"))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    err = info.value
    assert (err.kind, err.write_unconfirmed) == ("transport", False) and "nothing was sent" in str(err)
    assert len(mock_gorelo.requests) == 1 and fake_sleep.delays == [] and KEY not in str(err)


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_a_5xx_is_not_retried_and_is_write_unconfirmed(client_factory, mock_gorelo, fake_sleep, status):
    # 502 is the published answer when the key store is down ("UpstreamUnavailable", no ticket created): still not retried here
    mock_gorelo.on("POST", "/v1/tickets", error_envelope(status, [("070999", "UpstreamUnavailable")]))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    err = info.value
    assert (err.kind, err.status, err.write_unconfirmed) == ("http", status, True)
    assert len(mock_gorelo.requests) == 1 and fake_sleep.delays == [] and KEY not in str(err)


async def test_a_502_from_the_gateway_without_an_envelope_is_not_retried_and_is_write_unconfirmed(client_factory, mock_gorelo, fake_sleep):
    mock_gorelo.on("POST", "/v1/tickets", httpx.Response(502, text="<html>Bad Gateway</html>", headers={"Content-Type": "text/html"}))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    assert (info.value.kind, info.value.status, info.value.write_unconfirmed) == ("shape", 502, True)
    assert len(mock_gorelo.requests) == 1 and fake_sleep.delays == []


async def test_a_redirect_is_not_followed_and_is_write_unconfirmed(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/tickets", httpx.Response(303, headers={"Location": "https://elsewhere.example/"}))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    assert (info.value.kind, info.value.status, info.value.write_unconfirmed) == ("shape", 303, True)
    assert len(mock_gorelo.requests) == 1


async def test_a_409_while_the_first_request_runs_is_a_plain_refusal_never_waited_for(client_factory, mock_gorelo, fake_sleep):
    notes = [("070205", "A request with this Idempotency-Key is still running.", "Idempotency-Key")]
    mock_gorelo.on("POST", "/v1/tickets", httpx.Response(409, json=error_envelope(409, notes), headers={"Retry-After": "3"}))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    err = info.value
    assert (err.kind, err.status, err.write_unconfirmed) == ("http", 409, False)
    assert [n["code"] for n in err.notifications] == ["070205"] and err.notifications[0]["property"] == "Idempotency-Key"
    assert len(mock_gorelo.requests) == 1 and fake_sleep.delays == []  # no waiting and no retry for the Retry-After of a 409
    assert KEY not in str(err)


async def test_a_400_on_the_key_is_a_plain_refusal(client_factory, mock_gorelo, fake_sleep):
    notes = [("070101", "The same Idempotency-Key was used with a different body.", "Idempotency-Key")]
    mock_gorelo.on("POST", "/v1/tickets", error_envelope(400, notes))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    err = info.value
    assert (err.kind, err.status, err.write_unconfirmed) == ("http", 400, False)
    assert err.notifications[0]["property"] == "Idempotency-Key"
    assert len(mock_gorelo.requests) == 1 and fake_sleep.delays == []


async def test_a_failure_with_the_envelope_flag_false_is_an_envelope_error_not_unconfirmed(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/tickets", httpx.Response(200, json=error_envelope(400, [("070101", "no")])))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await create(client)
    assert (info.value.kind, info.value.write_unconfirmed) == ("envelope", False)


# --------------------------------------------------------------------------
# Logging: the header is named, its value never
# --------------------------------------------------------------------------


async def test_the_journal_line_names_the_header_and_only_this_call_has_it(client_factory, mock_gorelo, caplog):
    mock_gorelo.on("POST", "/v1/tickets", envelope(CREATED))
    caplog.set_level(logging.DEBUG)
    async with client_factory() as client:
        await create(client)
        await client.post(TICKETS, json_body=dict(BODY), tool="create_ticket")
    first, second = [r.getMessage() for r in the_key_lines(caplog)]
    assert first.startswith("tool=create_ticket op=POST /v1/tickets path=/v1/tickets status=200 latency_ms=")
    assert first.endswith("attempts=1 query=none body=ClientId,Title headers=Idempotency-Key")
    assert second.endswith("attempts=1 query=none body=ClientId,Title")  # every other line is as before
    assert "headers=" not in second


async def test_no_log_record_holds_the_key_on_success_retry_or_failure(client_factory, mock_gorelo, caplog):
    caplog.set_level(logging.DEBUG)
    mock_gorelo.on("POST", "/v1/tickets", in_order(
        too_many(1), envelope(CREATED), httpx.ReadTimeout("slow"), error_envelope(409, [("070205", "running")]),
        error_envelope(502, [("070999", "UpstreamUnavailable")]), error_envelope(400, [("070101", "different body", "Idempotency-Key")]),
    ))
    async with client_factory() as client:
        await create(client)
        for _ in range(4):
            with pytest.raises(GoreloAPIError) as info:
                await create(client)
            assert KEY not in str(info.value) and KEY not in repr(info.value)
    assert caplog.records and len(the_key_lines(caplog)) == 5
    assert any("HTTP 429" in r.getMessage() for r in caplog.records)  # the retry warning is there, without the key
    assert KEY not in everything_logged(caplog)
    assert KEY not in "".join(str(vars(r)) for r in caplog.records)
    assert not [r for r in caplog.records if r.name.split(".")[0] in ("httpx", "httpcore")]


async def test_a_refusal_before_any_call_logs_no_key_either(client_factory, caplog):
    caplog.set_level(logging.DEBUG)
    bad = "BAD KEY SECRET-9876"
    async with client_factory() as client:
        with pytest.raises(SpecViolation) as info:
            await create(client, key=bad)
        with pytest.raises(SpecViolation):
            await client.post_idempotent("POST /v1/clients", json_body={}, idempotency_key=bad, tool="t")
    assert "SECRET-9876" not in str(info.value) and "SECRET-9876" not in everything_logged(caplog)


def test_the_module_docstring_lists_the_helper_and_the_retry_rules():
    doc = " ".join(gorelo_client.__doc__.split())
    assert "post_idempotent" in doc and "Idempotency-Key" in doc and "Idempotent-Replayed" in doc
    assert "never waited for or retried here" in doc and "headers=Idempotency-Key" in doc

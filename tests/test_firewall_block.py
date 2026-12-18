"""The web firewall hotfix (2026-12-17), edge cases beyond tests/test_client.py and tests/test_tools_documents.py (offline).

Gorelo's API sits behind a web firewall that answers a request it blocks with HTTP 403 (or 406) and a short page that is not
JSON, and saves nothing. The confirmed trigger is document body text shaped like an HTML event handler (on<word>=, for
example onboot=1). These tests pin what a model or Gorelo would see around the two halves of the fix: the client turns the
block page into a kind "firewall" error (and nothing else, whatever the content type, method or operation), and
create_document and update_document refuse a body that holds a known trigger before anything is sent, also when the
trigger is only stored in the document and update_document would send the whole body back.
"""

import logging
import time
from contextlib import contextmanager

import httpx
import pytest
from conftest import (
    TEST_API_KEY,
    call_tool,
    call_tool_error,
    call_tool_raw,
    envelope,
    error_envelope,
    in_order,
    quiet_loggers,
    uid,
)

from gorelo_client import GoreloAPIError
from server import install_log_value_filter, remove_log_value_filter

pytestmark = pytest.mark.anyio

CREATE_CLIENT = "POST /v1/clients"
CLIENT_OP = "GET /v1/clients/{clientId}"
DOCUMENT_PATCH = "PATCH /v1/documents/{documentId}"
DOCUMENT_PDF = "GET /v1/documents/{documentId}/pdf"
INVOICE_PDF = "GET /v1/invoices/{invoiceId}/pdf"
RELATED_REMOVE = "DELETE /v1/documents/{documentId}/related-items/{relatedItemId}"
UPLOAD = "POST /v1/attachments"

DOC = uid(1)
DOC_PATH = f"/v1/documents/{DOC}"
CLIENT = 9102
PAGE_SECRET = "PAGE-SECRET-77"  # sits in every block page: it must never be quoted
BODY_SECRET = "BODY-SECRET-88"  # sits in every request: it must never be quoted
HTML_PAGE = f"<html><head><title>403 Forbidden</title></head><body><p>{PAGE_SECRET}</p></body></html>"
PLAN = {"Name": "plan.pdf", "Url": "https://files.example.test/documents/1/plan.pdf?sig=READ-TOKEN"}
NEW_FILE = {"Name": "new.txt", "Url": "https://files.example.test/documents/1/new.txt?sig=UPLOAD-TOKEN"}

ASKED_TO_REWORD = (
    " Known trigger: text shaped like an HTML event handler, on<word>= (for example onboot=1)."
    " Reword it (onboot: 1, or Start at boot: Yes) "
)
WHOLE_BODY = (
    " For documents the whole body is sent on every update, so one blocked string anywhere in the document blocks"
    " all edits to it."
)


def block_page(status=403, content_type="text/html", text=HTML_PAGE):
    return httpx.Response(status, text=text, headers={"content-type": content_type})


def detail(**extra):
    record = {
        "Id": DOC, "Title": "Runbook", "Body": "<p>x</p>", "ClientId": CLIENT, "IsStarred": False,
        "PublicLinkEnabled": False, "PublishToPortalEnabled": False, "AlternateName": None,
        "Status": {"Id": 1, "Name": "Active"}, "Attachments": [], "RelatedItems": [], "Children": [],
    }
    record.update(extra)
    return record


def echo_patch(mock):
    """PATCH answers what it was sent, as Gorelo does for an accepted write."""

    def answer(request):
        return envelope(detail(**{key: value for key, value in request.json.items() if key in ("Title", "Body", "IsStarred", "Attachments")}))

    mock.on("PATCH", DOC_PATH, answer)


def stored(mock, body, **extra):
    mock.on("GET", DOC_PATH, envelope(detail(Body=body, **extra)))


def edit(find, replace):
    return {"find": find, "replace": replace}


@pytest.fixture
def server(server_factory):
    return server_factory(destructive=True)


# --------------------------------------------------------------------------
# The client: what counts as a block page, and what does not
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content_type, page",
    [
        pytest.param("text/html; charset=utf-8", "HTML block page", id="html-with-charset"),
        pytest.param("TEXT/HTML", "HTML block page", id="html-in-capitals"),
        pytest.param("Text/Html;charset=ISO-8859-1", "HTML block page", id="html-mixed-case-without-space"),
        pytest.param("application/xhtml+xml", "a block page that is not JSON", id="xhtml-is-not-text-html"),
        pytest.param("application/octet-stream", "a block page that is not JSON", id="binary-label"),
    ],
)
async def test_a_block_page_is_named_whatever_its_content_type_parameters_or_case(client_factory, mock_gorelo, content_type, page):
    mock_gorelo.on("POST", "/v1/clients", block_page(content_type=content_type))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.post(CREATE_CLIENT, json_body={"Name": "x", "Location": {"Name": "y"}}, tool="create_client")
    assert info.value.kind == "firewall" and f"(HTTP 403, {page})" in str(info.value)


async def test_an_html_page_without_any_content_type_header_is_a_block_page(client_factory, mock_gorelo):
    # a proxy that forgets the header: the body still is not JSON, so it is not a Gorelo answer
    response = httpx.Response(403, content=b"<html>blocked</html>")
    assert "content-type" not in response.headers
    mock_gorelo.on("POST", "/v1/clients", response)
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.post(CREATE_CLIENT, json_body={"Name": "x", "Location": {"Name": "y"}}, tool="create_client")
    assert (info.value.kind, info.value.status) == ("firewall", 403)
    assert "(HTTP 403, a block page that is not JSON)" in str(info.value)


async def test_an_empty_403_labelled_html_is_a_block_page_but_an_empty_403_without_a_label_is_not(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/clients", in_order(block_page(text=""), httpx.Response(403, content=b"")))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as labelled:
            await client.post(CREATE_CLIENT, json_body={"Name": "x", "Location": {"Name": "y"}}, tool="create_client")
        with pytest.raises(GoreloAPIError) as bare:
            await client.post(CREATE_CLIENT, json_body={"Name": "x", "Location": {"Name": "y"}}, tool="create_client")
    assert labelled.value.kind == "firewall"
    assert bare.value.kind == "shape" and "an empty body" in str(bare.value)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('{"title": "Forbidden", "status": 403}', id="problem-details-object"),
        pytest.param("[]", id="empty-list"),
        pytest.param('"Forbidden"', id="json-string"),
        pytest.param("null", id="json-null"),
    ],
)
async def test_json_labelled_html_is_never_taken_for_a_block_page(client_factory, mock_gorelo, body):
    # what decides is whether the body is JSON, not the label: a label cannot turn a JSON answer into a firewall block
    mock_gorelo.on("POST", "/v1/clients", block_page(text=body))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.post(CREATE_CLIENT, json_body={"Name": "x", "Location": {"Name": "y"}}, tool="create_client")
    assert info.value.kind == "shape" and "firewall" not in str(info.value)


async def test_a_406_plain_text_page_on_a_read_is_a_block_page(client_factory, mock_gorelo):
    mock_gorelo.on("GET", "/v1/clients/7", block_page(406, "text/plain", "Not Acceptable"))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.get_one(CLIENT_OP, path_params={"clientId": 7}, tool="get_client")
    assert (info.value.kind, info.value.status, info.value.write_unconfirmed) == ("firewall", 406, False)
    assert "(HTTP 406, a block page that is not JSON). This was a read, nothing was changed." in str(info.value)


async def test_a_block_page_costs_no_second_request_and_no_wait_for_a_read_or_a_write(client_factory, mock_gorelo, fake_sleep):
    # a 502, 503 or 504 read is sent once more after 2 s; a 403 must not be, and the client stays usable afterwards
    mock_gorelo.on("GET", "/v1/clients/7", in_order(block_page(), envelope({"Id": 7})))
    mock_gorelo.on("POST", "/v1/clients", in_order(block_page(), envelope({"Id": 8})))
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError):
            await client.get_one(CLIENT_OP, path_params={"clientId": 7}, tool="get_client")
        assert len(mock_gorelo.requests) == 1
        with pytest.raises(GoreloAPIError):
            await client.post(CREATE_CLIENT, json_body={"Name": "x", "Location": {"Name": "y"}}, tool="create_client")
        assert len(mock_gorelo.requests) == 2
        assert await client.get_one(CLIENT_OP, path_params={"clientId": 7}, tool="get_client") == {"Id": 7}
    assert fake_sleep.delays == []


# --------------------------------------------------------------------------
# The client: the other kinds of call
# --------------------------------------------------------------------------


async def test_a_blocked_delete_is_a_firewall_error_that_nothing_was_applied_and_is_sent_once(client_factory, mock_gorelo):
    mock_gorelo.on("DELETE", f"{DOC_PATH}/related-items/5", block_page())
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.delete(RELATED_REMOVE, path_params={"documentId": DOC, "relatedItemId": 5}, tool="remove_document_related_item")
    err = info.value
    assert (err.kind, err.status, err.op_key, err.write_unconfirmed) == ("firewall", 403, RELATED_REMOVE, False)
    assert "whole body" not in str(err)  # not a document body write
    # a DELETE carries no text of the caller: there is nothing to reword, and "saved" is the wrong word for it
    assert "Nothing was deleted." in str(err) and "Reword it" not in str(err)
    assert str(err).endswith("This request sent no text that could be reworded, so tell the user.")
    assert len(mock_gorelo.requests) == 1


async def test_a_blocked_read_by_id_says_it_sent_no_text_to_reword(client_factory, mock_gorelo):
    mock_gorelo.on("GET", "/v1/clients/7", block_page())
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.get_one(CLIENT_OP, path_params={"clientId": 7}, tool="get_client")
    text = str(info.value)
    assert "This was a read, nothing was changed." in text and "Reword it" not in text
    assert text.endswith("This request sent no text that could be reworded, so tell the user.")


async def test_a_blocked_read_with_query_text_is_told_to_reword_it(client_factory, mock_gorelo):
    mock_gorelo.on("GET", "/v1/clients", block_page())
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.get_page("GET /v1/clients", query={"Query": "onboot=1"}, tool="list_clients")
    text = str(info.value)
    assert "This was a read, nothing was changed." in text and "whole body" not in text
    assert text.endswith(ASKED_TO_REWORD + "and repeat the call.")


async def test_a_document_patch_that_sends_no_body_is_not_told_about_the_whole_body(server, mock_gorelo):
    # archive_document sends only the status: the whole-body sentence and "in the same edit" are for a request with Body
    mock_gorelo.on("PATCH", DOC_PATH, block_page())
    text = await call_tool_error(server, "archive_document", {"document_id": DOC})
    assert "web firewall blocked this request (HTTP 403, HTML block page). Nothing was saved." in text
    assert "whole body" not in text and "in the same edit" not in text
    assert text.endswith(ASKED_TO_REWORD + "and repeat the call.")


async def test_a_title_only_update_that_is_blocked_is_not_told_about_the_whole_body(server, mock_gorelo):
    stored(mock_gorelo, "<p>x</p>")
    mock_gorelo.on("PATCH", DOC_PATH, block_page())
    text = await call_tool_error(server, "update_document", {"document_id": DOC, "title": "Plan B"})
    assert "whole body" not in text and "in the same edit" not in text
    assert text.endswith(ASKED_TO_REWORD + "and repeat the call.")
    assert [(request.method, request.json if request.method == "PATCH" else None) for request in mock_gorelo.requests] == [
        ("GET", None), ("PATCH", {"Title": "Plan B"})
    ]


async def test_a_blocked_multipart_upload_is_a_firewall_error_not_an_unconfirmed_upload(client_factory, mock_gorelo):
    mock_gorelo.on("POST", "/v1/attachments", block_page())
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.post_multipart(
                UPLOAD, files={"file": ("notes.txt", BODY_SECRET.encode(), "text/plain")},
                form={"itemType": "document", "itemId": DOC}, tool="upload_attachment",
            )
    assert (info.value.kind, info.value.write_unconfirmed) == ("firewall", False)
    assert BODY_SECRET not in str(info.value) and PAGE_SECRET not in str(info.value)
    # the text that may be blocked is the user's file: it is not reworded without asking
    assert "Reword it" not in str(info.value)
    assert str(info.value).endswith("If the file or its name holds such text, ask the user before changing it.")
    assert len(mock_gorelo.requests) == 1


async def test_upload_attachment_tells_the_model_the_firewall_blocked_it_and_that_it_may_upload_again(server, mock_gorelo):
    mock_gorelo.on("POST", "/v1/attachments", block_page())
    text = await call_tool_error(
        server, "upload_attachment", {"item_type": "document", "item_id": DOC, "filename": "notes.txt", "content_text": "hello"}
    )
    # the generic upload failure says the file may already be stored; here it is certain it is not
    assert text.startswith("upload_attachment: POST /v1/attachments: Gorelo's web firewall blocked this request (HTTP 403, HTML block page). Nothing was saved.")
    assert "did not confirm" not in text and "may already be stored" not in text
    assert len(mock_gorelo.requests) == 1


async def test_a_blocked_document_pdf_download_is_a_firewall_error_and_is_not_asked_again(client_factory, mock_gorelo):
    mock_gorelo.on("GET", f"{DOC_PATH}/pdf", block_page())
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.get_binary(DOCUMENT_PDF, path_params={"documentId": DOC}, max_bytes=1_000_000, tool="export_document_pdf")
    assert (info.value.kind, info.value.write_unconfirmed) == ("firewall", False)
    assert "This was a read, nothing was changed." in str(info.value)
    assert len(mock_gorelo.requests) == 1


async def test_a_blocked_invoice_pdf_export_is_a_firewall_error_that_records_no_export(client_factory, mock_gorelo):
    # the invoice PDF is a GET that records an export event; every other failure of it is write_unconfirmed, but the
    # firewall stopped this one before Gorelo, so it must not tell the model that an export may be recorded
    invoice = uid(5)
    mock_gorelo.on("GET", f"/v1/invoices/{invoice}/pdf", block_page())
    async with client_factory() as client:
        with pytest.raises(GoreloAPIError) as info:
            await client.get_binary(INVOICE_PDF, path_params={"invoiceId": invoice}, max_bytes=5_000_000, tool="export_invoice_pdf")
    assert (info.value.kind, info.value.status, info.value.write_unconfirmed) == ("firewall", 403, False)
    assert "export" not in str(info.value).lower().replace("export_invoice_pdf", "")
    # the server treats this GET as a write (SIDE_EFFECT_GETS), so it is not called a read
    assert "(HTTP 403, HTML block page). Nothing was saved." in str(info.value) and "This was a read" not in str(info.value)
    assert len(mock_gorelo.requests) == 1


async def test_export_invoice_pdf_tells_the_model_it_was_blocked_and_can_be_asked_again(server, mock_gorelo):
    invoice = uid(5)
    mock_gorelo.on("GET", f"/v1/invoices/{invoice}/pdf", block_page())
    text = await call_tool_error(server, "export_invoice_pdf", {"invoice_id": invoice})
    assert text.startswith("export_invoice_pdf: GET /v1/invoices/{invoiceId}/pdf: Gorelo's web firewall blocked this request (HTTP 403, HTML block page).")
    assert "may already be recorded" not in text and "did not confirm" not in text
    assert len(mock_gorelo.requests) == 1


async def test_export_document_pdf_tells_the_model_it_was_blocked(server, mock_gorelo):
    mock_gorelo.on("GET", f"{DOC_PATH}/pdf", block_page(406, "text/html"))
    text = await call_tool_error(server, "export_document_pdf", {"document_id": DOC})
    assert text.startswith("export_document_pdf: GET /v1/documents/{documentId}/pdf: Gorelo's web firewall blocked this request (HTTP 406, HTML block page).")


async def test_a_block_page_on_the_read_after_a_successful_write_is_a_warning_that_does_not_ask_for_rewording(server, mock_gorelo):
    # the links were added; only the follow-up read was blocked, so "reword it in the same edit" would be wrong here
    mock_gorelo.on("POST", f"{DOC_PATH}/related-items", envelope([]))
    mock_gorelo.on("GET", f"{DOC_PATH}/related-items", block_page())
    result = await call_tool(
        server, "add_document_related_items", {"document_id": DOC, "related_items": [{"item_type": "custom_asset", "item_id": uid(51)}]}
    )
    assert result["warning"] == (
        "the links were added; reading the full list afterwards failed: GET /v1/documents/{documentId}/related-items "
        "was blocked by Gorelo's web firewall (HTTP 403). Do not repeat the call; check with list_document_related_items."
    )


# --------------------------------------------------------------------------
# The text of a block that reaches the model through the two document writers
# --------------------------------------------------------------------------


async def test_create_document_gets_the_whole_firewall_text_with_repeat_the_call(server, mock_gorelo):
    mock_gorelo.on("POST", "/v1/documents", block_page())
    text = await call_tool_error(server, "create_document", {"title": "Runbook", "client_id": CLIENT, "body": "<p>nothing known</p>"})
    assert text == (
        "create_document: POST /v1/documents: Gorelo's web firewall blocked this request (HTTP 403, HTML block page)."
        " Nothing was saved." + WHOLE_BODY + ASKED_TO_REWORD + "and repeat the call."
    )
    assert len(mock_gorelo.requests) == 1


async def test_update_document_gets_the_whole_firewall_text_with_in_the_same_edit_and_no_page(server, mock_gorelo):
    stored(mock_gorelo, "<p>x</p>")
    mock_gorelo.on("PATCH", DOC_PATH, block_page())
    text = await call_tool_error(server, "update_document", {"document_id": DOC, "body": f"<p>{BODY_SECRET}</p>"})
    assert text == (
        "update_document: PATCH /v1/documents/{documentId}: Gorelo's web firewall blocked this request (HTTP 403, HTML block page)."
        " Nothing was saved." + WHOLE_BODY + ASKED_TO_REWORD + "in the same edit."
    )
    assert PAGE_SECRET not in text and BODY_SECRET not in text


# --------------------------------------------------------------------------
# The pre-flight: which body is scanned
# --------------------------------------------------------------------------


async def test_an_edit_that_adds_a_trigger_to_a_clean_document_is_refused_before_the_patch(server, mock_gorelo):
    stored(mock_gorelo, "<p>Backups at 02:00.</p>")
    text = await call_tool_error(server, "update_document", {"document_id": DOC, "edits": [edit("02:00", "onboot=1")]})
    assert text.startswith("edits: ")
    assert '"<p>Backups at onboot=1.</p>"' in text  # the place, with its surroundings, as the final body would read
    assert [request.method for request in mock_gorelo.requests] == ["GET"]


async def test_a_trigger_that_only_exists_after_two_edits_together_is_refused(server, mock_gorelo):
    # each edit alone is clean ("onboot", "=1"); the body that goes out holds onboot=1, so the final body is what is scanned
    stored(mock_gorelo, "<p>AAABBB</p>")
    text = await call_tool_error(
        server, "update_document", {"document_id": DOC, "edits": [edit("AAA", "onboot"), edit("BBB", "=1")]}
    )
    assert text.startswith("edits: ") and '"<p>onboot=1</p>"' in text
    assert [request.method for request in mock_gorelo.requests] == ["GET"]


async def test_a_trigger_that_a_later_edit_removes_again_does_not_stop_the_update(server, mock_gorelo):
    stored(mock_gorelo, "<p>x</p>")
    echo_patch(mock_gorelo)
    await call_tool(server, "update_document", {"document_id": DOC, "edits": [edit("x", "onboot=1"), edit("onboot=1", "onboot: 1")]})
    assert mock_gorelo.last.json == {"Body": "<p>onboot: 1</p>"}


async def test_rewording_one_of_two_stored_triggers_names_only_the_one_that_is_left(server, mock_gorelo):
    stored(mock_gorelo, "<p>onboot=1</p><p>onstart=0</p>")
    text = await call_tool_error(server, "update_document", {"document_id": DOC, "edits": [edit("onboot=1", "onboot: 1")]})
    assert "1 place with" in text and '"<p>onboot: 1</p><p>onstart=0</p>"' in text
    assert "2 places" not in text
    assert [request.method for request in mock_gorelo.requests] == ["GET"]


async def test_is_starred_alone_is_sent_without_reading_or_scanning_the_stored_body(server, mock_gorelo):
    stored(mock_gorelo, "<p>onboot=1</p>")
    echo_patch(mock_gorelo)
    await call_tool(server, "update_document", {"document_id": DOC, "is_starred": True})
    assert [(request.method, request.json) for request in mock_gorelo.requests] == [("PATCH", {"IsStarred": True})]


async def test_a_new_attachment_list_is_sent_even_when_the_stored_body_holds_a_trigger(server, mock_gorelo):
    # only the attachment list goes out; the stored body does not, so the firewall cannot block it
    stored(mock_gorelo, "<p>onboot=1</p>", Attachments=[PLAN])
    echo_patch(mock_gorelo)
    await call_tool(
        server, "update_document",
        {"document_id": DOC, "attachments": [{"name": "plan.pdf", "url": PLAN["Url"]}, {"name": "new.txt", "url": NEW_FILE["Url"]}]},
    )
    assert mock_gorelo.last.method == "PATCH" and mock_gorelo.last.json == {"Attachments": [PLAN, NEW_FILE]}


@pytest.mark.parametrize("text", ["onboot: 1", "online", "one = two", "on = off"])
async def test_the_near_misses_of_the_task_are_sent_untouched_by_both_writers(server, mock_gorelo, text):
    body = f"<p>VM 100: {text}</p>"
    echo_patch(mock_gorelo)
    mock_gorelo.on("POST", "/v1/documents", envelope(detail(Body=body)))
    stored(mock_gorelo, "<p>x</p>")
    await call_tool(server, "update_document", {"document_id": DOC, "body": body})
    await call_tool(server, "create_document", {"title": "Runbook", "client_id": CLIENT, "body": body})
    assert [request.json.get("Body") for request in mock_gorelo.requests if request.method in ("PATCH", "POST")] == [body, body]


async def test_a_refused_body_is_refused_with_return_body_false_too_and_a_reworded_one_returns_its_length(server, mock_gorelo):
    stored(mock_gorelo, "<p>VM 100 has onboot=1.</p>")
    echo_patch(mock_gorelo)
    blocked = await call_tool_error(server, "update_document", {"document_id": DOC, "edits": [edit("100", "101")], "return_body": False})
    assert blocked.startswith("edits: ") and [request.method for request in mock_gorelo.requests] == ["GET"]
    mock_gorelo.reset()
    result = await call_tool(server, "update_document", {"document_id": DOC, "edits": [edit("onboot=1", "onboot: 1")], "return_body": False})
    assert mock_gorelo.last.json == {"Body": "<p>VM 100 has onboot: 1.</p>"}
    assert "Body" not in result and result["BodyLength"] == 28


# --------------------------------------------------------------------------
# How the places are quoted
# --------------------------------------------------------------------------


async def test_quotes_newlines_and_non_ascii_text_are_quoted_as_json_text_with_the_letters_kept(server, mock_gorelo):
    body = 'He said "go"\nonboot=1\ncafé Zürich'
    text = await call_tool_error(server, "update_document", {"document_id": DOC, "body": body})
    # JSON text: the quotes and the newline are escaped so the piece can be copied into a find; accented letters stay letters
    assert 'He said \\"go\\"\\nonboot=1\\ncafé Zürich' in text
    assert "\\u00e9" not in text and "\\u00fc" not in text
    assert mock_gorelo.requests == []


async def test_a_place_is_cut_by_characters_not_bytes_when_the_text_before_it_is_astral(server, mock_gorelo):
    body = "\U0001F600" * 30 + "onboot=1"
    text = await call_tool_error(server, "update_document", {"document_id": DOC, "body": body})
    assert '..."' + "\U0001F600" * 20 + 'onboot=1"' in text
    assert mock_gorelo.requests == []


# --------------------------------------------------------------------------
# Long bodies stay fast
# --------------------------------------------------------------------------


async def test_a_body_at_the_length_limit_without_a_trigger_is_scanned_fast_and_sent_whole(server, mock_gorelo):
    unit = "<p>online one = two on = off onboot: 1</p>"  # 42 characters, none of them a trigger
    body = unit * 21000  # 882000 characters
    assert len(unit) == 42 and len(body) == 882000
    stored(mock_gorelo, "<p>x</p>")
    echo_patch(mock_gorelo)
    started = time.perf_counter()
    await call_tool(server, "update_document", {"document_id": DOC, "body": body, "return_body": False})
    assert time.perf_counter() - started < 10
    assert mock_gorelo.last.json == {"Body": body}


async def test_a_trigger_at_the_very_end_of_a_long_body_is_found_and_quoted_with_a_cut_start(server, mock_gorelo):
    body = "a" * 899_989 + " onboot=1"  # 899998 characters; the match starts at 899990, so 20 characters before it start at 899970
    started = time.perf_counter()
    text = await call_tool_error(server, "update_document", {"document_id": DOC, "body": body})
    assert time.perf_counter() - started < 10
    assert '..."' + "a" * 19 + ' onboot=1"' in text and len(text) < 3000
    assert mock_gorelo.requests == []


async def test_a_hundred_thousand_triggers_give_one_short_refusal_quickly(server, mock_gorelo):
    body = "onboot=1 " * 100_000  # exactly 900000 characters
    assert len(body) == 900_000
    started = time.perf_counter()
    text = await call_tool_error(server, "update_document", {"document_id": DOC, "body": body})
    assert time.perf_counter() - started < 10
    assert "100000 places with" in text and len(text) < 3000
    assert mock_gorelo.requests == []


# --------------------------------------------------------------------------
# The journal never holds the document text
# --------------------------------------------------------------------------

FASTMCP_ARGUMENT_LINE = "fastmcp.server.mixins.mcp_operations"  # at DEBUG FastMCP itself logs the arguments of a call


class ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


@contextmanager
def logs_at(level, *, filtered):
    """Every record of the root, "fastmcp" and "mcp" loggers at `level`, with the log filter installed as main() does (or not)."""
    handler = ListHandler()
    names = ("", "fastmcp", "mcp")
    loggers = [logging.getLogger(name) for name in names]
    with quiet_loggers(names, level):
        for logger in loggers:
            logger.addHandler(handler)
        if filtered:
            install_log_value_filter()
        try:
            yield handler.records
        finally:
            remove_log_value_filter()
            for logger in loggers:
                logger.removeHandler(handler)


def loggers_holding(records, needle):
    """The names of the loggers whose records hold `needle` anywhere a handler could print it (message, arguments, traceback)."""
    found = set()
    for record in records:
        parts = [str(record.msg), repr(record.args), record.exc_text or ""]
        try:
            parts.append(record.getMessage())
        except Exception:
            pass
        if record.exc_info and record.exc_info[1] is not None:
            parts.append(repr(record.exc_info[1]) + str(record.exc_info[1]))
        if needle in "\n".join(parts):
            found.add(record.name)
    return found


@pytest.mark.parametrize("filtered", [True, False], ids=["filter-on", "filter-off"])
@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG], ids=["info", "debug"])
async def test_a_refusal_about_text_stored_in_the_document_leaves_that_text_out_of_every_log_record(server_factory, mock_gorelo, level, filtered):
    # the stored text is not an argument of the call, so not even FastMCP's DEBUG line may hold it
    server = server_factory(destructive=True)
    stored(mock_gorelo, f"<p>{BODY_SECRET} onboot=1</p>")
    with logs_at(level, filtered=filtered) as records:
        result = await call_tool_raw(server, "update_document", {"document_id": DOC, "edits": [edit("<p>", "<div>")]})
    assert result.is_error and "onboot=1" in result.content[0].text  # the model gets the place
    assert records, "nothing was logged: the check below would prove nothing"
    assert loggers_holding(records, "onboot") == set()
    assert loggers_holding(records, BODY_SECRET) == set()


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG], ids=["info", "debug"])
async def test_a_refused_body_is_in_no_log_record_but_the_one_line_where_fastmcp_logs_its_arguments(server_factory, mock_gorelo, level):
    server = server_factory(destructive=True)
    with logs_at(level, filtered=True) as records:
        result = await call_tool_raw(server, "update_document", {"document_id": DOC, "body": f"<p>{BODY_SECRET} onboot=1</p>"})
    assert result.is_error and records
    allowed = {FASTMCP_ARGUMENT_LINE} if level == logging.DEBUG else set()
    assert loggers_holding(records, BODY_SECRET) <= allowed
    assert loggers_holding(records, "onboot=1") <= allowed


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG], ids=["info", "debug"])
async def test_a_block_page_answer_puts_neither_the_page_nor_the_key_in_any_log_record(server_factory, mock_gorelo, level):
    server = server_factory(destructive=True)
    stored(mock_gorelo, "<p>x</p>")
    mock_gorelo.on("PATCH", DOC_PATH, block_page())
    with logs_at(level, filtered=True) as records:
        result = await call_tool_raw(server, "update_document", {"document_id": DOC, "body": f"<p>{BODY_SECRET}</p>"})
    assert result.is_error and records
    assert loggers_holding(records, PAGE_SECRET) == set()
    assert loggers_holding(records, TEST_API_KEY) == set()
    allowed = {FASTMCP_ARGUMENT_LINE} if level == logging.DEBUG else set()
    assert loggers_holding(records, BODY_SECRET) <= allowed


async def test_a_block_page_on_a_patch_with_a_json_error_envelope_still_reads_as_a_gorelo_refusal(server, mock_gorelo):
    # control: a real Gorelo 403 (JSON envelope) is not a firewall block
    stored(mock_gorelo, "<p>x</p>")
    mock_gorelo.on("PATCH", DOC_PATH, error_envelope(403, [("070001", "Forbidden")]))
    text = await call_tool_error(server, "update_document", {"document_id": DOC, "body": "<p>y</p>"})
    assert "firewall" not in text and "HTTP 403" in text

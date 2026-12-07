"""Tests for the wiki API helper."""

import httpx
import pytest

from courtlistener_mcp.exceptions import WikiAPIError
from courtlistener_mcp.lib import wiki
from courtlistener_mcp.lib.wiki import wiki_get, wiki_write
from courtlistener_mcp.settings import settings
from courtlistener_mcp.tokens import TokenKind
from tests.helpers import access_token


def serve(monkeypatch, handler, token=None):
    """Answer the helper's HTTP with *handler*, as a caller holding *token*."""
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setattr(wiki, "get_access_token", lambda: token)


async def test_forwards_the_courtlistener_token(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"pages": []})

    serve(monkeypatch, handler, access_token(token="cl-token"))
    assert await wiki_get("pages/") == {"pages": []}
    assert seen["url"] == f"{settings.wiki_base_url}/api/v1/pages/"
    assert seen["auth"] == "Bearer cl-token"


@pytest.mark.parametrize("token", [None, access_token(TokenKind.API)])
async def test_reads_as_the_public_without_an_oauth_token(monkeypatch, token):
    def handler(request):
        assert "Authorization" not in request.headers
        return httpx.Response(200, json={"pages": []})

    serve(monkeypatch, handler, token)
    await wiki_get("pages/")


async def test_follows_redirects(monkeypatch):
    def handler(request):
        if request.url.path == "/api/v1/pages/old":
            return httpx.Response(
                301, headers={"Location": "/api/v1/pages/new"}
            )
        return httpx.Response(200, json={"path": "new"})

    serve(monkeypatch, handler)
    assert await wiki_get("pages/old") == {"path": "new"}


async def test_passes_query_parameters(monkeypatch):
    def handler(request):
        assert request.url.params["q"] == "deploy"
        return httpx.Response(200, json={"total": 0, "results": []})

    serve(monkeypatch, handler)
    assert (await wiki_get("search/", q="deploy"))["total"] == 0


async def test_names_a_missing_page(monkeypatch):
    serve(monkeypatch, lambda request: httpx.Response(404))
    with pytest.raises(WikiAPIError, match="'eng/nope'") as excinfo:
        await wiki_get("pages/eng/nope")
    assert excinfo.value.status == "404"


async def test_rejected_token_says_to_reconnect(monkeypatch):
    serve(
        monkeypatch,
        lambda request: httpx.Response(401),
        access_token(),
    )
    with pytest.raises(WikiAPIError, match="reconnect") as excinfo:
        await wiki_get("pages/")
    assert excinfo.value.status == "401"


async def test_other_errors_report_the_status(monkeypatch):
    serve(monkeypatch, lambda request: httpx.Response(503))
    with pytest.raises(WikiAPIError, match="HTTP 503") as excinfo:
        await wiki_get("pages/")
    assert excinfo.value.status == "503"


async def test_unreachable_wiki_is_a_connection_error(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("Connection refused")

    serve(monkeypatch, handler)
    with pytest.raises(WikiAPIError, match="could not be reached") as excinfo:
        await wiki_get("pages/")
    assert excinfo.value.status == "connection"


@pytest.mark.parametrize(
    "body, message, code",
    [
        (
            {"error": "locked", "detail": "Close the editor and try again."},
            "(HTTP 409): Close the editor and try again.",
            "locked",
        ),
        (
            {"error": "not_found"},
            "(HTTP 409): There's no such page, or you can't see it.",
            "not_found",
        ),
    ],
)
async def test_a_refused_write_carries_the_wikis_explanation(
    monkeypatch, body, message, code
):
    serve(
        monkeypatch,
        lambda request: httpx.Response(409, json=body),
        access_token(TokenKind.OAUTH),
    )
    with pytest.raises(WikiAPIError) as exc:
        await wiki.wiki_write("PATCH", "pages/eng", {"content": "x"})
    assert str(exc.value).endswith(message)
    assert exc.value.status == "409"
    assert exc.value.code == code


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirected_write_is_a_refusal(monkeypatch, status):
    """Followed, most redirects would turn the write into a GET, whose
    answer would pass for a save."""
    methods = []

    def handler(request):
        methods.append(request.method)
        if request.url.path.endswith("/moved"):
            return httpx.Response(200, json={"path": "moved"})
        return httpx.Response(status, headers={"Location": "/api/v1/moved"})

    serve(monkeypatch, handler, access_token())
    with pytest.raises(WikiAPIError, match="redirect to /api/v1/moved") as exc:
        await wiki_write("PATCH", "pages/old", {"content": "x"})
    assert exc.value.status == str(status)
    assert exc.value.code == "redirect"
    assert methods == ["PATCH"]


@pytest.mark.parametrize(
    "error, status",
    [
        (httpx.ConnectError("refused"), "unreachable"),
        (httpx.ConnectTimeout("slow"), "unreachable"),
        (httpx.ReadTimeout("slow"), "connection"),
        (httpx.RemoteProtocolError("cut off"), "connection"),
    ],
)
async def test_a_write_tells_unsent_from_cut_off(monkeypatch, error, status):
    """Only a request that failed partway may have been written."""

    def handler(request):
        raise error

    serve(monkeypatch, handler, access_token())
    with pytest.raises(WikiAPIError) as exc:
        await wiki_write("POST", "pages/", {})
    assert exc.value.status == status


async def test_an_unreadable_success_isnt_taken_for_one(monkeypatch):
    serve(
        monkeypatch,
        lambda request: httpx.Response(200, text="<html>proxy</html>"),
        access_token(),
    )
    with pytest.raises(WikiAPIError) as exc:
        await wiki_write("POST", "pages/", {})
    assert exc.value.status == "bad_response"


async def test_a_refused_sign_in_says_to_reconnect(monkeypatch):
    serve(
        monkeypatch,
        lambda request: httpx.Response(401, json={"error": "unauthorized"}),
        access_token(),
    )
    with pytest.raises(WikiAPIError, match="reconnect") as exc:
        await wiki_write("POST", "pages/", {})
    assert exc.value.status == "401"


async def test_an_html_error_page_isnt_pasted_in(monkeypatch):
    serve(
        monkeypatch,
        lambda request: httpx.Response(
            429, text="<!DOCTYPE html><html><title>429</title></html>"
        ),
        access_token(),
    )
    with pytest.raises(WikiAPIError) as exc:
        await wiki_write("POST", "pages/", {})
    assert str(exc.value) == (
        "The wiki refused the change (HTTP 429): Too Many Requests."
    )


async def test_an_outage_isnt_called_a_refusal(monkeypatch):
    serve(
        monkeypatch,
        lambda request: httpx.Response(
            503, json={"error": "courtlistener_unavailable"}
        ),
        access_token(),
    )
    with pytest.raises(WikiAPIError) as exc:
        await wiki_write("POST", "pages/", {})
    assert str(exc.value).startswith("The wiki couldn't take the change")
    assert exc.value.code == "courtlistener_unavailable"

"""Document text falls back across text fields and reports its source."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from courtlistener_mcp.exceptions import ToolArgumentValidationError
from courtlistener_mcp.lib.documents import (
    OPINION_TEXT_FIELDS,
    fetch_document_text,
)
from courtlistener_mcp.session import get_session
from courtlistener_mcp.tools.analyze_citations import AnalyzeCitationsTool
from courtlistener_mcp.tools.read_document import ReadDocumentTool
from courtlistener_mcp.tools.search_document import SearchDocumentTool
from tests.helpers import FakeIterator, api_error, tool_result

pytestmark = pytest.mark.usefixtures("memory_session")


def serve(
    client,
    opinion: dict | None = None,
    recap: dict | None = None,
    scotus: dict | None = None,
):
    """Serve *opinion*, *recap* and *scotus* from *client*'s document
    endpoints."""

    def getter(record):
        async def get(document_id, fields=None):
            return {f: (record or {}).get(f, "") for f in fields}

        return get

    client.opinions.get.side_effect = getter(opinion)
    client.recap_documents.get.side_effect = getter(recap)
    client.scotus_documents.get.side_effect = getter(scotus)
    return client


def make_client(opinion: dict | None = None, recap: dict | None = None):
    return serve(AsyncMock(), opinion, recap)


def fetch(document_type, client):
    return fetch_document_text(document_type, 1, client)


class TestFetchDocumentText:
    def test_fallback_order_matches_courtlistener(self):
        # CourtListener's own best-text order (OPINION_TEXT_SOURCE_FIELDS).
        assert OPINION_TEXT_FIELDS == [
            "html_with_citations",
            "xml_harvard",
            "xml_scan",
            "html_columbia",
            "html_lawbox",
            "html_anon_2020",
            "html",
            "plain_text",
        ]

    async def test_prefers_html_with_citations_in_one_request(self):
        client = make_client(
            {"html_with_citations": "<p>cited</p>", "plain_text": "plain"}
        )
        assert await fetch("opinion", client) == (
            "<p>cited</p>",
            "html_with_citations",
        )
        client.opinions.get.assert_called_once_with(
            1, fields=["html_with_citations"]
        )

    async def test_falls_back_in_order_with_one_more_request(self):
        client = make_client({"html": "<p>html</p>", "plain_text": "plain"})
        assert await fetch("opinion", client) == ("<p>html</p>", "html")
        assert client.opinions.get.call_count == 2
        assert (
            client.opinions.get.call_args.kwargs["fields"]
            == (OPINION_TEXT_FIELDS[1:])
        )

    @pytest.mark.parametrize("field", OPINION_TEXT_FIELDS)
    async def test_every_opinion_field_is_a_source(self, field):
        assert await fetch("opinion", make_client({field: "text"})) == (
            "text",
            field,
        )

    async def test_no_text_in_any_field(self):
        assert await fetch("opinion", make_client({})) is None
        assert await get_session().get_document("opinion", 1) is None

    async def test_recap_uses_plain_text_only(self):
        client = make_client(recap={"plain_text": "filed"})
        assert await fetch("recap_document", client) == (
            "filed",
            "plain_text",
        )
        client.recap_documents.get.assert_called_once_with(
            1, fields=["plain_text"]
        )

    async def test_recap_without_plain_text_makes_one_request(self):
        client = make_client(recap={})
        assert await fetch("recap_document", client) is None
        client.recap_documents.get.assert_called_once()

    async def test_cache_keeps_the_source(self):
        await fetch("opinion", make_client({"xml_harvard": "<opinion/>"}))
        client = make_client({})
        assert await fetch("opinion", client) == ("<opinion/>", "xml_harvard")
        client.opinions.get.assert_not_called()


class TestTextSourceInResponses:
    async def test_read_document(self, cl_client):
        serve(cl_client, {"plain_text": "plain"})
        result = await ReadDocumentTool().call({"opinion_id": 1})
        assert result["text_source"] == "plain_text"
        assert result["text"] == "plain"

    async def test_search_document(self, cl_client):
        serve(cl_client, {"html_lawbox": "<p>needle</p>"})
        result = await SearchDocumentTool().call(
            {"opinion_id": 1, "query": "needle"}
        )
        assert result["text_source"] == "html_lawbox"
        assert result["match_count"] == 1

    async def test_no_text_has_no_source(self, cl_client):
        serve(cl_client, {})
        result = await ReadDocumentTool().call({"opinion_id": 1})
        assert "text_source" not in result
        assert result["error"].startswith(
            "Text not available for opinion 1. If this id came from a search "
            "result it may be a cluster_id"
        )

    async def test_no_text_in_cluster_mode_has_no_id_hint(self, cl_client):
        serve(cl_client, {})
        cl_client.opinions.list = MagicMock(
            return_value=FakeIterator([{"id": 10}])
        )
        result = await SearchDocumentTool().call(
            {"cluster_id": 5, "query": "x"}
        )
        assert result["error"] == (
            "Text not available for opinion 10 of cluster 5."
        )

    async def test_no_text_for_recap_document(self, cl_client):
        serve(cl_client, recap={})
        result = await ReadDocumentTool().call({"recap_document_id": 7})
        assert result["error"] == "Text not available for RECAP document 7."

    @pytest.mark.usefixtures("stdio_credential")
    async def test_analyze_citations_verifies_citations_from_fallback_markup(
        self, cl_client
    ):
        serve(
            cl_client,
            {
                "xml_harvard": (
                    "<opinion><p>As held in Brown v. Board of Education, "
                    "347 U.S. 483 (1954), segregation is unlawful.</p>"
                    "</opinion>"
                )
            },
        )
        cl_client.citation_lookup.lookup_text.return_value = [
            {"citation": "347 U.S. 483", "status": 404}
        ]
        output = await AnalyzeCitationsTool().call({"opinion_id": 1})
        cl_client.citation_lookup.lookup_text.assert_awaited_once()
        sent = cl_client.citation_lookup.lookup_text.await_args.args[0]
        assert "347 U.S. 483" in sent
        assert output["text_source"] == "xml_harvard"
        assert output["cases"][0]["citation"] == "347 U.S. 483"
        assert output["cases"][0]["status"] == "not_found"

    async def test_analyze_citations_uses_the_fallback(self, cl_client):
        serve(cl_client, {"plain_text": "no citations here"})
        output = await AnalyzeCitationsTool().call({"opinion_id": 1})
        assert output["text_source"] == "plain_text"
        assert output["notes"] == ["No citations found."]


class TestScotusDocuments:
    async def test_read_document(self, cl_client):
        serve(cl_client, scotus={"plain_text": "brief"})
        result = await ReadDocumentTool().call({"scotus_document_id": 7})
        assert result == {
            "scotus_document_id": 7,
            "text_source": "plain_text",
            "total_chars": 5,
            "text": "brief",
        }
        cl_client.scotus_documents.get.assert_called_once_with(
            7, fields=["plain_text"]
        )
        cl_client.recap_documents.get.assert_not_called()

    async def test_search_several_documents(self, cl_client):
        serve(cl_client, scotus={"plain_text": "a needle"})
        result = await SearchDocumentTool().call(
            {"scotus_document_id": [7, 8], "query": "needle"}
        )
        assert [
            (r["scotus_document_id"], r["match_count"])
            for r in result["results"]
        ] == [(7, 1), (8, 1)]

    @pytest.mark.parametrize("given", [7, "7", "scotus_7"])
    async def test_takes_the_id_or_the_uid(self, cl_client, given):
        serve(cl_client, scotus={"plain_text": "a needle"})
        read = await tool_result(
            ReadDocumentTool(), {"scotus_document_id": given}
        )
        assert read["scotus_document_id"] == 7
        search = await tool_result(
            SearchDocumentTool(),
            {"scotus_document_id": [given, 8], "query": "needle"},
        )
        found = [r["scotus_document_id"] for r in search["results"]]
        assert found == [7, 8]

    @pytest.mark.parametrize("given", ["recap_7", "scotus_", "scotus_x"])
    async def test_refuses_other_strings(self, cl_client, given):
        with pytest.raises(ToolArgumentValidationError):
            await ReadDocumentTool().run({"scotus_document_id": given})

    async def test_cached_apart_from_recap_documents(self, cl_client):
        serve(
            cl_client,
            recap={"plain_text": "pacer"},
            scotus={"plain_text": "scotus"},
        )
        recap = await ReadDocumentTool().call({"recap_document_id": 7})
        scotus = await ReadDocumentTool().call({"scotus_document_id": 7})
        assert (recap["text"], scotus["text"]) == ("pacer", "scotus")

    async def test_missing_document(self, cl_client):
        cl_client.scotus_documents.get.side_effect = api_error(404)
        result = await ReadDocumentTool().call({"scotus_document_id": 7})
        assert result["error"] == "No Supreme Court document found with id 7."

    async def test_no_text(self, cl_client):
        serve(cl_client)
        result = await ReadDocumentTool().call({"scotus_document_id": 7})
        assert (
            result["error"]
            == "Text not available for Supreme Court document 7."
        )

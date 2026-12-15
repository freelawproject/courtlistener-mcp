"""Docket and RECAP search results leave out attorney, firm and party
lists unless `include_parties` is set or `fields` names them."""

from unittest.mock import MagicMock, patch

import pytest

from courtlistener_mcp.lib.results import PARTY_LIST_FIELDS
from courtlistener_mcp.tools.get_more_results import GetMoreResultsTool
from courtlistener_mcp.tools.search import SearchTool
from tests.helpers import FakeIterator

pytestmark = pytest.mark.usefixtures("memory_session", "stdio_credential")

PARTY_LISTS = {
    "attorney": ["Jane Roe"],
    "attorney_id": [1],
    "firm": ["Roe LLP"],
    "firm_id": [2],
    "party": ["Apple Inc."],
    "party_id": [3],
}


def docket(docket_id: int = 1) -> dict:
    return {"docket_id": docket_id, "caseName": "Apple v. Samsung"} | (
        PARTY_LISTS
    )


def serve(cl_client, results):
    cl_client.search.list = MagicMock(return_value=FakeIterator(results))


@pytest.mark.parametrize("search_type", ["d", "r", "Docket", "Recap"])
async def test_party_lists_left_out_by_default(cl_client, search_type):
    serve(cl_client, [docket()])
    result = await SearchTool().call({"type": search_type, "q": "Apple"})
    assert result["results"] == [
        {"docket_id": 1, "caseName": "Apple v. Samsung"}
    ]
    assert "note" not in result


@pytest.mark.parametrize("search_type", ["d", "r"])
async def test_include_parties_keeps_them(cl_client, search_type):
    serve(cl_client, [docket()])
    result = await SearchTool().call(
        {"type": search_type, "include_parties": True}
    )
    assert result["results"] == [docket()]
    assert "include_parties" not in cl_client.search.list.call_args.kwargs


def test_include_parties_is_in_the_schema():
    prop = SearchTool().get_input_schema()["properties"]["include_parties"]
    assert prop["type"] == "boolean"
    assert prop["default"] is False


async def test_named_fields_are_kept(cl_client):
    serve(cl_client, [docket()])
    result = await SearchTool().call(
        {"type": "d", "fields": "caseName, attorney"}
    )
    assert result["results"] == [
        {"caseName": "Apple v. Samsung", "attorney": ["Jane Roe"]}
    ]


@pytest.mark.parametrize(
    "search_type", ["o", "p", "oa", "rd", "Opinion", "Document", None]
)
async def test_other_search_types_are_untouched(cl_client, search_type):
    serve(cl_client, [docket()])
    arguments = {"type": search_type} if search_type else {}
    result = await SearchTool().call(arguments)
    assert result["results"][0].keys() >= set(PARTY_LIST_FIELDS)


async def test_get_more_results_leaves_them_out_too(cl_client, memory_session):
    serve(cl_client, [docket(1)])
    first = await SearchTool().call({"type": "d"})
    query_id = first["query_id"]

    next_page = FakeIterator([docket(2)])
    next_page._page_result_index = 0  # unconsumed results remain
    with patch(
        "courtlistener_mcp.tools.get_more_results.AsyncResourceIterator"
    ) as iterator_cls:
        iterator_cls.load.return_value = next_page
        result = await GetMoreResultsTool().call({"query_id": query_id})
        assert result["results"] == [
            {"docket_id": 2, "caseName": "Apple v. Samsung"}
        ]
        assert "note" not in result

        # The stored query keeps leaving them out on later pages.
        stored = await memory_session.get_query(query_id)
        assert stored["omit_fields"] == list(PARTY_LIST_FIELDS)


async def test_get_more_results_follows_include_parties(
    cl_client, memory_session
):
    serve(cl_client, [docket(1)])
    first = await SearchTool().call({"type": "d", "include_parties": True})

    next_page = FakeIterator([docket(2)])
    next_page._page_result_index = 0
    with patch(
        "courtlistener_mcp.tools.get_more_results.AsyncResourceIterator"
    ) as iterator_cls:
        iterator_cls.load.return_value = next_page
        result = await GetMoreResultsTool().call(
            {"query_id": first["query_id"]}
        )
    assert result["results"] == [docket(2)]

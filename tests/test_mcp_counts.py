"""The ``count`` output of `search` and `call_endpoint`."""

from unittest.mock import MagicMock

import pytest

from courtlistener_mcp.lib.results import prepare_count
from courtlistener_mcp.tools.call_endpoint import CallEndpointTool
from courtlistener_mcp.tools.search import SearchTool
from tests.helpers import FakeIterator

pytestmark = pytest.mark.usefixtures("memory_session", "stdio_credential")

COUNT_URL = "https://www.courtlistener.com/api/rest/v4/dockets/?count=on"


def deferred_count_iterator(results):
    iterator = FakeIterator(results)
    iterator._current_page.count = COUNT_URL
    return iterator


class TestPrepareCount:
    def test_integer_count_is_returned_as_is(self):
        assert prepare_count(12, "qid") == {"count": 12}

    def test_zero_count_is_kept(self):
        assert prepare_count(0, "qid") == {"count": 0}

    def test_deferred_count_is_null_with_a_hint(self):
        output = prepare_count(COUNT_URL, "qid12345")
        assert output["count"] is None
        assert "`get_counts`" in output["count_hint"]
        assert 'query_id="qid12345"' in output["count_hint"]

    def test_missing_count_is_null_without_a_hint(self):
        assert prepare_count(None, "qid") == {"count": None}


class TestToolCounts:
    async def test_call_endpoint_deferred_count(self, cl_client):
        cl_client.dockets.list = MagicMock(
            return_value=deferred_count_iterator([{"id": 1}])
        )
        result = await CallEndpointTool().call({"endpoint_id": "dockets"})
        assert result["count"] is None
        assert result["query_id"] in result["count_hint"]

    async def test_call_endpoint_integer_count(self, cl_client):
        cl_client.dockets.list = MagicMock(
            return_value=FakeIterator([{"id": 1}, {"id": 2}])
        )
        result = await CallEndpointTool().call({"endpoint_id": "dockets"})
        assert result["count"] == 2
        assert "count_hint" not in result

    async def test_search_integer_count(self, cl_client):
        cl_client.search.list = MagicMock(
            return_value=FakeIterator([{"caseName": "A"}])
        )
        result = await SearchTool().call({"type": "o"})
        assert result["count"] == 1
        assert "count_hint" not in result

"""``call_endpoint`` accepts ``ordering`` as another name for ``order_by``."""

from unittest.mock import MagicMock

import pytest
from courtlistener.models import ENDPOINTS

from courtlistener_mcp.tools.call_endpoint import CallEndpointTool
from tests.helpers import FakeIterator

pytestmark = pytest.mark.usefixtures("memory_session", "stdio_credential")


@pytest.mark.parametrize(
    "query,sent",
    [
        ({"ordering": "-date_filed"}, {"order_by": "-date_filed"}),
        ({"order_by": "-date_filed"}, {"order_by": "-date_filed"}),
        # Both given: left for the API client to reject.
        (
            {"ordering": "id", "order_by": "-id"},
            {"ordering": "id", "order_by": "-id"},
        ),
    ],
)
async def test_ordering_is_sent_as_order_by(cl_client, query, sent):
    cl_client.docket_entries.list = MagicMock(return_value=FakeIterator([]))
    await CallEndpointTool().call(
        {"endpoint_id": "docket-entries", "query": query}
    )
    cl_client.docket_entries.list.assert_called_once_with(**sent)


def test_no_endpoint_has_its_own_ordering_filter():
    assert not [
        name
        for name, model in ENDPOINTS.items()
        if "ordering" in model.model_fields
    ]

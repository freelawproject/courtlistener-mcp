"""Friendly error translation for mutation MCP tools.

Covers the regression in issue #120: ``delete_search_alert``,
``subscribe_to_docket_alert`` and ``create_search_alert`` previously
leaked raw ``HTTP 4xx: {...}`` strings (Django internals) to MCP
clients. They now return clean messages for the well-defined
client-error cases, while still bubbling genuine server errors.
"""

import pytest
from courtlistener.exceptions import CourtListenerAPIError

from courtlistener_mcp.tools.create_search_alert import CreateSearchAlertTool
from courtlistener_mcp.tools.delete_search_alert import DeleteSearchAlertTool
from courtlistener_mcp.tools.subscribe_to_docket_alert import (
    SubscribeToDocketAlertTool,
)
from courtlistener_mcp.tools.unsubscribe_from_docket_alert import (
    UnsubscribeFromDocketAlertTool,
)
from tests.helpers import api_error, tool_result

ALERT = {"name": "x", "query": "q=foo", "rate": "off"}


class TestDeleteSearchAlertErrors:
    async def test_missing_id_returns_clean_message(self, cl_client):
        cl_client.alerts.delete.side_effect = api_error(
            404, {"detail": "No Alert matches the given query."}
        )

        result = await tool_result(DeleteSearchAlertTool(), {"id": 99999999})

        assert result == {"error": "No alert found with id 99999999."}

    async def test_server_error_still_raises(self, cl_client):
        cl_client.alerts.delete.side_effect = api_error(500, "boom")

        with pytest.raises(CourtListenerAPIError) as exc_info:
            await DeleteSearchAlertTool().call({"id": 1})
        assert exc_info.value.status_code == 500

    async def test_success_path_unchanged(self, cl_client):
        cl_client.alerts.delete.return_value = None

        result = await DeleteSearchAlertTool().call({"id": 42})

        assert result == {"message": "Deleted search alert 42."}


class TestSubscribeToDocketAlertErrors:
    @pytest.mark.parametrize(
        "alert",
        [
            {"id": 1, "docket": 1, "alert_type": 1},
            {
                "id": 7,
                "docket": 1,
                "alert_type": 1,
                "already_subscribed": True,
            },
        ],
        ids=["new", "already_subscribed"],
    )
    async def test_alert_dict_passes_through(self, cl_client, alert):
        """The SDK answers a repeat subscription with the existing alert
        and ``already_subscribed=True``; the tool forwards it unchanged."""
        cl_client.docket_alerts.subscribe.return_value = alert

        assert await SubscribeToDocketAlertTool().call({"docket": 1}) == alert

    async def test_other_400_returns_clean_message(self, cl_client):
        cl_client.docket_alerts.subscribe.side_effect = api_error(
            400, {"docket": ["Invalid pk - object does not exist."]}
        )

        result = await tool_result(SubscribeToDocketAlertTool(), {"docket": 1})

        assert result["error"].startswith("Could not subscribe to docket 1:")
        assert "HTTP 400" not in result["error"]

    async def test_server_error_still_raises(self, cl_client):
        cl_client.docket_alerts.subscribe.side_effect = api_error(500, "boom")

        with pytest.raises(CourtListenerAPIError) as exc_info:
            await SubscribeToDocketAlertTool().call({"docket": 1})
        assert exc_info.value.status_code == 500


class TestUnsubscribeFromDocketAlert:
    async def test_deletes_the_docket_s_alert(self, cl_client):
        cl_client.docket_alerts.unsubscribe.return_value = True

        result = await UnsubscribeFromDocketAlertTool().call({"docket": 1})

        cl_client.docket_alerts.unsubscribe.assert_awaited_once_with(1)
        assert result == {
            "message": "Unsubscribed from docket alert for docket 1."
        }

    async def test_no_alert_returns_an_error(self, cl_client):
        cl_client.docket_alerts.unsubscribe.return_value = False

        result = await tool_result(
            UnsubscribeFromDocketAlertTool(), {"docket": 1}
        )

        assert result == {"error": "You have no docket alert for docket 1."}

    async def test_server_error_still_raises(self, cl_client):
        cl_client.docket_alerts.unsubscribe.side_effect = api_error(
            500, "boom"
        )

        with pytest.raises(CourtListenerAPIError) as exc_info:
            await UnsubscribeFromDocketAlertTool().call({"docket": 1})
        assert exc_info.value.status_code == 500


class TestCreateSearchAlertErrors:
    async def test_bad_request_returns_clean_message(self, cl_client):
        cl_client.alerts.create.side_effect = api_error(
            400, {"query": ["Invalid query syntax."]}
        )

        result = await tool_result(CreateSearchAlertTool(), ALERT)

        assert result["error"].startswith("Could not create search alert:")
        assert "HTTP 400" not in result["error"]

    async def test_server_error_still_raises(self, cl_client):
        cl_client.alerts.create.side_effect = api_error(500, "boom")

        with pytest.raises(CourtListenerAPIError) as exc_info:
            await CreateSearchAlertTool().call(ALERT)
        assert exc_info.value.status_code == 500

"""Tests for the pray_for_document and withdraw_prayer MCP tools."""

from unittest.mock import MagicMock

import pytest
from courtlistener.exceptions import CourtListenerAPIError

from courtlistener_mcp.tools.pray_for_document import PrayForDocumentTool
from courtlistener_mcp.tools.withdraw_prayer import WithdrawPrayerTool
from tests.helpers import FakeIterator, api_error, tool_result

UNAVAILABLE = {
    "id": 112,
    "is_available": False,
    "document_number": "21",
    "description": "Order",
}
PRAYER = {"id": 7, "status": 1, "recap_document": 112}


class TestPrayForDocument:
    @pytest.fixture
    def client(self, cl_client):
        cl_client.recap_documents.get.return_value = UNAVAILABLE
        cl_client.prayers.create.return_value = PRAYER
        return cl_client

    async def test_success_returns_prayer_with_document_context(self, client):
        result = await PrayForDocumentTool().call({"recap_document_id": 112})

        client.prayers.create.assert_awaited_once_with(112)
        assert result["id"] == 7
        assert result["recap_document"] == 112
        assert result["document_number"] == "21"
        assert result["description"] == "Order"
        assert "emailed" in result["message"]

    async def test_checks_availability_with_narrow_fields(self, client):
        await PrayForDocumentTool().call({"recap_document_id": 112})

        _, kwargs = client.recap_documents.get.await_args
        assert "is_available" in kwargs["fields"]
        assert "plain_text" not in kwargs["fields"]

    async def test_available_document_skips_prayer(self, client):
        client.recap_documents.get.return_value = {
            **UNAVAILABLE,
            "is_available": True,
        }

        result = await PrayForDocumentTool().call({"recap_document_id": 112})

        client.prayers.create.assert_not_awaited()
        assert "already available" in result["message"]
        assert "read_document" in result["message"]

    async def test_missing_document_returns_clean_message(self, client):
        client.recap_documents.get.side_effect = api_error(
            404, {"detail": "Not found."}
        )

        result = await tool_result(
            PrayForDocumentTool(), {"recap_document_id": 1}
        )

        client.prayers.create.assert_not_awaited()
        assert result == {"error": "No RECAP document found with id 1."}

    async def test_document_gone_when_praying(self, client):
        client.prayers.create.side_effect = api_error(
            404, {"detail": "Not found."}
        )

        result = await tool_result(
            PrayForDocumentTool(), {"recap_document_id": 112}
        )

        assert result == {"error": "No RECAP document found with id 112."}

    async def test_bad_document_lookup_returns_clean_message(self, client):
        client.recap_documents.get.side_effect = api_error(
            400, {"detail": "Bad id."}
        )

        result = await tool_result(
            PrayForDocumentTool(), {"recap_document_id": 112}
        )

        client.prayers.create.assert_not_awaited()
        assert result["error"].startswith(
            "Could not pray for RECAP document 112:"
        )

    async def test_duplicate_returns_already_praying(self, client):
        client.prayers.create.side_effect = api_error(
            400,
            {
                "non_field_errors": [
                    "The fields user, recap_document must make a unique set."
                ]
            },
        )

        result = await PrayForDocumentTool().call({"recap_document_id": 112})

        assert result["message"].startswith(
            "You are already praying for RECAP document"
        )

    async def test_quota_400_returns_clean_message(self, client):
        client.prayers.create.side_effect = api_error(
            400,
            {
                "non_field_errors": [
                    "You have reached the maximum number of prayers (5) "
                    "allowed in the last 24 hours."
                ]
            },
        )

        result = await tool_result(
            PrayForDocumentTool(), {"recap_document_id": 112}
        )

        assert result["error"].startswith(
            "Could not pray for RECAP document 112:"
        )
        assert "maximum number of prayers" in result["error"]
        assert "HTTP 400" not in result["error"]

    async def test_server_error_still_raises(self, client):
        client.prayers.create.side_effect = api_error(500, "boom")

        with pytest.raises(CourtListenerAPIError) as exc_info:
            await PrayForDocumentTool().call({"recap_document_id": 112})
        assert exc_info.value.status_code == 500

    async def test_document_lookup_server_error_still_raises(self, client):
        client.recap_documents.get.side_effect = api_error(503, "down")

        with pytest.raises(CourtListenerAPIError) as exc_info:
            await PrayForDocumentTool().call({"recap_document_id": 112})
        assert exc_info.value.status_code == 503


class TestWithdrawPrayer:
    async def test_deletes_pending_prayer_by_document(self, cl_client):
        cl_client.prayers.list = MagicMock(return_value=FakeIterator([PRAYER]))

        result = await WithdrawPrayerTool().call({"recap_document_id": 112})

        cl_client.prayers.list.assert_called_once_with(recap_document=112)
        cl_client.prayers.delete.assert_awaited_once_with(7)
        assert result == {"message": "Withdrew prayer for RECAP document 112."}

    async def test_no_prayer_returns_clean_message(self, cl_client):
        cl_client.prayers.list = MagicMock(return_value=FakeIterator([]))

        result = await WithdrawPrayerTool().call({"recap_document_id": 112})

        cl_client.prayers.delete.assert_not_awaited()
        assert result == {
            "message": "No pending prayer found for RECAP document 112."
        }

"""Tests for the tag MCP tools."""

from unittest.mock import MagicMock

import pytest
from courtlistener.exceptions import CourtListenerAPIError

from courtlistener_mcp.tools.add_docket_to_tag import AddDocketToTagTool
from courtlistener_mcp.tools.create_tag import CreateTagTool
from courtlistener_mcp.tools.delete_tag import DeleteTagTool
from courtlistener_mcp.tools.remove_docket_from_tag import (
    RemoveDocketFromTagTool,
)
from courtlistener_mcp.tools.update_tag import UpdateTagTool
from tests.helpers import FakeIterator, api_error, tool_result

TAG = {"id": 5, "name": "patents", "published": False}
DOCKET_TAG = {"id": 9, "tag": 5, "docket": 123}
DUPLICATE = {
    "non_field_errors": ["The fields user, name must make a unique set."]
}


class TestCreateTag:
    async def test_creates_the_tag(self, cl_client):
        cl_client.tags.create.return_value = TAG

        result = await CreateTagTool().call(
            {"name": "patents", "title": "Patents"}
        )

        cl_client.tags.create.assert_awaited_once_with(
            name="patents", title="Patents", description=None, published=None
        )
        assert result == TAG

    async def test_duplicate_name_returns_clean_message(self, cl_client):
        cl_client.tags.create.side_effect = api_error(400, DUPLICATE)

        result = await tool_result(CreateTagTool(), {"name": "patents"})

        assert result == {"error": "You already have a tag named 'patents'."}

    async def test_other_400_returns_detail(self, cl_client):
        cl_client.tags.create.side_effect = api_error(
            400, {"name": ["Enter a valid slug."]}
        )

        result = await tool_result(CreateTagTool(), {"name": "patents"})

        assert result["error"].startswith("Could not create tag:")
        assert "valid slug" in result["error"]

    async def test_server_error_still_raises(self, cl_client):
        cl_client.tags.create.side_effect = api_error(500, "boom")

        with pytest.raises(CourtListenerAPIError):
            await CreateTagTool().call({"name": "patents"})

    @pytest.mark.parametrize("name", ["two words", "a/b", "x" * 51])
    async def test_schema_rejects_names_that_are_not_slugs(self, name):
        errors = list(
            CreateTagTool().input_validator.iter_errors({"name": name})
        )
        assert errors

    async def test_schema_accepts_a_slug(self):
        validator = CreateTagTool().input_validator
        assert not list(validator.iter_errors({"name": "patent-cases_2"}))


class TestUpdateTag:
    async def test_passes_only_the_fields_given(self, cl_client):
        await UpdateTagTool().call(
            {"tag_id": 5, "published": True, "description": ""}
        )

        cl_client.tags.update.assert_awaited_once_with(
            5, published=True, description=""
        )

    async def test_nothing_to_change(self, cl_client):
        result = await UpdateTagTool().call({"tag_id": 5})

        cl_client.tags.update.assert_not_awaited()
        assert result["error"].startswith("Nothing to change")

    @pytest.mark.parametrize(
        "status, message",
        [
            (404, "No tag found with id 5."),
            (403, "Tag 5 belongs to another user."),
        ],
    )
    async def test_a_tag_the_user_cannot_change(
        self, cl_client, status, message
    ):
        cl_client.tags.update.side_effect = api_error(status, {"detail": "…"})

        result = await tool_result(
            UpdateTagTool(), {"tag_id": 5, "title": "x"}
        )

        assert result["error"].startswith(message)

    async def test_rename_to_a_taken_name(self, cl_client):
        cl_client.tags.update.side_effect = api_error(400, DUPLICATE)

        result = await tool_result(
            UpdateTagTool(), {"tag_id": 5, "name": "taken"}
        )

        assert result == {"error": "You already have a tag named 'taken'."}

    async def test_unique_set_400_without_a_rename(self, cl_client):
        cl_client.tags.update.side_effect = api_error(400, DUPLICATE)

        result = await tool_result(
            UpdateTagTool(), {"tag_id": 5, "title": "x"}
        )

        assert result["error"].startswith("Could not update tag 5:")

    @pytest.mark.parametrize(
        "error",
        [
            api_error(500, "boom"),
            api_error(429, {"detail": "Request was throttled."}),
        ],
        ids=["500", "429"],
    )
    async def test_server_errors_and_rate_limits_still_raise(
        self, cl_client, error
    ):
        cl_client.tags.update.side_effect = error

        with pytest.raises(CourtListenerAPIError):
            await UpdateTagTool().call({"tag_id": 5, "title": "x"})


class TestDeleteTag:
    async def test_deletes_the_tag(self, cl_client):
        result = await DeleteTagTool().call({"tag_id": 5})

        cl_client.tags.delete.assert_awaited_once_with(5)
        assert result == {"message": "Deleted tag 5."}

    @pytest.mark.parametrize(
        "status, message",
        [
            (404, "No tag found with id 5."),
            (403, "Tag 5 belongs to another user."),
        ],
    )
    async def test_a_tag_the_user_cannot_delete(
        self, cl_client, status, message
    ):
        cl_client.tags.delete.side_effect = api_error(status, {"detail": "…"})

        result = await tool_result(DeleteTagTool(), {"tag_id": 5})

        assert result["error"].startswith(message)

    async def test_server_error_still_raises(self, cl_client):
        cl_client.tags.delete.side_effect = api_error(500, "boom")

        with pytest.raises(CourtListenerAPIError):
            await DeleteTagTool().call({"tag_id": 5})


class TestAddDocketToTag:
    async def test_adds_the_docket(self, cl_client):
        cl_client.docket_tags.create.return_value = DOCKET_TAG

        result = await AddDocketToTagTool().call(
            {"tag_id": 5, "docket_id": 123}
        )

        cl_client.docket_tags.create.assert_awaited_once_with(5, 123)
        assert result == DOCKET_TAG

    @pytest.mark.parametrize(
        "detail, key, message",
        [
            (
                {"tag": ['Invalid pk "5" - object does not exist.']},
                "error",
                "You have no tag with id 5.",
            ),
            (
                {"docket": ['Invalid pk "123" - object does not exist.']},
                "error",
                "No docket found with id 123.",
            ),
            (
                {
                    "non_field_errors": [
                        "The fields docket, tag must make a unique set."
                    ]
                },
                "message",
                "Docket 123 is already in tag 5.",
            ),
            (
                "Bad request",
                "error",
                "Could not add docket 123 to tag 5: Bad request",
            ),
        ],
    )
    async def test_400s_return_clean_messages(
        self, cl_client, detail, key, message
    ):
        cl_client.docket_tags.create.side_effect = api_error(400, detail)

        result = await tool_result(
            AddDocketToTagTool(), {"tag_id": 5, "docket_id": 123}
        )

        assert list(result) == [key]
        assert result[key].startswith(message)

    async def test_server_error_still_raises(self, cl_client):
        cl_client.docket_tags.create.side_effect = api_error(503, "down")

        with pytest.raises(CourtListenerAPIError):
            await AddDocketToTagTool().call({"tag_id": 5, "docket_id": 123})


class TestRemoveDocketFromTag:
    @pytest.fixture
    def client(self, cl_client):
        cl_client.docket_tags.list = MagicMock(
            side_effect=lambda **kwargs: FakeIterator([DOCKET_TAG])
        )
        return cl_client

    async def test_removes_the_docket(self, client):
        result = await RemoveDocketFromTagTool().call(
            {"tag_id": 5, "docket_id": 123}
        )

        client.docket_tags.list.assert_called_once_with(tag=5, docket=123)
        client.docket_tags.delete.assert_awaited_once_with(9)
        assert result == {"message": "Removed docket 123 from tag 5."}

    async def test_docket_not_in_tag(self, client):
        client.docket_tags.list.side_effect = lambda **kwargs: FakeIterator([])

        result = await RemoveDocketFromTagTool().call(
            {"tag_id": 5, "docket_id": 123}
        )

        client.docket_tags.delete.assert_not_awaited()
        assert result == {"message": "Docket 123 isn't in tag 5."}

    async def test_another_users_tag(self, client):
        client.docket_tags.delete.side_effect = api_error(403, {"detail": "…"})

        result = await tool_result(
            RemoveDocketFromTagTool(), {"tag_id": 5, "docket_id": 123}
        )

        assert result["error"].startswith("Tag 5 belongs to another user.")

    async def test_another_users_tag_when_listing(self, client):
        async def refused(**kwargs):
            raise api_error(403, {"detail": "…"})
            yield

        client.docket_tags.list.side_effect = refused

        result = await tool_result(
            RemoveDocketFromTagTool(), {"tag_id": 5, "docket_id": 123}
        )

        client.docket_tags.delete.assert_not_awaited()
        assert result["error"].startswith("Tag 5 belongs to another user.")

    async def test_server_error_still_raises(self, client):
        client.docket_tags.delete.side_effect = api_error(500, "boom")

        with pytest.raises(CourtListenerAPIError):
            await RemoveDocketFromTagTool().call(
                {"tag_id": 5, "docket_id": 123}
            )

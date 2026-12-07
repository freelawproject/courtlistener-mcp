"""Tests for the MCP server's FastMCP middleware."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp.exceptions import ToolError

from courtlistener_mcp.server.middleware import (
    WIKI_TOOL_NAMES,
    WIKI_WRITE_TOOL_NAMES,
    WikiToolAccess,
)
from courtlistener_mcp.tokens import NO_CLIENT_ID, UNKNOWN_CLIENT_ID, TokenKind
from tests.helpers import access_token


class TestWikiToolAccess:
    @pytest.fixture
    def as_session(self, monkeypatch):
        def as_session(token):
            monkeypatch.setattr(
                "courtlistener_mcp.server.middleware.get_access_token",
                lambda: token,
            )

        return as_session

    @pytest.fixture
    def client(self, as_session):
        def client(client_id):
            as_session(
                None
                if client_id is None
                else access_token(client_id=client_id)
            )

        return client

    @pytest.mark.parametrize("excluded", [set(), {"chatgpt"}])
    def test_an_oauth_session_with_an_unknown_client_is_excluded(
        self, client, excluded
    ):
        """Until its id is known, a session could be a blocked client
        caching its tool list, so it doesn't get the wiki tools."""
        client(UNKNOWN_CLIENT_ID)
        assert WikiToolAccess(excluded).is_excluded()

    @pytest.mark.parametrize("client_id", [NO_CLIENT_ID, UNKNOWN_CLIENT_ID])
    def test_an_api_token_session_is_never_excluded(
        self, as_session, client_id
    ):
        as_session(access_token(TokenKind.API, client_id=client_id))
        assert not WikiToolAccess({client_id}).is_excluded()

    async def test_hides_the_wiki_tools_from_an_excluded_client(self, client):
        client("chatgpt")
        tools = [
            SimpleNamespace(name="search"),
            SimpleNamespace(name="wiki_search"),
        ]
        listed = await WikiToolAccess({"chatgpt"}).on_list_tools(
            None, AsyncMock(return_value=tools)
        )
        assert [tool.name for tool in listed] == ["search"]

    @pytest.mark.parametrize("client_id", ["claude", None])
    async def test_lists_them_for_everyone_else(self, client, client_id):
        client(client_id)
        tools = [SimpleNamespace(name="wiki_search")]
        listed = await WikiToolAccess({"chatgpt"}).on_list_tools(
            None, AsyncMock(return_value=tools)
        )
        assert listed == tools

    async def test_refuses_an_excluded_clients_wiki_call(self, client):
        client("chatgpt")
        context = SimpleNamespace(message=SimpleNamespace(name="wiki_search"))
        call_next = AsyncMock()
        with pytest.raises(ToolError):
            await WikiToolAccess({"chatgpt"}).on_call_tool(context, call_next)
        call_next.assert_not_awaited()

    async def test_lets_its_other_calls_through(self, client):
        client("chatgpt")
        context = SimpleNamespace(message=SimpleNamespace(name="search"))
        call_next = AsyncMock(return_value="ok")
        assert (
            await WikiToolAccess({"chatgpt"}).on_call_tool(context, call_next)
            == "ok"
        )


class TestWikiWriteTools:
    @pytest.fixture(params=["stdio", "api-token"])
    def reads_only(self, request, monkeypatch):
        token = (
            None if request.param == "stdio" else access_token(TokenKind.API)
        )
        monkeypatch.setattr(
            "courtlistener_mcp.server.middleware.get_access_token",
            lambda: token,
        )

    async def test_are_hidden_from_a_session_that_can_only_read(
        self, reads_only
    ):
        tools = [
            SimpleNamespace(name="wiki_search"),
            SimpleNamespace(name="wiki_propose_edit"),
            SimpleNamespace(name="wiki_confirm_edit"),
        ]
        listed = await WikiToolAccess(set()).on_list_tools(
            None, AsyncMock(return_value=tools)
        )
        assert [tool.name for tool in listed] == ["wiki_search"]

    async def test_are_refused_to_it(self, reads_only):
        context = SimpleNamespace(
            message=SimpleNamespace(name="wiki_propose_new_page")
        )
        call_next = AsyncMock()
        with pytest.raises(ToolError, match="OAuth"):
            await WikiToolAccess(set()).on_call_tool(context, call_next)
        call_next.assert_not_awaited()

    def test_cover_every_wiki_tool_that_writes(self):
        assert WIKI_WRITE_TOOL_NAMES <= WIKI_TOOL_NAMES
        assert {
            name
            for name in WIKI_TOOL_NAMES
            if "propose" in name or "_edit" in name
        } == WIKI_WRITE_TOOL_NAMES

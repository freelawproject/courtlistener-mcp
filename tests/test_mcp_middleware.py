"""Tests for the MCP server's FastMCP middleware."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from prometheus_client import REGISTRY

from courtlistener_mcp.exceptions import SentryExemptToolError
from courtlistener_mcp.lib.web import asset_path
from courtlistener_mcp.server.middleware import (
    RECONNECT_MESSAGE,
    ToolScopeAccess,
    denied_tools,
)
from courtlistener_mcp.tokens import TokenKind
from courtlistener_mcp.tools import MCP_TOOLS
from tests.helpers import access_token

EDIT_SCOPES = ["openid", "api", "wiki", "email"]
WRITE_TOOLS = {
    "wiki_propose_edit",
    "wiki_propose_new_page",
    "wiki_confirm_edit",
    "wiki_discard_edit",
}


@pytest.fixture
def as_session(monkeypatch):
    def as_session(token):
        for module in ("server.middleware", "metrics"):
            monkeypatch.setattr(
                f"courtlistener_mcp.{module}.get_access_token", lambda: token
            )

    return as_session


def counted(tool):
    labels = {"tool": tool, "outcome": "missing_scopes", "credential": "oauth"}
    return REGISTRY.get_sample_value("mcp_tool_calls_total", labels) or 0.0


def listing():
    return [SimpleNamespace(name=name) for name in MCP_TOOLS]


async def call(name, call_next):
    context = SimpleNamespace(message=SimpleNamespace(name=name))
    return await ToolScopeAccess().on_call_tool(context, call_next)


@pytest.mark.parametrize(
    "token",
    [
        access_token(scopes=["openid", "api"]),
        access_token(scopes=["openid", "api", "wiki"]),
        access_token(scopes=["api", "wiki", "profile", "email"]),
        access_token(TokenKind.API),
        None,
    ],
    ids=[
        "oauth-without-wiki",
        "oauth-partial",
        "oauth-without-openid",
        "api-token",
        "stdio",
    ],
)
async def test_hides_the_tools_a_sign_in_lacks_the_scopes_for(
    as_session, token
):
    as_session(token)
    listed = await ToolScopeAccess().on_list_tools(
        None, AsyncMock(return_value=listing())
    )
    assert {tool.name for tool in listed} == set(MCP_TOOLS) - WRITE_TOOLS
    assert {"wiki_search", "wiki_read_page", "wiki_list_pages"} <= {
        tool.name for tool in listed
    }


async def test_lists_every_tool_for_a_sign_in_with_the_scopes(as_session):
    as_session(access_token(scopes=EDIT_SCOPES))
    assert denied_tools() == frozenset()
    listed = await ToolScopeAccess().on_list_tools(
        None, AsyncMock(return_value=listing())
    )
    assert [tool.name for tool in listed] == list(MCP_TOOLS)


async def test_refuses_a_call_without_the_scopes(as_session):
    """A client can call a tool it listed before it lost the scopes."""
    as_session(access_token(scopes=["openid", "api"]))
    call_next = AsyncMock()
    before = counted("wiki_propose_edit")
    with pytest.raises(SentryExemptToolError) as exc:
        await call("wiki_propose_edit", call_next)
    assert str(exc.value).startswith(RECONNECT_MESSAGE)
    call_next.assert_not_awaited()
    assert counted("wiki_propose_edit") == before + 1


@pytest.mark.parametrize("token", [access_token(TokenKind.API), None])
async def test_tells_an_api_token_or_stdio_session_it_needs_oauth(
    as_session, token
):
    as_session(token)
    call_next = AsyncMock()
    with pytest.raises(SentryExemptToolError, match="needs an OAuth sign-in"):
        await call("wiki_confirm_edit", call_next)
    call_next.assert_not_awaited()


@pytest.mark.parametrize("name", ["search", "wiki_search", "not_a_tool"])
async def test_lets_other_calls_through(as_session, name):
    as_session(access_token(scopes=["openid", "api"]))
    call_next = AsyncMock(return_value="ok")
    assert await call(name, call_next) == "ok"


async def test_lets_a_call_with_the_scopes_through(as_session):
    as_session(access_token(scopes=EDIT_SCOPES))
    call_next = AsyncMock(return_value="ok")
    assert await call("wiki_propose_edit", call_next) == "ok"


def test_the_view_looks_for_the_reconnect_message():
    html = asset_path("html/wiki-edit.html").read_text()
    view_message = html.split('const RECONNECT_MESSAGE = "', 1)[1].split(
        '"', 1
    )[0]
    assert view_message == RECONNECT_MESSAGE

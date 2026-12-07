"""MCP middleware: keeps the wiki tools hidden from sign-ins that can't
use them."""

from collections.abc import Collection, Sequence
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from courtlistener_mcp.tokens import UNKNOWN_CLIENT_ID, TokenKind
from courtlistener_mcp.tools import MCP_TOOLS
from courtlistener_mcp.tools.base import WikiTool

WIKI_TOOL_NAMES = frozenset(
    name for name, tool in MCP_TOOLS.items() if isinstance(tool, WikiTool)
)

# The wiki tools that write as the user, which need an OAuth sign-in: an
# API token or a stdio session can only read the wiki.
WIKI_WRITE_TOOL_NAMES = frozenset(
    {
        "wiki_propose_edit",
        "wiki_propose_new_page",
        "wiki_confirm_edit",
        "wiki_discard_edit",
    }
)


class WikiToolAccess(Middleware):
    """Hide the wiki tools from, and refuse their calls for, the OAuth
    clients in *excluded*, and OAuth sessions whose client is unknown (so a
    blocked client can't cache a tool list before its id is known). API
    token and stdio sessions keep the tools that read the wiki, which they
    read as the public, but not those that write.
    """

    def __init__(self, excluded: Collection[str]) -> None:
        self.excluded = frozenset(excluded)

    def is_excluded(self) -> bool:
        """Whether the current request's client may not use the wiki tools."""
        token = get_access_token()
        if token is None or token.claims.get("token_kind") == TokenKind.API:
            return False
        return (
            token.client_id == UNKNOWN_CLIENT_ID
            or token.client_id in self.excluded
        )

    @staticmethod
    def reads_only() -> bool:
        """Whether the current request's sign-in can only read the wiki."""
        token = get_access_token()
        return token is None or token.claims.get("token_kind") == TokenKind.API

    def hidden(self) -> frozenset[str]:
        """The wiki tools the current request's sign-in may not use."""
        if self.is_excluded():
            return WIKI_TOOL_NAMES
        if self.reads_only():
            return WIKI_WRITE_TOOL_NAMES
        return frozenset()

    async def on_list_tools(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Sequence[Any]],
    ) -> Sequence[Any]:
        tools = await call_next(context)
        hidden = self.hidden()
        return [tool for tool in tools if tool.name not in hidden]

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        if context.message.name in self.hidden():
            if self.is_excluded():
                raise ToolError(
                    "The wiki tools are not available to this client."
                )
            raise ToolError(
                "Editing the wiki needs an OAuth sign-in to this server, "
                "not an API token."
            )
        return await call_next(context)

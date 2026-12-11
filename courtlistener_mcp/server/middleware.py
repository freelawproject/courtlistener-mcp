"""MCP middleware: keeps tools from sign-ins without their required
scopes."""

from collections.abc import Sequence
from typing import Any

from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from courtlistener_mcp.exceptions import SentryExemptToolError
from courtlistener_mcp.metrics import record_tool_call
from courtlistener_mcp.tokens import TokenKind
from courtlistener_mcp.tools import MCP_TOOLS

# Starts the refusal for an OAuth sign-in without a tool's scopes; the
# review view looks for it (RECONNECT_MESSAGE in wiki-edit.html).
RECONNECT_MESSAGE = (
    "Please disconnect and reconnect the CourtListener connector"
)


def denied_tools() -> frozenset[str]:
    """The tools whose ``required_scopes`` the current sign-in lacks.

    API token and stdio sessions have no OAuth scopes beyond ``api``, so
    they never get a tool that requires one."""
    token = get_access_token()
    scopes = frozenset(token.scopes) if token is not None else frozenset()
    return frozenset(
        name
        for name, tool in MCP_TOOLS.items()
        if not tool.required_scopes <= scopes
    )


class ToolScopeAccess(Middleware):
    """Hide the tools a sign-in lacks the scopes for, and refuse their
    calls from a client that listed them while it still had the scopes."""

    async def on_list_tools(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Sequence[Any]],
    ) -> Sequence[Any]:
        tools = await call_next(context)
        denied = denied_tools()
        return [tool for tool in tools if tool.name not in denied]

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        name = context.message.name
        if name not in denied_tools():
            return await call_next(context)
        await record_tool_call(name, "missing_scopes")
        token = get_access_token()
        if token is None or token.claims.get("token_kind") == TokenKind.API:
            raise SentryExemptToolError(
                f"`{name}` needs an OAuth sign-in to this server."
            )
        raise SentryExemptToolError(f"{RECONNECT_MESSAGE} to use `{name}`.")

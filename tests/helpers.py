"""Fakes and builders shared by the tests."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
from courtlistener.exceptions import CourtListenerAPIError
from fastmcp import Client
from fastmcp.server.auth.auth import AccessToken
from mcp.types import ToolAnnotations

from courtlistener_mcp.server.main import create_mcp_server
from courtlistener_mcp.session import RedisSession
from courtlistener_mcp.tokens import TokenKind
from courtlistener_mcp.tools.base import MCPTool


def api_error(status_code: int, detail=None) -> CourtListenerAPIError:
    """A CourtListener API error with the given status and detail."""
    response = MagicMock(spec=httpx.Response)
    response.status_code = status_code
    if detail is None:
        detail = {"detail": "x"}
    return CourtListenerAPIError(status_code, detail, response)


def access_token(
    kind: TokenKind | None = TokenKind.OAUTH,
    *,
    token: str = "t",
    scopes=("api",),
    client_id: str = "c",
    **claims,
) -> AccessToken:
    """A verified credential; ``kind=None`` leaves out the kind claim."""
    if kind is not None:
        claims = {"token_kind": kind, **claims}
    return AccessToken(
        token=token, client_id=client_id, scopes=list(scopes), claims=claims
    )


class FakeIterator:
    """The slice of the AsyncResourceIterator interface the tools consume."""

    def __init__(self, results):
        self._results = list(results)
        self._current_page = SimpleNamespace(
            results=self._results, count=len(self._results)
        )
        self._page_result_index = len(self._results)

    async def get_current_page(self):
        return self._current_page

    async def __aiter__(self):
        for item in self._results:
            yield item

    async def has_next(self):
        return False

    async def has_more(self):
        return self._page_result_index < len(self._results) or (
            await self.has_next()
        )

    async def dump(self):
        return {}


async def run_fake_tool(
    result, name: str = "fake_tool", arguments=None, **attributes
):
    """Run a bare tool whose call returns *result*, or raises it, with
    *arguments* and the class *attributes* given."""
    arguments = arguments or {}

    class FakeTool(MCPTool):
        annotations: ToolAnnotations = ToolAnnotations(title="Fake")

        def get_input_schema(self) -> dict:
            return {
                "type": "object",
                "properties": dict.fromkeys(arguments, {}),
            }

        async def call(self, arguments):
            if isinstance(result, BaseException):
                raise result
            return result

    for key, value in attributes.items():
        setattr(FakeTool, key, value)
    return await FakeTool(name=name).run(arguments)


async def tool_result(tool: MCPTool, arguments: dict) -> dict:
    """What *tool* returns through ``run``, decoded."""
    result = await tool.run(arguments)
    return json.loads(result.content[0].text)


async def call_tool(name: str, arguments: dict):
    """Call a tool through an in-memory FastMCP client."""
    async with Client(create_mcp_server()) as client:
        return await client.call_tool(name, arguments, raise_on_error=False)


def asgi_client(app) -> httpx.AsyncClient:
    """An HTTP client that talks to *app* in-process."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


def redis_session(**commands) -> RedisSession:
    """A RedisSession over a mock client with the given commands."""
    session = RedisSession("redis://example.test:6379")
    session._client = MagicMock(**commands)
    return session

"""Tool registration and dispatch through FastMCP.

The tools are registered natively, so FastMCP's own ``tools/list`` and
``tools/call`` handlers serve them and ``MCPTool.run`` owns argument
validation, error translation, and serialization. These tests drive
the server through a real client session.
"""

import json
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from key_value.aio.stores.memory import MemoryStore
from mcp.types import ToolAnnotations

import courtlistener_mcp.auth.store as storage_mod
import courtlistener_mcp.server.main as server_mod
from courtlistener_mcp.server.main import create_mcp_server
from courtlistener_mcp.server.middleware import WIKI_WRITE_TOOL_NAMES
from courtlistener_mcp.server.prompts import GLOBAL_INSTRUCTIONS
from courtlistener_mcp.session import (
    set_session,
)
from courtlistener_mcp.settings import settings
from courtlistener_mcp.tools import MCP_TOOLS
from courtlistener_mcp.tools.base import MCPTool, dump_result
from courtlistener_mcp.tools.get_counts import GetCountsTool
from tests.helpers import api_error, asgi_client, call_tool, redis_session

LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
ACCEPT = {"Accept": "application/json, text/event-stream"}


class TestListTools:
    async def test_lists_the_registry_unchanged(self):
        async with Client(create_mcp_server()) as client:
            listed = await client.list_tools()

        # Less the wiki write tools, which a stdio session can't use.
        assert [tool.name for tool in listed] == [
            name for name in MCP_TOOLS if name not in WIKI_WRITE_TOOL_NAMES
        ]
        for tool in listed:
            registered = MCP_TOOLS[tool.name]
            assert tool.input_schema == registered.get_input_schema()
            assert tool.description == type(registered).__doc__
            assert tool.annotations == registered.annotations
            assert tool.title == registered.annotations.title


class TestCallTool:
    async def test_returns_the_tool_result_as_json_text(self):
        result = await call_tool(
            "get_endpoint_schema", {"endpoint_id": "dockets"}
        )

        assert result.is_error is False
        schema = json.loads(result.content[0].text)
        assert "court" in schema["properties"]

    async def test_validates_arguments_against_the_published_schema(self):
        result = await call_tool(
            "get_endpoint_schema", {"endpoint": "dockets"}
        )

        assert result.is_error
        text = result.content[0].text
        assert "Invalid arguments for tool 'get_endpoint_schema'" in text
        assert "'endpoint' was unexpected" in text

    async def test_explicit_null_reaches_the_tool_as_unset(self):
        result = await call_tool(
            "extract_citations",
            {"text": "See Brown v. Board, 347 U.S. 483.", "resolve": None},
        )

        assert result.is_error is False
        assert "347 U.S. 483" in result.content[0].text

    async def test_typed_tool_errors_reach_the_client_unmasked(self):
        error = api_error(429, {"detail": "Request was throttled."})
        with patch.object(GetCountsTool, "call", side_effect=error):
            result = await call_tool("get_counts", {"query_id": "abc12345"})

        assert result.is_error
        assert result.content[0].text.startswith("Rate limit exceeded")
        assert "get_api_usage" in result.content[0].text

    async def test_unexpected_exceptions_are_wrapped_by_fastmcp(self):
        with patch.object(GetCountsTool, "call", side_effect=ValueError("x")):
            result = await call_tool("get_counts", {"query_id": "abc12345"})

        assert result.is_error
        assert result.content[0].text == "Error calling tool 'get_counts': x"

    async def test_unknown_tool_is_reported(self):
        result = await call_tool("no_such_tool", {})

        assert result.is_error
        assert "Unknown tool" in result.content[0].text


@pytest.mark.usefixtures("memory_session")
class TestHttpApp:
    """The HTTP app serves the same tools behind the dual-scheme auth."""

    @pytest.fixture
    def app(self):
        with (
            patch.object(settings, "redis_url", "redis://unused"),
            patch.object(settings, "oauth_client_id", "mcp-client"),
            patch.object(settings, "oauth_client_secret", "mcp-secret"),
            patch.object(server_mod, "get_oauth_store", MemoryStore),
            patch(
                "courtlistener_mcp.auth.verifiers.ApiTokenVerifier.check",
                new=AsyncMock(return_value={"user_hash": "h"}),
            ),
        ):
            yield server_mod.create_http_app()

    @pytest.fixture
    def redis_up(self):
        set_session(redis_session(ping=AsyncMock(return_value=True)))

    async def get_health(self, app):
        async with app.router.lifespan_context(app), asgi_client(app) as http:
            return (await http.get("/health")).json()

    @pytest.mark.parametrize("path", ["/", "/mcp", "/mcp/"])
    async def test_rejects_requests_without_a_credential(self, app, path):
        """/mcp and /mcp/ reach the MCP endpoint instead of 404ing.

        Microsoft Copilot Studio sends MCP requests to <origin>/mcp no
        matter what server URL it was given, so the aliases must behave
        exactly like /: here, an unauthenticated request draws the 401
        challenge rather than a 404.
        """
        async with app.router.lifespan_context(app), asgi_client(app) as http:
            response = await http.post(path, json=LIST_TOOLS, headers=ACCEPT)

        assert response.status_code == 401
        assert "resource_metadata=" in response.headers["www-authenticate"]

    async def test_a_neighbouring_path_is_not_found(self, app):
        async with app.router.lifespan_context(app), asgi_client(app) as http:
            response = await http.post(
                "/mcpx", json=LIST_TOOLS, headers=ACCEPT
            )

        assert response.status_code == 404

    @pytest.mark.parametrize("path", ["/", "/mcp"])
    async def test_serves_tools_to_an_api_token_client(self, app, path):
        # FastMCP's transport runs on httpx2, so the factory must build one.
        def factory(headers=None, timeout=None, auth=None, **kwargs):
            return httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
                headers=headers,
                timeout=timeout,
                auth=auth,
                follow_redirects=True,
            )

        transport = StreamableHttpTransport(
            f"http://testserver{path}",
            headers={"Authorization": "Token cl-api-token"},
            httpx_client_factory=factory,
        )
        async with (
            app.router.lifespan_context(app),
            Client(transport) as client,
        ):
            listed = await client.list_tools()
            result = await client.call_tool(
                "get_endpoint_schema", {"endpoint_id": "courts"}
            )

        # Less the wiki write tools, which an API token can't use.
        assert [tool.name for tool in listed] == [
            name for name in MCP_TOOLS if name not in WIKI_WRITE_TOOL_NAMES
        ]
        assert "id" in json.loads(result.content[0].text)["properties"]

    async def test_health_reports_the_session_store(self, app, redis_up):
        body = await self.get_health(app)

        assert body["status"] == "healthy"
        assert body["services"] == {"mcp": True, "redis": True}

    async def test_health_reports_postgres_when_configured(
        self, app, redis_up
    ):
        conn = MagicMock(execute=AsyncMock(), close=AsyncMock())
        probe = AsyncMock(return_value=None)

        bodies = {}
        for label, connect in (
            ("up", AsyncMock(return_value=conn)),
            ("down", AsyncMock(side_effect=OSError("refused"))),
        ):
            probe.side_effect = None if label == "up" else OSError("refused")
            with (
                patch.object(settings, "pghost", "db.example.test"),
                patch.object(settings, "pgpassword", "pa%41ss"),
                patch.object(storage_mod.asyncpg, "connect", new=connect),
                patch.object(
                    storage_mod,
                    "get_oauth_store",
                    return_value=MagicMock(get=probe),
                ),
            ):
                bodies[label] = await self.get_health(app)

        assert bodies["up"]["status"] == "healthy"
        assert bodies["up"]["services"]["postgres"] is True
        assert bodies["up"]["config"]["oauth_store"] is True
        assert bodies["down"]["status"] == "unhealthy"
        assert bodies["down"]["services"]["postgres"] is False
        assert bodies["down"]["config"]["oauth_store"] is False
        assert connect.await_args.kwargs["host"] == "db.example.test"
        assert connect.await_args.kwargs["password"] == "pa%41ss"
        assert probe.await_args.kwargs == {
            "key": "probe",
            "collection": "health",
        }

    async def test_health_reports_a_missing_store_schema(self, app, redis_up):
        conn = MagicMock(execute=AsyncMock(), close=AsyncMock())
        store = MagicMock(
            get=AsyncMock(side_effect=ValueError("Table does not exist"))
        )
        with (
            patch.object(settings, "pghost", "db.example.test"),
            patch.object(
                storage_mod.asyncpg,
                "connect",
                new=AsyncMock(return_value=conn),
            ),
            patch.object(storage_mod, "get_oauth_store", return_value=store),
        ):
            body = await self.get_health(app)

        assert body["status"] == "healthy"
        assert body["services"] == {
            "mcp": True,
            "redis": True,
            "postgres": True,
        }
        assert body["config"]["oauth_store"] is False

    async def test_health_reports_whether_the_oauth_client_is_configured(
        self, app
    ):
        bodies = {}
        for label, client_id in (
            ("set", "7djcaiT8" + "x" * 32),
            ("unset", None),
        ):
            with (
                patch.object(settings, "oauth_client_id", client_id),
                patch.object(settings, "oauth_client_secret", "s3cret"),
            ):
                bodies[label] = await self.get_health(app)

        assert bodies["set"]["config"] == {"oauth_client": True}
        assert bodies["unset"]["config"] == {"oauth_client": False}
        assert bodies["unset"]["status"] == "healthy"


async def test_dict_results_are_compact_json():
    class FakeTool(MCPTool):
        name: str = "fake"
        annotations: ToolAnnotations = ToolAnnotations(title="Fake")

        def get_input_schema(self) -> dict:
            return {"type": "object", "properties": {}}

        async def call(self, arguments):
            return {
                "case_name": "Müller v. Oregon",
                "date_filed": date(1908, 2, 24),
                "ids": [1, 2],
            }

    result = await FakeTool().run({})
    assert result.content[0].text == (
        '{"case_name":"Müller v. Oregon","date_filed":"1908-02-24",'
        '"ids":[1,2]}'
    )


async def test_lone_surrogates_are_escaped():
    text = dump_result(
        {"text": "a\ud800b", "name": "Müller", "date": date(1908, 2, 24)}
    )
    assert text == (
        '{"text":"a\\ud800b","name":"M\\u00fcller","date":"1908-02-24"}'
    )
    text.encode("utf-8")


def test_instructions_fit_within_client_limits():
    # Claude Code truncates server instructions at 4,096 characters.
    assert len(GLOBAL_INSTRUCTIONS) <= 4000

"""The ``User-Agent`` the server sends to CourtListener and the wiki."""

from unittest.mock import patch

import httpx
import pytest
from courtlistener.settings import get_user_agent
from fastmcp.server.auth.auth import AccessToken
from key_value.aio.stores.memory import MemoryStore

from courtlistener_mcp.auth.proxy import CourtListenerOAuthProxy
from courtlistener_mcp.auth.verifiers import (
    ApiTokenVerifier,
    OAuthTokenVerifier,
)
from courtlistener_mcp.lib import wiki
from courtlistener_mcp.lib.user_agent import (
    mcp_user_agent,
    package_version,
    user_agent_header,
)
from courtlistener_mcp.settings import settings
from courtlistener_mcp.tokens import TokenKind
from courtlistener_mcp.tools.search import SearchTool


@pytest.fixture(autouse=True)
def build(monkeypatch):
    monkeypatch.setattr(settings, "git_sha", "abc123")
    monkeypatch.setattr(settings, "mcp_base_url", "https://mcp.example.com")


def access_token(kind):
    return AccessToken(
        token="cl-token",
        client_id="c",
        scopes=["api"],
        claims={"token_kind": kind},
    )


def capture_requests(monkeypatch, seen):
    real = httpx.AsyncClient

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )


class TestMcpUserAgent:
    def test_http_names_the_server_url(self):
        assert mcp_user_agent() == (
            "courtlistener-mcp/abc123 "
            "(MCP Server; +https://mcp.example.com; Free Law Project)"
        )

    def test_stdio_says_stdio(self):
        assert mcp_user_agent(stdio=True) == (
            "courtlistener-mcp/abc123 (MCP Server; stdio; Free Law Project)"
        )

    def test_without_a_build_sha_it_names_the_package_version(
        self, monkeypatch
    ):
        monkeypatch.setattr(settings, "git_sha", "unknown")
        assert mcp_user_agent(stdio=True) == (
            f"courtlistener-mcp/{package_version()} "
            "(MCP Server; stdio; Free Law Project)"
        )
        assert package_version() != "unknown"

    def test_trailing_slash_is_dropped_from_the_url(self, monkeypatch):
        monkeypatch.setattr(
            settings, "mcp_base_url", "https://mcp.example.com/"
        )
        assert "+https://mcp.example.com;" in mcp_user_agent()

    def test_header_keeps_the_sdk_token(self):
        assert user_agent_header() == {
            "User-Agent": get_user_agent(mcp_user_agent())
        }


class TestGetClient:
    @pytest.mark.parametrize("kind", [TokenKind.OAUTH, TokenKind.API])
    def test_http_clients_carry_the_server_token(self, kind):
        with patch(
            "courtlistener_mcp.tools.base.get_access_token",
            return_value=access_token(kind),
        ):
            client = SearchTool().get_client()
        assert client.client.headers["User-Agent"] == get_user_agent(
            mcp_user_agent()
        )

    def test_stdio_client_says_stdio(self, monkeypatch):
        monkeypatch.setenv("COURTLISTENER_API_TOKEN", "env-token")
        with patch(
            "courtlistener_mcp.tools.base.get_access_token", return_value=None
        ):
            client = SearchTool().get_client()
        assert client.client.headers["User-Agent"] == get_user_agent(
            mcp_user_agent(stdio=True)
        )


@pytest.mark.asyncio
async def test_api_token_verification_sends_it(monkeypatch):
    seen = []
    capture_requests(monkeypatch, seen)
    await ApiTokenVerifier().check("tok")
    assert seen[0].headers["User-Agent"] == get_user_agent(mcp_user_agent())


@pytest.mark.asyncio
async def test_introspection_sends_it(monkeypatch):
    seen = []
    capture_requests(monkeypatch, seen)
    monkeypatch.setattr(settings, "oauth_client_id", "id")
    monkeypatch.setattr(settings, "oauth_client_secret", "secret")
    await OAuthTokenVerifier().check("tok")
    assert seen[0].headers["User-Agent"] == get_user_agent(mcp_user_agent())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "stdio"), [(access_token(TokenKind.OAUTH), False), (None, True)]
)
async def test_wiki_requests_send_it(monkeypatch, token, stdio):
    seen = []
    capture_requests(monkeypatch, seen)
    monkeypatch.setattr(wiki, "get_access_token", lambda: token)
    await wiki.wiki_get("pages/x")
    assert seen[0].headers["User-Agent"] == get_user_agent(
        mcp_user_agent(stdio=stdio)
    )


@pytest.mark.asyncio
async def test_oauth_proxy_token_calls_send_it():
    proxy = CourtListenerOAuthProxy(
        upstream_authorization_endpoint="https://example.test/o/authorize/",
        upstream_token_endpoint="https://example.test/o/token/",
        upstream_client_id="mcp-client",
        upstream_client_secret="mcp-secret",
        valid_scopes=["openid", "api"],
        base_url=settings.mcp_base_url,
        client_storage=MemoryStore(),
        jwt_signing_key="test-signing-key",
    )
    client = proxy._create_upstream_oauth_client()
    try:
        assert client._client.headers["User-Agent"] == get_user_agent(
            mcp_user_agent()
        )
    finally:
        await client.aclose()

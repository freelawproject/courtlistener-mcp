"""Duplicate refreshes get the tokens their twin was issued."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastmcp.server.auth.oauth_proxy.models import (
    JTIMapping,
    RefreshTokenMetadata,
    UpstreamTokenSet,
    _hash_token,
)
from key_value.aio.stores.memory import MemoryStore
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import LockNotOwnedError
from starlette.applications import Starlette
from starlette.routing import Route

from courtlistener_mcp.auth import proxy as proxy_module
from courtlistener_mcp.auth.proxy import (
    UPSTREAM_TIMEOUT_SECONDS,
    CourtListenerOAuthProxy,
    RetryRefreshPending,
)
from courtlistener_mcp.auth.refresh import (
    REFRESH_LOCK_SECONDS,
    REFRESH_WAIT_SECONDS,
    RefreshPending,
    seal,
    unseal,
)
from courtlistener_mcp.session import InMemorySession, LockState
from courtlistener_mcp.settings import settings
from tests.helpers import redis_session

CLIENT_ID = "https://claude.ai/oauth/mcp-oauth-client-metadata"
SCOPES = ["openid", "api"]

pytestmark = pytest.mark.usefixtures("memory_session")


def client(client_id: str = CLIENT_ID) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl("https://claude.ai/api/mcp/auth_callback")],
    )


def upstream(*responses) -> AsyncMock:
    """CourtListener's token endpoint, answering with *responses* in turn."""

    async def answer(**kwargs):
        await asyncio.sleep(0.05)
        response = responses[min(answer.calls, len(responses) - 1)]
        answer.calls += 1
        if isinstance(response, Exception):
            raise response
        return response

    answer.calls = 0
    return AsyncMock(side_effect=answer)


CL_TOKENS = {
    "access_token": "cl-access-2",
    "refresh_token": "cl-refresh-2",
    "expires_in": 3600,
    "token_type": "Bearer",
}


async def signed_in(refresh: AsyncMock) -> tuple[CourtListenerOAuthProxy, str]:
    """A proxy holding one grant, and the client's refresh token for it."""
    proxy = CourtListenerOAuthProxy(
        upstream_authorization_endpoint="https://example.test/o/authorize/",
        upstream_token_endpoint="https://example.test/o/token/",
        upstream_client_id="mcp-client",
        upstream_client_secret="mcp-secret",
        valid_scopes=SCOPES,
        base_url=settings.mcp_base_url,
        client_storage=MemoryStore(),
        jwt_signing_key="test-signing-key",
    )
    proxy.set_mcp_path("/mcp")
    now = time.time()
    await proxy._upstream_token_store.put(
        key="grant-1",
        value=UpstreamTokenSet(
            upstream_token_id="grant-1",
            access_token="cl-access-1",
            refresh_token="cl-refresh-1",
            refresh_token_expires_at=None,
            expires_at=now + 3600,
            token_type="Bearer",
            scope=" ".join(SCOPES),
            client_id=CLIENT_ID,
            created_at=now,
        ),
    )
    token = proxy.jwt_issuer.issue_refresh_token(
        client_id=CLIENT_ID, scopes=SCOPES, jti="jti-1", expires_in=86400
    )
    await proxy._jti_mapping_store.put(
        key="jti-1",
        value=JTIMapping(
            jti="jti-1", upstream_token_id="grant-1", created_at=now
        ),
    )
    await proxy._refresh_token_store.put(
        key=_hash_token(token),
        value=RefreshTokenMetadata(
            client_id=CLIENT_ID,
            scopes=SCOPES,
            expires_at=int(now) + 86400,
            created_at=now,
        ),
    )

    @asynccontextmanager
    async def oauth_client():
        yield MagicMock(refresh_token=refresh)

    proxy._upstream_oauth_client = oauth_client
    return proxy, token


async def refresh(proxy, token, who=None, scopes=None) -> OAuthToken | None:
    """What the SDK's token handler does with a refresh request."""
    who = who or client()
    loaded = await proxy.load_refresh_token(who, token)
    if loaded is None:
        return None
    return await proxy.exchange_refresh_token(
        who, loaded, scopes or loaded.scopes
    )


async def grant_alive(proxy) -> bool:
    return await proxy._upstream_token_store.get(key="grant-1") is not None


class TestDuplicateRefresh:
    async def test_concurrent_duplicates_refresh_upstream_once(self):
        cl = upstream(CL_TOKENS)
        proxy, token = await signed_in(cl)

        first, second = await asyncio.gather(
            refresh(proxy, token), refresh(proxy, token)
        )

        assert cl.await_count == 1
        assert first is not None and first == second
        assert await grant_alive(proxy)

    async def test_a_late_duplicate_gets_the_same_tokens(self, caplog):
        cl = upstream(CL_TOKENS)
        proxy, token = await signed_in(cl)
        first = await refresh(proxy, token)

        with caplog.at_level("INFO", logger="courtlistener_mcp.auth.proxy"):
            second = await refresh(proxy, token)

        assert cl.await_count == 1
        assert second == first
        assert await grant_alive(proxy)
        assert f"client={CLIENT_ID}" in caplog.text
        assert "Answered a duplicate refresh" in caplog.text

    async def test_the_new_refresh_token_still_works(self):
        cl = upstream(
            CL_TOKENS, {**CL_TOKENS, "refresh_token": "cl-refresh-3"}
        )
        proxy, token = await signed_in(cl)
        first = await refresh(proxy, token)
        await refresh(proxy, token)

        assert first is not None and first.refresh_token is not None
        third = await refresh(proxy, first.refresh_token)

        assert third is not None and third != first
        assert cl.await_count == 2

    async def test_another_client_gets_nothing(self):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        await refresh(proxy, token)

        assert (
            await refresh(proxy, token, client("https://other.test/")) is None
        )

    async def test_a_replay_after_the_window_still_ends_the_grant(self):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        await refresh(proxy, token)
        key = _hash_token(token)
        await proxy._refresh_replay_store.delete(key=key)
        rotated = await proxy._rotated_refresh_store.get(key=key)
        assert rotated is not None
        await proxy._rotated_refresh_store.put(
            key=key,
            value=rotated.model_copy(update={"rotated_at": time.time() - 120}),
        )
        proxy._revoke_upstream = AsyncMock()

        assert await refresh(proxy, token) is None
        assert not await grant_alive(proxy)
        proxy._revoke_upstream.assert_awaited_once()

    async def test_a_failed_refresh_asks_the_duplicate_to_retry(self):
        cl = upstream(TimeoutError("slow"), CL_TOKENS)
        proxy, token = await signed_in(cl)

        first, second = await asyncio.gather(
            refresh(proxy, token),
            refresh(proxy, token),
            return_exceptions=True,
        )

        assert isinstance(first, TimeoutError)
        assert isinstance(second, RefreshPending)
        assert cl.await_count == 1
        assert isinstance(await refresh(proxy, token), OAuthToken)
        assert cl.await_count == 2

    async def test_a_duplicate_just_after_the_rotation_gets_the_same_tokens(
        self,
    ):
        cl = upstream(CL_TOKENS)
        proxy, token = await signed_in(cl)
        rotated = asyncio.Event()
        put = proxy._refresh_replay_store.put

        async def slow_put(**kwargs):
            rotated.set()
            await asyncio.sleep(0.05)
            await put(**kwargs)

        proxy._refresh_replay_store.put = slow_put

        async def duplicate():
            await rotated.wait()
            return await refresh(proxy, token)

        first, second = await asyncio.gather(
            refresh(proxy, token), duplicate()
        )

        assert first is not None and second == first
        assert cl.await_count == 1

    async def test_a_rejected_refresh_reaches_the_client_as_invalid_grant(
        self,
    ):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        await proxy._upstream_token_store.delete(key="grant-1")

        with pytest.raises(TokenError) as raised:
            await refresh(proxy, token)

        assert raised.value.error == "invalid_grant"

    async def test_a_duplicate_that_waits_too_long_asks_to_retry(
        self, memory_session, monkeypatch
    ):
        cl = upstream(CL_TOKENS)
        proxy, token = await signed_in(cl)
        monkeypatch.setattr(proxy_module, "REFRESH_WAIT_SECONDS", 0.01)

        async with memory_session.lock(f"refresh:{_hash_token(token)}", 60, 1):
            with pytest.raises(RefreshPending):
                await refresh(proxy, token)

        assert cl.await_count == 0

    async def test_without_the_lock_store_the_refresh_goes_ahead(
        self, monkeypatch
    ):
        @asynccontextmanager
        async def unavailable(*args):
            yield LockState.UNAVAILABLE

        cl = upstream(CL_TOKENS)
        proxy, token = await signed_in(cl)
        monkeypatch.setattr(
            proxy_module,
            "get_session",
            lambda: MagicMock(lock=unavailable),
        )

        assert isinstance(await refresh(proxy, token), OAuthToken)
        assert cl.await_count == 1

    async def test_a_failed_replay_write_still_returns_the_tokens(
        self, caplog
    ):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        proxy._refresh_replay_store.put = AsyncMock(
            side_effect=RuntimeError("store down")
        )

        issued = await refresh(proxy, token)

        assert issued is not None
        assert issued.access_token
        assert "Could not store the replay" in caplog.text

    async def test_a_replay_counts_down_the_lifetime(self, monkeypatch):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        first = await refresh(proxy, token)
        assert first is not None and first.expires_in is not None

        later = time.time() + 30
        monkeypatch.setattr(
            "courtlistener_mcp.auth.refresh.time.time", lambda: later
        )
        second = await refresh(proxy, token)

        assert second is not None and second.expires_in is not None
        assert (
            first.expires_in - 31 <= second.expires_in <= first.expires_in - 29
        )
        assert second.access_token == first.access_token

    async def test_a_replay_with_other_scopes_is_refused(self):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        await refresh(proxy, token)

        with pytest.raises(TokenError) as raised:
            await refresh(proxy, token, scopes=["api"])

        assert raised.value.error == "invalid_scope"

    async def test_a_replay_ignores_scope_order(self):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        first = await refresh(proxy, token)

        assert await refresh(proxy, token, scopes=SCOPES[::-1]) == first


class TestTimings:
    async def test_the_upstream_client_waits_for_a_slow_courtlistener(self):
        proxy, _ = await signed_in(upstream(CL_TOKENS))
        client = proxy._create_upstream_oauth_client()
        try:
            assert client._client.timeout.read == UPSTREAM_TIMEOUT_SECONDS
        finally:
            await client.aclose()

    def test_a_duplicate_outlasts_an_upstream_refresh(self):
        load_balancer_idle_timeout = 60
        assert (
            UPSTREAM_TIMEOUT_SECONDS
            < REFRESH_WAIT_SECONDS
            < load_balancer_idle_timeout
            < REFRESH_LOCK_SECONDS
        )


class TestRetryResponse:
    async def test_the_token_route_answers_a_pending_refresh_with_503(self):
        async def pending(scope, receive, send):
            raise RefreshPending("a refresh with this token is in flight")

        app = Starlette(routes=[Route("/token", RetryRefreshPending(pending))])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            response = await http.post("/token")

        assert response.status_code == 503
        assert response.headers["Retry-After"] == "1"
        assert response.json()["error"] == "temporarily_unavailable"

    async def test_the_proxy_wraps_its_token_route(self):
        proxy, _ = await signed_in(upstream(CL_TOKENS))
        (token_route,) = [
            route
            for route in proxy.get_routes("/mcp")
            if isinstance(route, Route) and route.path == "/token"
        ]

        assert isinstance(token_route.app.app, RetryRefreshPending)


class TestSealedReplay:
    def test_only_the_old_refresh_token_opens_it(self):
        issued = OAuthToken(
            access_token="new-access", refresh_token="new-refresh"
        )
        replay = seal("old-token", CLIENT_ID, SCOPES, issued)

        assert "new-access" not in replay.model_dump_json()
        assert unseal("old-token", replay) == issued
        assert unseal("someone-else", replay) is None

    async def test_the_store_never_holds_the_tokens_in_the_clear(self):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        issued = await refresh(proxy, token)
        assert issued is not None

        stored = await proxy._client_storage.get(
            key=_hash_token(token), collection="mcp-refresh-replays"
        )

        assert stored is not None
        assert issued.access_token not in str(stored)
        assert str(issued.refresh_token) not in str(stored)


class TestSessionLock:
    async def test_in_memory_lock_serializes_holders(self):
        session = InMemorySession()
        order = []

        async def hold(name):
            async with session.lock("x", 60, 5) as state:
                order.append((name, state))
                await asyncio.sleep(0.02)
                order.append((name, "out"))

        await asyncio.gather(hold("a"), hold("b"))

        assert order in (
            [("a", LockState.FREE), ("a", "out")]
            + [("b", LockState.WAITED), ("b", "out")],
            [("b", LockState.FREE), ("b", "out")]
            + [("a", LockState.WAITED), ("a", "out")],
        )
        assert session._locks == {}

    async def test_in_memory_lock_gives_up_after_waiting(self):
        session = InMemorySession()
        async with (
            session.lock("x", 60, 5),
            session.lock("x", 60, 0.01) as state,
        ):
            assert state is LockState.BUSY

    @pytest.mark.parametrize(
        ("results", "state", "released"),
        [
            ([True], LockState.FREE, True),
            ([False, True], LockState.WAITED, True),
            ([False, False], LockState.BUSY, False),
        ],
    )
    async def test_redis_lock(self, results, state, released):
        lock = MagicMock(
            acquire=AsyncMock(side_effect=results), release=AsyncMock()
        )
        session = redis_session(lock=MagicMock(return_value=lock))

        async with session.lock("x", 60, 45) as got:
            assert got is state

        session.client.lock.assert_called_once_with("mcp:lock:x", timeout=60)
        assert lock.acquire.await_args_list[0].kwargs == {"blocking": False}
        if len(results) > 1:
            assert lock.acquire.await_args_list[1].kwargs == {
                "blocking_timeout": 45
            }
        assert lock.release.await_count == (1 if released else 0)

    async def test_redis_down_proceeds_without_the_lock(self):
        lock = MagicMock(
            acquire=AsyncMock(side_effect=RedisConnectionError("down")),
            release=AsyncMock(),
        )
        session = redis_session(lock=MagicMock(return_value=lock))

        async with session.lock("x", 60, 45) as state:
            assert state is LockState.UNAVAILABLE

        lock.release.assert_not_awaited()

    async def test_an_expired_lock_is_not_an_error(self):
        lock = MagicMock(
            acquire=AsyncMock(return_value=True),
            release=AsyncMock(side_effect=LockNotOwnedError("expired")),
        )
        session = redis_session(lock=MagicMock(return_value=lock))

        async with session.lock("x", 60, 45) as state:
            assert state is LockState.FREE

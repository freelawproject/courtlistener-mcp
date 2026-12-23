"""Duplicate refreshes get the tokens their twin was issued."""

from __future__ import annotations

import asyncio
import socket
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import httpx
import key_value.aio._utils.managed_entry as managed_entry
import pytest
import uvicorn
from fastmcp.server.auth.oauth_proxy.models import (
    JTIMapping,
    RefreshTokenMetadata,
    UpstreamTokenSet,
    _hash_token,
)
from key_value.aio.stores.memory import MemoryStore
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from prometheus_client import REGISTRY
from pydantic import AnyUrl
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import LockNotOwnedError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from courtlistener_mcp.auth import proxy as proxy_module
from courtlistener_mcp.auth.proxy import (
    UPSTREAM_CONNECT_TIMEOUT_SECONDS,
    UPSTREAM_TIMEOUT_SECONDS,
    CourtListenerOAuthProxy,
    MarkRequest,
    RetryRefreshPending,
    _revoking,
)
from courtlistener_mcp.auth.refresh import (
    REFRESH_LOCK_SECONDS,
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


async def signed_in(
    refresh: AsyncMock, **options
) -> tuple[CourtListenerOAuthProxy, str]:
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
        **options,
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


async def age_rotation(proxy, token: str, seconds: float) -> None:
    """Make *token*'s rotation look *seconds* old."""
    key = _hash_token(token)
    rotated = await proxy._rotated_refresh_store.get(key=key)
    assert rotated is not None
    await proxy._rotated_refresh_store.put(
        key=key,
        value=rotated.model_copy(
            update={"rotated_at": rotated.rotated_at - seconds}
        ),
    )


OUTCOMES = ("concurrent", "replayed", "refused")


@pytest.fixture
def reuses() -> ReuseCounter:
    return ReuseCounter()


class ReuseCounter:
    """Counts and seconds of ``mcp_refresh_token_reuse_seconds`` observed
    since the test started, by outcome."""

    def __init__(self) -> None:
        self.start = {o: self._read(o) for o in OUTCOMES}

    @staticmethod
    def _read(outcome: str) -> tuple[float, float]:
        def sample(suffix: str) -> float:
            value = REGISTRY.get_sample_value(
                f"mcp_refresh_token_reuse_seconds_{suffix}",
                {"outcome": outcome},
            )
            return value or 0.0

        return sample("count"), sample("sum")

    def counts(self) -> dict[str, int]:
        return {
            o: int(n)
            for o in OUTCOMES
            if (n := self._read(o)[0] - self.start[o][0])
        }

    def seconds(self, outcome: str) -> float:
        return self._read(outcome)[1] - self.start[outcome][1]


async def revoke(proxy, token, who=None) -> None:
    """What the SDK's revocation handler does with a refresh token, inside
    the ``/revoke`` route."""
    who = who or client()
    reset = _revoking.set(True)
    try:
        loaded = await proxy.load_refresh_token(who, token)
        if loaded is not None and loaded.client_id == who.client_id:
            await proxy.revoke_token(loaded)
    finally:
        _revoking.reset(reset)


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

    async def test_a_reuse_after_the_window_is_refused_but_the_grant_lives(
        self, reuses
    ):
        cl = upstream(
            CL_TOKENS, {**CL_TOKENS, "refresh_token": "cl-refresh-3"}
        )
        proxy, token = await signed_in(cl)
        first = await refresh(proxy, token)
        await proxy._refresh_replay_store.delete(key=_hash_token(token))
        await age_rotation(proxy, token, 900)
        proxy._revoke_upstream = AsyncMock()

        assert await refresh(proxy, token) is None
        assert await grant_alive(proxy)
        proxy._revoke_upstream.assert_not_awaited()
        assert first is not None and first.refresh_token is not None
        assert isinstance(
            await refresh(proxy, first.refresh_token), OAuthToken
        )
        assert reuses.counts() == {"refused": 1}
        assert 900 <= reuses.seconds("refused") < 910

    @pytest.mark.parametrize("age", [90, 290])
    async def test_a_duplicate_within_five_minutes_is_replayed(
        self, monkeypatch, age
    ):
        cl = upstream(CL_TOKENS)
        proxy, token = await signed_in(cl)
        first = await refresh(proxy, token)
        await age_rotation(proxy, token, age)
        real_now = managed_entry.now
        monkeypatch.setattr(
            managed_entry, "now", lambda: real_now() + timedelta(seconds=age)
        )

        second = await refresh(proxy, token)

        assert first is not None and second is not None
        assert second.access_token == first.access_token
        assert cl.await_count == 1
        assert await grant_alive(proxy)

    async def test_a_duplicate_after_five_minutes_is_refused(
        self, monkeypatch, reuses
    ):
        cl = upstream(CL_TOKENS)
        proxy, token = await signed_in(cl)
        first = await refresh(proxy, token)
        await age_rotation(proxy, token, 310)
        real_now = managed_entry.now
        monkeypatch.setattr(
            managed_entry, "now", lambda: real_now() + timedelta(seconds=310)
        )

        assert await refresh(proxy, token) is None
        assert reuses.counts() == {"refused": 1}
        assert cl.await_count == 1
        assert await grant_alive(proxy)
        assert first is not None and first.refresh_token is not None
        assert isinstance(
            await refresh(proxy, first.refresh_token), OAuthToken
        )

    async def test_a_late_duplicate_counts_as_replayed(self, reuses):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        await refresh(proxy, token)
        key = _hash_token(token)
        replay = await proxy._refresh_replay_store.get(key=key)
        assert replay is not None
        await proxy._refresh_replay_store.put(
            key=key,
            value=replay.model_copy(
                update={"issued_at": replay.issued_at - 90}
            ),
        )

        await refresh(proxy, token)

        assert reuses.counts() == {"replayed": 1}
        assert 90 <= reuses.seconds("replayed") < 100

    async def test_a_concurrent_duplicate_counts_as_concurrent(self, reuses):
        proxy, token = await signed_in(upstream(CL_TOKENS))

        await asyncio.gather(refresh(proxy, token), refresh(proxy, token))

        assert reuses.counts() == {"concurrent": 1}

    async def test_tokens_that_were_never_rotated_are_not_counted(
        self, reuses
    ):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        await refresh(proxy, token)
        await proxy._refresh_replay_store.delete(key=_hash_token(token))

        assert await refresh(proxy, "not-a-token") is None
        assert (
            await refresh(proxy, token, client("https://other.test/")) is None
        )
        assert reuses.counts() == {}

    async def test_an_unreadable_rotation_record_is_still_a_refusal(self):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        await refresh(proxy, token)
        await proxy._refresh_replay_store.delete(key=_hash_token(token))
        proxy._rotated_refresh_store.get = AsyncMock(
            side_effect=ConnectionError("store down")
        )

        assert await refresh(proxy, token) is None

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


class TestRevocation:
    @pytest.mark.parametrize("replay_kept", [True, False])
    async def test_revoking_a_rotated_refresh_token_ends_its_grant(
        self, reuses, replay_kept
    ):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        first = await refresh(proxy, token)
        if not replay_kept:
            await proxy._refresh_replay_store.delete(key=_hash_token(token))
            await age_rotation(proxy, token, 900)
        proxy._revoke_upstream = AsyncMock()

        await revoke(proxy, token)

        assert reuses.counts() == {}
        assert not await grant_alive(proxy)
        proxy._revoke_upstream.assert_awaited_once_with("cl-refresh-2")
        assert await refresh(proxy, token) is None
        assert first is not None and first.refresh_token is not None
        with pytest.raises(TokenError):
            await refresh(proxy, first.refresh_token)

    async def test_revoking_the_live_refresh_token_still_ends_its_grant(self):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        proxy._revoke_upstream = AsyncMock()

        await revoke(proxy, token)

        assert not await grant_alive(proxy)
        proxy._revoke_upstream.assert_awaited_once_with("cl-refresh-1")

    async def test_another_client_cannot_revoke_a_rotated_token(self):
        proxy, token = await signed_in(upstream(CL_TOKENS))
        await refresh(proxy, token)
        await proxy._refresh_replay_store.delete(key=_hash_token(token))

        await revoke(proxy, token, client("https://other.test/"))

        assert await grant_alive(proxy)

    async def test_the_proxy_marks_its_revocation_route(self):
        proxy, _ = await signed_in(
            upstream(CL_TOKENS),
            upstream_revocation_endpoint="https://example.test/o/revoke_token/",
        )
        (revoke_route,) = [
            route
            for route in proxy.get_routes("/mcp")
            if isinstance(route, Route) and route.path == "/revoke"
        ]

        assert isinstance(revoke_route.app, MarkRequest)

    @pytest.mark.parametrize("hint", [None, "refresh_token", "access_token"])
    async def test_a_revocation_request_ends_a_rotated_tokens_grant(
        self, reuses, hint
    ):
        proxy, token = await signed_in(
            upstream(CL_TOKENS),
            upstream_revocation_endpoint="https://example.test/o/revoke_token/",
        )
        await proxy.register_client(
            client().model_copy(
                update={
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                }
            )
        )
        await refresh(proxy, token)
        await proxy._refresh_replay_store.delete(key=_hash_token(token))
        await age_rotation(proxy, token, 900)
        proxy._revoke_upstream = AsyncMock()
        form = {"token": token, "client_id": CLIENT_ID, "client_secret": ""}
        if hint:
            form["token_type_hint"] = hint
        app = Starlette(routes=proxy.get_routes("/mcp"))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=settings.mcp_base_url,
        ) as http:
            response = await http.post("/revoke", data=form)

        assert response.status_code == 200
        assert not await grant_alive(proxy)
        proxy._revoke_upstream.assert_awaited_once_with("cl-refresh-2")
        assert reuses.counts() == {}
        assert _revoking.get() is False

    async def test_the_mark_lasts_only_for_the_request(self):
        seen = []

        async def endpoint(scope, receive, send):
            seen.append(_revoking.get())
            await JSONResponse({})(scope, receive, send)

        app = Starlette(
            routes=[Route("/revoke", MarkRequest(endpoint, _revoking))]
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            await http.post("/revoke")

        assert seen == [True]
        assert _revoking.get() is False


class TestTimings:
    async def test_the_upstream_client_waits_for_a_slow_courtlistener(self):
        proxy, _ = await signed_in(upstream(CL_TOKENS))
        client = proxy._create_upstream_oauth_client()
        try:
            assert client._client.timeout.read == UPSTREAM_TIMEOUT_SECONDS
            assert (
                client._client.timeout.connect
                == UPSTREAM_CONNECT_TIMEOUT_SECONDS
            )
        finally:
            await client.aclose()

    def test_the_lock_outlasts_an_upstream_refresh(self):
        # From any CourtListener endpoint; token refreshes peaked at 135 s.
        slowest_courtlistener_answer_seen = 214
        assert slowest_courtlistener_answer_seen < UPSTREAM_TIMEOUT_SECONDS
        assert (
            UPSTREAM_CONNECT_TIMEOUT_SECONDS + UPSTREAM_TIMEOUT_SECONDS
            < REFRESH_LOCK_SECONDS
        )

    async def test_a_refresh_finishes_after_its_client_hangs_up(self):
        """Under a real server, a client that gives up on a slow refresh
        still gets its tokens when it retries, without a second refresh."""

        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(**kwargs):
            started.set()
            await release.wait()
            return CL_TOKENS

        cl = AsyncMock(side_effect=slow)
        proxy, token = await signed_in(cl)
        await proxy.register_client(
            client().model_copy(
                update={
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                }
            )
        )
        app = Starlette(
            routes=proxy.get_routes("/mcp"),
            middleware=[
                *proxy.get_middleware(),
                Middleware(CORSMiddleware, allow_origins=["*"]),
            ],
        )
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="error", ws="none", lifespan="off")
        )
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        form = {
            "grant_type": "refresh_token",
            "refresh_token": token,
            "client_id": CLIENT_ID,
        }
        try:
            while not server.started and not serving.done():
                await asyncio.sleep(0.01)
            base_url = f"http://127.0.0.1:{port}"

            # The client hangs up while CourtListener is still answering.
            body = urlencode(form).encode()
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                b"POST /token HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/x-www-form-urlencoded\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
            )
            await writer.drain()
            await asyncio.wait_for(started.wait(), 5)
            writer.close()
            await writer.wait_closed()
            for _ in range(500):
                if not server.server_state.connections:
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("the server never saw the client hang up")

            # CourtListener answers; the refresh still stores its replay.
            release.set()
            key = _hash_token(token)
            for _ in range(500):
                if await proxy._refresh_replay_store.get(key=key):
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("the refresh stopped when its client hung up")

            async with httpx.AsyncClient(base_url=base_url) as http:
                retry = await http.post("/token", data=form, timeout=5)
        finally:
            release.set()
            server.should_exit = True
            await serving
            sock.close()

        assert retry.status_code == 200
        assert retry.json()["access_token"]
        assert cl.await_count == 1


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

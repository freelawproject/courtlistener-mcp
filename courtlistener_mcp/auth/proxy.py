"""The OAuth proxy that makes this server an authorization server in
front of CourtListener, and the auth gate that also admits CourtListener
API tokens."""

from __future__ import annotations

import logging
import re
import time
from contextvars import ContextVar
from typing import Any, cast

import httpx2
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.middleware import RequireAuthMiddleware
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import (
    ProxyDCRClient,
    RotatedRefreshToken,
    _hash_token,
)
from fastmcp.server.auth.oauth_proxy.upstream import AsyncOAuth2Client
from key_value.aio.adapters.pydantic import PydanticAdapter
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import (
    AuthenticatedUser,
    BearerAuthBackend,
)
from mcp.server.auth.middleware.bearer_auth import (
    RequireAuthMiddleware as SDKRequireAuthMiddleware,
)
from mcp.server.auth.provider import AccessToken as SDKAccessToken
from mcp.server.auth.provider import RefreshToken, TokenError
from mcp.server.auth.provider import TokenVerifier as TokenVerifierProtocol
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.applications import Starlette
from starlette.authentication import AuthCredentials
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from courtlistener_mcp.auth.refresh import (
    REFRESH_LOCK_SECONDS,
    REFRESH_REPLAY_SECONDS,
    REFRESH_WAIT_SECONDS,
    RefreshPending,
    RefreshReplay,
    seal,
    unseal,
)
from courtlistener_mcp.auth.verifiers import (
    ApiTokenVerifier,
    OAuthTokenVerifier,
)
from courtlistener_mcp.lib.user_agent import user_agent_header
from courtlistener_mcp.metrics import (
    auth_rejections_total,
    oauth_registrations_total,
    refresh_token_reuse_seconds,
)
from courtlistener_mcp.session import LockState, get_session
from courtlistener_mcp.tokens import UNKNOWN_CLIENT_ID, TokenKind

logger = logging.getLogger(__name__)

# The shape of a client id CourtListener issued when it was the authorization
# server. Clients still holding one are recognised on first use.
LEGACY_CLIENT_ID = re.compile(r"[A-Za-z0-9]{40}")

# How long to wait for CourtListener's token endpoint to answer: longer than
# CourtListener has been seen to take. Giving up early loses a refresh
# CourtListener goes on to complete, and with it the rotated refresh token.
# The slowest token refresh seen took 135 s and the slowest answer from any
# CourtListener endpoint 214 s; CourtListener's own 504s come back at about
# 180 to 190 s.
UPSTREAM_TIMEOUT_SECONDS = 240
# How long to wait for a connection to CourtListener. A refresh that never
# reached CourtListener can't have been completed there, so it fails fast and
# frees its lock for the client's retry.
UPSTREAM_CONNECT_TIMEOUT_SECONDS = 10

# When the refresh request being handled arrived, to tell a duplicate sent at
# the same time from one retried later.
_refresh_arrived_at: ContextVar[float | None] = ContextVar(
    "refresh_arrived_at", default=None
)

# Set while a /revoke request is handled (see MarkRevocation).
_revoking: ContextVar[bool] = ContextVar("revoking", default=False)


class CourtListenerOAuthProxy(OAuthProxy):
    """Authorization server for MCP clients that brokers CourtListener
    logins and also accepts CourtListener API tokens."""

    def __init__(self, **kwargs: Any) -> None:
        self.courtlistener_verifier = OAuthTokenVerifier()
        super().__init__(
            token_verifier=self.courtlistener_verifier,
            forward_resource=False,
            require_authorization_consent="external",
            **kwargs,
        )
        self._refresh_replay_store = PydanticAdapter[RefreshReplay](
            key_value=self._client_storage,
            pydantic_model=RefreshReplay,
            default_collection="mcp-refresh-replays",
        )

    def _create_upstream_oauth_client(self) -> AsyncOAuth2Client:
        """FastMCP's client for code exchange and refresh at CourtListener,
        sending the server's ``User-Agent`` and waiting
        ``UPSTREAM_TIMEOUT_SECONDS`` for answers."""
        client = super()._create_upstream_oauth_client()
        client._client.headers.update(user_agent_header())
        client._client.timeout = httpx2.Timeout(
            UPSTREAM_TIMEOUT_SECONDS, connect=UPSTREAM_CONNECT_TIMEOUT_SECONDS
        )
        return client

    async def load_access_token(self, token: str) -> AccessToken | None:
        """Tokens this server issued, plus, until CourtListener stops issuing
        to clients directly, CourtListener tokens presented as bearers."""
        if (access := await super().load_access_token(token)) is not None:
            return self.with_mcp_client(token, cast(AccessToken, access))
        if token_issuer(token) == "mcp":
            return None
        return await self.courtlistener_verifier.verify_token(token)

    def with_mcp_client(self, token: str, access: AccessToken) -> AccessToken:
        """Put the MCP client that holds *token* back on *access*.

        For a token it issued, the proxy returns the upstream verification,
        whose client is this server's own CourtListener application; the
        client the token was issued to is only in the JWT. If that can't
        be read, the client is ``UNKNOWN_CLIENT_ID``."""
        client_id = None
        try:
            client_id = self.jwt_issuer.verify_token(token).get("client_id")
        except Exception as exc:
            logger.warning("could not re-read an issued token: %s", exc)
        return access.model_copy(
            update={"client_id": str(client_id or UNKNOWN_CLIENT_ID)}
        )

    # Duplicate refreshes get the tokens their twin was issued, as proposed in
    # https://github.com/PrefectHQ/fastmcp/issues/4901, and a rotated refresh
    # token that comes back later is refused without ending its grant. On
    # every FastMCP upgrade, check whether FastMCP now does the first itself
    # (if so, remove load_refresh_token, exchange_refresh_token and
    # auth/refresh.py's replay), and that _end_grant_on_refresh_reuse is
    # still the hook that ends a grant on reuse.
    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        """A live refresh token, or one rotated in the last
        ``REFRESH_REPLAY_SECONDS``, whose tokens are replayed.

        At ``/revoke``, a rotated refresh token of this client is also
        loaded after that window, so that revoking it ends its grant."""
        _refresh_arrived_at.set(time.time())
        replay = await self._refresh_replay(client, refresh_token)
        if replay is None:
            loaded = await super().load_refresh_token(client, refresh_token)
            if loaded is not None:
                return loaded
            # A twin may have rotated it and not yet stored its tokens.
            async with get_session().lock(
                f"refresh:{_hash_token(refresh_token)}",
                REFRESH_LOCK_SECONDS,
                REFRESH_WAIT_SECONDS,
            ):
                replay = await self._refresh_replay(client, refresh_token)
            if replay is None:
                return await self._refused(client, refresh_token)
        return RefreshToken(
            token=refresh_token,
            client_id=replay.client_id,
            scopes=replay.scopes,
            expires_at=None,
        )

    async def _end_grant_on_refresh_reuse(
        self, client: OAuthClientInformationFull, token_hash: str
    ) -> None:
        """Leave the grant alone when a rotated refresh token comes back.

        FastMCP takes a reuse more than 60 seconds after the rotation as
        theft and ends the grant, which signs out a client that already
        holds the newer tokens whenever a stale copy of the old one turns up
        late. The old token is still refused (``load_refresh_token`` returns
        None), and refresh tokens still rotate."""

    async def _refused(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        """None for a refresh token past the replay window, counting it if
        this client's rotation left it; at ``/revoke``, that token itself."""
        rotated = await self._rotated(client.client_id, refresh_token)
        if rotated is None:
            return None
        if _revoking.get():
            return RefreshToken(
                token=refresh_token,
                client_id=rotated.client_id,
                scopes=[],
                expires_at=None,
            )
        seconds = time.time() - rotated.rotated_at
        logger.info(
            "Refused a rotated refresh token for client=%s (token_hash=%s), "
            "%.0f s after its rotation",
            client.client_id,
            _hash_token(refresh_token)[:8],
            seconds,
        )
        refresh_token_reuse_seconds.labels(outcome="refused").observe(seconds)
        return None

    async def _rotated(
        self, client_id: str | None, refresh_token: str
    ) -> RotatedRefreshToken | None:
        """FastMCP's record of *refresh_token*'s rotation, if this client's.

        A store error reads as no record, so it can't turn a refusal or a
        revocation into a server error."""
        try:
            rotated = await self._rotated_refresh_store.get(
                key=_hash_token(refresh_token)
            )
        except Exception:
            logger.exception("Could not read a refresh token's rotation")
            return None
        if rotated is None or rotated.client_id != client_id:
            return None
        return rotated

    async def revoke_token(self, token: SDKAccessToken | RefreshToken) -> None:
        """Revoking a rotated refresh token ends its grant, as revoking the
        live one does: upstream too, and its replay is dropped. FastMCP finds
        no grant for it, since rotation deleted its mapping."""
        if isinstance(token, RefreshToken) and (
            rotated := await self._rotated(token.client_id, token.token)
        ):
            await self._refresh_replay_store.delete(
                key=_hash_token(token.token)
            )
            upstream = await self._upstream_token_store.get(
                key=rotated.upstream_token_id
            )
            if upstream is not None and upstream.refresh_token:
                await self._revoke_upstream(upstream.refresh_token)
            await self._end_grant(rotated.upstream_token_id)
            logger.info(
                "Revoked a rotated refresh token for client=%s and ended its "
                "grant",
                token.client_id,
            )
            return
        await super().revoke_token(token)

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        """Refresh at most once per refresh token: a duplicate waits for the
        refresh in flight and gets the same tokens, or a retryable error if
        that refresh failed."""
        token = refresh_token.token
        if (
            issued := await self._replayed_tokens(client, token, scopes)
        ) is not None:
            return issued
        key = _hash_token(token)
        async with get_session().lock(
            f"refresh:{key}", REFRESH_LOCK_SECONDS, REFRESH_WAIT_SECONDS
        ) as state:
            if state is LockState.BUSY:
                raise RefreshPending("a refresh with this token is in flight")
            if (
                issued := await self._replayed_tokens(client, token, scopes)
            ) is not None:
                return issued
            if state is LockState.WAITED:
                raise RefreshPending("a refresh with this token just failed")
            issued = await super().exchange_refresh_token(
                client, refresh_token, scopes
            )
            try:
                await self._refresh_replay_store.put(
                    key=key,
                    value=seal(token, client.client_id, scopes, issued),
                    ttl=REFRESH_REPLAY_SECONDS,
                )
            except Exception:
                logger.exception(
                    "Could not store the replay for a refresh (token_hash=%s)",
                    key[:8],
                )
            return issued

    async def _refresh_replay(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshReplay | None:
        replay = await self._refresh_replay_store.get(
            key=_hash_token(refresh_token)
        )
        if replay is None or replay.client_id != client.client_id:
            return None
        return replay

    async def _replayed_tokens(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
        scopes: list[str],
    ) -> OAuthToken | None:
        replay = await self._refresh_replay(client, refresh_token)
        if replay is None:
            return None
        if set(scopes) != set(replay.scopes):
            raise TokenError(
                "invalid_scope", "Scopes differ from the original refresh"
            )
        logger.info(
            "Answered a duplicate refresh for client=%s (token_hash=%s) "
            "with the tokens already issued",
            client.client_id,
            _hash_token(refresh_token)[:8],
        )
        # A duplicate that arrived before its twin's tokens were issued was
        # sent at the same time, not retried late.
        arrived = _refresh_arrived_at.get() or time.time()
        if arrived < replay.issued_at:
            refresh_token_reuse_seconds.labels(outcome="concurrent").observe(0)
        else:
            refresh_token_reuse_seconds.labels(outcome="replayed").observe(
                arrived - replay.issued_at
            )
        return unseal(refresh_token, replay)

    def get_middleware(self) -> list:
        return [
            Middleware(
                AuthenticationMiddleware,
                backend=CourtListenerAuthBackend(self, ApiTokenVerifier()),
            ),
            Middleware(AuthContextMiddleware),
        ]

    async def register_client(
        self, client_info: OAuthClientInformationFull
    ) -> None:
        await super().register_client(client_info)
        oauth_registrations_total.labels(source="dcr").inc()

    def get_challenge_scopes(
        self, required_scopes: list[str] | None = None
    ) -> list[str]:
        """Advertise preferred scopes in the WWW-Authenticate challenge."""
        options = cast(
            ClientRegistrationOptions, self.client_registration_options
        )
        return list(cast("list[str]", options.valid_scopes))

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        """FastMCP 4 registers the OIDC discovery alias only through
        ``get_well_known_routes``, which ``http_app`` never calls; serve
        it here for clients that discover via OpenID Connect."""
        routes = super().get_routes(mcp_path)
        alias = [
            Route(
                "/.well-known/openid-configuration",
                endpoint=route.endpoint,
                methods=route.methods,
            )
            for route in routes
            if isinstance(route, Route)
            and route.path == "/.well-known/oauth-authorization-server"
        ]
        for route in routes:
            if isinstance(route, Route) and route.path == "/token":
                cors = cast(CORSMiddleware, route.app)
                cors.app = RetryRefreshPending(cors.app)
            if isinstance(route, Route) and route.path == "/revoke":
                route.app = MarkRevocation(route.app)
        return routes + alias

    async def get_client(
        self, client_id: str
    ) -> OAuthClientInformationFull | None:
        """Registered clients, plus clients registered with CourtListener
        before this server became the authorization server, which are
        registered here the first time they show up."""
        client = await super().get_client(client_id)
        if client is None:
            if not LEGACY_CLIENT_ID.fullmatch(client_id):
                return None
            await super().register_client(
                OAuthClientInformationFull(
                    client_id=client_id,
                    redirect_uris=[AnyUrl("http://localhost")],
                    grant_types=["authorization_code", "refresh_token"],
                    token_endpoint_auth_method="none",
                )
            )
            oauth_registrations_total.labels(source="legacy").inc()
            client = await super().get_client(client_id)
        if (
            client is not None
            and LEGACY_CLIENT_ID.fullmatch(client_id)
            and isinstance(client, ProxyDCRClient)
        ):
            # Registered on first use with a placeholder redirect URI; the
            # real one is known only to CourtListener, so accept what the
            # client presents, as DCR would have let it register anyway.
            client.allow_unregistered_redirect_uris = True
        return client


class RetryRefreshPending:
    """Answer ``RefreshPending`` with a 503 the client can retry."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        try:
            await self.app(scope, receive, send)
        except RefreshPending as exc:
            logger.info("Asked a duplicate refresh to retry: %s", exc)
            response = JSONResponse(
                {
                    "error": "temporarily_unavailable",
                    "error_description": str(exc),
                },
                status_code=503,
                headers={"Retry-After": "1", "Cache-Control": "no-store"},
            )
            await response(scope, receive, send)


class MarkRevocation:
    """Mark a ``/revoke`` request, so that the proxy loads a rotated refresh
    token presented to it and revoking that token ends its grant."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        reset = _revoking.set(True)
        try:
            await self.app(scope, receive, send)
        finally:
            _revoking.reset(reset)


class CourtListenerAuthBackend(BearerAuthBackend):
    """``Bearer`` is an MCP-issued token, checked by the proxy; ``Token``
    is a CourtListener API token, checked by *api_verifier*. The scheme
    is binding."""

    def __init__(
        self, proxy: TokenVerifierProtocol, api_verifier: ApiTokenVerifier
    ) -> None:
        super().__init__(proxy)
        self.api_verifier = api_verifier

    async def authenticate(self, conn: HTTPConnection):
        auth_header = next(
            (
                conn.headers.get(key)
                for key in conn.headers
                if key.lower() == "authorization"
            ),
            None,
        )
        if not auth_header:
            return None

        scheme, _, credential = auth_header.partition(" ")
        kind = TokenKind.from_scheme(scheme)
        if kind is TokenKind.OAUTH:
            result = await super().authenticate(conn)
            if result is None:
                auth_rejections_total.labels(
                    scheme=kind.scheme, issuer=token_issuer(credential)
                ).inc()
            return result
        if kind is not TokenKind.API or not (credential := credential.strip()):
            return None

        auth_info = await self.api_verifier.verify_token(credential)
        if auth_info and (
            not auth_info.expires_at
            or auth_info.expires_at >= int(time.time())
        ):
            return AuthCredentials(auth_info.scopes), AuthenticatedUser(
                auth_info
            )
        auth_rejections_total.labels(
            scheme=kind.scheme, issuer="courtlistener"
        ).inc()
        return None


class DualSchemeAuthGate:
    """Admit an authenticated user whatever scheme it arrived under.

    FastMCP's route gate 401s any request without a ``Bearer`` header
    before looking at the user the auth backend authenticated, which
    would lock out the ``Token`` scheme; skip the header check once the
    backend has authenticated, keeping the SDK's scope enforcement."""

    def __init__(self, gate: RequireAuthMiddleware) -> None:
        self.gate = gate

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] == "http" and isinstance(
            scope.get("user"), AuthenticatedUser
        ):
            await SDKRequireAuthMiddleware.__call__(
                self.gate, scope, receive, send
            )
            return
        await self.gate(scope, receive, send)


def admit_token_scheme(app: Starlette) -> None:
    """Wrap FastMCP's auth gates in *app* so the ``Token`` scheme passes."""
    for route in app.routes:
        if isinstance(route, Route) and isinstance(
            route.app, RequireAuthMiddleware
        ):
            route.app = DualSchemeAuthGate(route.app)


def token_issuer(credential: str) -> str:
    """``mcp`` for a token shaped like this server's JWTs, else ``courtlistener``."""
    return "mcp" if credential.strip().count(".") == 2 else "courtlistener"

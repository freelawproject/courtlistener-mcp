"""Per-user session state in Redis or memory: stored queries, citation
jobs, cached token checks and the shared document cache."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    contextmanager,
)
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from typing import Any, cast

import redis.asyncio as redis
from courtlistener.settings import get_api_token
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.dependencies import get_access_token
from redis.exceptions import LockError

from courtlistener_mcp.exceptions import SessionUnavailableError
from courtlistener_mcp.settings import (
    ACTIVE_USERS_TTL_SECONDS,
    DOCUMENT_TTL_SECONDS,
    REDIS_CONNECT_TIMEOUT_SECONDS,
    REDIS_SOCKET_TIMEOUT_SECONDS,
    SESSION_TTL_SECONDS,
    settings,
)
from courtlistener_mcp.tokens import TokenInfo, TokenKind

logger = logging.getLogger(__name__)

# How long a proposed wiki edit waits for the user to confirm it.
WIKI_EDIT_TTL_SECONDS = 30 * 60


class LockState(Enum):
    """How a ``Session.lock`` went."""

    FREE = "free"  # acquired at once
    WAITED = "waited"  # acquired after another holder let go
    BUSY = "busy"  # still held when the wait ran out
    UNAVAILABLE = "unavailable"  # the lock store couldn't be reached


class _ReleaseOnExit(AbstractAsyncContextManager[LockState]):
    """Releases the lock without throwing the body's exception into the
    generator, where contextlib would set its ``__traceback__``: frozen
    exceptions such as the MCP SDK's ``TokenError`` refuse that."""

    def __init__(self, held: AbstractAsyncContextManager[LockState]) -> None:
        self._held = held

    async def __aenter__(self) -> LockState:
        return await self._held.__aenter__()

    async def __aexit__(self, *exc_info: object) -> None:
        await self._held.__aexit__(None, None, None)


def json_default(obj):
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")


def hmac_hex(value: str) -> str:
    return hmac.new(
        settings.mcp_secret_bytes, value.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def token_info_key(token: str, kind: TokenKind) -> str:
    """Cache key for a verified credential."""
    return f"mcp:token_info:{kind}:{hmac_hex(token)}"


def document_key(document_type: str, document_id: int) -> str:
    """Cache key for a document's text and the field it came from."""
    return f"mcp:doc:v2:{document_type}:{document_id}"


def active_users_key(credential: str, day: date) -> str:
    """Key of the set of users active on *day* under *credential*."""
    return f"mcp:active:{credential}:{day.isoformat()}"


def active_users_keys(credential: str, days: int, today: date) -> list[str]:
    """Keys of the *days* days ending on *today*, newest first."""
    return [
        active_users_key(credential, today - timedelta(days=offset))
        for offset in range(days)
    ]


def utc_today() -> date:
    """The current UTC date, which activity is bucketed by."""
    return datetime.now(UTC).date()


def token_user_key(access_token: AccessToken) -> str:
    """A verified token's ``user_hash`` claim, else an HMAC of the token."""
    return access_token.claims.get("user_hash") or hmac_hex(access_token.token)


def user_key() -> str:
    """The per-user key prefix for the current request.

    HTTP mode: see ``token_user_key``. stdio mode: an HMAC of the env var
    credential.
    """
    access_token = get_access_token()
    if access_token is not None:
        return token_user_key(access_token)
    token = get_api_token()
    if not token:
        raise ValueError("No credential; cannot derive the user key.")
    return hmac_hex(token)


class Session:
    """Storage backend for MCP server state."""

    async def _get(self, key: str) -> str | None:
        raise NotImplementedError("_get must be implemented by subclass")

    async def _set(
        self, key: str, value: str, ttl_seconds: int, *, degrade: bool = True
    ) -> None:
        """Store *key*. A store outage is a silent no-op, as for a cache,
        unless *degrade* is false: then it raises
        ``SessionUnavailableError``."""
        raise NotImplementedError("_set must be implemented by subclass")

    async def _delete(self, key: str) -> None:
        raise NotImplementedError("_delete must be implemented by subclass")

    async def _pop(self, key: str, *, degrade: bool = True) -> str | None:
        """Get and delete *key* in one step, so two callers can't both
        get it. *degrade* is as for ``_set``."""
        raise NotImplementedError("_pop must be implemented by subclass")

    def lock(
        self, name: str, timeout: float, wait: float
    ) -> AbstractAsyncContextManager[LockState]:
        """Hold *name* for up to *timeout* seconds, waiting up to *wait*
        seconds for it. The lock is held only for ``FREE`` and ``WAITED``."""
        return _ReleaseOnExit(self._lock(name, timeout, wait))

    @asynccontextmanager
    async def _lock(
        self, name: str, timeout: float, wait: float
    ) -> AsyncGenerator[LockState]:
        raise NotImplementedError("_lock must be implemented by subclass")
        yield LockState.UNAVAILABLE

    async def _get_user_scoped(self, suffix: str) -> Any:
        raw = await self._get(f"mcp:{user_key()}:{suffix}")
        if raw is None:
            return None
        return json.loads(raw)

    async def _set_user_scoped(self, suffix: str, value: Any) -> None:
        await self._set(
            f"mcp:{user_key()}:{suffix}",
            json.dumps(value, default=json_default),
            SESSION_TTL_SECONDS,
        )

    async def get_query(self, query_id: str) -> dict | None:
        return await self._get_user_scoped(f"query:{query_id}")

    async def store_query(self, query_id: str, data: dict) -> None:
        await self._set_user_scoped(f"query:{query_id}", data)

    async def get_citation_analysis(self, job_id: str) -> dict | None:
        return await self._get_user_scoped(f"citation:{job_id}")

    async def store_citation_analysis(self, job_id: str, data: dict) -> None:
        await self._set_user_scoped(f"citation:{job_id}", data)

    async def get_document(
        self, document_type: str, document_id: int
    ) -> tuple[str, str] | None:
        """Return the cached ``(text, text_source)``, or None on a miss."""
        raw = await self._get(document_key(document_type, document_id))
        if raw is None:
            return None
        cached = json.loads(raw)
        return cached["text"], cached["text_source"]

    async def store_document(
        self, document_type: str, document_id: int, text: str, text_source: str
    ) -> None:
        # Not user-scoped so that fetched documents are shared across users.
        await self._set(
            document_key(document_type, document_id),
            json.dumps({"text": text, "text_source": text_source}),
            DOCUMENT_TTL_SECONDS,
        )

    async def store_wiki_edit(
        self,
        token: str,
        data: dict,
        ttl_seconds: int = WIKI_EDIT_TTL_SECONDS,
    ) -> None:
        """Keep a proposed wiki edit until the user confirms it. It can't
        be lost quietly, so a store outage raises
        ``SessionUnavailableError``."""
        await self._set(
            f"mcp:{user_key()}:wiki-edit:{token}",
            json.dumps(data, default=json_default),
            ttl_seconds,
            degrade=False,
        )

    async def pop_wiki_edit(self, token: str) -> dict | None:
        """The current user's proposed wiki edit *token*, removed so it can
        be applied only once; None if it expired or was already used. A
        store outage raises ``SessionUnavailableError``."""
        raw = await self._pop(
            f"mcp:{user_key()}:wiki-edit:{token}", degrade=False
        )
        return None if raw is None else json.loads(raw)

    async def get_token_info(
        self, token: str, kind: TokenKind
    ) -> TokenInfo | None:
        """Return the cached verification of *token* as a *kind* credential."""
        raw = await self._get(token_info_key(token, kind))
        if raw is None:
            return None
        return json.loads(raw)

    async def store_token_info(
        self,
        token: str,
        kind: TokenKind,
        info: TokenInfo,
        ttl_seconds: int | None = None,
    ) -> None:
        """Cache the verification of *token* for *ttl_seconds*."""
        if ttl_seconds is None:
            ttl_seconds = settings.token_cache_ttl_seconds
        await self._set(
            token_info_key(token, kind), json.dumps(info), ttl_seconds
        )

    async def invalidate_token(self, token: str, kind: TokenKind) -> None:
        """Drop a cached token verification."""
        try:
            await self._delete(token_info_key(token, kind))
        except Exception as exc:
            logger.warning("failed to invalidate token cache: %s", exc)

    async def mark_active(
        self, user_hash: str, credential: str, day: date
    ) -> bool:
        """Record *user_hash* as active on *day*; ``False`` if not stored."""
        raise NotImplementedError(
            "mark_active must be implemented by subclass"
        )

    async def active_users(
        self, credential: str, days: int, today: date
    ) -> int | None:
        """Distinct users active in the *days* days ending on *today*.

        ``None`` when the store is unavailable.
        """
        raise NotImplementedError(
            "active_users must be implemented by subclass"
        )


@contextmanager
def degrade_on_connection_error(
    op: str, degrade: bool = True
) -> Iterator[None]:
    """Treat redis connection errors and timeouts as cache misses. Unless
    *degrade*, raise them, and any other redis error, as
    ``SessionUnavailableError``."""
    try:
        yield
    except (redis.ConnectionError, redis.TimeoutError) as exc:
        if not degrade:
            raise SessionUnavailableError(f"redis {op} failed: {exc}") from exc
        logger.warning("redis %s failed; degrading to miss: %s", op, exc)
    except redis.RedisError as exc:
        # Other failures (READONLY in a failover, out of memory) are bugs
        # for a cache, but state that can't degrade reports them the same.
        if not degrade:
            raise SessionUnavailableError(f"redis {op} failed: {exc}") from exc
        raise


class RedisSession(Session):
    """Redis-backed session storage, shared across workers."""

    def __init__(self, url: str) -> None:
        self._url = url
        self._client: redis.Redis | None = None

    @property
    def client(self) -> redis.Redis:
        if self._client is None:
            self._client = redis.from_url(
                self._url,
                decode_responses=True,
                protocol=3,
                socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
                socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
            )
        return self._client

    async def _get(self, key: str) -> str | None:
        with degrade_on_connection_error("get"):
            return await self.client.get(key)
        return None

    async def _set(
        self, key: str, value: str, ttl_seconds: int, *, degrade: bool = True
    ) -> None:
        with degrade_on_connection_error("set", degrade):
            await self.client.set(key, value, ex=ttl_seconds)

    async def _delete(self, key: str) -> None:
        with degrade_on_connection_error("delete"):
            await self.client.delete(key)

    async def _pop(self, key: str, *, degrade: bool = True) -> str | None:
        # GET and DEL in one transaction (GETDEL needs Redis 6.2).
        with degrade_on_connection_error("pop", degrade):
            async with self.client.pipeline(transaction=True) as pipe:
                pipe.get(key)
                pipe.delete(key)
                value, _ = await pipe.execute()
            return value
        return None

    async def mark_active(
        self, user_hash: str, credential: str, day: date
    ) -> bool:
        key = active_users_key(credential, day)
        with degrade_on_connection_error("pfadd"):
            async with self.client.pipeline(transaction=True) as pipe:
                pipe.pfadd(key, user_hash)
                pipe.expire(key, ACTIVE_USERS_TTL_SECONDS)
                await pipe.execute()
            return True
        return False

    async def active_users(
        self, credential: str, days: int, today: date
    ) -> int | None:
        keys = active_users_keys(credential, days, today)
        with degrade_on_connection_error("pfcount"):
            return int(await self.client.pfcount(*keys))
        return None

    @asynccontextmanager
    async def _lock(
        self, name: str, timeout: float, wait: float
    ) -> AsyncGenerator[LockState]:
        lock = self.client.lock(f"mcp:lock:{name}", timeout=timeout)
        state = LockState.UNAVAILABLE
        with degrade_on_connection_error("lock"):
            if await lock.acquire(blocking=False):
                state = LockState.FREE
            elif await lock.acquire(blocking_timeout=wait):
                state = LockState.WAITED
            else:
                state = LockState.BUSY
        acquired = state in (LockState.FREE, LockState.WAITED)
        try:
            yield state
        finally:
            if acquired:
                with degrade_on_connection_error("unlock"):
                    try:
                        await lock.release()
                    except LockError:
                        logger.warning("lock %s expired before release", name)

    async def ping(self) -> bool:
        with degrade_on_connection_error("ping"):
            return bool(await cast("Awaitable[bool]", self.client.ping()))
        return False


class InMemorySession(Session):
    """Dict-backed session storage for local/stdio use without Redis."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float]] = {}
        self._active: dict[str, set[str]] = {}
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def _get(self, key: str) -> str | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if time.monotonic() >= expires_at:
            del self._data[key]
            return None
        return value

    async def _set(
        self, key: str, value: str, ttl_seconds: int, *, degrade: bool = True
    ) -> None:
        self._data[key] = (value, time.monotonic() + ttl_seconds)

    async def _delete(self, key: str) -> None:
        self._data.pop(key, None)

    async def _pop(self, key: str, *, degrade: bool = True) -> str | None:
        value = await self._get(key)
        self._data.pop(key, None)
        return value

    @asynccontextmanager
    async def _lock(
        self, name: str, timeout: float, wait: float
    ) -> AsyncGenerator[LockState]:
        lock, users = self._locks.get(name, (asyncio.Lock(), 0))
        self._locks[name] = (lock, users + 1)
        try:
            if not lock.locked():
                await lock.acquire()
                state = LockState.FREE
            else:
                try:
                    await asyncio.wait_for(lock.acquire(), wait)
                    state = LockState.WAITED
                except TimeoutError:
                    state = LockState.BUSY
            acquired = state is not LockState.BUSY
            try:
                yield state
            finally:
                if acquired:
                    lock.release()
        finally:
            lock, users = self._locks[name]
            if users == 1:
                del self._locks[name]
            else:
                self._locks[name] = (lock, users - 1)

    async def mark_active(
        self, user_hash: str, credential: str, day: date
    ) -> bool:
        key = active_users_key(credential, day)
        self._active.setdefault(key, set()).add(user_hash)
        return True

    async def active_users(
        self, credential: str, days: int, today: date
    ) -> int:
        active: set[str] = set()
        for key in active_users_keys(credential, days, today):
            active |= self._active.get(key, set())
        return len(active)


_session: Session | None = None


def get_session() -> Session:
    """Return the process-wide session store, creating it on first use."""
    global _session
    if _session is None:
        url = settings.redis_url
        if url:
            _session = RedisSession(url)
        else:
            logger.warning(
                "REDIS_URL is not set; using in-memory sessions. State "
                "is per-process and will be lost on restart."
            )
            _session = InMemorySession()
    return _session


def set_session(session: Session | None) -> None:
    """Replace the process-wide session store (for tests)."""
    global _session
    _session = session


def make_id() -> str:
    """Generate a short, random UUID for session-scoped tool state."""
    return str(uuid.uuid4())[:8]

"""Prometheus metrics: tool calls, auth outcomes and active users."""

import os
from collections.abc import Iterable, Mapping
from datetime import date

from courtlistener.exceptions import CourtListenerAPIError
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.dependencies import get_access_token
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
    multiprocess,
)
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector
from pydantic import ValidationError

from courtlistener_mcp.exceptions import (
    SessionDataNotFoundError,
    SessionStoreToolError,
    ToolArgumentValidationError,
    UnauthorizedToolError,
    UpstreamCourtListenerError,
    WikiToolError,
)
from courtlistener_mcp.session import (
    Session,
    get_session,
    token_user_key,
    utc_today,
)
from courtlistener_mcp.tokens import TokenKind

tool_calls_total = Counter(
    "mcp_tool_calls_total",
    "MCP tool calls by tool, outcome, and credential",
    ["tool", "outcome", "credential"],
)
"""
Usage:
    tool_calls_total.labels(
        tool="search", outcome="ok", credential="oauth"
    ).inc()

Labels:
    tool: a registered tool name (see MCP_TOOLS)
    outcome: one of OUTCOMES
    credential: a TokenKind value, as in mcp_active_users
"""

oauth_registrations_total = Counter(
    "mcp_oauth_registrations_total",
    "OAuth clients registered with the MCP server, by source: dcr for a "
    "registration request, legacy for a CourtListener-issued client id "
    "recognised on first use",
    ["source"],
)

auth_rejections_total = Counter(
    "mcp_auth_rejections_total",
    "Requests whose credential the MCP server rejected, by scheme and by "
    "issuer: mcp for this server's own tokens, courtlistener for tokens "
    "CourtListener issued",
    ["scheme", "issuer"],
)

client_disconnects_total = Counter(
    "mcp_client_disconnects_total",
    "Requests whose client hung up before their body was read, by path",
    ["path"],
)
"""
Labels:
    path: one of DISCONNECT_PATHS, or "other"
"""

DISCONNECT_PATHS = ("/", "/token", "/register", "/consent")

refresh_token_reuse_seconds = Histogram(
    "mcp_refresh_token_reuse_seconds",
    "Rotated refresh tokens presented again at the token endpoint, by "
    "outcome, and how many seconds after their rotation they arrived",
    ["outcome"],
    buckets=(
        1,
        5,
        10,
        30,
        60,
        90,
        120,
        180,
        240,
        300,
        450,
        600,
        1800,
        3600,
        21600,
        86400,
    ),
)
"""
Labels:
    outcome: concurrent for a duplicate that arrived while its twin's
        refresh was in flight (observed as 0), replayed for one answered with
        the tokens already issued, refused for one past the replay window
"""


def count_client_disconnect(path: str) -> None:
    label = path if path in DISCONNECT_PATHS else "other"
    client_disconnects_total.labels(path=label).inc()


OUTCOMES = (
    "ok",
    "validation_error",
    "session_data_not_found",
    "unauthorized",
    "missing_scopes",
    "rate_limited",
    "api_error",
    "store_unavailable",
    "upstream_error",
    "timeout",
    "error",
)


def error_outcome(exc: BaseException) -> str:
    """Map a tool-call exception to a bounded outcome label."""
    if isinstance(exc, (ToolArgumentValidationError, ValidationError)):
        return "validation_error"
    if isinstance(exc, SessionDataNotFoundError):
        return "session_data_not_found"
    if isinstance(exc, UnauthorizedToolError):
        return "unauthorized"
    if isinstance(exc, UpstreamCourtListenerError):
        return "timeout" if exc.status == "timeout" else "upstream_error"
    if isinstance(exc, SessionStoreToolError):
        return "store_unavailable"
    if isinstance(exc, WikiToolError):
        if exc.status == "401":
            return "unauthorized"
        if exc.status == "429":
            return "rate_limited"
        if exc.status.isdigit() and int(exc.status) < 500:
            return "api_error"
        return "upstream_error"
    cause = exc.__cause__
    if isinstance(cause, CourtListenerAPIError):
        if cause.status_code == 401:
            return "unauthorized"
        if cause.status_code == 429:
            return "rate_limited"
        if cause.status_code >= 500:
            return "upstream_error"
        return "api_error"
    return "error"


ACTIVE_USER_WINDOWS = {"1d": 1, "7d": 7, "30d": 30}
"""Trailing windows of ``mcp_active_users``: label value to days."""

ActiveUserCounts = Mapping[tuple[str, str], int]
"""Distinct active users keyed by ``(window, credential)`` labels."""


class ActiveUsersCollector(Collector):
    """Exposes scrape-time active-user counts as ``mcp_active_users``."""

    def __init__(self, counts: ActiveUserCounts) -> None:
        self._counts = counts

    def collect(self) -> Iterable[Metric]:
        gauge = GaugeMetricFamily(
            "mcp_active_users",
            "Distinct MCP users active in the trailing window, by credential",
            labels=["window", "credential"],
        )
        for (window, credential), count in self._counts.items():
            gauge.add_metric([window, credential], count)
        yield gauge


async def active_user_counts(
    session: Session, today: date
) -> ActiveUserCounts | None:
    """Distinct active users per window and credential as of *today*.

    ``None`` when the store can't answer, so the scrape omits the gauge
    instead of reporting zeros.
    """
    counts: dict[tuple[str, str], int] = {}
    for window, days in ACTIVE_USER_WINDOWS.items():
        for kind in TokenKind:
            count = await session.active_users(kind.value, days, today)
            if count is None:
                return None
            counts[(window, kind.value)] = count
    return counts


def credential_label(access_token: AccessToken | None) -> str:
    """A request's ``credential`` label; stdio (no token) uses an API token."""
    if access_token is None:
        return TokenKind.API.value
    return str(access_token.claims.get("token_kind", TokenKind.OAUTH))


class ActiveUserMarker:
    """Marks the request's user active once per UTC day per process."""

    def __init__(self) -> None:
        self._day: date | None = None
        self._marked: set[tuple[date, str, str]] = set()

    async def mark(self, access_token: AccessToken | None) -> None:
        """Mark the verified user active today; a no-op without a token."""
        if access_token is None:
            return
        credential = credential_label(access_token)
        user_hash = token_user_key(access_token)
        today = utc_today()
        if today != self._day:
            self._day, self._marked = today, set()
        entry = (today, credential, user_hash)
        if entry in self._marked:
            return
        if await get_session().mark_active(user_hash, credential, today):
            self._marked.add(entry)


active_user_marker = ActiveUserMarker()


async def record_tool_call(tool: str, outcome: str) -> None:
    """Count a completed tool call and mark its user active."""
    access_token = get_access_token()
    tool_calls_total.labels(
        tool=tool, outcome=outcome, credential=credential_label(access_token)
    ).inc()
    await active_user_marker.mark(access_token)


async def render_metrics() -> tuple[bytes, str]:
    """Render the scrape payload and its content type.

    Under gunicorn, each worker owns a private registry, so a scrape would
    report one worker's counts. With PROMETHEUS_MULTIPROC_DIR set, the client
    library writes to per-process files instead, and this merges them.
    Active-user counts come from Redis at scrape time and are left out
    of the scrape when it is unreachable.
    """
    registry = CollectorRegistry()
    if "PROMETHEUS_MULTIPROC_DIR" in os.environ:
        multiprocess.MultiProcessCollector(registry)
    else:
        registry.register(REGISTRY)
    counts = await active_user_counts(get_session(), utc_today())
    if counts is not None:
        registry.register(ActiveUsersCollector(counts))
    return generate_latest(registry), CONTENT_TYPE_LATEST

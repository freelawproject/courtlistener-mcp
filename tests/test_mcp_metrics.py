"""Prometheus metrics: per-tool call counter, the active-user gauge,
and the /metrics route."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
from fastmcp.exceptions import ToolError
from prometheus_client import REGISTRY
from pydantic import BaseModel, ValidationError

import courtlistener_mcp.metrics as metrics_mod
from courtlistener_mcp.exceptions import (
    SessionDataNotFoundError,
    SessionStoreToolError,
    ToolArgumentValidationError,
    UnauthorizedToolError,
    UpstreamCourtListenerError,
    WikiToolError,
)
from courtlistener_mcp.metrics import (
    OUTCOMES,
    ActiveUserMarker,
    active_user_counts,
    error_outcome,
    render_metrics,
    tool_calls_total,
)
from courtlistener_mcp.server.main import (
    CountClientDisconnects,
    create_mcp_server,
)
from courtlistener_mcp.session import set_session, utc_today
from tests.helpers import (
    access_token,
    api_error,
    asgi_client,
    call_tool,
    run_fake_tool,
)

OK = {"a": 1}


class _Model(BaseModel):
    n: int


def _validation_error() -> ValidationError:
    try:
        _Model(n="x")
    except ValidationError as exc:
        return exc
    raise AssertionError("expected a ValidationError")


def _count(tool: str, outcome: str, credential: str = "api_token") -> float:
    """Counter sample; with no token the stdio ``api_token`` label applies."""
    value = REGISTRY.get_sample_value(
        "mcp_tool_calls_total",
        {"tool": tool, "outcome": outcome, "credential": credential},
    )
    return value or 0.0


def _access_token(user_hash="uh", token_kind="oauth"):
    return access_token(token_kind, token="tok", user_hash=user_hash)


@pytest.fixture
def marking_session(monkeypatch):
    """A mock session behind a fresh active-user marker."""
    session = MagicMock(mark_active=AsyncMock(return_value=True))
    monkeypatch.setattr(metrics_mod, "get_session", lambda: session)
    monkeypatch.setattr(metrics_mod, "active_user_marker", ActiveUserMarker())
    return session


@pytest.fixture
def sign_in(monkeypatch):
    def sign_in(token):
        monkeypatch.setattr(metrics_mod, "get_access_token", lambda: token)

    return sign_in


async def get_metrics():
    app = create_mcp_server().http_app(path="/", stateless_http=True)
    async with asgi_client(app) as http:
        return await http.get("/metrics")


class TestOutcomeFor:
    def test_known_tool_errors(self):
        assert (
            error_outcome(ToolArgumentValidationError("m", "t", ["a"]))
            == "validation_error"
        )
        assert (
            error_outcome(SessionDataNotFoundError("m", "t", "a"))
            == "session_data_not_found"
        )
        assert error_outcome(UnauthorizedToolError("m", "t")) == "unauthorized"
        assert (
            error_outcome(UpstreamCourtListenerError("m", "t", "503"))
            == "upstream_error"
        )

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (401, "unauthorized"),
            (429, "rate_limited"),
            (404, "api_error"),
            (502, "upstream_error"),
        ],
    )
    def test_classifies_by_upstream_status(self, status, expected):
        exc = ToolError("wrapped")
        exc.__cause__ = api_error(status)
        assert error_outcome(exc) == expected

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            ("401", "unauthorized"),
            ("404", "api_error"),
            ("429", "rate_limited"),
            ("503", "upstream_error"),
            ("connection", "upstream_error"),
        ],
    )
    def test_classifies_wiki_errors_by_status(self, status, expected):
        assert error_outcome(WikiToolError("m", "t", status)) == expected

    def test_a_session_store_outage_is_its_own_outcome(self):
        assert (
            error_outcome(SessionStoreToolError("m", "t"))
            == "store_unavailable"
        )

    def test_unknown_exception_is_error(self):
        assert error_outcome(RuntimeError("boom")) == "error"

    def test_every_outcome_is_declared(self):
        seen = {
            error_outcome(ToolArgumentValidationError("m", "t", ["a"])),
            error_outcome(SessionDataNotFoundError("m", "t", "a")),
            error_outcome(UnauthorizedToolError("m", "t")),
            error_outcome(UpstreamCourtListenerError("m", "t", "503")),
            error_outcome(UpstreamCourtListenerError("m", "t", "timeout")),
            error_outcome(SessionStoreToolError("m", "t")),
            error_outcome(RuntimeError()),
        }
        for status in (401, 429, 404, 502):
            exc = ToolError("wrapped")
            exc.__cause__ = api_error(status)
            seen.add(error_outcome(exc))
        # The scope middleware records missing_scopes itself.
        assert seen | {"ok", "missing_scopes"} == set(OUTCOMES)


class TestToolCallCounter:
    async def test_success_counts_ok(self):
        before = _count("metrics_ok_tool", "ok")
        await run_fake_tool(OK, "metrics_ok_tool")
        assert _count("metrics_ok_tool", "ok") == before + 1

    async def test_client_validation_error_counts_validation_error(self):
        before = _count("metrics_invalid_tool", "validation_error")
        with pytest.raises(ToolArgumentValidationError):
            await run_fake_tool(_validation_error(), "metrics_invalid_tool")
        assert _count("metrics_invalid_tool", "validation_error") == before + 1

    async def test_rate_limit_counts_rate_limited(self):
        before = _count("metrics_429_tool", "rate_limited")
        with pytest.raises(ToolError):
            await run_fake_tool(api_error(429), "metrics_429_tool")
        assert _count("metrics_429_tool", "rate_limited") == before + 1
        assert _count("metrics_429_tool", "ok") == 0

    async def test_upstream_failure_counts_upstream_error(self):
        before = _count("metrics_503_tool", "upstream_error")
        with pytest.raises(UpstreamCourtListenerError):
            await run_fake_tool(api_error(503), "metrics_503_tool")
        assert _count("metrics_503_tool", "upstream_error") == before + 1

    async def test_read_timeout_counts_timeout(self):
        before = _count("metrics_timeout_tool", "timeout")
        with pytest.raises(UpstreamCourtListenerError):
            await run_fake_tool(httpx.ReadTimeout(""), "metrics_timeout_tool")
        assert _count("metrics_timeout_tool", "timeout") == before + 1

    async def test_connect_timeout_counts_upstream_error(self):
        before = _count("metrics_connect_timeout_tool", "upstream_error")
        with pytest.raises(UpstreamCourtListenerError):
            await run_fake_tool(
                httpx.ConnectTimeout(""), "metrics_connect_timeout_tool"
            )
        assert (
            _count("metrics_connect_timeout_tool", "upstream_error")
            == before + 1
        )

    async def test_unknown_tool_is_not_counted(self):
        result = await call_tool("no_such_tool", {})
        assert result.is_error
        for outcome in OUTCOMES:
            assert _count("no_such_tool", outcome) == 0


@pytest.mark.usefixtures("marking_session")
class TestToolCallCredentialLabel:
    @pytest.mark.parametrize("kind", ["oauth", "api_token"])
    async def test_labels_by_token_kind(self, sign_in, kind):
        sign_in(_access_token("u", kind))
        other = "api_token" if kind == "oauth" else "oauth"
        tool = f"metrics_cred_{kind}_tool"
        before = _count(tool, "ok", kind)
        await run_fake_tool(OK, tool)
        assert _count(tool, "ok", kind) == before + 1
        assert _count(tool, "ok", other) == 0

    async def test_no_access_token_labels_api_token(self, sign_in):
        sign_in(None)
        before = _count("metrics_stdio_tool", "ok", "api_token")
        await run_fake_tool(OK, "metrics_stdio_tool")
        assert _count("metrics_stdio_tool", "ok", "api_token") == before + 1
        assert _count("metrics_stdio_tool", "ok", "oauth") == 0

    async def test_label_matches_active_users_credential(
        self, sign_in, marking_session
    ):
        sign_in(_access_token("u", "oauth"))
        await run_fake_tool(OK, "metrics_cred_match_tool")
        assert _count("metrics_cred_match_tool", "ok", "oauth") == 1
        marking_session.mark_active.assert_awaited_once_with(
            "u", "oauth", utc_today()
        )


def _disconnects(path: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "mcp_client_disconnects_total", {"path": path}
        )
        or 0.0
    )


class TestClientDisconnectCounter:
    async def _call(self, path: str, *messages: dict) -> None:
        received = iter(messages)

        async def receive():
            return next(received)

        async def app(scope, receive, send):
            while (await receive())["type"] != "http.disconnect":
                pass

        await CountClientDisconnects(app)(
            {"type": "http", "path": path}, receive, AsyncMock()
        )

    async def test_counts_a_hang_up_before_the_body_by_path(self):
        before = _disconnects("/token")
        await self._call(
            "/token",
            {"type": "http.request", "body": b"{", "more_body": True},
            {"type": "http.disconnect"},
        )
        assert _disconnects("/token") == before + 1

    async def test_unknown_paths_count_as_other(self):
        before = _disconnects("other")
        await self._call("/wp-login.php", {"type": "http.disconnect"})
        assert _disconnects("other") == before + 1
        assert (
            REGISTRY.get_sample_value(
                "mcp_client_disconnects_total", {"path": "/wp-login.php"}
            )
            is None
        )

    async def test_a_hang_up_after_the_body_is_not_counted(self):
        before = _disconnects("/")
        await self._call(
            "/",
            {"type": "http.request", "body": b"{}", "more_body": False},
            {"type": "http.disconnect"},
        )
        assert _disconnects("/") == before


class TestMetricsRoute:
    async def test_render_metrics_exposes_counter(self):
        tool_calls_total.labels(
            tool="metrics_render_tool", outcome="ok", credential="oauth"
        )
        body, content_type = await render_metrics()
        assert content_type.startswith("text/plain")
        assert b"mcp_tool_calls_total" in body

    async def test_metrics_route_serves_scrape(self):
        response = await get_metrics()
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert "mcp_tool_calls_total" in response.text


class TestActiveUserMarking:
    """``run`` marks the verified user active, once per user, credential,
    and UTC day per process."""

    @pytest.fixture
    def session(self, marking_session):
        return marking_session

    async def test_marks_once_per_user_per_day(self, sign_in, session):
        sign_in(_access_token())
        await run_fake_tool(OK, "metrics_active_tool")
        await run_fake_tool(OK, "metrics_active_tool")
        session.mark_active.assert_awaited_once_with(
            "uh", "oauth", utc_today()
        )

    async def test_failed_calls_mark_too(self, sign_in, session):
        sign_in(_access_token())
        with pytest.raises(RuntimeError):
            await run_fake_tool(RuntimeError("boom"), "metrics_active_tool")
        session.mark_active.assert_awaited_once_with(
            "uh", "oauth", utc_today()
        )

    async def test_each_user_and_credential_marks(self, sign_in, session):
        today = utc_today()
        for token in (
            _access_token("a", "oauth"),
            _access_token("a", "api_token"),
            _access_token("b", "oauth"),
            _access_token("b", "oauth"),
        ):
            sign_in(token)
            await run_fake_tool(OK, "metrics_active_tool")
        assert session.mark_active.await_args_list == [
            call("a", "oauth", today),
            call("a", "api_token", today),
            call("b", "oauth", today),
        ]

    async def test_a_new_utc_day_marks_again(
        self, monkeypatch, sign_in, session
    ):
        today = utc_today()
        tomorrow = today + timedelta(days=1)
        sign_in(_access_token())
        monkeypatch.setattr(metrics_mod, "utc_today", lambda: today)
        await run_fake_tool(OK, "metrics_active_tool")
        monkeypatch.setattr(metrics_mod, "utc_today", lambda: tomorrow)
        await run_fake_tool(OK, "metrics_active_tool")
        await run_fake_tool(OK, "metrics_active_tool")
        assert session.mark_active.await_args_list == [
            call("uh", "oauth", today),
            call("uh", "oauth", tomorrow),
        ]

    async def test_a_degraded_write_is_retried(self, sign_in, session):
        session.mark_active.side_effect = [False, True, True]
        sign_in(_access_token())
        for _ in range(3):
            await run_fake_tool(OK, "metrics_active_tool")
        assert session.mark_active.await_count == 2

    async def test_no_access_token_is_a_noop(self, sign_in, session):
        sign_in(None)
        await run_fake_tool(OK, "metrics_active_tool")
        session.mark_active.assert_not_awaited()


class TestActiveUsersGauge:
    @pytest.fixture(autouse=True)
    def session(self, memory_session):
        return memory_session

    async def test_render_metrics_exposes_the_gauge(self, session):
        today = utc_today()
        await session.mark_active("u1", "oauth", today)
        await session.mark_active("u2", "oauth", today)
        for n in range(5):
            await session.mark_active(
                f"a{n}", "api_token", today - timedelta(days=20)
            )
        body, _ = await render_metrics()
        text = body.decode()
        assert "# TYPE mcp_active_users gauge" in text
        assert 'mcp_active_users{credential="oauth",window="1d"} 2.0' in text
        assert (
            'mcp_active_users{credential="api_token",window="30d"} 5.0' in text
        )

    async def test_gauge_stays_off_the_default_registry(self, session):
        await session.mark_active("u1", "oauth", utc_today())
        body, _ = await render_metrics()
        assert b"mcp_active_users" in body
        assert b"mcp_tool_calls_total" in body
        assert (
            REGISTRY.get_sample_value(
                "mcp_active_users", {"window": "1d", "credential": "oauth"}
            )
            is None
        )

    async def test_gauge_is_omitted_when_the_store_is_unavailable(self):
        """A gap is honest; zeros would read as "no users"."""
        set_session(MagicMock(active_users=AsyncMock(return_value=None)))
        body, _ = await render_metrics()
        assert b"mcp_active_users" not in body
        assert b"mcp_tool_calls_total" in body

    async def test_counts_cover_every_window_and_credential(self, session):
        today = utc_today()
        await session.mark_active("u1", "oauth", today)
        await session.mark_active("u2", "oauth", today - timedelta(days=3))
        await session.mark_active(
            "u3", "api_token", today - timedelta(days=20)
        )
        assert await active_user_counts(session, today) == {
            ("1d", "oauth"): 1,
            ("1d", "api_token"): 0,
            ("7d", "oauth"): 2,
            ("7d", "api_token"): 0,
            ("30d", "oauth"): 2,
            ("30d", "api_token"): 1,
        }

    async def test_metrics_route_reports_active_users(self, session):
        today = utc_today()
        await session.mark_active("u1", "oauth", today)
        await session.mark_active("u2", "oauth", today - timedelta(days=3))
        await session.mark_active("u3", "api_token", today)
        text = (await get_metrics()).text
        assert 'mcp_active_users{credential="oauth",window="1d"} 1.0' in text
        assert 'mcp_active_users{credential="oauth",window="7d"} 2.0' in text
        assert (
            'mcp_active_users{credential="api_token",window="1d"} 1.0' in text
        )
        assert (
            'mcp_active_users{credential="api_token",window="30d"} 1.0' in text
        )

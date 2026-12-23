"""Sentry exemption for triaged known-noise tool errors.

Routine 429 throttling raises ``SentryExemptToolError``, which the
``before_send`` hook drops. 401s are split by how the token passed
admission: cache-verified tokens that CL rejects are routine
mid-session rotation (exempt), while freshly-verified tokens that CL
rejects mean the authorization server and API disagree (reported).
Upstream 5xx always reports.
"""

import json
import logging
import sys
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from courtlistener.exceptions import InvalidFieldsError, InvalidIDError
from courtlistener.models.generated.endpoints.opinion_search import (
    OpinionSearchEndpoint,
)
from fastmcp.exceptions import ToolError
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from courtlistener_mcp.exceptions import (
    MissingDataError,
    SentryExemptToolError,
    SessionDataNotFoundError,
    ToolArgumentValidationError,
    UnauthorizedToolError,
    UpstreamCourtListenerError,
    WikiAPIError,
    WikiToolError,
    before_send,
)
from courtlistener_mcp.tools import MCP_TOOLS
from tests.helpers import access_token, api_error, run_fake_tool


class TestRunErrorClassification:
    async def test_429_raises_sentry_exempt_error(self):
        error = api_error(
            429, {"detail": "Request was throttled. Rate limit exceeded."}
        )
        with pytest.raises(SentryExemptToolError) as excinfo:
            await run_fake_tool(error)
        assert "Rate limit exceeded" in str(excinfo.value)
        assert "Call `get_api_usage`" in str(excinfo.value)
        assert "donate.free.law" in str(excinfo.value)

    async def test_429_from_usage_tool_does_not_point_at_itself(self):
        error = api_error(429, {"detail": "Request was throttled."})
        with pytest.raises(SentryExemptToolError) as excinfo:
            await run_fake_tool(error, suggest_usage_on_rate_limit=False)
        assert "get_api_usage" not in str(excinfo.value)
        assert "donate.free.law" in str(excinfo.value)

    def _fake_access_token(self, monkeypatch, cached, token_kind="oauth"):
        token = access_token(
            token_kind, token="tok", user_hash="uh", cached=cached
        )
        monkeypatch.setattr(
            "courtlistener_mcp.tools.base.get_access_token",
            lambda: token,
        )
        session = MagicMock()
        session.invalidate_token = AsyncMock()
        session.mark_active = AsyncMock()
        monkeypatch.setattr(
            "courtlistener_mcp.tools.base.get_session", lambda: session
        )
        return session

    async def test_401_on_cached_token_is_exempt(self, monkeypatch):
        """Cache-verified token rejected by CL = routine mid-session
        expiry/rotation: cache busted, error exempt from Sentry."""
        session = self._fake_access_token(monkeypatch, cached=True)
        error = api_error(401, {"detail": "Invalid token."})
        with pytest.raises(SentryExemptToolError) as excinfo:
            await run_fake_tool(error)
        assert "retry to re-authenticate" in str(excinfo.value)
        session.invalidate_token.assert_awaited_once_with("tok", "oauth")

    async def test_401_on_cached_api_token_invalidates_its_own_kind(
        self, monkeypatch
    ):
        """The kind is part of the cache key, so a revoked API token
        must be evicted under ``api_token`` — invalidating the OAuth
        key would leave the stale entry serving requests for the full
        TTL with no error anywhere (the self-heal would silently never
        fire)."""
        session = self._fake_access_token(
            monkeypatch, cached=True, token_kind="api_token"
        )
        error = api_error(401, {"detail": "Invalid token."})
        with pytest.raises(SentryExemptToolError):
            await run_fake_tool(error)
        session.invalidate_token.assert_awaited_once_with("tok", "api_token")

    async def test_401_on_freshly_verified_token_reports(self, monkeypatch):
        """Fresh introspection said valid, CL said invalid: AS/API disagree.
        This is the outage signature and must keep reporting."""
        self._fake_access_token(monkeypatch, cached=False)
        error = api_error(401, {"detail": "Invalid token."})
        with pytest.raises(UnauthorizedToolError) as excinfo:
            await run_fake_tool(error)
        assert excinfo.value.tool_name == "fake_tool"

    async def test_401_without_token_context_reports(self):
        """No access token in context (can't tell cached from fresh):
        report, conservatively."""
        error = api_error(401, {"detail": "Invalid token."})
        with pytest.raises(UnauthorizedToolError):
            await run_fake_tool(error)

    async def test_upstream_500_raises_typed_error(self):
        error = api_error(500, {"detail": "Internal Server Error."})
        with pytest.raises(UpstreamCourtListenerError) as excinfo:
            await run_fake_tool(error)
        assert excinfo.value.tool_name == "fake_tool"
        assert excinfo.value.status == "500"

    async def test_transport_failure_raises_typed_error(self):
        error = httpx.ConnectError("[Errno 104] Connection reset by peer")
        with pytest.raises(UpstreamCourtListenerError) as excinfo:
            await run_fake_tool(error)
        assert excinfo.value.status == "connection"
        assert excinfo.value.log_level == logging.ERROR

    async def test_upstream_5xx_leaves_out_the_body(self):
        error = api_error(
            504, "<html><body>504 Gateway Time-out</body></html>"
        )
        with pytest.raises(UpstreamCourtListenerError) as excinfo:
            await run_fake_tool(error)
        assert str(excinfo.value) == (
            "CourtListener API error: HTTP 504 Gateway Timeout."
        )
        assert excinfo.value.status == "504"

    async def test_upstream_5xx_keeps_a_json_body(self):
        detail = {"detail": "Internal Server Error. Please try again later."}
        with pytest.raises(UpstreamCourtListenerError) as excinfo:
            await run_fake_tool(api_error(500, detail))
        assert (
            str(excinfo.value)
            == f"CourtListener API error: HTTP 500: {detail}"
        )

    async def test_unknown_5xx_gives_the_status_alone(self):
        with pytest.raises(UpstreamCourtListenerError) as excinfo:
            await run_fake_tool(api_error(599, "<html></html>"))
        assert str(excinfo.value) == "CourtListener API error: HTTP 599."

    async def test_timeout_raises_typed_error(self):
        with pytest.raises(UpstreamCourtListenerError) as excinfo:
            await run_fake_tool(httpx.ReadTimeout(""))
        assert excinfo.value.status == "timeout"
        assert str(excinfo.value) == "CourtListener took too long to respond."
        assert excinfo.value.log_level == logging.WARNING

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ConnectTimeout(""),
            httpx.PoolTimeout(""),
            httpx.WriteTimeout(""),
        ],
    )
    async def test_other_timeouts_stay_connection_errors(self, error):
        with pytest.raises(UpstreamCourtListenerError) as excinfo:
            await run_fake_tool(error)
        assert excinfo.value.status == "connection"

    async def test_wiki_error_raises_typed_error(self):
        error = WikiAPIError("The wiki has no page you can read.", "404")
        with pytest.raises(WikiToolError) as excinfo:
            await run_fake_tool(error)
        assert str(excinfo.value) == str(error)
        assert excinfo.value.tool_name == "fake_tool"
        assert excinfo.value.status == "404"

    async def test_invalid_fields_maps_to_argument_validation(self):
        """The library's fields check is argument validation the input
        schema can't express; ``MCPTool.run`` reclassifies it so it
        lands in the tool-argument Sentry issue."""
        error = InvalidFieldsError("Invalid fields: ['case_nam'].")
        with pytest.raises(ToolArgumentValidationError) as excinfo:
            await run_fake_tool(error)
        assert excinfo.value.tool_name == "fake_tool"
        assert excinfo.value.argument_names == ["fields"]
        assert excinfo.value.error_kind == "invalid_fields"
        assert "case_nam" in str(excinfo.value)

    async def test_invalid_id_maps_to_argument_validation(self):
        error = InvalidIDError("Invalid id 'x': `dockets` ids are integers.")
        with pytest.raises(ToolArgumentValidationError) as excinfo:
            await run_fake_tool(error)
        assert excinfo.value.argument_names == ["item_id"]
        assert excinfo.value.error_kind == "invalid_id"
        assert str(excinfo.value) == str(error)

    async def test_4xx_stays_plain_tool_error(self):
        error = api_error(404, {"detail": "Not found."})
        with pytest.raises(ToolError) as excinfo:
            await run_fake_tool(error)
        assert not isinstance(excinfo.value, UpstreamCourtListenerError)
        assert not isinstance(excinfo.value, SentryExemptToolError)

    async def test_4xx_with_a_message_returns_an_error_result(self):
        error = api_error(400, {"name": ["Enter a valid slug."]})
        result = await run_fake_tool(
            error,
            arguments={"id": 5},
            client_error_messages={400: "Could not change {id}: {detail}"},
        )
        assert json.loads(result.content[0].text) == {
            "error": "Could not change 5: {'name': ['Enter a valid slug.']}"
        }

    async def test_4xx_without_a_message_still_raises(self):
        error = api_error(404, {"detail": "Not found."})
        with pytest.raises(ToolError, match="CourtListener API error"):
            await run_fake_tool(
                error, client_error_messages={400: "Bad: {detail}"}
            )

    async def test_missing_data_returns_an_error_result_with_its_ids(self):
        error = MissingDataError("Nothing here.", cluster_id=5, opinion_id=7)
        result = await run_fake_tool(error)
        assert json.loads(result.content[0].text) == {
            "cluster_id": 5,
            "opinion_id": 7,
            "error": "Nothing here.",
        }


class TestThroughTheClient:
    """CourtListener's answers through the real API client."""

    @pytest.fixture
    def serve(self, monkeypatch):
        real = httpx.AsyncClient
        monkeypatch.setenv("COURTLISTENER_API_TOKEN", "env-api-token")

        def serve(handler):
            monkeypatch.setattr(
                httpx,
                "AsyncClient",
                lambda **kw: real(
                    transport=httpx.MockTransport(handler), **kw
                ),
            )

        return serve

    async def get_docket(self):
        await MCP_TOOLS["get_endpoint_item"].run(
            {"endpoint_id": "dockets", "item_id": 1}
        )

    async def test_html_error_page_stays_out_of_the_error(self, serve):
        page = "<html><body><h1>504 Gateway Time-out</h1></body></html>"
        serve(lambda request: httpx.Response(504, html=page))
        with pytest.raises(UpstreamCourtListenerError) as excinfo:
            await self.get_docket()
        assert str(excinfo.value) == (
            "CourtListener API error: HTTP 504 Gateway Timeout."
        )

    async def test_timeout_is_a_tool_error(self, serve):
        def handler(request):
            raise httpx.ReadTimeout("timed out", request=request)

        serve(handler)
        with pytest.raises(UpstreamCourtListenerError) as excinfo:
            await self.get_docket()
        assert excinfo.value.status == "timeout"


class TestBeforeSend:
    def _hint_for(self, exc: BaseException) -> dict:
        try:
            raise exc
        except BaseException:
            return {"exc_info": sys.exc_info()}

    def test_drops_exempt_errors(self):
        event = {"event_id": "abc"}
        hint = self._hint_for(SentryExemptToolError("Rate limit exceeded"))
        assert before_send(event, hint) is None

    def test_drops_client_disconnects(self):
        event = {"event_id": "abc"}
        hint = self._hint_for(ClientDisconnect())
        assert before_send(event, hint) is None

    def test_keeps_plain_tool_errors(self):
        event = {"event_id": "abc"}
        hint = self._hint_for(ToolError("CourtListener API error"))
        assert before_send(event, hint) is event

    def test_wiki_errors_grouped_by_status(self):
        event = {"event_id": "abc"}
        hint = self._hint_for(WikiToolError("m", "wiki_read_page", "404"))
        assert before_send(event, hint) is event
        assert event["fingerprint"] == ["wiki", "404"]
        assert event["tags"] == {
            "tool": "wiki_read_page",
            "upstream_status": "404",
        }

    def test_keeps_events_without_exc_info(self):
        event = {"event_id": "abc"}
        assert before_send(event, {}) is event

    def test_drops_message_only_error_calling_tool_events(self):
        event = {
            "event_id": "abc",
            "logger": "fastmcp.server.server",
            "logentry": {"message": "Error calling tool 'search': boom"},
        }
        assert before_send(event, {}) is None

    def test_keeps_error_calling_tool_events_with_exception(self):
        event = {
            "event_id": "abc",
            "logger": "fastmcp.server.server",
            "logentry": {"message": "Error calling tool 'search': boom"},
            "exception": {"values": [{"type": "RuntimeError"}]},
        }
        assert before_send(event, {}) is event

    def test_keeps_message_only_events_from_other_loggers(self):
        event = {
            "event_id": "abc",
            "logger": "courtlistener_mcp.session",
            "logentry": {"message": "Error calling tool 'search': boom"},
        }
        assert before_send(event, {}) is event

    def test_keeps_other_fastmcp_messages(self):
        event = {
            "event_id": "abc",
            "logger": "fastmcp.server.server",
            "logentry": {"message": "Server started"},
        }
        assert before_send(event, {}) is event


class TestValidationErrorFingerprint:
    """All ValidationErrors share one issue; `model` and `field` tags
    carry the breakdown for the issue-page tag view and dashboards.
    """

    def _validation_error(self, **kwargs):
        try:
            OpinionSearchEndpoint(type="o", **kwargs)
        except ValidationError as exc:
            return exc
        raise AssertionError("expected ValidationError")

    def test_before_send_sets_fingerprint_and_tags(self):
        exc = self._validation_error(court="njsupct")
        event = {}
        result = before_send(event, {"exc_info": (type(exc), exc, None)})
        assert result is event
        assert result["fingerprint"] == ["endpoint-model-validation"]
        assert result["tags"] == {
            "model": "OpinionSearchEndpoint",
            "field": "court",
            "error_kind": "value_error",
        }

    def test_error_kind_joins_pydantic_error_types(self):
        from courtlistener_mcp.exceptions import before_send

        exc = self._validation_error(court="njsupct", bogus=1)
        event = {}
        before_send(event, {"exc_info": (type(exc), exc, None)})
        assert event["tags"]["error_kind"] == "extra_forbidden,value_error"

    def test_multiple_fields_join_in_field_tag(self):
        exc = self._validation_error(
            court="njsupct", order_by="relevance desc"
        )
        event = {}
        before_send(event, {"exc_info": (type(exc), exc, None)})
        assert event["tags"]["field"] == "court,order_by"

    def test_existing_tags_are_preserved(self):
        exc = self._validation_error(court="njsupct")
        event = {"tags": {"release": "1.0"}}
        before_send(event, {"exc_info": (type(exc), exc, None)})
        assert event["tags"]["release"] == "1.0"
        assert event["tags"]["model"] == "OpinionSearchEndpoint"

    @staticmethod
    async def _events_for(tool_name: str, arguments: dict) -> list[dict]:
        import sentry_sdk
        from sentry_sdk.transport import Transport

        events: list[dict] = []

        class Capture(Transport):
            def capture_envelope(self, envelope):
                event = envelope.get_event()
                if event is not None:
                    events.append(event)

        client = sentry_sdk.Client(
            dsn="https://key@sentry.invalid/1",
            transport=Capture,
            before_send=before_send,
            default_integrations=False,
        )
        with sentry_sdk.isolation_scope() as scope:
            scope.set_client(client)
            with pytest.raises(ToolArgumentValidationError):
                await MCP_TOOLS[tool_name].run(arguments)
        client.close()
        return events

    @pytest.mark.usefixtures("stdio_credential")
    async def test_call_endpoint_query_errors_still_reach_mcp_76(self):
        """The client gets a readable tool error, which Sentry never sees;
        the model's ValidationError is reported as before."""
        [event] = await self._events_for(
            "call_endpoint",
            {"endpoint_id": "dockets", "query": {"case_name": "x"}},
        )
        assert event["fingerprint"] == ["endpoint-model-validation"]
        assert event["tags"] == {
            "model": "DocketsEndpoint",
            "field": "case_name",
            "error_kind": "extra_forbidden",
        }

    @pytest.mark.usefixtures("stdio_credential")
    async def test_search_errors_still_reach_mcp_76(self):
        [event] = await self._events_for("search", {"court": "notarealcourt"})
        assert event["fingerprint"] == ["endpoint-model-validation"]
        assert event["tags"] == {
            "model": "SearchEndpoint",
            "field": "court",
            "error_kind": "value_error",
        }

    def test_before_send_leaves_other_errors_alone(self):
        event = {}
        err = RuntimeError("boom")
        result = before_send(event, {"exc_info": (RuntimeError, err, None)})
        assert result is event
        assert "fingerprint" not in result


class TestToolArgumentFingerprint:
    """All argument-schema failures share one issue; `tool` and `field`
    tags carry the breakdown. The error stays a ToolError subclass, so
    the model-facing message is unchanged.
    """

    def _error_for(self, tool, arguments):
        with pytest.raises(ToolArgumentValidationError) as exc_info:
            MCP_TOOLS[tool].validate_arguments(arguments)
        return exc_info.value

    def test_unexpected_property_names_the_argument(self):
        # The historical MCP-2H sample: models passing call_endpoint's
        # `query` shape to search. error.path is empty for
        # additionalProperties, so names are recovered from arguments.
        exc = self._error_for("search", {"type": "o", "query": {"q": "x"}})
        assert exc.tool_name == "search"
        assert exc.argument_names == ["query"]
        assert isinstance(exc, ToolError)

    def test_missing_required_names_the_argument(self):
        # `required` violations also have an empty error.path; the
        # missing names come from the schema's required list.
        exc = self._error_for("get_more_results", {})
        assert exc.argument_names == ["query_id"]

    def test_bad_value_names_the_argument(self):
        exc = self._error_for("search", {"type": "o", "fields": 123})
        assert exc.argument_names == ["fields"]

    def test_before_send_sets_fingerprint_and_tags(self):
        exc = self._error_for("search", {"type": "o", "query": {}})
        event = {}
        result = before_send(event, {"exc_info": (type(exc), exc, None)})
        assert result is event
        assert result["fingerprint"] == ["tool-argument-validation"]
        assert result["tags"] == {
            "tool": "search",
            "field": "query",
            "error_kind": "additionalProperties",
        }

    @pytest.mark.parametrize(
        "tool, arguments, error_kind",
        [
            ("get_more_results", {}, "required"),
            ("search", {"type": "o", "query": {}}, "additionalProperties"),
            ("get_more_results", {"query_id": 123}, "type"),
            (
                "get_more_results",
                {"query": {}},
                "additionalProperties,required",
            ),
        ],
    )
    def test_error_kind_names_the_schema_validators(
        self, tool, arguments, error_kind
    ):
        exc = self._error_for(tool, arguments)
        assert exc.error_kind == error_kind
        event = {}
        before_send(event, {"exc_info": (type(exc), exc, None)})
        assert event["tags"]["error_kind"] == error_kind

    def test_error_kind_alias_conflict(self):
        from courtlistener_mcp.exceptions import ToolArgumentValidationError
        from courtlistener_mcp.tools import MCP_TOOLS

        with pytest.raises(ToolArgumentValidationError) as exc_info:
            MCP_TOOLS["search"].resolve_argument_aliases(
                {"q": "privacy", "query": "speech"}
            )
        assert exc_info.value.error_kind == "alias_conflict"

    def test_error_kind_exactly_one_of(self):
        from courtlistener_mcp.exceptions import ToolArgumentValidationError
        from courtlistener_mcp.tools import MCP_TOOLS

        with pytest.raises(ToolArgumentValidationError) as exc_info:
            MCP_TOOLS["read_document"].require_one_of(
                {"opinion_id": 1, "cluster_id": 2}, "opinion_id", "cluster_id"
            )
        assert exc_info.value.error_kind == "exactly_one_of"

    def test_error_kind_defaults_to_custom(self):
        from courtlistener_mcp.exceptions import ToolArgumentValidationError

        exc = ToolArgumentValidationError("m", "t", ["a"])
        event = {}
        before_send(event, {"exc_info": (type(exc), exc, None)})
        assert event["tags"]["error_kind"] == "custom"

    def test_captured_event_carries_error_kind_tag(self):
        import sentry_sdk
        from sentry_sdk.transport import Transport

        events = []

        class CapturingTransport(Transport):
            def capture_envelope(self, envelope):
                event = envelope.get_event()
                if event is not None:
                    events.append(event)

        exc = self._error_for("get_more_results", {})
        client = sentry_sdk.Client(
            dsn="https://key@sentry.invalid/1",
            transport=CapturingTransport,
            before_send=before_send,
        )
        with sentry_sdk.isolation_scope() as scope:
            scope.set_client(client)
            scope.capture_exception(exc)
        client.close()
        [event] = events
        assert event["fingerprint"] == ["tool-argument-validation"]
        assert event["tags"]["error_kind"] == "required"

    def test_multiple_arguments_join_in_field_tag(self):
        exc = self._error_for("get_more_results", {"query": {}})
        event = {}
        before_send(event, {"exc_info": (type(exc), exc, None)})
        assert event["tags"]["tool"] == "get_more_results"
        assert event["tags"]["field"] == "query,query_id"


class TestUnauthorizedFingerprint:
    """All fresh-token 401 rejections share one issue; the chained
    CourtListenerAPIError's stack trace differs per tool and client
    code path, which would otherwise split default grouping into a
    bucket per call path. A `tool` tag carries the breakdown.
    """

    def test_before_send_sets_fingerprint_and_tags(self):
        exc = UnauthorizedToolError("unauthorized", tool_name="search")
        event = {}
        result = before_send(event, {"exc_info": (type(exc), exc, None)})
        assert result is event
        assert result["fingerprint"] == ["unauthorized-tool-call"]
        assert result["tags"] == {"tool": "search"}

    def test_different_tools_share_a_fingerprint(self):
        def fingerprint(tool):
            exc = UnauthorizedToolError("unauthorized", tool_name=tool)
            event = {}
            before_send(event, {"exc_info": (type(exc), exc, None)})
            return event["fingerprint"]

        assert fingerprint("search") == fingerprint("analyze_citations")


class TestSessionDataFingerprint:
    """Stale query/job ids get their own issue, separate from the
    tool-argument bucket: they're usually TTL expiry, and a spike
    points at Redis/session-store health rather than model behavior.
    """

    def test_before_send_sets_fingerprint_and_tags(self):
        exc = SessionDataNotFoundError(
            "Query ID 'abc123' not found.",
            tool_name="get_more_results",
            argument_name="query_id",
        )
        event = {}
        result = before_send(event, {"exc_info": (type(exc), exc, None)})
        assert result is event
        assert result["fingerprint"] == ["session-data-not-found"]
        assert result["tags"] == {
            "tool": "get_more_results",
            "field": "query_id",
        }

    def test_query_and_job_ids_share_a_fingerprint(self):
        def fingerprint(tool, argument_name):
            exc = SessionDataNotFoundError(
                "not found", tool_name=tool, argument_name=argument_name
            )
            event = {}
            before_send(event, {"exc_info": (type(exc), exc, None)})
            return event["fingerprint"]

        assert fingerprint("get_counts", "query_id") == fingerprint(
            "resume_citation_analysis", "job_id"
        )


class TestUpstreamFingerprint:
    """Upstream failures are keyed by status alone: a 500 spike and a
    502 spike are different upstream conditions, but which tool tripped
    one is irrelevant and lives in the `tool` tag instead.
    """

    def _fingerprint(self, tool, status):
        exc = UpstreamCourtListenerError(
            "upstream", tool_name=tool, status=status
        )
        event = {}
        before_send(event, {"exc_info": (type(exc), exc, None)})
        return event

    def test_before_send_sets_fingerprint_and_tags(self):
        event = self._fingerprint("search", "502")
        assert event["fingerprint"] == ["courtlistener-upstream", "502"]
        assert event["tags"] == {"tool": "search", "upstream_status": "502"}

    def test_different_tools_share_a_fingerprint(self):
        assert (
            self._fingerprint("search", "502")["fingerprint"]
            == self._fingerprint("read_document", "502")["fingerprint"]
        )

    def test_different_statuses_get_different_fingerprints(self):
        assert (
            self._fingerprint("search", "500")["fingerprint"]
            != self._fingerprint("search", "502")["fingerprint"]
        )


def test_wiki_edit_arguments_are_scrubbed_from_traces():
    from courtlistener_mcp.exceptions import before_send_transaction

    event = {
        "contexts": {"trace": {"data": {"mcp.request.argument.token": "t"}}},
        "spans": [
            {
                "data": {
                    "mcp.request.argument.content": "private page",
                    "mcp.request.argument.edits": "[...]",
                    "mcp.request.argument.path": "eng/x",
                }
            },
            {},
        ],
    }
    scrubbed = before_send_transaction(event, {})
    assert scrubbed["contexts"]["trace"]["data"] == {
        "mcp.request.argument.token": "[Filtered]"
    }
    assert scrubbed["spans"][0]["data"] == {
        "mcp.request.argument.content": "[Filtered]",
        "mcp.request.argument.edits": "[Filtered]",
        "mcp.request.argument.path": "eng/x",
    }


def test_a_session_store_outage_isnt_grouped_as_a_wiki_error():
    from courtlistener_mcp.exceptions import SessionStoreToolError, before_send

    exc = SessionStoreToolError("down", "wiki_confirm_edit")
    event = before_send({}, {"exc_info": (type(exc), exc, None)})
    assert event["fingerprint"] == ["session-store"]
    assert event["tags"] == {"tool": "wiki_confirm_edit"}

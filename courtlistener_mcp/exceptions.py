"""The errors tools raise, and the Sentry filter that decides which
ones to report."""

import logging

from fastmcp.exceptions import ToolError
from pydantic import ValidationError
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber
from starlette.requests import ClientDisconnect


class SentryExemptToolError(ToolError):
    """A `ToolError` triaged as known noise; not reported to Sentry."""

    def __init__(self, message: str) -> None:
        super().__init__(message, log_level=logging.INFO)


class ToolArgumentValidationError(ToolError):
    """Tool arguments failed input-schema validation."""

    def __init__(
        self,
        message: str,
        tool_name: str,
        argument_names: list[str],
        error_kind: str = "custom",
    ) -> None:
        super().__init__(message, log_level=logging.WARNING)
        self.tool_name = tool_name
        self.argument_names = argument_names
        self.error_kind = error_kind


class UnauthorizedToolError(ToolError):
    """CL rejected a freshly-verified token as unauthorized."""

    def __init__(self, message: str, tool_name: str) -> None:
        super().__init__(message)
        self.tool_name = tool_name


class SessionDataNotFoundError(ToolError):
    """A session-scoped ID (query, job) has no stored data."""

    def __init__(
        self, message: str, tool_name: str, argument_name: str
    ) -> None:
        super().__init__(message, log_level=logging.WARNING)
        self.tool_name = tool_name
        self.argument_name = argument_name


class SessionUnavailableError(Exception):
    """The session store couldn't be reached to keep or read state that
    can't be treated as a cache miss, such as a proposed wiki change."""


class SessionStoreError(Exception):
    """A tool couldn't do its work because the session store is down; its
    message is for the user. ``MCPTool`` raises it as a
    ``SessionStoreToolError``."""


class SessionStoreToolError(ToolError):
    """A tool's session store outage, reported apart from the upstream
    services' errors: the server's own store, not CourtListener or the
    wiki."""

    def __init__(self, message: str, tool_name: str) -> None:
        super().__init__(message)
        self.tool_name = tool_name


class UpstreamCourtListenerError(ToolError):
    """The upstream CL request failed. ``status`` is the HTTP status of a
    5xx, ``"timeout"`` (logged as a warning) or ``"connection"``."""

    def __init__(self, message: str, tool_name: str, status: str) -> None:
        timeout = status == "timeout"
        super().__init__(
            message, log_level=logging.WARNING if timeout else logging.ERROR
        )
        self.tool_name = tool_name
        self.status = status


class MissingDataError(Exception):
    """The request was fine, but CourtListener doesn't have the data.

    ``MCPTool`` returns it as an ``error`` result, after the ``ids``
    given, instead of raising, so it isn't reported to Sentry.
    """

    def __init__(self, message: str, **ids: int) -> None:
        super().__init__(message)
        self.ids = ids


class WikiAPIError(Exception):
    """A wiki request failed: the wiki's API answered with an error, or
    the request didn't get an answer.

    ``status`` is the HTTP status, or one of ``"unreachable"`` (nothing
    was sent), ``"connection"`` (the request failed partway, so a write
    may have landed) and ``"bad_response"`` (a success the server couldn't
    read). ``code`` is the wiki's own error code, such as ``"locked"``,
    when it gave one.
    """

    def __init__(
        self, message: str, status: str, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class WikiToolError(ToolError):
    """A tool's wiki request failed; see ``WikiAPIError.status``. A 4xx is
    the wiki refusing a request (no such page, a stale revision, no
    permission), logged as a warning; anything else is an error, including
    a 401, the wiki rejecting a sign-in this server accepted."""

    def __init__(self, message: str, tool_name: str, status: str) -> None:
        refused = status.startswith("4") and status != "401"
        super().__init__(
            message, log_level=logging.WARNING if refused else logging.ERROR
        )
        self.tool_name = tool_name
        self.status = status


def validation_error_fields(exc: ValidationError) -> list[str]:
    """Top-level field names that failed validation."""
    return sorted(
        {
            str(err["loc"][0]) if err["loc"] else "__root__"
            for err in exc.errors()
        }
    )


def validation_error_kinds(exc: ValidationError) -> list[str]:
    """Pydantic error types that fired, e.g. `missing`, `extra_forbidden`."""
    return sorted({err["type"] for err in exc.errors()})


def before_send(event, hint):
    """Sentry `before_send` hook.

    - Drops FastMCP's message-only "Error calling tool" log events.
    - Drops exempt-marked tool errors.
    - Drops client disconnects.
    - ToolArgumentValidationErrors tagged by tool, arguments, and kind.
    - ValidationErrors tagged by model, fields, and kind.
    - UnauthorizedToolErrors tagged by tool.
    - UpstreamCourtListenerErrors keyed by status, tagged by tool and status.
    - WikiToolErrors likewise.
    - SessionStoreToolErrors grouped as one issue, tagged by tool.
    - The local variables of every frame dropped from an event that passed
      through code handling private wiki content (see
      ``drop_private_frame_variables``).
    - SessionDataNotFoundErrors tagged by tool and field.
    """
    # Message-only: always a duplicate of an exception event grouped below.
    if (
        event.get("logger") == "fastmcp.server.server"
        and "exception" not in event
        and (event.get("logentry") or {})
        .get("message", "")
        .startswith("Error calling tool")
    ):
        return None
    exc_info = hint.get("exc_info")
    exc = exc_info[1] if exc_info is not None else None
    if isinstance(exc, (SentryExemptToolError, ClientDisconnect)):
        return None
    if isinstance(exc, SessionDataNotFoundError):
        event["fingerprint"] = ["session-data-not-found"]
        event.setdefault("tags", {}).update(
            {
                "tool": exc.tool_name,
                "field": exc.argument_name,
            }
        )
    elif isinstance(exc, UnauthorizedToolError):
        event["fingerprint"] = ["unauthorized-tool-call"]
        event.setdefault("tags", {}).update({"tool": exc.tool_name})
    elif isinstance(exc, UpstreamCourtListenerError):
        event["fingerprint"] = ["courtlistener-upstream", exc.status]
        event.setdefault("tags", {}).update(
            {
                "tool": exc.tool_name,
                "upstream_status": exc.status,
            }
        )
    elif isinstance(exc, SessionStoreToolError):
        event["fingerprint"] = ["session-store"]
        event.setdefault("tags", {}).update({"tool": exc.tool_name})
    elif isinstance(exc, WikiToolError):
        event["fingerprint"] = ["wiki", exc.status]
        event.setdefault("tags", {}).update(
            {
                "tool": exc.tool_name,
                "upstream_status": exc.status,
            }
        )
    elif isinstance(exc, ToolArgumentValidationError):
        event["fingerprint"] = ["tool-argument-validation"]
        event.setdefault("tags", {}).update(
            {
                "tool": exc.tool_name,
                "field": ",".join(exc.argument_names),
                "error_kind": exc.error_kind,
            }
        )
    elif isinstance(exc, ValidationError):
        event["fingerprint"] = ["endpoint-model-validation"]
        event.setdefault("tags", {}).update(
            {
                "model": exc.title,
                "field": ",".join(validation_error_fields(exc)),
                "error_kind": ",".join(validation_error_kinds(exc)),
            }
        )
    drop_private_frame_variables(event)
    return event


# Modules whose frames hold private wiki page content, a confirmation token
# or a user's CourtListener tokens, in local variables of any name: their
# variables aren't sent. The
# event scrubber (``SCRUBBED_KEYS``) catches the same values under known
# names in other frames, such as a tool's ``arguments``.
PRIVATE_FRAME_MODULES = (
    # Also lib.wiki_edits.
    "courtlistener_mcp.lib.wiki",
    "courtlistener_mcp.tools.wiki_",
    "courtlistener_mcp.session",
    "courtlistener_mcp.auth.consent",
    # Its frames hold the call's context, arguments and all.
    "courtlistener_mcp.server.middleware",
)

# Keys the event scrubber blanks wherever they appear in an event, nested
# ones included, on top of Sentry's defaults (which include ``token``):
# wiki page content, edits, proposals and request bodies.
SCRUBBED_KEYS = (
    "content",
    "markdown",
    "edits",
    "proposal",
    "body",
    "stored",
    "old_source",
    "new_source",
    "html",
    "diff",
)


def event_scrubber() -> EventScrubber:
    """Sentry's scrubber, with ``SCRUBBED_KEYS`` added to its defaults and
    run through nested values too, such as a frame's ``arguments`` dict."""
    return EventScrubber(
        denylist=[*DEFAULT_DENYLIST, *SCRUBBED_KEYS], recursive=True
    )


def drop_private_frame_variables(event: dict) -> None:
    """Drop the local variables of *event*'s stack frames if any of them,
    in any exception of its chain, is in ``PRIVATE_FRAME_MODULES``: then
    the others may hold the same content too, inside objects the scrubber
    can't see into (FastMCP's middleware context, an HTTP library's
    request body), which Sentry sends as their ``repr``."""
    frames = [
        frame
        for value in (event.get("exception") or {}).get("values") or []
        for frame in (value.get("stacktrace") or {}).get("frames") or []
    ]
    if any(
        (frame.get("module") or "").startswith(PRIVATE_FRAME_MODULES)
        for frame in frames
    ):
        for frame in frames:
            frame.pop("vars", None)


# Tool arguments Sentry's MCP integration records on spans that may hold
# private wiki content, or a live confirmation token.
SCRUBBED_TOOL_ARGUMENTS = ("token", "content", "edits")


def before_send_transaction(event, hint):
    """Sentry ``before_send_transaction`` hook: blanks the tool arguments in
    ``SCRUBBED_TOOL_ARGUMENTS``, which the MCP integration records on every
    sampled tool span whatever ``send_default_pii`` says."""
    keys = {f"mcp.request.argument.{name}" for name in SCRUBBED_TOOL_ARGUMENTS}
    trace = (event.get("contexts") or {}).get("trace") or {}
    for data in [trace.get("data")] + [
        span.get("data") for span in event.get("spans") or []
    ]:
        if isinstance(data, dict):
            for key in keys & data.keys():
                data[key] = "[Filtered]"
    return event

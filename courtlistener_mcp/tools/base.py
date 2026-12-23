"""``MCPTool``, the base class every tool extends."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from functools import cached_property
from typing import Any, ClassVar

import httpx
import sentry_sdk
from courtlistener import AsyncCourtListener
from courtlistener.exceptions import (
    CourtListenerAPIError,
    InvalidFieldsError,
    InvalidIDError,
)
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.tools import Tool, ToolResult
from jsonschema import Draft202012Validator
from mcp.types import TextContent, ToolAnnotations
from pydantic import Field, ValidationError
from pydantic_core import ErrorDetails

from courtlistener_mcp.exceptions import (
    MissingDataError,
    SentryExemptToolError,
    SessionStoreError,
    SessionStoreToolError,
    ToolArgumentValidationError,
    UnauthorizedToolError,
    UpstreamCourtListenerError,
    WikiAPIError,
    WikiToolError,
    validation_error_fields,
    validation_error_kinds,
)
from courtlistener_mcp.lib.opinions import resolve_cluster_opinions
from courtlistener_mcp.lib.user_agent import mcp_user_agent
from courtlistener_mcp.metrics import error_outcome, record_tool_call
from courtlistener_mcp.session import get_session, json_default
from courtlistener_mcp.tokens import TokenKind


def schema_allows_type(schema: Mapping[str, Any], type_name: str) -> bool:
    """Whether *schema* or any of its union branches declares *type_name*."""
    declared = schema.get("type", [])
    if type_name in ([declared] if isinstance(declared, str) else declared):
        return True
    return any(
        schema_allows_type(branch, type_name)
        for key in ("anyOf", "oneOf")
        for branch in schema.get(key, [])
    )


def array_item_schemas(schema: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The ``items`` schemas of *schema* and its union branches."""
    items = schema.get("items")
    return ([items] if isinstance(items, Mapping) else []) + [
        item
        for key in ("anyOf", "oneOf")
        for branch in schema.get(key, [])
        for item in array_item_schemas(branch)
    ]


def coerce_integral_floats(value: Any, schema: Mapping[str, Any]) -> Any:
    """*value* with integral floats as ints where *schema* wants integers."""
    if isinstance(value, float):
        if (
            value.is_integer()
            and schema_allows_type(schema, "integer")
            and not schema_allows_type(schema, "number")
        ):
            return int(value)
    elif isinstance(value, list):
        items = {"anyOf": array_item_schemas(schema)}
        return [coerce_integral_floats(item, items) for item in value]
    return value


# The id arguments of the document tools, exactly one of which is given.
DOCUMENT_ID_ARGUMENTS = (
    "opinion_id",
    "recap_document_id",
    "scotus_document_id",
    "cluster_id",
)

# A Supreme Court document's id, or its `uid` in search results.
SCOTUS_DOCUMENT_ID_SCHEMAS = [
    {"type": "integer"},
    {"type": "string", "pattern": r"^(scotus_)?\d+$"},
]


def parse_scotus_document_id(value: int | str | list) -> int | list[int]:
    """The number in a Supreme Court document's id or ``uid``."""
    if isinstance(value, list):
        return [int(str(item).removeprefix("scotus_")) for item in value]
    return int(str(value).removeprefix("scotus_"))


async def resolve_document_arguments(
    arguments: dict, client: AsyncCourtListener
) -> tuple[str, Any, list[dict]]:
    """Map a document tool's id arguments to what to read.

    Returns the document type, the id argument as given (an int, or a
    list where the tool accepts one) and, for a ``cluster_id``, the
    cluster's opinions, main opinion first, whose id is returned.
    """
    cluster_id = arguments.get("cluster_id")
    if cluster_id is not None:
        opinions = await resolve_cluster_opinions(cluster_id, client)
        return "opinion", opinions[0]["id"], opinions
    if arguments.get("opinion_id") is not None:
        return "opinion", arguments["opinion_id"], []
    scotus_document_id = arguments.get("scotus_document_id")
    if scotus_document_id is not None:
        return (
            "scotus_document",
            parse_scotus_document_id(scotus_document_id),
            [],
        )
    return "recap_document", arguments["recap_document_id"], []


def dump_result(result: dict) -> str:
    """*result* as compact JSON, with non-ASCII characters as they are
    unless the text can't be encoded as UTF-8 (a lone surrogate)."""
    text = json.dumps(
        result,
        default=json_default,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(result, default=json_default, separators=(",", ":"))
    return text


class MCPTool(Tool):
    """A FastMCP tool with a hand-written input schema and a CL client."""

    # pyrefly: ignore[bad-override-mutable-attribute]
    annotations: ToolAnnotations
    parameters: dict[str, Any] = Field(default_factory=dict)
    argument_aliases: ClassVar[dict[str, str]] = {}
    # Messages for 4xx errors the user can act on, by status, formatted
    # with the arguments and the API's `detail`; returned as `error`.
    client_error_messages: ClassVar[dict[int, str]] = {}
    suggest_usage_on_rate_limit: ClassVar[bool] = True
    # The argument whose contents the API client's model validates, when
    # it isn't the arguments themselves; its errors are reported under it.
    client_model_argument: ClassVar[str | None] = None
    # OAuth scopes a sign-in needs to see and call the tool.
    required_scopes: ClassVar[frozenset[str]] = frozenset()

    def model_post_init(self, context: Any, /) -> None:
        super().model_post_init(context)
        if self.description is None:
            self.description = type(self).__doc__ or ""
        if not self.parameters:
            self.parameters = self.get_input_schema()

    def get_input_schema(self) -> dict:
        raise NotImplementedError(
            "get_input_schema must be implemented by subclass"
        )

    async def call(self, arguments: dict) -> dict | ToolResult:
        """The tool body; ``run`` validates, translates errors, serializes."""
        raise NotImplementedError("call must be implemented by subclass")

    def require_one_of(self, arguments: dict, *names: str) -> None:
        """Raise unless exactly one of the arguments *names* is given."""
        given = [name for name in names if arguments.get(name) is not None]
        if len(given) != 1:
            listed = ", ".join(names[:-1]) + f", or {names[-1]}"
            raise ToolArgumentValidationError(
                f"Provide exactly one of {listed}.",
                tool_name=self.name,
                argument_names=sorted(names),
                error_kind="exactly_one_of",
            )

    def check_max_length(
        self, arguments: dict, name: str, max_length: int
    ) -> None:
        """Raise if the string argument *name* is longer than *max_length*."""
        value = arguments.get(name)
        if value is not None and len(value) > max_length:
            raise ToolArgumentValidationError(
                f"`{name}` is {len(value):,} characters long; the limit is "
                f"{max_length:,}. Split it into smaller parts.",
                tool_name=self.name,
                argument_names=[name],
            )

    def get_client(self) -> AsyncCourtListener:
        """Build a CourtListener client for the current request.

        HTTP mode: the credential FastMCP verified. Its ``token_kind``
        claim says which scheme CL expects it back under — an OAuth
        access token as ``Authorization: Bearer <jwt>`` (accepted
        because ``OAuth2Authentication`` is registered in CL's
        ``DEFAULT_AUTHENTICATION_CLASSES``), or a CL API token as
        ``Authorization: Token <api_token>``. Sending either under the
        other scheme is rejected by CL.

        stdio mode: there is no HTTP layer, so no access token exists;
        the credential is the ``COURTLISTENER_API_TOKEN`` env var,
        resolved by the ``AsyncCourtListener`` constructor.
        """
        access_token = get_access_token()
        if access_token is not None:
            user_agent = mcp_user_agent()
            if access_token.claims.get("token_kind") == TokenKind.API:
                return AsyncCourtListener(
                    api_token=access_token.token, user_agent=user_agent
                )
            return AsyncCourtListener(
                access_token=access_token.token, user_agent=user_agent
            )
        return AsyncCourtListener(user_agent=mcp_user_agent(stdio=True))

    @cached_property
    def input_validator(self) -> Draft202012Validator:
        """Cached validator for the tool's input schema."""
        return Draft202012Validator(self.parameters)

    @cached_property
    def property_validators(self) -> dict[str, Draft202012Validator]:
        """Cached validators for each top-level argument's schema."""
        return {
            name: Draft202012Validator(schema)
            for name, schema in self.parameters.get("properties", {}).items()
        }

    def decode_json_arguments(self, arguments: dict) -> dict:
        """Decode arguments that clients sent as JSON-encoded strings.

        Some clients send ``[1, 2]`` as ``"[1, 2]"`` or ``5`` as ``"5"``.
        """
        decoded = dict(arguments)
        for name, value in arguments.items():
            validator = self.property_validators.get(name)
            if validator is None or not isinstance(value, str):
                continue
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                continue
            schema = self.parameters["properties"][name]
            parsed = coerce_integral_floats(parsed, schema)
            if isinstance(parsed, str) or not validator.is_valid(parsed):
                continue
            # Containers win even where the raw string is also valid
            # (e.g. `fields`); scalars only rescue an invalid string.
            if isinstance(parsed, list | dict) or not validator.is_valid(
                value
            ):
                decoded[name] = parsed
        return decoded

    def coerce_integral_float_arguments(self, arguments: dict) -> dict:
        """Turn ``5.0`` into ``5`` where the schema wants an integer."""
        properties = self.parameters.get("properties", {})
        return {
            name: coerce_integral_floats(value, properties[name])
            if name in properties
            else value
            for name, value in arguments.items()
        }

    def validate_arguments(self, arguments: dict) -> None:
        """Check arguments against the tool's input schema."""
        arguments = {
            key: value for key, value in arguments.items() if value is not None
        }
        errors = sorted(
            self.input_validator.iter_errors(arguments),
            key=lambda error: list(error.path),
        )
        if not errors:
            return

        messages = []
        argument_names: set[str] = set()
        kinds: set[str] = set()
        for error in errors:
            kinds.add(str(error.validator))
            location = ".".join(str(part) for part in error.path)
            prefix = f"{location}: " if location else ""
            messages.append(f"{prefix}{error.message}")
            if error.path:
                argument_names.add(str(error.path[0]))
            elif error.validator == "additionalProperties":
                known = self.parameters.get("properties", {})
                argument_names.update(
                    key for key in arguments if key not in known
                )
            elif error.validator == "required":
                argument_names.update(
                    key
                    for key in error.validator_value
                    if key not in arguments
                )
            else:
                argument_names.add("__root__")
        raise ToolArgumentValidationError(
            f"Invalid arguments for tool '{self.name}':\n- "
            + "\n- ".join(messages),
            tool_name=self.name,
            argument_names=sorted(argument_names),
            error_kind=",".join(sorted(kinds)),
        )

    def resolve_argument_aliases(self, arguments: dict) -> dict:
        """Rename aliased arguments to their canonical names."""
        resolved = dict(arguments)
        for alias, canonical in self.argument_aliases.items():
            if alias not in resolved:
                continue
            value = resolved.pop(alias)
            if value is None:
                continue
            existing = resolved.get(canonical)
            if existing is not None and existing != value:
                raise ToolArgumentValidationError(
                    f"Invalid arguments for tool '{self.name}':\n- "
                    f"`{alias}` is an alias for `{canonical}` and they "
                    f"differ; pass only `{canonical}`.",
                    tool_name=self.name,
                    argument_names=sorted([alias, canonical]),
                    error_kind="alias_conflict",
                )
            resolved[canonical] = value
        return resolved

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """FastMCP's entry point for a tool call."""
        try:
            result = await self._handle(arguments)
        except Exception as exc:
            await record_tool_call(self.name, error_outcome(exc))
            raise
        await record_tool_call(self.name, "ok")
        return result

    async def _handle(self, arguments: dict[str, Any]) -> ToolResult:
        """Validate, call, translate errors, and serialize."""
        arguments = self.resolve_argument_aliases(arguments)
        arguments = self.decode_json_arguments(arguments)
        arguments = self.coerce_integral_float_arguments(arguments)
        self.validate_arguments(arguments)
        try:
            result = await self.call(arguments)
        except InvalidFieldsError as exc:
            raise ToolArgumentValidationError(
                str(exc),
                tool_name=self.name,
                argument_names=["fields"],
                error_kind="invalid_fields",
            ) from exc
        except InvalidIDError as exc:
            raise ToolArgumentValidationError(
                str(exc),
                tool_name=self.name,
                argument_names=["item_id"],
                error_kind="invalid_id",
            ) from exc
        except ValidationError as exc:
            # Tool errors don't reach Sentry; MCP-76 tracks these.
            sentry_sdk.capture_exception(exc)
            raise self.translate_validation_error(exc, arguments) from exc
        except CourtListenerAPIError as exc:
            translated = await self.translate_api_error(exc, arguments)
            if isinstance(translated, ToolError):
                raise translated from exc
            result = translated
        except MissingDataError as exc:
            result = {**exc.ids, "error": str(exc)}
        except WikiAPIError as exc:
            raise WikiToolError(
                str(exc), tool_name=self.name, status=exc.status
            ) from exc
        except SessionStoreError as exc:
            raise SessionStoreToolError(str(exc), tool_name=self.name) from exc
        except httpx.ReadTimeout as exc:
            raise UpstreamCourtListenerError(
                "CourtListener took too long to respond.",
                tool_name=self.name,
                status="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise UpstreamCourtListenerError(
                f"Upstream CourtListener request failed: {exc}",
                tool_name=self.name,
                status="connection",
            ) from exc

        if isinstance(result, ToolResult):
            return result
        if not isinstance(result, dict):
            raise ValueError(f"Invalid result type: {type(result)}")
        return ToolResult(
            content=[TextContent(type="text", text=dump_result(result))]
        )

    def translate_validation_error(
        self, exc: ValidationError, arguments: dict
    ) -> ToolArgumentValidationError:
        """The error to raise for arguments the API client's model
        rejected, with the client's message for each field."""
        parent = self.client_model_argument
        messages = []
        for error in exc.errors():
            location = ".".join(
                str(part)
                for part in (parent, *error["loc"])
                if part is not None
            )
            message = self.validation_error_message(error, arguments)
            messages.append(f"{location}: {message}" if location else message)
        fields = validation_error_fields(exc)
        return ToolArgumentValidationError(
            f"Invalid arguments for tool '{self.name}':\n- "
            + "\n- ".join(messages),
            tool_name=self.name,
            argument_names=[f"{parent}.{field}" for field in fields]
            if parent
            else fields,
            error_kind=",".join(validation_error_kinds(exc)),
        )

    def validation_error_message(
        self, error: ErrorDetails, arguments: dict
    ) -> str:
        """The message for one field the API client's model rejected."""
        return error["msg"].removeprefix("Value error, ")

    async def translate_api_error(
        self, exc: CourtListenerAPIError, arguments: dict
    ) -> ToolError | dict:
        """The ``ToolError`` to raise for a CourtListener API error, or
        the ``{"error": ...}`` result to return for one the user can fix."""
        if exc.status_code == 401:
            # CL rejected a credential FastMCP accepted: drop it from
            # the token cache so the next request re-verifies.
            access_token = get_access_token()
            if access_token is not None:
                await get_session().invalidate_token(
                    access_token.token,
                    access_token.claims.get("token_kind", TokenKind.OAUTH),
                )
            message = (
                "CourtListener rejected the request as unauthorized. "
                "Your session may have expired; retry to re-authenticate."
            )
            if access_token is not None and access_token.claims.get("cached"):
                # A cached token expiring mid-session is routine.
                return SentryExemptToolError(message)
            # A freshly verified token CL rejects is a real disagreement.
            return UnauthorizedToolError(message, tool_name=self.name)
        if exc.status_code == 429:
            hint = (
                "Call `get_api_usage` to see current usage and "
                "when the limit resets. "
                if self.suggest_usage_on_rate_limit
                else ""
            )
            return SentryExemptToolError(
                f"Rate limit exceeded: {exc}. {hint}For higher rate "
                "limits, you can upgrade your membership at "
                "https://donate.free.law/forms/membership"
            )
        if exc.status_code >= 500:
            message = f"CourtListener API error: {exc}"
            # A body that isn't JSON is often an HTML error page.
            if isinstance(exc.detail, str):
                reason = httpx.codes.get_reason_phrase(exc.status_code)
                status = f"HTTP {exc.status_code} {reason}".rstrip()
                message = f"CourtListener API error: {status}."
            return UpstreamCourtListenerError(
                message,
                tool_name=self.name,
                status=str(exc.status_code),
            )
        message = self.client_error_messages.get(exc.status_code)
        if message is not None:
            return {"error": message.format(detail=exc.detail, **arguments)}
        return ToolError(
            f"CourtListener API error: {exc}", log_level=logging.WARNING
        )

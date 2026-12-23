from functools import cache
from typing import Any, ClassVar

from courtlistener.models import ENDPOINTS
from mcp.types import ToolAnnotations
from pydantic_core import ErrorDetails

from courtlistener_mcp.lib.opinions import add_opinion_ids
from courtlistener_mcp.lib.results import (
    collect_results,
    filter_results_by_fields,
    normalize_fields,
    omit_result_fields,
    prepare_count,
    prepare_has_more_str,
    prepare_query_id,
    search_omit_fields,
)
from courtlistener_mcp.lib.schema import num_results_property, prepare_filter
from courtlistener_mcp.settings import DEFAULT_NUM_RESULTS
from courtlistener_mcp.tools.base import MCPTool


@cache
def search_filter_types() -> dict[str, list[str]]:
    """The search types each search filter applies to."""
    filter_types: dict[str, list[str]] = {}
    for endpoint_name, endpoint in ENDPOINTS.items():
        if endpoint_name.endswith("_search"):
            properties = endpoint.model_json_schema()["properties"]
            search_type = properties["type"]["const"]
            for filter_name in properties:
                if filter_name != "type":
                    filter_types.setdefault(filter_name, []).append(
                        search_type
                    )
    return filter_types


class SearchTool(MCPTool):
    """Search for case law, dockets, judges, and oral arguments.

    `absolute_url` is a relative path; prefix it with
    `https://www.courtlistener.com`. Pass IDs, not URLs, to other tools.

    RECAP results include Supreme Court documents, whose `id` is null: use
    their `uid` instead.
    """

    name: str = "search"
    argument_aliases: ClassVar[dict[str, str]] = {"query": "q"}
    annotations: ToolAnnotations = ToolAnnotations(
        title="Search",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )

    def get_input_schema(self) -> dict:
        """Get the input schema for the search tool."""
        search_endpoint = ENDPOINTS["search"]
        search_properties: dict[str, dict[str, Any]] = (
            search_endpoint.model_json_schema()["properties"]
        )
        filter_types = search_filter_types()

        updated_properties: dict[str, Any] = {
            "fields": {
                "anyOf": [
                    {"items": {"type": "string"}, "type": "array"},
                    {"type": "string"},
                    {"type": "null"},
                ],
                "description": (
                    "Filter which fields are returned. Use the field names "
                    "as they appear in search results (e.g. `caseName`, "
                    "`dateFiled`), which differ from the API field names "
                    "used by `call_endpoint` and `get_endpoint_item`."
                ),
            },
            "num_results": num_results_property(),
            "include_parties": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Include the attorney, firm and party lists (and their "
                    "ids) on docket and RECAP results. They can be very "
                    "large."
                ),
            },
        }
        for filter_name, filter in list(search_properties.items()):
            # Add the valid types to the description
            if filter_name != "type":
                search_types = filter_types.get(filter_name, [])
                filter["description"] = (
                    filter.get("description", "")
                    + "\n\n"
                    + f"Valid when type in: {search_types}"
                ).strip()
            default = filter.get("default")
            prepared = prepare_filter(
                filter,
                endpoint_id="search",
                field_name=filter_name,
            )
            if default is not None:
                prepared["default"] = default
            updated_properties[filter_name] = prepared
        return {
            "type": "object",
            "properties": updated_properties,
            "additionalProperties": False,
        }

    def validation_error_message(
        self, error: ErrorDetails, arguments: dict
    ) -> str:
        """Name the types a filter applies to when it doesn't apply to
        the one searched."""
        loc = error["loc"]
        search_types = search_filter_types().get(str(loc[0])) if loc else None
        if error["type"] == "extra_forbidden" and search_types:
            search_type = (
                arguments.get("type")
                or ENDPOINTS["search"].model_fields["type"].default
            )
            return (
                f"not a filter for type '{search_type}'. "
                f"Valid when type in: {search_types}"
            )
        return super().validation_error_message(error, arguments)

    async def call(self, arguments: dict) -> dict:
        """Call the search tool."""
        async with self.get_client() as client:
            fields = normalize_fields(arguments.pop("fields", None))
            num_results = arguments.pop("num_results", DEFAULT_NUM_RESULTS)
            include_parties = arguments.pop("include_parties", False)

            response = client.search.list(**arguments)
            omit_fields = search_omit_fields(
                arguments.get("type"), fields, include_parties
            )
            results = await collect_results(response, num_results)
            add_opinion_ids(results)

            query_id = await prepare_query_id(
                response, fields=fields, omit_fields=omit_fields
            )
            current_page = await response.get_current_page()
            filtered_results, missing_fields = filter_results_by_fields(
                results, fields
            )
            omit_result_fields(filtered_results, omit_fields)

            outputs = {
                "query_id": query_id,
                **prepare_count(current_page.count, query_id),
                "results": filtered_results,
            }

            if missing_fields:
                outputs["missing_fields"] = (
                    f"WARNING: Some fields in {fields} not found in results.\n\n"
                    f"Available fields: {', '.join(results[0].keys())}"
                )

            has_more_str = await prepare_has_more_str(response, query_id)
            if has_more_str is not None:
                outputs["has_more"] = has_more_str

            return outputs

from typing import ClassVar

from mcp.types import ToolAnnotations

from courtlistener_mcp.lib.results import (
    collect_results,
    prepare_count,
    prepare_has_more_str,
    prepare_query_id,
)
from courtlistener_mcp.lib.schema import (
    endpoint_id_property,
    endpoint_name,
    num_results_property,
)
from courtlistener_mcp.settings import DEFAULT_NUM_RESULTS
from courtlistener_mcp.tools.base import MCPTool


class CallEndpointTool(MCPTool):
    """Call CourtListener API endpoint.

    Use this for additional API endpoints which do not have a
    dedicated MCP tool. These endpoints are distinct from the
    search endpoint and often include more detailed metadata.
    """

    name: str = "call_endpoint"
    client_model_argument: ClassVar[str | None] = "query"
    annotations: ToolAnnotations = ToolAnnotations(
        title="Call API Endpoint",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )

    def get_input_schema(self) -> dict:
        """Get the input schema for the call_endpoint tool."""
        return {
            "type": "object",
            "properties": {
                "endpoint_id": endpoint_id_property("The endpoint to call."),
                "query": {
                    "type": "object",
                    "description": (
                        "Should match the endpoint schema returned by the "
                        "`get_endpoint_schema` tool. Every endpoint "
                        "parameter goes in here, including `fields` — "
                        "unlike the `search` tool, this tool takes no "
                        "top-level `fields` argument. Do not put "
                        "`page_size` or `num_results` in here; to control "
                        "how many results come back, use the top-level "
                        "`num_results` argument."
                    ),
                    "additionalProperties": True,
                },
                "num_results": num_results_property(),
            },
            "required": ["endpoint_id"],
            "additionalProperties": False,
        }

    async def call(self, arguments: dict) -> dict:
        """Call the call_endpoint tool."""
        endpoint_id = arguments["endpoint_id"]
        query = dict(arguments.get("query") or {})
        # Django REST Framework's default name for `order_by`.
        if "ordering" in query and "order_by" not in query:
            query["order_by"] = query.pop("ordering")
        num_results = arguments.get("num_results", DEFAULT_NUM_RESULTS)
        resource_name = endpoint_name(endpoint_id)
        async with self.get_client() as client:
            resource = getattr(client, resource_name)
            response = resource.list(**query)

            results = await collect_results(response, num_results)
            query_id = await prepare_query_id(response)
            current_page = await response.get_current_page()

            outputs = {
                "query_id": query_id,
                **prepare_count(current_page.count, query_id),
                "results": results,
            }

            has_more_str = await prepare_has_more_str(response, query_id)
            if has_more_str is not None:
                outputs["has_more"] = has_more_str
            return outputs

from typing import ClassVar

from mcp.types import ToolAnnotations

from courtlistener_mcp.tools.base import MCPTool


class CreateSearchAlertTool(MCPTool):
    """Create a search alert on CourtListener.

    Use `call_endpoint` with endpoint_id "alerts" to list existing alerts.
    """

    name: str = "create_search_alert"
    annotations: ToolAnnotations = ToolAnnotations(
        title="Create Search Alert",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
    client_error_messages: ClassVar[dict[int, str]] = {
        400: "Could not create search alert: {detail}"
    }

    def get_input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "A name for the alert.",
                },
                "query": {
                    "anyOf": [{"type": "string"}, {"type": "object"}],
                    "description": (
                        "Search query as a URL query string "
                        '(e.g. "q=test&court=scotus") or a structured dict '
                        '(e.g. {"q": "test", "court": "scotus"}). '
                        "The alert's type is the query's `type`, defaulting "
                        'to "o" (opinions); "oa" is oral arguments. For a '
                        'RECAP query (`type` "r" or "d"), `alert_type` '
                        "sets it instead."
                    ),
                },
                "rate": {
                    "type": "string",
                    "enum": ["rt", "dly", "wly", "mly", "off"],
                    "description": (
                        "Alert frequency: "
                        '"rt" (real time), "dly" (daily), "wly" (weekly), '
                        '"mly" (monthly), or "off" (disabled).'
                    ),
                },
                "alert_type": {
                    "type": "string",
                    "enum": ["r", "d"],
                    "description": (
                        'Required for a RECAP query (`type` "r" or "d") and '
                        'used only for one: "d" alerts on new cases only, '
                        '"r" on new cases and filings.'
                    ),
                },
            },
            "required": ["name", "query", "rate"],
            "additionalProperties": False,
        }

    async def call(self, arguments: dict) -> dict:
        name = arguments["name"]
        query = arguments["query"]
        rate = arguments["rate"]
        alert_type = arguments.get("alert_type")

        async with self.get_client() as client:
            return await client.alerts.create(
                name=name,
                query=query,
                rate=rate,
                alert_type=alert_type,
            )

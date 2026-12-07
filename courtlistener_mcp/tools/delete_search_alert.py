from typing import ClassVar

from mcp.types import ToolAnnotations

from courtlistener_mcp.tools.base import MCPTool


class DeleteSearchAlertTool(MCPTool):
    """Delete a search alert on CourtListener.

    Use `call_endpoint` with endpoint_id "alerts" to list existing alerts.
    """

    name: str = "delete_search_alert"
    annotations: ToolAnnotations = ToolAnnotations(
        title="Delete Search Alert",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    )
    client_error_messages: ClassVar[dict[int, str]] = {
        404: "No alert found with id {id}."
    }

    def get_input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "id": {
                    "type": "integer",
                    "description": "The ID of the search alert to delete.",
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        }

    async def call(self, arguments: dict) -> dict:
        alert_id = arguments["id"]

        async with self.get_client() as client:
            await client.alerts.delete(alert_id)
            return {"message": f"Deleted search alert {alert_id}."}

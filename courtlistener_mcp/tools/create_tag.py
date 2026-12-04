from typing import ClassVar

from courtlistener.exceptions import CourtListenerAPIError
from mcp.types import ToolAnnotations

from courtlistener_mcp.lib.tags import TAG_PROPERTIES, is_duplicate
from courtlistener_mcp.tools.base import MCPTool


class CreateTagTool(MCPTool):
    """Create a tag on CourtListener: a named collection of dockets.

    Tags are private unless published. Returns the new tag; pass its
    `id` to `add_docket_to_tag` to add dockets to it.

    Use `call_endpoint` with endpoint_id "tags" to list tags. The list
    includes other users' published tags, which can be read but not
    changed; `published=false` lists only the user's own private tags.
    """

    name: str = "create_tag"
    annotations: ToolAnnotations = ToolAnnotations(
        title="Create Tag",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
    client_error_messages: ClassVar[dict[int, str]] = {
        400: "Could not create tag: {detail}"
    }

    def get_input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": TAG_PROPERTIES,
            "required": ["name"],
            "additionalProperties": False,
        }

    async def call(self, arguments: dict) -> dict:
        name = arguments["name"]

        async with self.get_client() as client:
            try:
                return await client.tags.create(
                    name=name,
                    title=arguments.get("title"),
                    description=arguments.get("description"),
                    published=arguments.get("published"),
                )
            except CourtListenerAPIError as e:
                if is_duplicate(e):
                    return {"error": f"You already have a tag named {name!r}."}
                raise

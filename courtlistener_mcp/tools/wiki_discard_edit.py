from mcp.types import ToolAnnotations

from courtlistener_mcp.exceptions import SessionUnavailableError, WikiAPIError
from courtlistener_mcp.lib.views import WIKI_EDIT_VIEW
from courtlistener_mcp.session import get_session
from courtlistener_mcp.tools.base import WikiTool


class WikiDiscardEditTool(WikiTool):
    """Drop a proposed wiki change the user discarded in the review view,
    so the view can't save it if it's shown again.

    Called by the review view when the user clicks Discard, not by the
    model.
    """

    name: str = "wiki_discard_edit"
    annotations: ToolAnnotations = ToolAnnotations(
        title="Discard Reviewed Wiki Change",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    meta: dict | None = WIKI_EDIT_VIEW.app_tool_meta()

    def get_input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {"token": {"type": "string"}},
            "required": ["token"],
            "additionalProperties": False,
        }

    async def call_wiki(self, arguments: dict) -> dict:
        try:
            await get_session().pop_wiki_edit(arguments["token"])
        except SessionUnavailableError as exc:
            raise WikiAPIError(
                "The change couldn't be dropped just now; it expires on its "
                "own within 30 minutes.",
                "store",
            ) from exc
        return {"message": "Discarded. Nothing was saved."}

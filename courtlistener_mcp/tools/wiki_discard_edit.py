from mcp.types import ToolAnnotations

from courtlistener_mcp.exceptions import (
    SessionStoreError,
    SessionUnavailableError,
)
from courtlistener_mcp.lib.views import app_tool_meta
from courtlistener_mcp.lib.wiki_edits import TOKEN_PROPERTY
from courtlistener_mcp.session import get_session
from courtlistener_mcp.settings import WIKI_EDIT_SCOPES, WIKI_EDIT_TTL_SECONDS
from courtlistener_mcp.tools.base import MCPTool


class WikiDiscardEditTool(MCPTool):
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
    meta: dict | None = app_tool_meta()
    required_scopes = WIKI_EDIT_SCOPES

    def get_input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {"token": TOKEN_PROPERTY},
            "required": ["token"],
            "additionalProperties": False,
        }

    async def call(self, arguments: dict) -> dict:
        """Says whether there was a proposal to drop (``discarded``), and
        whether a try to save it may have gone through (``maybe_saved``),
        so the view doesn't tell the user nothing was saved when that's
        not known. A proposal no longer waiting may have been saved, by
        this view or another, so it's ``maybe_saved``."""
        try:
            proposal = await get_session().discard_wiki_edit(
                arguments["token"]
            )
        except SessionUnavailableError as exc:
            raise SessionStoreError(
                "The change couldn't be dropped just now; it expires on its "
                f"own within {WIKI_EDIT_TTL_SECONDS // 60} minutes."
            ) from exc
        if proposal is None:
            return {
                "message": "It was no longer waiting to be saved: it "
                "expired, was already saved or discarded, or the connector "
                "was reconnected since.",
                "discarded": False,
                "maybe_saved": True,
            }
        if proposal.get("uncertain"):
            return {
                "message": "Discarded, but an earlier try to save it may "
                "have gone through. Check the page.",
                "discarded": True,
                "maybe_saved": True,
            }
        return {
            "message": "Discarded. Nothing was saved.",
            "discarded": True,
            "maybe_saved": False,
        }

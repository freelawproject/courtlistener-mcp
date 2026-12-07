import asyncio
import time
from urllib.parse import quote

from mcp.types import ToolAnnotations

from courtlistener_mcp.exceptions import SessionUnavailableError, WikiAPIError
from courtlistener_mcp.lib.views import WIKI_EDIT_VIEW
from courtlistener_mcp.lib.wiki import wiki_get, wiki_page_url, wiki_write
from courtlistener_mcp.lib.wiki_edits import (
    GONE_MESSAGE,
    MAYBE_SAVED_MESSAGE,
    RETRY_HINT,
    already_saved,
    may_have_saved,
    save_may_succeed_later,
)
from courtlistener_mcp.session import get_session
from courtlistener_mcp.tools.base import WikiTool


class WikiConfirmEditTool(WikiTool):
    """Save a new wiki page or an edit the user approved in the review
    view.

    Called by the review view when the user clicks Save, not by the model.
    """

    name: str = "wiki_confirm_edit"
    annotations: ToolAnnotations = ToolAnnotations(
        title="Save Reviewed Wiki Change",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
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
        session = get_session()
        token = arguments["token"]
        try:
            proposal = await session.pop_wiki_edit(token)
        except SessionUnavailableError as exc:
            # The pop may or may not have run, so promise nothing: a
            # second try either saves or finds the change gone.
            raise WikiAPIError(
                "The change couldn't be read just now; you can try saving "
                "again.",
                "store",
            ) from exc
        if proposal is None:
            raise WikiAPIError(
                f"{GONE_MESSAGE}: it expired, or was already saved or "
                "discarded. Check the page before asking for it to be "
                "proposed again.",
                "410",
            )
        body = dict(proposal)
        action = body.pop("action", "edit")
        expires_at = body.pop("expires_at", 0)
        # Set when an earlier try failed in a way that may have saved it.
        uncertain = body.pop("uncertain", False)
        renames = body.pop("renames", True)
        path = body.pop("path", None)
        try:
            if action == "create":
                page = await wiki_write("POST", "pages/", body)
            else:
                page = await wiki_write(
                    "PATCH", f"pages/{quote(path, safe='/')}", body
                )
        except asyncio.CancelledError:
            # The view gave up waiting and cancelled: the edit may have
            # been sent, so it's put back, for a retry to settle.
            if action != "create":
                await asyncio.shield(
                    self.put_back(token, proposal, expires_at, True)
                )
            raise
        except WikiAPIError as exc:
            if uncertain and already_saved(exc):
                # The wiki makes that check first, so the page has the
                # change: an earlier try saved it after all.
                return await self.saved_already(path, proposal)
            # A try that failed partway may have saved it, and so may an
            # earlier one, whatever stopped this one.
            maybe = may_have_saved(exc) or uncertain
            if not save_may_succeed_later(exc, action):
                if maybe:
                    raise self.maybe_saved(
                        exc, self.why_final(exc, action, renames)
                    ) from exc
                raise
            match await self.put_back(token, proposal, expires_at, maybe):
                case "kept":
                    raise WikiAPIError(
                        f"{exc} {RETRY_HINT}", exc.status, code=exc.code
                    ) from exc
                case "expired":
                    why = "It has expired, so it can't be tried again."
                case "discarded":
                    why = "It was discarded meanwhile."
                case _:
                    why = "It couldn't be kept to try again."
            if maybe:
                raise self.maybe_saved(exc, why) from exc
            raise WikiAPIError(
                f"{exc} {why} Ask for it to be proposed again.",
                exc.status,
                code=exc.code,
            ) from exc
        return self.saved(page)

    @staticmethod
    async def put_back(
        token: str, proposal: dict, expires_at: int, uncertain: bool
    ) -> str:
        """Put *proposal* back for another try, for the time it had left:
        ``"kept"``, or why not (``"expired"``, ``"discarded"`` meanwhile,
        or ``"store"`` down)."""
        left = int(expires_at - time.time())
        if left < 1:
            return "expired"
        kept = {**proposal, "uncertain": uncertain}
        try:
            restored = await get_session().restore_wiki_edit(token, kept, left)
        except SessionUnavailableError:
            return "store"
        return "kept" if restored else "discarded"

    @staticmethod
    def why_final(exc: WikiAPIError, action: str, renames: bool) -> str:
        """Why a save that may have gone through can't be tried again."""
        if action == "create":
            return (
                "It can't be tried again: a second create could make the "
                "page twice."
            )
        if exc.status == "404":
            return (
                "The page is no longer at its old path"
                + (
                    ", as it wouldn't be if that try renamed it"
                    if renames
                    else ""
                )
                + "."
            )
        return "It can't be tried again."

    @staticmethod
    def maybe_saved(exc: WikiAPIError, why: str) -> WikiAPIError:
        """The error for a save *exc* leaves in doubt that can't be tried
        again to settle it, for *why*: reported as neither a save nor a
        failure, so the user checks the page before it's proposed again."""
        return WikiAPIError(
            f"{MAYBE_SAVED_MESSAGE}. {exc} {why} Check the page before "
            "asking for it to be proposed again.",
            exc.status,
            code=exc.code,
        )

    @classmethod
    async def saved_already(cls, path: str, proposal: dict) -> dict:
        """The save of *proposal*, which the page at *path* already has;
        without its revision if the page can't be read."""
        try:
            page = await wiki_get(f"pages/{quote(path, safe='/')}", raw="true")
        except WikiAPIError:
            page = {"path": path, "title": proposal.get("title")}
        return cls.saved(page)

    @staticmethod
    def saved(page: dict) -> dict:
        return {
            "path": page.get("path"),
            "title": page.get("title"),
            "revision": page.get("revision"),
            "url": wiki_page_url(page["path"]) if page.get("path") else None,
        }

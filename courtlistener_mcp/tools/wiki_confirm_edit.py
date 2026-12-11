import time
from urllib.parse import quote

from mcp.types import ToolAnnotations

from courtlistener_mcp.exceptions import (
    SessionStoreError,
    SessionUnavailableError,
    WikiAPIError,
)
from courtlistener_mcp.lib.views import app_tool_meta
from courtlistener_mcp.lib.wiki import (
    sentence,
    wiki_get,
    wiki_page_url,
    wiki_write,
)
from courtlistener_mcp.lib.wiki_edits import (
    GONE_MESSAGE,
    MAYBE_SAVED_MESSAGE,
    PROPOSE_AGAIN,
    RETRY_HINT,
    TOKEN_PROPERTY,
    already_saved,
    may_have_saved,
    save_may_succeed_later,
)
from courtlistener_mcp.session import get_session
from courtlistener_mcp.settings import WIKI_EDIT_SCOPES
from courtlistener_mcp.tools.base import MCPTool


class WikiConfirmEditTool(MCPTool):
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
        token = arguments["token"]
        try:
            proposal = await get_session().pop_wiki_edit(token)
        except SessionUnavailableError as exc:
            # The pop may or may not have run, so promise nothing: a
            # second try either saves it or finds it gone.
            raise SessionStoreError(
                "The change couldn't be read just now, so nothing was sent "
                "to the wiki. If it's still there, you can try saving again."
            ) from exc
        if proposal is None:
            raise WikiAPIError(
                f"{GONE_MESSAGE}: it expired, was already saved or "
                "discarded, or the connector was reconnected since. Check "
                "the page before asking for it to be proposed again.",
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
                raise WikiAPIError(
                    f"{sentence(str(exc))} {PROPOSE_AGAIN}",
                    exc.status,
                    code=exc.code,
                ) from exc
            match await self.put_back(token, proposal, expires_at, maybe):
                case "kept" if maybe:
                    raise WikiAPIError(
                        f"{MAYBE_SAVED_MESSAGE}. {sentence(str(exc))} If it "
                        f"was, saving again will say so. {RETRY_HINT}",
                        exc.status,
                        code=exc.code,
                    ) from exc
                case "kept":
                    raise WikiAPIError(
                        f"{sentence(str(exc))} {RETRY_HINT}",
                        exc.status,
                        code=exc.code,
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
                f"{sentence(str(exc))} {why} {PROPOSE_AGAIN}",
                exc.status,
                code=exc.code,
            ) from exc
        if not isinstance(page.get("path"), str):
            # The wiki said yes, but not to what.
            raise WikiAPIError(
                f"{MAYBE_SAVED_MESSAGE}: the wiki accepted it, but its "
                "answer didn't say where the page is. Check the page before "
                "asking for it to be proposed again.",
                "bad_response",
            )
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
            f"{MAYBE_SAVED_MESSAGE}. {sentence(str(exc))} {why} Check the "
            "page before asking for it to be proposed again.",
            exc.status,
            code=exc.code,
        )

    @classmethod
    async def saved_already(cls, path: str, proposal: dict) -> dict:
        """The save of *proposal*, which the page at *path* already has;
        without its revision if the page can't be read back."""
        page = None
        try:
            page = await wiki_get(f"pages/{quote(path, safe='/')}", raw="true")
        except (WikiAPIError, ValueError):
            pass
        if not isinstance(page, dict) or not isinstance(page.get("path"), str):
            page = {"path": path, "title": proposal.get("title")}
        return cls.saved(page)

    @staticmethod
    def saved(page: dict) -> dict:
        return {
            "path": page["path"],
            "title": page.get("title"),
            "revision": page.get("revision"),
            "url": wiki_page_url(page["path"]),
        }

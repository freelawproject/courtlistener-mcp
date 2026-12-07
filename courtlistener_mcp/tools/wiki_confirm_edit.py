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
    lf,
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
        session = get_session()
        try:
            proposal = await session.pop_wiki_edit(arguments["token"])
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
        try:
            if action == "create":
                page = await wiki_write("POST", "pages/", body)
            else:
                path = body.pop("path")
                page = await wiki_write(
                    "PATCH", f"pages/{quote(path, safe='/')}", body
                )
        except WikiAPIError as exc:
            if uncertain and exc.code == "conflict":
                # The page moved on since the proposal: perhaps to the
                # proposal itself, saved by the try that seemed to fail.
                page = await self.page_if_saved(proposal)
                if page is not None:
                    return self.saved(page)
            if uncertain and exc.status == "404":
                # A try that seemed to fail but renamed the page moved it.
                raise WikiAPIError(
                    f"{MAYBE_SAVED_MESSAGE}: an earlier try's answer was "
                    "lost, and the page is no longer at its old path, as "
                    "it wouldn't be if that try renamed it. Check the page "
                    "before asking for it to be proposed again.",
                    exc.status,
                    code=exc.code,
                ) from exc
            # A lock or rate limit refuses before saving; an outage or a
            # timeout may come after. Either may follow a try that did.
            may_have_saved = (
                exc.status == "connection"
                or exc.status.startswith("5")
                or (uncertain and save_may_succeed_later(exc, action))
            )
            # Put it back if the wiki may take it on a second try, for the
            # time it had left.
            left = int(expires_at - time.time())
            if not save_may_succeed_later(exc, action) or left < 1:
                if may_have_saved:
                    raise self.maybe_saved(
                        exc,
                        "It can't be tried again: a second create could "
                        "make the page twice."
                        if action == "create"
                        else "It has expired, so it can't be tried again.",
                    ) from exc
                raise
            kept = {**proposal, "uncertain": may_have_saved}
            try:
                await session.store_wiki_edit(arguments["token"], kept, left)
            except SessionUnavailableError:
                if may_have_saved:
                    raise self.maybe_saved(
                        exc, "It couldn't be kept to try again."
                    ) from exc
                raise WikiAPIError(
                    f"{exc} The change couldn't be kept, so ask for it to "
                    "be proposed again.",
                    exc.status,
                    code=exc.code,
                ) from exc
            raise WikiAPIError(
                f"{exc} {RETRY_HINT}", exc.status, code=exc.code
            ) from exc
        return self.saved(page)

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

    @staticmethod
    def saved(page: dict) -> dict:
        return {
            "path": page.get("path"),
            "title": page.get("title"),
            "revision": page.get("revision"),
            "url": wiki_page_url(page["path"]) if page.get("path") else None,
        }

    @staticmethod
    async def page_if_saved(proposal: dict) -> dict | None:
        """The page *proposal* edits, if it now has the proposal's title,
        content and data source; None if not, or if it can't be read."""
        path = proposal.get("path", "")
        try:
            page = await wiki_get(f"pages/{quote(path, safe='/')}", raw="true")
        except WikiAPIError:
            return None
        settings = ("title", "data_source_url", "data_source_ttl")
        if lf(page.get("content") or "") != lf(proposal["content"]) or any(
            field in proposal and page.get(field) != proposal[field]
            for field in settings
        ):
            return None
        return page

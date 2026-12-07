import asyncio
import logging
import time
from collections.abc import Awaitable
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
    STORE_FAILED_MESSAGE,
    TOKEN_PROPERTY,
    already_saved,
    may_have_saved,
    save_may_succeed_later,
)
from courtlistener_mcp.session import get_session
from courtlistener_mcp.tools.base import WikiTool

logger = logging.getLogger(__name__)

# How long a save waits to read back a page an earlier try saved: it's
# saved either way, and the answer has to reach the review view within the
# MCP Apps SDK's 60-second wait, after the save's own.
READ_BACK_SECONDS = 10

# Put-backs still running after the call that started them was cancelled,
# kept so they aren't garbage collected before they finish.
_put_backs: set[asyncio.Task] = set()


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
    meta: dict | None = app_tool_meta()
    writes = True

    def get_input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {"token": TOKEN_PROPERTY},
            "required": ["token"],
            "additionalProperties": False,
        }

    async def call_wiki(self, arguments: dict) -> dict:
        token = arguments["token"]
        proposal = await self.take(token)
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
        except asyncio.CancelledError:
            # The request was cancelled, as when the host's connection
            # drops (a cancel the host sends later doesn't reach this
            # call, which runs statelessly). The edit may have been sent,
            # so it's put back, for a retry to settle.
            if action != "create":
                await self.finish_despite_cancel(
                    self.put_back(token, proposal, expires_at, True),
                    "a cancelled save",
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
                raise WikiAPIError(
                    f"{sentence(str(exc))} {PROPOSE_AGAIN}",
                    exc.status,
                    code=exc.code,
                ) from exc
            # Shielded, so a cancel meanwhile can't lose the proposal: the
            # put-back finishes in the background.
            kept = self.held(
                self.put_back(token, proposal, expires_at, maybe),
                "a failed save",
            )
            match await asyncio.shield(kept):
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

    async def take(self, token: str) -> dict | None:
        """The proposal *token*, taken out of the store so it's saved only
        once; None if it's gone. A cancel can't lose it: the store may
        already have handed it over, so it's put back once it arrives."""
        pop = asyncio.ensure_future(get_session().pop_wiki_edit(token))
        try:
            return await asyncio.shield(pop)
        except asyncio.CancelledError:
            await self.finish_despite_cancel(
                self.put_back_when_taken(token, pop), "a cancelled take"
            )
            raise
        except SessionUnavailableError as exc:
            # The store may or may not have handed it over, so promise
            # nothing: a second try either saves it or finds it gone.
            raise SessionStoreError(
                f"{STORE_FAILED_MESSAGE}. If it's still there, you can try "
                "saving again."
            ) from exc

    @classmethod
    async def put_back_when_taken(
        cls, token: str, pop: Awaitable[dict | None]
    ) -> str:
        """Put back the proposal *pop* takes for *token*, once it does."""
        proposal = await pop
        if proposal is None:
            return "gone"
        return await cls.put_back(
            token,
            proposal,
            proposal.get("expires_at", 0),
            proposal.get("uncertain", False),
        )

    @staticmethod
    def held(work: Awaitable[str], what: str) -> asyncio.Task:
        """*work*, a put-back after *what*, as a task kept until it's done,
        so it finishes even if the call waiting for it is cancelled, and
        logged if it fails or doesn't keep the proposal."""

        def done(task: asyncio.Task) -> None:
            _put_backs.discard(task)
            if task.cancelled():
                logger.warning("The put-back after %s was cancelled.", what)
            elif (exc := task.exception()) is not None:
                logger.warning(
                    "The put-back after %s failed.", what, exc_info=exc
                )
            elif task.result() != "kept":
                logger.info(
                    "The put-back after %s didn't keep it: %s.",
                    what,
                    task.result(),
                )

        task = asyncio.ensure_future(work)
        _put_backs.add(task)
        task.add_done_callback(done)
        return task

    @classmethod
    async def finish_despite_cancel(
        cls, work: Awaitable[str], what: str
    ) -> None:
        """Let *work*, a put-back after *what*, finish though the call that
        started it was cancelled (see ``held``). It's waited for if the
        cancel came once, as from ``Task.cancel``, so a retry finds it done;
        a cancel scope that cancels again at once (anyio's, as the MCP SDK
        uses) leaves it to finish in the background. Either way the caller
        goes on to raise its cancellation, whatever *work* raised."""
        task = cls.held(work, what)
        try:
            await asyncio.shield(task)
        except (Exception, asyncio.CancelledError):
            # Logged when it's done.
            pass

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
            async with asyncio.timeout(READ_BACK_SECONDS):
                page = await wiki_get(
                    f"pages/{quote(path, safe='/')}", raw="true"
                )
        except (WikiAPIError, ValueError, TimeoutError):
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

"""Proposed wiki changes, which the user reviews before they're saved:
applying edits to a page's source, rendering previews, and the proposal
the review view is sent."""

import secrets
import time

from courtlistener_mcp.exceptions import (
    SessionUnavailableError,
    ToolArgumentValidationError,
    WikiAPIError,
)
from courtlistener_mcp.lib.wiki import wiki_write
from courtlistener_mcp.session import WIKI_EDIT_TTL_SECONDS, get_session

# The key under the tool result's ``_meta`` that carries the proposed edit
# to the review view. Hosts hand a result's ``_meta`` to the view, not to
# the model, so the confirmation token stays out of the model's reach.
PROPOSAL_META_KEY = "courtlistener/wikiEditProposal"

# Ends the error a save gets when the wiki may take it on a second try:
# the proposal is kept, and the review view, which looks for this text,
# lets the user click Save again.
RETRY_HINT = "The change is kept, so you can try saving again."

# Starts the error a save gets when its proposal is gone: it expired, or
# was saved or discarded already. The review view looks for this text, so
# it doesn't report a failure for a change that may have been saved.
GONE_MESSAGE = "This change is no longer waiting to be saved"

# Starts the error a save gets when a try may have saved it but it can't
# be tried again to find out: a create, or a proposal that couldn't be
# kept. The review view looks for this text too, and reports it as
# neither saved nor failed.
MAYBE_SAVED_MESSAGE = "This change may already have been saved"

# The wiki's limits on the text fields it strips and requires.
TITLE_MAX_LENGTH = 255
CHANGE_MESSAGE_MAX_LENGTH = 500


def invalid(
    message: str, tool_name: str, argument_names: list[str], error_kind: str
) -> ToolArgumentValidationError:
    """A bad argument to a wiki write tool, worded as the other tools'
    argument errors are."""
    return ToolArgumentValidationError(
        f"Invalid arguments for tool '{tool_name}':\n- {message}",
        tool_name=tool_name,
        argument_names=argument_names,
        error_kind=error_kind,
    )


def checked_text(
    value: str,
    field: str,
    tool_name: str,
    *,
    max_length: int | None = None,
    strip: bool = True,
) -> str:
    """*value* as the wiki would take it for *field*: stripped (unless
    *strip* is false, as for page content), not empty when stripped, at
    most *max_length* characters, and storable. Checked here so a change
    the wiki is sure to refuse isn't shown to the user for review, only to
    be refused when they save it."""
    if strip:
        value = value.strip()
        if not value:
            raise invalid(
                f"`{field}` can't be empty.", tool_name, [field], "empty_text"
            )
    if max_length is not None and len(value) > max_length:
        raise invalid(
            f"`{field}` is {len(value):,} characters long; the wiki allows "
            f"{max_length:,}.",
            tool_name,
            [field],
            "text_too_long",
        )
    if "\x00" in value:
        raise invalid(
            f"`{field}` can't contain NUL characters.",
            tool_name,
            [field],
            "invalid_text",
        )
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise invalid(
            f"`{field}` isn't valid Unicode.",
            tool_name,
            [field],
            "invalid_text",
        ) from None
    return value


async def store_proposal(proposal: dict) -> tuple[str, int]:
    """Keep *proposal* for the user to review, under a new single-use
    token; returns the token and when the proposal expires."""
    token = secrets.token_urlsafe(24)
    expires_at = int(time.time()) + WIKI_EDIT_TTL_SECONDS
    try:
        await get_session().store_wiki_edit(
            token, {**proposal, "expires_at": expires_at}
        )
    except SessionUnavailableError as exc:
        raise WikiAPIError(
            "The change couldn't be kept for review just now. Try again "
            "in a moment.",
            "store",
        ) from exc
    return token, expires_at


def checked_change(arguments: dict, tool_name: str) -> dict:
    """*arguments* with the text fields a create or an edit sends checked
    and, where the wiki strips them, stripped (see ``checked_text``)."""
    arguments = dict(arguments)
    arguments["change_message"] = checked_text(
        arguments["change_message"],
        "change_message",
        tool_name,
        max_length=CHANGE_MESSAGE_MAX_LENGTH,
    )
    if "title" in arguments:
        arguments["title"] = checked_text(
            arguments["title"], "title", tool_name, max_length=TITLE_MAX_LENGTH
        )
    if "content" in arguments:
        arguments["content"] = checked_text(
            arguments["content"], "content", tool_name, strip=False
        )
    if "data_source_url" in arguments:
        # Empty is allowed: it removes an edited page's data source.
        arguments["data_source_url"] = checked_text(
            arguments["data_source_url"],
            "data_source_url",
            tool_name,
            max_length=500,
            strip=False,
        ).strip()
    return arguments


def save_may_succeed_later(exc: WikiAPIError, action: str) -> bool:
    """Whether a save the wiki refused with *exc* could be tried again
    unchanged. An edit can, if the page is open in the wiki's editor, the
    wiki is limiting the user's rate, or it's down or unreachable: if the
    first try did save, the second is refused as a stale revision. A create
    has no such guard, and a 5xx or a timeout can come after the page was
    made, so only a rate limit, which refuses before saving, is retried."""
    if action == "create":
        return exc.status == "429"
    return (
        exc.code == "locked"
        or exc.status in ("429", "connection")
        or exc.status.startswith("5")
    )


def without_nulls(arguments: dict) -> dict:
    """*arguments* less those sent as null, which means not sent: some
    clients send every optional argument, as null when unused."""
    return {
        key: value for key, value in arguments.items() if value is not None
    }


def lf(text: str) -> str:
    return text.replace("\r\n", "\n")


async def render_preview(
    content: str,
    data_source_url: str | None,
    tool_name: str,
    *,
    strict: bool = True,
) -> str | None:
    """*content* rendered to HTML by the wiki as the user would see it, with
    placeholders filled from *data_source_url*; None if it can't be
    rendered, since a missing preview shouldn't stop the edit being
    reviewed. But a rate limit means the save would be refused too, so it's
    raised; and so, when *strict*, is a preview the wiki refuses as an
    invalid request (a data source it doesn't allow), as a bad argument to
    *tool_name*. Leave *strict* off when the save won't send the data
    source, as for a page's own, which the wiki may since have stopped
    allowing: it refuses only the preview, not the save."""
    body = {"content": content}
    if data_source_url:
        body["data_source_url"] = data_source_url
    try:
        return (await wiki_write("POST", "preview/", body))["html"]
    except WikiAPIError as exc:
        if strict and exc.code == "invalid_request":
            detail = str(exc).partition(": ")[2] or str(exc)
            raise invalid(
                detail, tool_name, ["data_source_url"], "wiki_invalid_request"
            ) from exc
        if exc.status == "429":
            raise WikiAPIError(
                "The wiki is limiting how fast you can make changes; wait a "
                "minute and propose this again.",
                exc.status,
                code=exc.code,
            ) from exc
        return None
    except (KeyError, TypeError, ValueError):
        return None


def with_final_newline_of(old: str, new: str) -> str:
    """*new* ending in a newline exactly when *old* does. Whether a page
    ends in one is invisible in a line diff and the review view, so the
    page keeps its own, and a change the diff can't show (the same lines,
    differing only in trailing newlines) is no change at all."""
    if not new:
        return new
    body = new.removesuffix("\n")
    new = body + "\n" if old.endswith("\n") else body
    return old if new.splitlines() == old.splitlines() else new


def apply_edits(
    content: str, edits: list[dict], tool_name: str = "wiki_propose_edit"
) -> str:
    """*content* with each ``{old, new}`` edit applied in order; each
    ``old`` must occur exactly once in the text as it then stands."""
    for n, edit in enumerate(edits, start=1):
        old, new = lf(edit["old"]), lf(edit["new"])
        at = content.find(old) if old else -1
        if at == -1:
            raise invalid(
                f"Edit {n}: its `old` text isn't in the page source. Edits "
                "apply to the source, which differs from a normal read "
                "(placeholders and wiki links aren't filled in): read the "
                "page with `raw: true` and copy `old` from that.",
                tool_name,
                ["edits"],
                "edit_not_found",
            )
        # Matches that overlap count too: `--` in `---` is ambiguous.
        if content.find(old, at + 1) != -1:
            raise invalid(
                f"Edit {n}: its `old` text occurs more than once in the page "
                "source; include more of the surrounding text so it occurs "
                "exactly once.",
                tool_name,
                ["edits"],
                "edit_ambiguous",
            )
        content = content[:at] + new + content[at + len(old) :]
    return content

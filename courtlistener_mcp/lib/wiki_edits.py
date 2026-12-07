"""Proposed wiki changes, which the user reviews before they're saved:
applying edits to a page's source, rendering previews, and the proposal
the review view is sent."""

import difflib
import json
import re
import secrets
import time
import unicodedata

from courtlistener_mcp.exceptions import (
    SessionStoreError,
    SessionUnavailableError,
    ToolArgumentValidationError,
    WikiAPIError,
)
from courtlistener_mcp.lib.wiki import wiki_write
from courtlistener_mcp.session import get_session
from courtlistener_mcp.settings import WIKI_EDIT_TTL_SECONDS

# The key under the tool result's ``_meta`` that carries the proposed edit
# to the review view. Hosts hand a result's ``_meta`` to the view, not to
# the model, so the confirmation token stays out of the model's reach.
PROPOSAL_META_KEY = "courtlistener/wikiEditProposal"

# A confirmation token: ``secrets.token_urlsafe(TOKEN_BYTES)``.
TOKEN_BYTES = 24
TOKEN_PROPERTY = {"type": "string", "pattern": "^[A-Za-z0-9_-]{32}$"}

# Ends the error a save gets when the wiki may take it on a second try:
# the proposal is kept, and the review view, which looks for this text,
# lets the user click Save again.
RETRY_HINT = "The change is kept, so you can try saving again."

# Ends the error a save gets when it failed for good and nothing was
# saved. The review view looks for this text: an error that ends neither
# so nor with RETRY_HINT, and starts with none of the messages below, came
# before the proposal was taken (a sign-in to renew, say), so Save stays.
PROPOSE_AGAIN = "Ask for it to be proposed again."

# Starts the error a save gets when the session store failed as the
# proposal was taken out: nothing reached the wiki, but the proposal may
# be gone. The review view looks for this text, so it doesn't later
# report a gone proposal as perhaps saved.
STORE_FAILED_MESSAGE = (
    "The server couldn't read the change from its session store, so "
    "nothing was sent to the wiki"
)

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
DATA_SOURCE_URL_MAX_LENGTH = 500
# The longest slug the wiki can store, less room for the `-2` it adds
# when the directory already has the slug. (wiki#204 makes the wiki cut a
# slug down to fit instead, after which only an empty slug fails.)
SLUG_MAX_LENGTH = 255 - len("-99")

# The largest request body the wiki reads: Django's default
# DATA_UPLOAD_MAX_MEMORY_SIZE, which it doesn't change. A bigger one gets
# an HTML 400. Room is left for the fields beside the content.
REQUEST_MAX_BYTES = 2_621_440
REQUEST_ROOM_BYTES = 8_192

# Part of the wiki's detail when it refuses an edit the page already has,
# a check it makes before any other, a lock or a stale revision included.
# (The wiki gives it no error code of its own, so its text is matched.)
ALREADY_HAS_IT = "Nothing to change: the page already has that title"

# markdown2's tab width, which the wiki expands tabs to when it saves.
TAB_WIDTH = 4
FENCE_LINE = re.compile(r"^\s*(`{3,})")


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
    token = secrets.token_urlsafe(TOKEN_BYTES)
    expires_at = int(time.time()) + WIKI_EDIT_TTL_SECONDS
    try:
        await get_session().store_wiki_edit(
            token, {**proposal, "expires_at": expires_at}
        )
    except SessionUnavailableError as exc:
        raise SessionStoreError(
            "The change couldn't be kept for review just now. Try again "
            "in a moment."
        ) from exc
    return token, expires_at


def checked_change(
    arguments: dict, tool_name: str, *, new_title: bool = True
) -> dict:
    """*arguments* with the text fields a create or an edit sends checked
    and, where the wiki strips them, stripped (see ``checked_text``). A
    title is checked for the path it makes only if it's *new_title*: an
    edit checks that once it knows the title has changed, since a page
    keeps its path when its title doesn't change."""
    arguments = dict(arguments)
    arguments["change_message"] = checked_text(
        arguments["change_message"],
        "change_message",
        tool_name,
        max_length=CHANGE_MESSAGE_MAX_LENGTH,
    )
    if "title" in arguments:
        arguments["title"] = (
            checked_title(arguments["title"], tool_name)
            if new_title
            else checked_text(
                arguments["title"],
                "title",
                tool_name,
                max_length=TITLE_MAX_LENGTH,
            )
        )
    if "content" in arguments:
        arguments["content"] = checked_text(
            arguments["content"], "content", tool_name, strip=False
        )
    if "data_source_url" in arguments:
        # Stripped first, as the wiki strips it before checking its
        # length. Empty is allowed: it removes an edited page's data
        # source.
        arguments["data_source_url"] = checked_text(
            arguments["data_source_url"].strip(),
            "data_source_url",
            tool_name,
            max_length=DATA_SOURCE_URL_MAX_LENGTH,
            strip=False,
        )
    return arguments


def slugify(value: str) -> str:
    """*value* as Django's ``slugify`` makes it, which is how the wiki
    makes a page's slug, and so its path, from its title: ASCII only."""
    value = (
        unicodedata.normalize("NFKD", value)
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    value = re.sub(r"[^\w\s-]", "", value.lower())
    return re.sub(r"[-\s]+", "-", value).strip("-_")


def checked_title(title: str, tool_name: str) -> str:
    """*title* checked as ``checked_text`` checks it, and for the slug the
    wiki would make from it: one with no ASCII letters or digits is empty,
    which gives the page its directory's path, where it can't be reached,
    and one that expands past what the wiki stores (with room for the
    `-2` it adds to a slug already in use) fails to save."""
    title = checked_text(
        title, "title", tool_name, max_length=TITLE_MAX_LENGTH
    )
    slug = slugify(title)
    if not slug:
        raise invalid(
            "`title` needs at least one ASCII letter or digit: the wiki "
            "makes the page's path from them.",
            tool_name,
            ["title"],
            "empty_slug",
        )
    if len(slug) > SLUG_MAX_LENGTH:
        raise invalid(
            f"`title` makes a path {len(slug):,} characters long; it can be "
            f"at most {SLUG_MAX_LENGTH:,}. Shorten it.",
            tool_name,
            ["title"],
            "text_too_long",
        )
    return title


def not_sent(exc: WikiAPIError) -> bool:
    """Whether the wiki surely didn't save a change that failed with
    *exc*: it couldn't be reached, or refused the request before looking
    at it (a rate limit, a sign-in it didn't accept or couldn't check)."""
    return (
        exc.status in ("unreachable", "429", "401")
        or exc.code == "courtlistener_unavailable"
    )


def may_have_saved(exc: WikiAPIError) -> bool:
    """Whether a save that failed with *exc* may have gone through anyway:
    the request failed partway, the wiki failed after taking it, or it
    answered with a success that couldn't be read."""
    return not not_sent(exc) and (
        exc.status in ("connection", "bad_response")
        or exc.status.startswith("5")
    )


def save_may_succeed_later(exc: WikiAPIError, action: str) -> bool:
    """Whether a save that failed with *exc* could be tried again
    unchanged. One the wiki never took can. An edit can also when the page
    is open in the wiki's editor, or when it may have saved: a second try
    is then refused as making no change, which ``already_saved`` spots,
    or as a stale revision. A create has no such guard, so one that may
    have saved isn't tried again, which could make the page twice."""
    if not_sent(exc):
        return True
    return action != "create" and (exc.code == "locked" or may_have_saved(exc))


def already_saved(exc: WikiAPIError) -> bool:
    """Whether the wiki refused an edit with *exc* because the page
    already has it."""
    return (
        exc.status == "400"
        and exc.code == "invalid_request"
        and ALREADY_HAS_IT in str(exc)
    )


def checked_size(content: str, tool_name: str, field: str = "content") -> None:
    """Refuse *content* that would make a request bigger than the wiki
    reads, which it would refuse on save, after the user had reviewed it.
    Measured as JSON, as it's sent."""
    size = len(json.dumps(content, ensure_ascii=False).encode("utf-8"))
    if size > REQUEST_MAX_BYTES - REQUEST_ROOM_BYTES:
        limit = (REQUEST_MAX_BYTES - REQUEST_ROOM_BYTES) // 1024
        raise invalid(
            f"The page source is {size // 1024:,} KiB as sent; the wiki "
            f"takes at most {limit:,} KiB.",
            tool_name,
            [field],
            "text_too_long",
        )


def count_lines(n: int) -> str:
    return f"{n} line" if n == 1 else f"{n} lines"


def without_nulls(arguments: dict) -> dict:
    """*arguments* less those sent as null, which means not sent: some
    clients send every optional argument, as null when unused."""
    return {
        key: value for key, value in arguments.items() if value is not None
    }


def lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def lines(text: str) -> list[str]:
    """*text*'s lines, split only at ``\n``, as the wiki's Markdown splits
    them. ``str.splitlines`` also splits at form feeds, U+2028 and the
    like, so a change between one of those and a newline wouldn't show in
    a diff of its lines."""
    return text.removesuffix("\n").split("\n") if text else []


def expand_tabs(content: str) -> str:
    """*content* with its tabs expanded to spaces outside fenced code, as
    the wiki does when it saves a page (``expand_tabs`` in its
    ``lib/markdown_source.py``), so the diff and the "nothing to change"
    check see the content as it will be stored."""
    if "\t" not in content:
        return content
    out, fence = [], 0
    for line in content.split("\n"):
        delimiter = FENCE_LINE.match(line)
        if delimiter:
            run = len(delimiter.group(1))
            if not fence:
                fence = run
            elif run >= fence:
                fence = 0
            out.append(line)
        else:
            out.append(line if fence else line.expandtabs(TAB_WIDTH))
    return "\n".join(out)


async def render_preview(
    content: str,
    data_source_url: str | None,
    tool_name: str,
    *,
    strict: bool = True,
    directory: str | None = None,
) -> dict | None:
    """The wiki's preview of *content*, with placeholders filled from
    *data_source_url*: its rendered ``html``, as the user would see it,
    and the ``content`` as a save would store it, if the wiki gives it.
    None if it can't be rendered, since a missing preview shouldn't stop
    the change being reviewed.

    What means the save would be refused too is raised: a rate limit, a
    sign-in the wiki doesn't accept or an account that can't edit it, an
    invalid request (content the wiki won't take, or when *strict*, a data
    source it doesn't allow) as a bad argument to *tool_name*, and for a
    new page in *directory*, a directory that doesn't exist. Leave
    *strict* off when the save won't send the data source, as for a
    page's own, which the wiki may since have stopped allowing: it
    refuses only the preview, not the save.

    *directory* is checked as a create would check it by a wiki that
    takes it (wiki#204); one that doesn't ignores it."""
    body = {"content": content}
    if data_source_url:
        body["data_source_url"] = data_source_url
    if directory is not None:
        body["directory"] = directory
    try:
        preview = await wiki_write("POST", "preview/", body)
    except WikiAPIError as exc:
        if exc.code == "invalid_request":
            detail = str(exc).partition(": ")[2] or str(exc)
            # The wiki names the field it refused; anything else is about
            # the content.
            field = next(
                (
                    name
                    for name in ("data_source_url", "directory")
                    if f"`{name}`" in detail
                ),
                "content",
            )
            if field != "data_source_url" or strict:
                raise invalid(
                    detail, tool_name, [field], "wiki_invalid_request"
                ) from exc
            return None
        if exc.code == "not_found" and directory is not None:
            raise WikiAPIError(
                f"There's no directory {directory!r} you can see in the "
                "wiki. List the pages to find the right one.",
                exc.status,
                code=exc.code,
            ) from exc
        if exc.status == "429":
            raise WikiAPIError(
                "The wiki is limiting how fast you can make changes; wait a "
                "minute and propose this again.",
                exc.status,
                code=exc.code,
            ) from exc
        if exc.status in ("401", "403"):
            raise
        return None
    if not isinstance(preview.get("html"), str):
        return None
    return preview


def stored_content(preview: dict | None, content: str) -> str:
    """*content* as the wiki will store it, from *preview* if the wiki
    gave it there (with its final newline as *content* has it), and
    otherwise with its tabs expanded, the part of the wiki's normalization
    that can be done here."""
    normalized = preview.get("content") if preview else None
    if not isinstance(normalized, str):
        return expand_tabs(content)
    return with_final_newline_of(content, lf(normalized))


def with_line_endings_of(stored: str, new: str) -> str:
    """*new*, an edit of *stored* with LF line endings, with *stored*'s own
    line endings: each line kept from *stored*, or put in place of one, has
    the ending that line had there, and each added line the ending most of
    *stored*'s lines have. So a page stored with CRLFs, or with a mix,
    shows only the lines that changed in its history, as in the review
    view's diff. The lines both start and end with are paired directly, so
    only the part between is matched, as a diff does (in time that grows
    faster than its length)."""
    if "\r\n" not in stored:
        return new
    crlf = stored.count("\r\n") * 2 >= stored.count("\n")
    old = stored.split("\n")
    # Each of *stored*'s lines, as its LF form has it, and whether a CRLF
    # ended it; its last has no ending.
    old_lines = [
        line[:-1] if n < len(old) - 1 and line.endswith("\r") else line
        for n, line in enumerate(old)
    ]
    old_crlf = [
        n < len(old) - 1 and line.endswith("\r") for n, line in enumerate(old)
    ]
    new_lines = new.split("\n")
    endings = [crlf] * len(new_lines)

    def keep(i: int, j: int) -> None:
        # *stored*'s last line had no ending to keep.
        if i < len(old) - 1:
            endings[j] = old_crlf[i]

    # The lines they start and end with alike.
    head = 0
    limit = min(len(old_lines), len(new_lines))
    while head < limit and old_lines[head] == new_lines[head]:
        keep(head, head)
        head += 1
    tail = 0
    while tail < limit - head and old_lines[-1 - tail] == new_lines[-1 - tail]:
        keep(len(old_lines) - 1 - tail, len(new_lines) - 1 - tail)
        tail += 1
    # The part between, matched as a diff would match it.
    matcher = difflib.SequenceMatcher(
        None,
        old_lines[head : len(old_lines) - tail],
        new_lines[head : len(new_lines) - tail],
    )
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("equal", "replace"):
            for k in range(min(i2 - i1, j2 - j1)):
                keep(head + i1 + k, head + j1 + k)
    return "\n".join(
        line + "\r" if ending and n < len(new_lines) - 1 else line
        for n, (line, ending) in enumerate(
            zip(new_lines, endings, strict=True)
        )
    )


def with_final_newline_of(old: str, new: str) -> str:
    """*new* ending in a newline exactly when *old* does. Whether a page
    ends in one is invisible in a line diff and the review view, so the
    page keeps its own, and a change the diff can't show (the same lines,
    differing only in trailing newlines) is no change at all."""
    if not new:
        return new
    body = new.removesuffix("\n")
    new = body + "\n" if old.endswith("\n") else body
    return old if lines(new) == lines(old) else new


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

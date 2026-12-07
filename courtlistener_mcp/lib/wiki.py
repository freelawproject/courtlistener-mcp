"""The Free Law Project wiki: its API client (reads, and writes as the
user), and what the wiki tools share (scope checks, page paths and
tidying, schema properties)."""

import asyncio
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.dependencies import get_access_token

from courtlistener_mcp.exceptions import (
    ToolArgumentValidationError,
    WikiAPIError,
)
from courtlistener_mcp.lib.user_agent import user_agent_header
from courtlistener_mcp.settings import WIKI_SCOPES, settings
from courtlistener_mcp.tokens import TokenKind

# How long a write to the wiki may take in all. httpx's timeout is for
# each phase (connecting, sending, waiting, reading), so one request could
# take far longer; this keeps a save's answer inside the MCP Apps SDK's
# 60-second wait for a tool call, so the review view hears how it went.
WIKI_WRITE_DEADLINE_SECONDS = 40


def oauth_sign_in() -> AccessToken | None:
    """The current request's OAuth token, or None for an API token or a
    stdio session, which read the wiki as the public and can't write."""
    token = get_access_token()
    if token is None or token.claims.get("token_kind") == TokenKind.API:
        return None
    return token


def sentence(text: str) -> str:
    """*text* ending as a sentence does, so more can follow it."""
    text = text.rstrip()
    return text if not text or text[-1] in ".!?" else f"{text}."


async def wiki_get(path: str, **params: Any) -> dict:
    """GET *path* from the Free Law Project wiki's API as the current user."""
    token = oauth_sign_in()
    headers = user_agent_header(stdio=get_access_token() is None)
    if token is not None:
        headers["Authorization"] = f"Bearer {token.token}"
    try:
        async with httpx.AsyncClient(
            base_url=settings.wiki_base_url, timeout=30, follow_redirects=True
        ) as http:
            resp = await http.get(
                f"/api/v1/{path}", params=params, headers=headers
            )
    except httpx.HTTPError as exc:
        raise WikiAPIError(
            f"The wiki could not be reached: {exc}", "connection"
        ) from exc
    status = str(resp.status_code)
    if resp.status_code == 401:
        raise WikiAPIError(
            "The wiki did not accept your CourtListener sign-in; "
            "reconnect this server to grant it wiki access.",
            status,
        )
    if resp.status_code == 404:
        page = path.removeprefix("pages/")
        raise WikiAPIError(
            f"The wiki has no page you can read at {page!r}.", status
        )
    if not resp.is_success:
        raise WikiAPIError(f"The wiki returned HTTP {status}.", status)
    return resp.json()


def wiki_oauth_token() -> AccessToken:
    """The current user's OAuth token, which writing to the wiki needs: an
    API token or a stdio session can only read it, as the public."""
    token = oauth_sign_in()
    if token is None:
        raise WikiAPIError(
            "Editing the wiki needs an OAuth sign-in to this server, "
            "not an API token.",
            # Not 401, which is kept for the wiki rejecting a sign-in.
            "403",
        )
    return token


async def wiki_write(method: str, path: str, body: dict) -> dict:
    """Send a JSON ``POST`` or ``PATCH`` to the wiki's API as the current
    user: a write, or a preview rendered as them. It needs the user's OAuth
    bearer; a refusal comes back as a ``WikiAPIError`` carrying the wiki's
    own explanation and error code. Redirects aren't followed: httpx would
    follow most as a body-less ``GET``, whose answer would pass for the
    write's. It takes at most ``WIKI_WRITE_DEADLINE_SECONDS``."""
    token = wiki_oauth_token()
    try:
        async with (
            asyncio.timeout(WIKI_WRITE_DEADLINE_SECONDS),
            httpx.AsyncClient(
                base_url=settings.wiki_base_url, timeout=30
            ) as http,
        ):
            resp = await http.request(
                method,
                f"/api/v1/{path}",
                json=body,
                headers={
                    **user_agent_header(),
                    "Authorization": f"Bearer {token.token}",
                },
            )
    except (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
    ) as exc:
        # Refused before anything was sent, so nothing was written.
        raise WikiAPIError(
            f"The wiki could not be reached: {reason(exc)}",
            "unreachable",
        ) from exc
    except (httpx.HTTPError, TimeoutError) as exc:
        # Failed partway, perhaps after the wiki got the request.
        raise WikiAPIError(
            "The connection to the wiki failed before it answered: "
            f"{reason(exc)}",
            "connection",
        ) from exc
    if resp.is_success:
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            # Success, but not the wiki's JSON (a proxy's page, perhaps),
            # so it can't be told what happened.
            raise WikiAPIError(
                f"The wiki's answer (HTTP {resp.status_code}) couldn't be "
                "read.",
                "bad_response",
            )
        return data
    if resp.status_code == 401:
        raise WikiAPIError(
            "The wiki did not accept your CourtListener sign-in; "
            "reconnect this server to grant it wiki access.",
            "401",
        )
    if resp.is_redirect:
        raise WikiAPIError(
            f"The wiki refused the change (HTTP {resp.status_code}): it "
            "answered with a redirect to "
            f"{resp.headers.get('location', 'another address')} instead.",
            str(resp.status_code),
            code="redirect",
        )
    try:
        error = resp.json()
    except ValueError:
        error = None
    if not isinstance(error, dict):
        error = {}
    code = error.get("error")
    code = code if isinstance(code, str) else None
    detail = error.get("detail")
    if not isinstance(detail, str):
        # A page from a proxy or the wiki's HTML rate limit page says
        # nothing worth showing; its status does.
        detail = ERROR_CODE_DETAILS.get(code or "") or resp.reason_phrase
    detail = sentence(with_refusal_facts(detail, error))
    failed = "couldn't take" if resp.status_code >= 500 else "refused"
    raise WikiAPIError(
        f"The wiki {failed} the change (HTTP {resp.status_code}): {detail}",
        str(resp.status_code),
        code=code,
    )


def reason(exc: Exception) -> str:
    """Why *exc* happened, in a sentence: its message, or for one without
    a message (as timeouts often are), its kind."""
    if isinstance(exc, TimeoutError):
        return "it took too long."
    return sentence(str(exc) or type(exc).__name__)


# What the wiki's error codes mean, for errors it gives without a detail.
ERROR_CODE_DETAILS = {
    "not_found": "There's no such page, or you can't see it.",
    "forbidden": "Your account can't do that.",
    "courtlistener_unavailable": "It couldn't check your sign-in with "
    "CourtListener just now.",
}


def with_refusal_facts(detail: str, error: dict) -> str:
    """The wiki's *detail* with the facts it gives beside it: when an edit
    lock lapses and who holds it, which the detail names only as
    ``locked_until``, and the revision a stale edit lost to. The holder's
    name is one they chose, so it's quoted, on one line and kept short:
    it reaches the model, and shouldn't read as anything but a name."""
    until = error.get("locked_until")
    if isinstance(until, str):
        try:
            when = datetime.fromisoformat(until.replace("Z", "+00:00"))
            until = when.astimezone(UTC).strftime("%H:%M UTC on %Y-%m-%d")
        except ValueError:
            pass
        if "locked_until" in detail:
            detail = detail.replace("locked_until", until)
        else:
            detail = f"{sentence(detail)} The lock lapses at {until}."
    holder = error.get("locked_by")
    name = (
        # Without quotes of its own, which could end the one it's in.
        " ".join(holder.replace("“", "'").replace("”", "'").split())[
            :HOLDER_NAME_MAX_LENGTH
        ]
        if isinstance(holder, str)
        else ""
    )
    if name and detail.startswith("Someone "):
        detail = f"The wiki user “{name}”" + detail.removeprefix("Someone")
    revision = error.get("revision")
    if error.get("error") == "conflict" and isinstance(revision, int):
        detail = f"{sentence(detail)} It is now at revision {revision}."
    return detail


# How much of an edit lock holder's name is shown.
HOLDER_NAME_MAX_LENGTH = 80


MISSING_WIKI_SCOPES_MESSAGE = (
    "Please disconnect and reconnect the CourtListener connector to access "
    "the wiki."
)


# The `page` argument of the wiki's paginated list and search endpoints.
WIKI_PAGE_PROPERTY = {
    "type": "integer",
    "minimum": 1,
    "description": "Page of results to return (default 1).",
}


def missing_wiki_scopes() -> bool:
    """Whether the request's OAuth sign-in lacks a scope the wiki needs.

    API token and stdio sessions have no scopes; they read the wiki as
    the public, as ``wiki_get`` sends them without a credential."""
    token = oauth_sign_in()
    if token is None:
        return False
    return not set(WIKI_SCOPES) <= set(token.scopes)


def wiki_page_url(path: str) -> str:
    """The URL of the wiki page at *path*."""
    return f"{settings.wiki_base_url}/c/{path}"


def page_path(
    value: str, tool_name: str, argument: str = "path", what: str = "page"
) -> str:
    """The wiki content path *value* names: a path, a page URL, or a link
    from page content (the wiki's ``#path`` syntax, or a site link
    ``/c/...``), less any query or ``#anchor``. A bare ``c/...`` is a path,
    under a directory ``c``. URLs and links arrive percent-encoded and are
    decoded, so the path isn't encoded twice on its way to the API; a plain
    path is taken literally. A *value* that names no page is reported as a
    bad *argument* to *tool_name*. Directories are named the same way, with
    *what* ``"directory"``."""

    def invalid(message: str) -> ToolArgumentValidationError:
        return ToolArgumentValidationError(
            f"Invalid arguments for tool '{tool_name}':\n- {message}",
            tool_name=tool_name,
            argument_names=[argument],
            error_kind="invalid_path",
        )

    value = value.strip()
    is_link = value.startswith(("#", "/c/"))
    value = value.removeprefix("#")
    url = urlsplit(value)
    is_url = bool(url.scheme or url.netloc)
    if is_url and (
        url.netloc != urlsplit(settings.wiki_base_url).netloc
        or not url.path.startswith("/c/")
    ):
        raise invalid(f"{value!r} is not a wiki {what} URL.")
    path = unquote(url.path) if is_url or is_link else url.path
    if path.startswith("/c/"):
        path = path.removeprefix("/c/")
    path = path.strip("/")
    if not path:
        raise invalid(f"`{argument}` must name a wiki {what}.")
    if any(segment in (".", "..") for segment in path.split("/")):
        # The client would resolve them, sending the request outside
        # `pages/` on the wiki's API.
        raise invalid(f"`{argument}` can't contain `.` or `..` segments.")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise invalid(f"`{argument}` isn't valid Unicode.") from None
    return path


DATA_SOURCE_FIELDS = ("data_source_url", "data_source_ttl")


def data_source_properties(*, editing: bool) -> dict:
    """Input schema for a page's data source, which fills its `[[ key ]]`
    placeholders, as the create tool (*editing* false) or the edit tool
    takes it; only an edit can remove one."""
    url_description = (
        "The page's data source: a URL returning JSON whose values fill "
        "its `[[ key ]]` placeholders (`[[ stats.open ]]` for nested "
        "keys), at most 500 characters. Only domains the wiki allows "
        "work."
    )
    if editing:
        url_description += ' `""` removes it.'
    return {
        "data_source_url": {
            "type": "string",
            "description": url_description,
        },
        "data_source_ttl": {
            "type": "integer",
            "minimum": 10,
            "maximum": 86400,
            "description": "Seconds to cache the data source's response, "
            "from 10 to 86400 (a day); 300 by default.",
        },
    }


def tidy_page(page: dict) -> dict:
    """*page* with a ``url`` and its text fields' CRLFs turned into LFs,
    which the wiki stores but which only cost the model tokens."""
    for field in ("description", "snippet", "content"):
        if isinstance(page.get(field), str):
            page[field] = page[field].replace("\r\n", "\n")
    if "path" in page:
        page["url"] = wiki_page_url(page["path"])
    return page


def tidy_listing(data: dict, key: str, arguments: dict) -> dict:
    """A page of the wiki's list or search results, made ready to return.

    Each page summary under *key* is tidied. The wiki answers a ``page``
    past the end with the last page; that comes back empty instead, under
    the page number asked for, so a caller looping on ``page`` sees no
    duplicates."""
    requested = arguments.get("page")
    if requested is not None and data.get("page") not in (None, requested):
        data.update(page=requested, next_page=None, **{key: []})
    for page in data.get(key, []):
        tidy_page(page)
    return data


def wiki_page_params(arguments: dict) -> dict:
    """The ``page`` query parameter, when the caller asked for one."""
    page = arguments.get("page")
    return {} if page is None else {"page": page}

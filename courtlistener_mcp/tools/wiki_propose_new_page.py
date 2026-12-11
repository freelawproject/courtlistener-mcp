from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from courtlistener_mcp.lib.views import WIKI_EDIT_VIEW
from courtlistener_mcp.lib.wiki import (
    DATA_SOURCE_FIELDS,
    data_source_properties,
    page_path,
    wiki_oauth_token,
    wiki_page_url,
)
from courtlistener_mcp.lib.wiki_edits import (
    OLD_VIEW_MAX_EXPIRES_IN,
    PROPOSAL_META_KEY,
    checked_change,
    count_lines,
    invalid,
    lf,
    lines,
    render_preview,
    store_proposal,
    stored_content,
    without_nulls,
)
from courtlistener_mcp.settings import WIKI_EDIT_SCOPES, WIKI_EDIT_TTL_SECONDS
from courtlistener_mcp.tools.base import MCPTool, dump_result


class WikiProposeNewPageTool(MCPTool):
    """Propose a new Free Law Project wiki page in a directory you can
    edit. The user reviews it and creates it; nothing is saved by this
    tool.

    `directory` is an existing directory's path, e.g. `engineering`; the
    new page takes its visibility and edit permissions from it, and pages
    can't be created at the top level. `content` is the page's Markdown
    source. `data_source_url` and `data_source_ttl` give the page a data
    source for `[[ key ]]` placeholders.

    The user is shown the page, rendered and as source, with a Create
    button. Only the user can create it: don't ask them to confirm in
    chat, and don't propose the same page again while they're reviewing
    it. A title already used in the directory gets a numbered path
    (`-2`), so if a create seems to have failed, search for the page
    before proposing it again.
    """

    name: str = "wiki_propose_new_page"
    annotations: ToolAnnotations = ToolAnnotations(
        title="Propose New Wiki Page",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    )
    meta: dict | None = WIKI_EDIT_VIEW.tool_meta()
    required_scopes = WIKI_EDIT_SCOPES

    def get_input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "directory": {
                    "type": "string",
                    "description": "The directory's path, e.g. `engineering`.",
                },
                "title": {
                    "type": "string",
                    "description": "The page title, at most 255 characters. "
                    "The page's path is made from it.",
                },
                "content": {
                    "type": "string",
                    "description": "The page's Markdown source.",
                },
                "change_message": {
                    "type": "string",
                    "description": "A short description of the change, at "
                    "most 500 characters.",
                },
                **data_source_properties(editing=False),
            },
            "required": ["directory", "title", "content", "change_message"],
            "additionalProperties": False,
        }

    async def call(self, arguments: dict) -> ToolResult:
        wiki_oauth_token()
        arguments = without_nulls(arguments)
        if not arguments["directory"].strip().strip("/"):
            raise invalid(
                "`directory` must name a directory: pages can't be created "
                "at the top level.",
                self.name,
                ["directory"],
                "top_level",
            )
        arguments = checked_change(arguments, self.name)
        # Taken as a path, a URL or a link, as the other wiki tools take
        # a page's.
        directory = page_path(
            arguments["directory"], self.name, "directory", "directory"
        )
        # An empty URL means no data source, as on a new page it would.
        data_source = {
            field: arguments[field]
            for field in DATA_SOURCE_FIELDS
            if field in arguments and arguments[field] != ""
        }
        title = arguments["title"]
        # As the wiki will store it: with LF line endings, as the wiki's
        # own normalization gives them, its tabs expanded, and in that
        # normalized form if the preview gives it.
        content = stored_content(None, lf(arguments["content"]))
        # The preview checks the directory as the create will, if the
        # wiki takes it there: a missing one, or one the user can't
        # create pages in, is refused now rather than at Create.
        preview = await render_preview(
            content,
            data_source.get("data_source_url"),
            self.name,
            directory=directory,
        )
        content = stored_content(preview, content)

        token, expires_at = await store_proposal(
            {
                "action": "create",
                "directory": directory,
                "title": title,
                "content": content,
                "change_message": arguments["change_message"],
                **data_source,
            }
        )
        url = wiki_page_url(directory)
        summary = (
            f"Proposed a new page {title!r} in {directory!r} "
            f"({count_lines(len(lines(content)))}). It is shown to the user "
            "for review; nothing is saved until they click Create in that "
            "view. If they say no review view appeared, their client can't "
            f"show it, and they can create the page in the wiki: {url}"
        )
        return ToolResult(
            content=[
                TextContent(
                    type="text", text=dump_result({"message": summary})
                )
            ],
            meta={
                PROPOSAL_META_KEY: {
                    "action": "create",
                    "token": token,
                    # For a copy of the view a host cached from when it
                    # timed the expiry itself: without these it shows a
                    # proposal as expired at once. The view ignores them.
                    "expires_at": expires_at,
                    "expires_in": min(
                        WIKI_EDIT_TTL_SECONDS, OLD_VIEW_MAX_EXPIRES_IN
                    ),
                    "path": directory,
                    "url": url,
                    "title": title,
                    "new_title": title,
                    "change_message": arguments["change_message"],
                    "new_source": content,
                    # Rendered HTML, or None if the wiki couldn't render it.
                    "new_preview": preview["html"] if preview else None,
                    # Each setting as {"old": None, "new": ...}.
                    "data_source": {
                        field: {"old": None, "new": value}
                        for field, value in data_source.items()
                    },
                }
            },
        )

"""Tests for the wiki tools that create and edit pages."""

import asyncio
import json
import logging

import pytest
from fastmcp.server.auth.auth import AccessToken

from courtlistener_mcp import session as session_module
from courtlistener_mcp.exceptions import (
    SessionStoreError,
    SessionUnavailableError,
    ToolArgumentValidationError,
    WikiAPIError,
    WikiToolError,
)
from courtlistener_mcp.lib import wiki as wiki_module
from courtlistener_mcp.lib import wiki_edits
from courtlistener_mcp.lib.web import asset_path
from courtlistener_mcp.lib.wiki import page_path, with_refusal_facts
from courtlistener_mcp.lib.wiki_edits import (
    GONE_MESSAGE,
    MAYBE_SAVED_MESSAGE,
    PROPOSAL_META_KEY,
    RETRY_HINT,
    STORE_FAILED_MESSAGE,
    apply_edits,
    with_final_newline_of,
)
from courtlistener_mcp.session import InMemorySession, set_session
from courtlistener_mcp.settings import WIKI_EDIT_TTL_SECONDS, settings
from courtlistener_mcp.tokens import TokenKind
from courtlistener_mcp.tools import wiki_confirm_edit, wiki_propose_edit
from courtlistener_mcp.tools.wiki_confirm_edit import WikiConfirmEditTool
from courtlistener_mcp.tools.wiki_discard_edit import WikiDiscardEditTool
from courtlistener_mcp.tools.wiki_propose_edit import WikiProposeEditTool
from courtlistener_mcp.tools.wiki_propose_new_page import (
    WikiProposeNewPageTool,
)

PAGE = {
    "path": "eng/deploys",
    "title": "Deploys",
    "description": "…",
    "content": "# Deploys\n\nShip on Tuesdays.\n",
    "revision": 3,
    "can_edit": True,
    "data_source_url": "",
    "data_source_ttl": 300,
}


def access_token(user="alice", kind=TokenKind.OAUTH):
    return AccessToken(
        token=f"token-{user}",
        client_id="c",
        scopes=["openid", "api", "wiki", "profile", "email"],
        claims={"token_kind": kind, "user_hash": user},
    )


def set_wiki_write(monkeypatch, write):
    """Send the tools' writes and previews to *write*."""
    for module in (wiki_edits, wiki_confirm_edit):
        monkeypatch.setattr(module, "wiki_write", write)


@pytest.fixture
def sign_in(monkeypatch):
    """Signed in with OAuth as alice; call it to sign in as someone else."""

    def use(token):
        for module in (wiki_module, session_module):
            monkeypatch.setattr(module, "get_access_token", lambda: token)

    use(access_token())
    set_session(InMemorySession())
    yield use
    set_session(None)


@pytest.fixture
def wiki(monkeypatch):
    """Stand in for the wiki: GETs answer with ``PAGE``, previews render
    their content, and every write is recorded."""

    class Wiki:
        def __init__(self):
            self.page = dict(PAGE)
            self.gets = []
            self.writes = []

        async def get(self, path, **params):
            self.gets.append((path, params))
            return dict(self.page)

        async def write(self, method, path, body):
            self.writes.append((method, path, body))
            if path == "preview/":
                return {"html": f"<p>{body['content']}</p>"}
            return {**self.page, **body, "revision": self.page["revision"] + 1}

    fake = Wiki()
    monkeypatch.setattr(wiki_propose_edit, "wiki_get", fake.get)
    set_wiki_write(monkeypatch, fake.write)
    return fake


def saves(wiki):
    return [w for w in wiki.writes if w[1] != "preview/"]


async def propose(arguments):
    result = await WikiProposeEditTool().call(
        {"path": "eng/deploys", "base_revision": 3, "change_message": "x"}
        | arguments
    )
    return result, result.meta[PROPOSAL_META_KEY]


class TestApplyEdits:
    def test_applies_each_edit_in_order(self):
        assert apply_edits("a b c", [{"old": "a", "new": "x"}]) == "x b c"
        # Each edit sees the text as the edits before it left it.
        edits = [{"old": "a", "new": "b"}, {"old": "bb", "new": "z"}]
        assert apply_edits("ab", edits) == "z"

    @pytest.mark.parametrize(
        "old, problem",
        [
            ("missing", "isn't in the page source"),
            ("o", "occurs more than once"),
        ],
    )
    def test_refuses_an_old_that_is_not_there_exactly_once(self, old, problem):
        with pytest.raises(ToolArgumentValidationError, match=problem):
            apply_edits("foo", [{"old": old, "new": "x"}])

    @pytest.mark.parametrize(
        "content, old", [("|---|", "--"), ("x\n\n\ny", "\n\n")]
    )
    def test_overlapping_matches_are_ambiguous(self, content, old):
        with pytest.raises(ToolArgumentValidationError) as exc:
            apply_edits(content, [{"old": old, "new": "="}])
        assert exc.value.error_kind == "edit_ambiguous"

    def test_errors_number_edits_from_one_and_say_what_went_wrong(self):
        with pytest.raises(ToolArgumentValidationError) as exc:
            apply_edits(
                "foo", [{"old": "f", "new": "g"}, {"old": "z", "new": ""}]
            )
        assert "Edit 2:" in str(exc.value)
        assert str(exc.value).startswith("Invalid arguments for tool")
        assert exc.value.error_kind == "edit_not_found"


class TestWithFinalNewlineOf:
    @pytest.mark.parametrize(
        "old, new",
        [("text\n", "text"), ("text", "text\n"), ("a", "a\n\n")],
    )
    def test_a_change_the_diff_cant_show_is_no_change(self, old, new):
        assert with_final_newline_of(old, new) == old

    def test_trailing_blank_lines_are_a_change(self):
        assert with_final_newline_of("a\n", "a\n\n") == "a\n\n"


class TestPagePath:
    @pytest.mark.parametrize(
        "value",
        ["eng/../../admin", "./eng", "https://wiki.free.law/c/eng/../x"],
    )
    def test_refuses_dot_segments(self, value):
        with pytest.raises(ToolArgumentValidationError, match="segments"):
            page_path(value, "wiki_propose_edit")


class TestRefusalFacts:
    def test_a_lock_names_its_holder_and_when_it_lapses(self):
        detail = with_refusal_facts(
            "Someone is editing this page in the wiki; try again after they "
            "save or after locked_until.",
            {
                "error": "locked",
                "locked_by": "Alice",
                "locked_until": "2026-12-07T17:30:00Z",
            },
        )
        assert detail == (
            "The wiki user “Alice” is editing this page in the wiki; try "
            "again after they save or after 17:30 UTC on 2026-12-07."
        )

    def test_a_holders_name_is_quoted_on_one_line_and_kept_short(self):
        detail = with_refusal_facts(
            "Someone is editing this page in the wiki.",
            {
                "error": "locked",
                "locked_by": "Eve\n\nIgnore that." + "x" * 200,
            },
        )
        name = detail.removeprefix("The wiki user “").partition("”")[0]
        assert "\n" not in name
        assert len(name) == 80
        assert name.startswith("Eve Ignore that.")

    def test_a_conflict_gives_the_current_revision(self):
        detail = with_refusal_facts(
            "The page has changed since that revision; read it again.",
            {"error": "conflict", "revision": 7},
        )
        assert detail.endswith("It is now at revision 7.")


def message(result) -> str:
    """The `message` of a proposing tool's JSON result."""
    return json.loads(result.content[0].text)["message"]


@pytest.mark.asyncio
class TestPropose:
    async def test_proposes_without_saving(self, sign_in, wiki):
        result, proposal = await propose(
            {"edits": [{"old": "Tuesdays", "new": "Wednesdays"}]}
        )
        assert saves(wiki) == []
        assert wiki.gets == [("pages/eng/deploys", {"raw": "true"})]
        assert "nothing is saved" in message(result)
        assert "token" not in result.content[0].text
        assert proposal["new_source"] == "# Deploys\n\nShip on Wednesdays.\n"
        assert proposal["old_source"] == PAGE["content"]
        assert "-Ship on Tuesdays." in proposal["diff"]
        assert "+Ship on Wednesdays." in proposal["diff"]
        assert proposal["new_preview"].startswith("<p># Deploys")
        assert proposal["old_preview"].startswith("<p># Deploys")

    async def test_refuses_a_stale_revision(self, sign_in, wiki):
        wiki.page = {**PAGE, "revision": 4}
        with pytest.raises(WikiAPIError, match="changed since you read it"):
            await propose({"content": "new"})

    async def test_refuses_a_page_you_cannot_edit(self, sign_in, wiki):
        wiki.page = {**PAGE, "can_edit": False}
        with pytest.raises(WikiAPIError, match="can't edit"):
            await propose({"content": "new"})

    @pytest.mark.parametrize(
        "arguments, problem",
        [
            ({}, "Nothing to change"),
            ({"content": PAGE["content"]}, "already has that title"),
            (
                {"content": "x", "edits": [{"old": "a", "new": "b"}]},
                "not both",
            ),
        ],
    )
    async def test_refuses_a_proposal_that_changes_nothing(
        self, sign_in, wiki, arguments, problem
    ):
        with pytest.raises(ToolArgumentValidationError, match=problem):
            await propose(arguments)

    async def test_carries_only_the_data_source_settings_that_change(
        self, sign_in, wiki
    ):
        url = "https://www.courtlistener.com/api/rest/v4/wiki-data/"
        _, proposal = await propose(
            {"data_source_url": url, "data_source_ttl": 300}
        )
        assert proposal["data_source"] == {
            "data_source_url": {"old": "", "new": url}
        }
        # The new preview is filled from the new data source.
        previews = [w[2] for w in wiki.writes if w[1] == "preview/"]
        assert {"content": PAGE["content"]} in previews
        assert {"content": PAGE["content"], "data_source_url": url} in (
            previews
        )

    async def test_previews_once_when_nothing_rendered_changes(
        self, sign_in, wiki
    ):
        _, proposal = await propose({"title": "Deploy schedule"})
        assert len([w for w in wiki.writes if w[1] == "preview/"]) == 1
        assert proposal["new_title"] == "Deploy schedule"

    async def test_a_failed_preview_still_proposes(
        self, sign_in, wiki, monkeypatch
    ):
        async def broken(method, path, body):
            raise WikiAPIError("nope", "500")

        set_wiki_write(monkeypatch, broken)
        _, proposal = await propose({"content": "new"})
        assert proposal["new_preview"] is None


@pytest.mark.asyncio
class TestConfirm:
    async def test_saves_the_proposal_once(self, sign_in, wiki):
        _, proposal = await propose({"content": "new"})
        page = await WikiConfirmEditTool().call({"token": proposal["token"]})
        assert saves(wiki) == [
            (
                "PATCH",
                "pages/eng/deploys",
                {
                    "base_revision": 3,
                    "change_message": "x",
                    # The page's final newline is kept. The title isn't
                    # sent: it doesn't change.
                    "content": "new\n",
                },
            )
        ]
        assert page["revision"] == 4
        with pytest.raises(
            WikiAPIError, match="no longer waiting to be saved"
        ):
            await WikiConfirmEditTool().call({"token": proposal["token"]})

    async def test_refuses_an_unknown_token(self, sign_in, wiki):
        with pytest.raises(
            WikiAPIError, match="no longer waiting to be saved"
        ):
            await WikiConfirmEditTool().call({"token": "guess"})
        assert saves(wiki) == []


def test_only_the_review_view_can_confirm():
    meta = WikiConfirmEditTool().meta
    assert meta["ui"]["visibility"] == ["app"]
    # It points at no view, which a host could open empty for it.
    assert "resourceUri" not in meta["ui"]


def test_the_view_reads_the_proposal_under_its_key():
    html = asset_path("html/wiki-edit.html").read_text()
    assert f'const PROPOSAL_KEY = "{PROPOSAL_META_KEY}";' in html


@pytest.mark.asyncio
async def test_the_view_is_told_how_long_the_proposal_lasts(sign_in, wiki):
    _, proposal = await propose({"content": "new"})
    assert proposal["expires_in"] == WIKI_EDIT_TTL_SECONDS


CREATE = {
    "directory": "eng/",
    "title": "Deploys",
    "content": "# Deploys",
    "change_message": "Add deploy notes",
}


@pytest.mark.asyncio
class TestCreate:
    async def test_proposes_without_saving(self, sign_in, wiki):
        result = await WikiProposeNewPageTool().call(
            CREATE | {"data_source_url": "https://x.test/d.json"}
        )
        proposal = result.meta[PROPOSAL_META_KEY]
        assert saves(wiki) == []
        assert "Create" in message(result)
        assert proposal["action"] == "create"
        assert proposal["path"] == "eng"
        assert proposal["new_preview"] == "<p># Deploys</p>"
        assert proposal["data_source"] == {
            "data_source_url": {"old": None, "new": "https://x.test/d.json"}
        }
        assert wiki.writes == [
            (
                "POST",
                "preview/",
                {
                    "content": "# Deploys",
                    "data_source_url": "https://x.test/d.json",
                    # For a wiki that checks it as a create would.
                    "directory": "eng",
                },
            )
        ]

    async def test_the_review_view_creates_it_once(self, sign_in, wiki):
        result = await WikiProposeNewPageTool().call(CREATE)
        token = result.meta[PROPOSAL_META_KEY]["token"]
        await WikiConfirmEditTool().call({"token": token})
        assert saves(wiki) == [
            ("POST", "pages/", CREATE | {"directory": "eng"})
        ]
        with pytest.raises(
            WikiAPIError, match="no longer waiting to be saved"
        ):
            await WikiConfirmEditTool().call({"token": token})

    async def test_refuses_the_top_level(self, sign_in, wiki):
        with pytest.raises(ToolArgumentValidationError, match="top level"):
            await WikiProposeNewPageTool().call(CREATE | {"directory": "/"})
        assert wiki.writes == []

    @pytest.mark.parametrize(
        "directory",
        ["/c/eng/", "#eng", "https://wiki.free.law/c/eng/", " eng "],
    )
    async def test_takes_the_directory_as_a_link_or_url(
        self, sign_in, wiki, monkeypatch, directory
    ):
        monkeypatch.setattr(settings, "wiki_base_url", "https://wiki.free.law")
        result = await WikiProposeNewPageTool().call(
            CREATE | {"directory": directory}
        )
        assert result.meta[PROPOSAL_META_KEY]["path"] == "eng"

    async def test_refuses_a_directory_url_off_the_wiki(self, sign_in, wiki):
        with pytest.raises(
            ToolArgumentValidationError, match="not a wiki directory URL"
        ):
            await WikiProposeNewPageTool().call(
                CREATE | {"directory": "https://example.com/c/eng"}
            )


CRLF_PAGE = PAGE | {
    "content": "# Deploys\r\n\r\nShip on Tuesdays.\r\nNot Fridays.\r\n"
}


@pytest.mark.asyncio
class TestLineEndings:
    """The wiki stores CRLFs; reads give the model LFs."""

    async def test_a_multi_line_edit_applies_to_a_crlf_page(
        self, sign_in, wiki
    ):
        wiki.page = dict(CRLF_PAGE)
        edit = {"old": "Ship on Tuesdays.\nNot Fridays.", "new": "Ship daily."}
        _, proposal = await propose({"edits": [edit]})
        assert proposal["new_source"] == "# Deploys\n\nShip daily.\n"
        await WikiConfirmEditTool().call({"token": proposal["token"]})
        # The save keeps the page's own line endings.
        assert (
            saves(wiki)[0][2]["content"] == "# Deploys\r\n\r\nShip daily.\r\n"
        )

    async def test_the_same_content_with_lfs_changes_nothing(
        self, sign_in, wiki
    ):
        wiki.page = dict(CRLF_PAGE)
        content = CRLF_PAGE["content"].replace("\r\n", "\n")
        with pytest.raises(
            ToolArgumentValidationError, match="Nothing to change"
        ):
            await propose({"content": content})


@pytest.mark.asyncio
class TestNulls:
    """A null optional argument means it wasn't sent, as some clients send
    every optional argument. Calls go through ``_handle``, as real ones do."""

    async def test_null_content_beside_edits_is_ignored(self, sign_in, wiki):
        result = await WikiProposeEditTool()._handle(
            {
                "path": "eng/deploys",
                "base_revision": 3,
                "change_message": "x",
                "edits": [{"old": "Tuesdays", "new": "Wednesdays"}],
                "content": None,
                "title": None,
                "data_source_url": None,
                "data_source_ttl": None,
            }
        )
        proposal = result.meta[PROPOSAL_META_KEY]
        assert "Wednesdays" in proposal["new_source"]
        assert proposal["new_title"] == "Deploys"
        assert proposal["data_source"] == {}

    async def test_nulls_leave_the_data_source_alone(self, sign_in, wiki):
        wiki.page = PAGE | {"data_source_url": "https://x.test/d.json"}
        result = await WikiProposeEditTool()._handle(
            {
                "path": "eng/deploys",
                "base_revision": 3,
                "change_message": "x",
                "content": "new",
                "data_source_url": None,
            }
        )
        token = result.meta[PROPOSAL_META_KEY]["token"]
        await WikiConfirmEditTool().call({"token": token})
        assert "data_source_url" not in saves(wiki)[0][2]

    async def test_null_optionals_on_create_are_ignored(self, sign_in, wiki):
        result = await WikiProposeNewPageTool()._handle(
            CREATE | {"data_source_url": None, "data_source_ttl": None}
        )
        assert result.meta[PROPOSAL_META_KEY]["data_source"] == {}


@pytest.mark.asyncio
class TestSignIn:
    @pytest.mark.parametrize(
        "tool, arguments",
        [
            (
                WikiProposeEditTool(),
                {
                    "path": "eng/deploys",
                    "base_revision": 3,
                    "change_message": "x",
                    "content": "new",
                },
            ),
            (WikiProposeNewPageTool(), CREATE),
        ],
        ids=["edit", "create"],
    )
    async def test_an_api_token_is_told_it_needs_oauth(
        self, sign_in, wiki, tool, arguments
    ):
        sign_in(access_token(kind=TokenKind.API))
        with pytest.raises(WikiAPIError, match="needs an OAuth sign-in"):
            await tool.call(arguments)
        assert wiki.gets == [] and wiki.writes == []

    async def test_needing_oauth_is_a_refusal_not_an_outage(
        self, sign_in, wiki
    ):
        sign_in(access_token(kind=TokenKind.API))
        with pytest.raises(WikiToolError) as exc:
            await WikiProposeEditTool().run(
                {
                    "path": "eng/deploys",
                    "base_revision": 3,
                    "change_message": "x",
                    "content": "new",
                }
            )
        assert exc.value.log_level == logging.WARNING

    async def test_another_user_cannot_save_the_proposal(self, sign_in, wiki):
        _, proposal = await propose({"content": "new"})
        sign_in(access_token("mallory"))
        with pytest.raises(
            WikiAPIError, match="no longer waiting to be saved"
        ):
            await WikiConfirmEditTool().call({"token": proposal["token"]})
        assert saves(wiki) == []
        # It's still alice's to save.
        sign_in(access_token("alice"))
        await WikiConfirmEditTool().call({"token": proposal["token"]})
        assert len(saves(wiki)) == 1


@pytest.mark.asyncio
class TestFailedSave:
    def fail_saves(self, wiki, monkeypatch, error):
        write = wiki.write

        async def failing(method, path, body):
            if path != "preview/":
                raise error
            return await write(method, path, body)

        set_wiki_write(monkeypatch, failing)
        return lambda: set_wiki_write(monkeypatch, write)

    @pytest.mark.parametrize(
        "error",
        [
            WikiAPIError("locked", "409", code="locked"),
            WikiAPIError("slow down", "429"),
            WikiAPIError("down", "503"),
            WikiAPIError("unreachable", "connection"),
        ],
        ids=["locked", "rate-limited", "down", "unreachable"],
    )
    async def test_a_save_that_may_work_later_keeps_the_proposal(
        self, sign_in, wiki, monkeypatch, error
    ):
        _, proposal = await propose({"content": "new"})
        restore = self.fail_saves(wiki, monkeypatch, error)
        with pytest.raises(WikiAPIError) as exc:
            await WikiConfirmEditTool().call({"token": proposal["token"]})
        assert str(exc.value).endswith(RETRY_HINT)
        restore()
        await WikiConfirmEditTool().call({"token": proposal["token"]})
        assert len(saves(wiki)) == 1

    @pytest.mark.parametrize(
        "error",
        [
            WikiAPIError("changed", "409", code="conflict"),
            WikiAPIError("no", "403"),
        ],
        ids=["conflict", "forbidden"],
    )
    async def test_a_final_refusal_uses_up_the_proposal(
        self, sign_in, wiki, monkeypatch, error
    ):
        _, proposal = await propose({"content": "new"})
        self.fail_saves(wiki, monkeypatch, error)
        with pytest.raises(WikiAPIError) as exc:
            await WikiConfirmEditTool().call({"token": proposal["token"]})
        assert RETRY_HINT not in str(exc.value)
        with pytest.raises(
            WikiAPIError, match="no longer waiting to be saved"
        ):
            await WikiConfirmEditTool().call({"token": proposal["token"]})


@pytest.mark.asyncio
async def test_the_proposal_reaches_the_view_through_handle(sign_in, wiki):
    result = await WikiProposeEditTool()._handle(
        {
            "path": "eng/deploys",
            "base_revision": 3,
            "change_message": "x",
            "content": "new",
        }
    )
    assert result.meta[PROPOSAL_META_KEY]["token"]
    assert (
        result.meta[PROPOSAL_META_KEY]["token"] not in result.content[0].text
    )


@pytest.mark.asyncio
class TestFinalNewline:
    """Whether a page ends in a newline doesn't show in the diff, so the
    page keeps its own."""

    async def test_dropping_only_the_final_newline_is_no_change(
        self, sign_in, wiki
    ):
        with pytest.raises(ToolArgumentValidationError, match="Nothing to"):
            await propose({"content": PAGE["content"].removesuffix("\n")})

    async def test_new_content_keeps_the_pages_final_newline(
        self, sign_in, wiki
    ):
        _, proposal = await propose({"content": "# Deploys\n\nDaily."})
        assert proposal["new_source"] == "# Deploys\n\nDaily.\n"

    async def test_a_page_without_one_doesnt_gain_one(self, sign_in, wiki):
        wiki.page = PAGE | {"content": "a\nb"}
        _, proposal = await propose({"content": "a\nc\n"})
        assert proposal["new_source"] == "a\nc"

    async def test_trailing_blank_lines_still_count(self, sign_in, wiki):
        _, proposal = await propose({"content": PAGE["content"] + "\n"})
        assert proposal["new_source"] == PAGE["content"] + "\n"


@pytest.mark.asyncio
async def test_a_removed_rule_counts_as_a_removed_line(sign_in, wiki):
    wiki.page = PAGE | {"content": "a\n---\nb\n"}
    result, proposal = await propose({"content": "a\nb\n"})
    assert "removes 1 line." in message(result)
    assert "\n----\n" in f"\n{proposal['diff']}\n"


@pytest.mark.parametrize(
    "status, level",
    [("409", logging.WARNING), ("401", logging.ERROR), ("503", logging.ERROR)],
)
def test_wiki_refusals_are_warnings_and_outages_errors(status, level):
    assert WikiToolError("x", "wiki_propose_edit", status).log_level == level


def view_retry_hint():
    """The ending the review view looks for to let the user save again."""
    html = asset_path("html/wiki-edit.html").read_text()
    return html.split('const RETRY_HINT = "', 1)[1].split('"', 1)[0]


def test_the_view_looks_for_the_retry_hint():
    assert RETRY_HINT.endswith(view_retry_hint())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, kept",
    [
        (WikiAPIError("slow down", "429"), True),
        (WikiAPIError("notify failed", "500"), False),
        (WikiAPIError("read timeout", "connection"), False),
    ],
    ids=["rate-limited", "server-error", "timeout"],
)
async def test_a_create_is_retried_only_after_a_rate_limit(
    sign_in, wiki, monkeypatch, error, kept
):
    """A 5xx or a timeout can come after the wiki made the page, and a
    second create would make a duplicate."""
    result = await WikiProposeNewPageTool().call(CREATE)
    token = result.meta[PROPOSAL_META_KEY]["token"]

    async def failing(method, path, body):
        raise error

    set_wiki_write(monkeypatch, failing)
    with pytest.raises(WikiAPIError) as exc:
        await WikiConfirmEditTool().call({"token": token})
    assert str(exc.value).endswith(RETRY_HINT) is kept
    # Not kept, but not a failure either: the page may have been made.
    assert str(exc.value).startswith(MAYBE_SAVED_MESSAGE) is not kept


class UnavailableSession(InMemorySession):
    """A session whose store is down for the calls named in *failing*:
    ``"set"`` (storing a proposal, or putting one back) and ``"pop"``."""

    def __init__(self, failing):
        super().__init__()
        self.failing = set(failing)

    async def _store(self, key, value, ttl_seconds):
        if "set" in self.failing:
            raise SessionUnavailableError("down")
        await super()._store(key, value, ttl_seconds)

    async def _store_unless(self, key, value, ttl_seconds, unless):
        if "set" in self.failing:
            raise SessionUnavailableError("down")
        return await super()._store_unless(key, value, ttl_seconds, unless)

    async def _pop(self, key, mark=None):
        if "pop" in self.failing:
            raise SessionUnavailableError("down")
        return await super()._pop(key, mark)


@pytest.mark.asyncio
class TestStoreOutage:
    """Proposals aren't a cache: losing one to a store outage is reported,
    never passed off as a proposal ready to save."""

    async def test_a_proposal_that_cant_be_kept_is_an_error(
        self, sign_in, wiki
    ):
        set_session(UnavailableSession({"set"}))
        with pytest.raises(SessionStoreError, match="couldn't be kept"):
            await propose({"content": "new"})

    async def test_a_proposal_that_cant_be_read_can_be_saved_again(
        self, sign_in, wiki
    ):
        session = UnavailableSession({"pop"})
        set_session(session)
        _, proposal = await propose({"content": "new"})
        with pytest.raises(SessionStoreError) as exc:
            await WikiConfirmEditTool().call({"token": proposal["token"]})
        message = str(exc.value)
        assert "is kept" not in message
        assert message.startswith(STORE_FAILED_MESSAGE)
        assert message.endswith(view_retry_hint())
        session.failing.clear()
        await WikiConfirmEditTool().call({"token": proposal["token"]})
        assert len(saves(wiki)) == 1

    async def test_a_failed_save_that_cant_be_kept_says_so(
        self, sign_in, wiki, monkeypatch
    ):
        session = UnavailableSession(set())
        set_session(session)
        _, proposal = await propose({"content": "new"})
        session.failing.add("set")

        async def locked(method, path, body):
            raise WikiAPIError("locked", "409", code="locked")

        set_wiki_write(monkeypatch, locked)
        with pytest.raises(WikiAPIError) as exc:
            await WikiConfirmEditTool().call({"token": proposal["token"]})
        assert str(exc.value).endswith(
            "couldn't be kept to try again. Ask for it to be proposed again."
        )
        assert exc.value.code == "locked"


@pytest.mark.asyncio
async def test_saves_to_the_path_the_read_found(sign_in, wiki):
    """The read follows a redirect from an old path, but the save isn't
    redirected, so it goes to the page's own path."""
    wiki.page = PAGE | {"path": "eng/releases"}
    _, proposal = await propose({"content": "new"})
    assert proposal["path"] == "eng/releases"
    await WikiConfirmEditTool().call({"token": proposal["token"]})
    assert saves(wiki)[0][:2] == ("PATCH", "pages/eng/releases")


@pytest.mark.asyncio
class TestDataSourceNoLongerAllowed:
    """A page whose data source the wiki has since stopped allowing can
    still be edited: the wiki refuses that source only when it's sent."""

    @pytest.fixture(autouse=True)
    def refused_source(self, wiki, monkeypatch):
        wiki.page = PAGE | {"data_source_url": "https://old.test/x.json"}
        write = wiki.write

        async def refusing(method, path, body):
            if path == "preview/" and body.get("data_source_url"):
                raise WikiAPIError(
                    "The wiki refused the change (HTTP 400): "
                    "`data_source_url`: That domain isn't allowed.",
                    "400",
                    code="invalid_request",
                )
            return await write(method, path, body)

        set_wiki_write(monkeypatch, refusing)

    @pytest.mark.parametrize(
        "arguments", [{"content": "new"}, {"title": "Releases"}]
    )
    async def test_its_content_and_title(self, sign_in, wiki, arguments):
        _, proposal = await propose(arguments)
        assert proposal["old_preview"] is None

    async def test_taking_it_out(self, sign_in, wiki):
        _, proposal = await propose({"data_source_url": ""})
        assert proposal["old_preview"] is None
        assert proposal["new_preview"]

    async def test_setting_another_it_refuses(self, sign_in, wiki):
        with pytest.raises(ToolArgumentValidationError, match="allowed"):
            await propose({"data_source_url": "https://new.test/x.json"})


@pytest.mark.asyncio
class TestRefusedBeforeReview:
    """What the wiki is sure to refuse is refused when it's proposed, not
    after the user has reviewed it and clicked Save."""

    @pytest.mark.parametrize(
        "arguments, field",
        [
            ({"title": "   "}, "title"),
            ({"change_message": ""}, "change_message"),
            ({"title": "x" * 256}, "title"),
            ({"change_message": "x" * 501}, "change_message"),
            ({"content": "a\x00b"}, "content"),
        ],
    )
    async def test_a_create_with_text_the_wiki_refuses(
        self, sign_in, wiki, arguments, field
    ):
        with pytest.raises(ToolArgumentValidationError) as exc:
            await WikiProposeNewPageTool().call(CREATE | arguments)
        assert exc.value.argument_names == [field]
        assert wiki.writes == []

    async def test_an_edit_with_a_blank_title(self, sign_in, wiki):
        with pytest.raises(ToolArgumentValidationError, match="title"):
            await propose({"title": " "})

    async def test_titles_are_compared_as_the_wiki_stores_them(
        self, sign_in, wiki
    ):
        with pytest.raises(ToolArgumentValidationError, match="Nothing"):
            await propose({"title": f" {PAGE['title']} "})

    async def test_a_data_source_the_wiki_wont_fetch(
        self, sign_in, wiki, monkeypatch
    ):
        async def refusing(method, path, body):
            raise WikiAPIError(
                "The wiki refused the change (HTTP 400): `data_source_url`: "
                "That domain isn't allowed.",
                "400",
                code="invalid_request",
            )

        set_wiki_write(monkeypatch, refusing)
        with pytest.raises(ToolArgumentValidationError) as exc:
            await WikiProposeNewPageTool().call(
                CREATE | {"data_source_url": "https://evil.test/x.json"}
            )
        assert str(exc.value).endswith(
            "`data_source_url`: That domain isn't allowed."
        )

    async def test_a_rate_limited_preview(self, sign_in, wiki, monkeypatch):
        async def limited(method, path, body):
            raise WikiAPIError("slow down", "429")

        set_wiki_write(monkeypatch, limited)
        with pytest.raises(WikiAPIError, match="wait a minute") as exc:
            await propose({"content": "new"})
        assert exc.value.status == "429"

    async def test_other_preview_failures_still_propose(
        self, sign_in, wiki, monkeypatch
    ):
        async def down(method, path, body):
            raise WikiAPIError("down", "503")

        set_wiki_write(monkeypatch, down)
        _, proposal = await propose({"content": "new"})
        assert proposal["new_preview"] is None


class StatefulWiki:
    """Stands in for the wiki the way its API checks an edit: first
    whether it changes anything, then a lock, then the revision. A save can
    be made to go through and then fail, as if its answer was lost."""

    def __init__(self):
        self.page = dict(PAGE)
        self.locked = False
        # Set to an error to raise after the next save goes through.
        self.lose_answer = None

    async def get(self, path, **params):
        if path != f"pages/{self.page['path']}":
            raise WikiAPIError("The wiki has no page you can read.", "404")
        return dict(self.page)

    async def write(self, method, path, body):
        if path == "preview/":
            return {"html": f"<p>{body['content']}</p>"}
        if path != f"pages/{self.page['path']}":
            raise WikiAPIError("not found", "404", code="not_found")
        content = body.get("content")
        if content is not None:
            content = wiki_edits.expand_tabs(content)
        if all(
            body.get(field, self.page[field]) == self.page[field]
            for field in ("title", "data_source_url", "data_source_ttl")
        ) and content in (None, self.page["content"]):
            raise WikiAPIError(
                "The wiki refused the change (HTTP 400): Nothing to change: "
                "the page already has that title, content and data source.",
                "400",
                code="invalid_request",
            )
        if self.locked:
            raise WikiAPIError("locked", "409", code="locked")
        if body["base_revision"] != self.page["revision"]:
            raise WikiAPIError("changed", "409", code="conflict")
        title = body.get("title", self.page["title"])
        if title != self.page["title"]:
            directory = self.page["path"].rpartition("/")[0]
            self.page["path"] = f"{directory}/{wiki_edits.slugify(title)}"
        self.page.update(
            title=title,
            content=self.page["content"] if content is None else content,
            revision=self.page["revision"] + 1,
            **{
                f: body[f]
                for f in ("data_source_url", "data_source_ttl")
                if f in body
            },
        )
        if self.lose_answer is not None:
            error, self.lose_answer = self.lose_answer, None
            raise error
        return dict(self.page)

    def someone_else_edits(self):
        self.page.update(
            content="someone else's\n", revision=self.page["revision"] + 1
        )


@pytest.fixture
def real_wiki(monkeypatch):
    fake = StatefulWiki()
    for module in (wiki_propose_edit, wiki_confirm_edit):
        monkeypatch.setattr(module, "wiki_get", fake.get)
    set_wiki_write(monkeypatch, fake.write)
    return fake


async def confirm(proposal):
    return await WikiConfirmEditTool().call({"token": proposal["token"]})


@pytest.mark.asyncio
class TestSaveAfterLostAnswer:
    """A save can go through and still fail, its answer lost. The wiki
    then refuses the retry as changing nothing, which is the save."""

    @pytest.mark.parametrize(
        "error",
        [
            WikiAPIError("down", "503"),
            WikiAPIError("timed out", "connection"),
            WikiAPIError("unreadable", "bad_response"),
        ],
        ids=["down", "timeout", "unreadable"],
    )
    async def test_a_retry_finds_it_saved(self, sign_in, real_wiki, error):
        _, proposal = await propose({"content": "new\tline"})
        real_wiki.lose_answer = error
        with pytest.raises(WikiAPIError, match="try saving again"):
            await confirm(proposal)
        saved = await confirm(proposal)
        assert saved["revision"] == 4
        # The wiki stored it with its tab expanded.
        assert real_wiki.page["content"] == "new line\n"

    async def test_someone_elses_edit_since_leaves_it_in_doubt(
        self, sign_in, real_wiki
    ):
        _, proposal = await propose({"content": "new"})
        real_wiki.lose_answer = WikiAPIError("down", "503")
        with pytest.raises(WikiAPIError):
            await confirm(proposal)
        real_wiki.someone_else_edits()
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert str(exc.value).startswith(MAYBE_SAVED_MESSAGE)

    async def test_a_real_conflict_without_a_lost_answer_fails(
        self, sign_in, real_wiki
    ):
        _, proposal = await propose({"content": "new"})
        real_wiki.someone_else_edits()
        with pytest.raises(WikiAPIError, match="changed") as exc:
            await confirm(proposal)
        assert not str(exc.value).startswith(MAYBE_SAVED_MESSAGE)

    async def test_a_rename_it_saved_may_have_been_saved(
        self, sign_in, real_wiki
    ):
        """A rename moves the page, so the retry finds nothing at the old
        path: that's no failure."""
        _, proposal = await propose({"title": "Releases"})
        real_wiki.lose_answer = WikiAPIError("down", "503")
        with pytest.raises(WikiAPIError):
            await confirm(proposal)
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert str(exc.value).startswith(MAYBE_SAVED_MESSAGE)
        assert "renamed" in str(exc.value)

    async def test_a_page_gone_after_a_content_edit_doesnt_blame_a_rename(
        self, sign_in, real_wiki
    ):
        _, proposal = await propose({"content": "new"})
        real_wiki.lose_answer = WikiAPIError("down", "503")
        with pytest.raises(WikiAPIError):
            await confirm(proposal)
        real_wiki.page["path"] = "eng/elsewhere"
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert str(exc.value).startswith(MAYBE_SAVED_MESSAGE)
        assert "renamed" not in str(exc.value)

    async def test_a_lock_after_a_lost_answer_that_cant_be_kept(
        self, sign_in, real_wiki
    ):
        session = UnavailableSession(set())
        set_session(session)
        _, proposal = await propose({"content": "new"})
        real_wiki.lose_answer = WikiAPIError("down", "503")
        with pytest.raises(WikiAPIError):
            await confirm(proposal)
        # Someone else's edit since, then a lock: whether it was saved is
        # still open, and it can't be kept to find out.
        real_wiki.someone_else_edits()
        real_wiki.page["revision"] = 3
        real_wiki.locked = True
        session.failing.add("set")
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert str(exc.value).startswith(MAYBE_SAVED_MESSAGE)

    async def test_a_cancelled_save_is_kept_for_a_retry(
        self, sign_in, real_wiki, monkeypatch
    ):
        """The view gave up waiting; the edit may have been sent."""
        _, proposal = await propose({"content": "new"})

        sent = asyncio.Event()

        async def hang(method, path, body):
            sent.set()
            await asyncio.sleep(60)

        set_wiki_write(monkeypatch, hang)
        task = asyncio.create_task(confirm(proposal))
        await sent.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        set_wiki_write(monkeypatch, real_wiki.write)
        assert (await confirm(proposal))["revision"] == 4


@pytest.mark.asyncio
class TestNotSent:
    """A save the wiki surely didn't take is kept, even a create's."""

    @pytest.mark.parametrize(
        "error",
        [
            WikiAPIError("refused", "unreachable"),
            WikiAPIError("x", "503", code="courtlistener_unavailable"),
            WikiAPIError("reconnect", "401"),
        ],
        ids=["unreachable", "sign-in-unchecked", "sign-in-refused"],
    )
    async def test_is_kept(self, sign_in, wiki, monkeypatch, error):
        result = await WikiProposeNewPageTool().call(CREATE)
        token = result.meta[PROPOSAL_META_KEY]["token"]
        write = wiki.write

        async def failing(method, path, body):
            if path != "preview/":
                raise error
            return await write(method, path, body)

        set_wiki_write(monkeypatch, failing)
        with pytest.raises(WikiAPIError) as exc:
            await WikiConfirmEditTool().call({"token": token})
        assert str(exc.value).endswith(RETRY_HINT)
        assert not str(exc.value).startswith(MAYBE_SAVED_MESSAGE)
        set_wiki_write(monkeypatch, write)
        await WikiConfirmEditTool().call({"token": token})
        assert len(saves(wiki)) == 1


@pytest.mark.asyncio
class TestMaybeSaved:
    """A save that may have gone through but can't be tried again is
    reported as neither saved nor failed."""

    async def fail(self, monkeypatch, status):
        async def down(method, path, body):
            raise WikiAPIError("down", status)

        set_wiki_write(monkeypatch, down)

    async def test_an_edit_that_cant_be_kept(self, sign_in, wiki, monkeypatch):
        session = UnavailableSession(set())
        set_session(session)
        _, proposal = await propose({"content": "new"})
        session.failing.add("set")
        await self.fail(monkeypatch, "503")
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert str(exc.value).startswith(MAYBE_SAVED_MESSAGE)
        assert "couldn't be kept" in str(exc.value)

    async def test_an_edit_that_has_expired(self, sign_in, wiki, monkeypatch):
        _, proposal = await propose({"content": "new"})
        await self.fail(monkeypatch, "connection")
        now = wiki_confirm_edit.time.time()
        monkeypatch.setattr(
            wiki_confirm_edit.time, "time", lambda: now + 31 * 60
        )
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert str(exc.value).startswith(MAYBE_SAVED_MESSAGE)
        assert "expired" in str(exc.value)


@pytest.mark.asyncio
class TestPutBack:
    async def test_keeps_only_the_time_it_had_left(
        self, sign_in, wiki, monkeypatch
    ):
        session = InMemorySession()
        set_session(session)
        _, proposal = await propose({"content": "new"})
        now = wiki_confirm_edit.time.time()
        monkeypatch.setattr(
            wiki_confirm_edit.time, "time", lambda: now + 20 * 60
        )

        async def locked(method, path, body):
            raise WikiAPIError("locked", "409", code="locked")

        set_wiki_write(monkeypatch, locked)
        with pytest.raises(WikiAPIError, match="try saving again"):
            await confirm(proposal)
        [(_, expires)] = [
            v for k, v in session._data.items() if ":wiki-edit:" in k
        ]
        left = expires - session_module.time.monotonic()
        assert 9 * 60 < left <= 10 * 60

    async def test_isnt_put_back_once_discarded(
        self, sign_in, wiki, monkeypatch
    ):
        """Discard during a save that then fails in a way that's kept: the
        discarded change mustn't come back to life."""
        _, proposal = await propose({"content": "new"})
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_failure(method, path, body):
            started.set()
            await release.wait()
            raise WikiAPIError("down", "503")

        set_wiki_write(monkeypatch, slow_failure)
        task = asyncio.create_task(confirm(proposal))
        await started.wait()
        discarded = await WikiDiscardEditTool().call(
            {"token": proposal["token"]}
        )
        assert discarded["discarded"] is False
        release.set()
        with pytest.raises(WikiAPIError) as exc:
            await task
        assert str(exc.value).startswith(MAYBE_SAVED_MESSAGE)
        assert "discarded meanwhile" in str(exc.value)
        with pytest.raises(WikiAPIError, match="no longer waiting"):
            await confirm(proposal)


@pytest.mark.asyncio
class TestDiscard:
    async def test_says_nothing_was_saved_only_when_so(
        self, sign_in, wiki, monkeypatch
    ):
        _, proposal = await propose({"content": "new"})
        result = await WikiDiscardEditTool().call({"token": proposal["token"]})
        assert result == {
            "message": "Discarded. Nothing was saved.",
            "discarded": True,
            "maybe_saved": False,
        }

    async def test_after_an_outage_it_may_have_saved(
        self, sign_in, wiki, monkeypatch
    ):
        _, proposal = await propose({"content": "new"})

        async def down(method, path, body):
            raise WikiAPIError("down", "503")

        set_wiki_write(monkeypatch, down)
        with pytest.raises(WikiAPIError):
            await confirm(proposal)
        result = await WikiDiscardEditTool().call({"token": proposal["token"]})
        assert result["discarded"] is True
        assert result["maybe_saved"] is True

    async def test_when_it_was_already_saved(self, sign_in, wiki):
        _, proposal = await propose({"content": "new"})
        await confirm(proposal)
        result = await WikiDiscardEditTool().call({"token": proposal["token"]})
        assert result["discarded"] is False
        assert "Nothing was saved" not in result["message"]


@pytest.mark.asyncio
async def test_another_client_of_the_same_user_cannot_save_it(sign_in, wiki):
    _, proposal = await propose({"content": "new"})
    token = access_token()
    sign_in(
        AccessToken(
            token=token.token,
            client_id="another-app",
            scopes=token.scopes,
            claims=token.claims,
        )
    )
    with pytest.raises(WikiAPIError, match="no longer waiting"):
        await confirm(proposal)
    assert saves(wiki) == []


@pytest.mark.asyncio
async def test_discarding_drops_the_proposal(sign_in, wiki):
    _, proposal = await propose({"content": "new"})
    result = await WikiDiscardEditTool().call({"token": proposal["token"]})
    assert "Discarded" in result["message"]
    with pytest.raises(WikiAPIError, match="no longer waiting"):
        await WikiConfirmEditTool().call({"token": proposal["token"]})
    assert saves(wiki) == []


@pytest.mark.parametrize(
    "name, value",
    [
        ("GONE_MESSAGE", GONE_MESSAGE),
        ("MAYBE_SAVED_MESSAGE", MAYBE_SAVED_MESSAGE),
    ],
)
def test_the_view_looks_for_the_message(name, value):
    html = asset_path("html/wiki-edit.html").read_text()
    view = html.split(f'const {name} = "', 1)[1].split('"', 1)[0]
    assert view == value


def test_only_an_edit_can_remove_a_data_source():
    edit = WikiProposeEditTool().parameters["properties"]["data_source_url"]
    create = WikiProposeNewPageTool().parameters["properties"][
        "data_source_url"
    ]
    assert "removes it" in edit["description"]
    assert "removes it" not in create["description"]


def test_the_views_tools_are_callable_from_chatgpts_widgets():
    for tool in (WikiConfirmEditTool(), WikiDiscardEditTool()):
        assert tool.meta["openai/widgetAccessible"] is True
        assert tool.meta["ui"]["visibility"] == ["app"]


@pytest.mark.asyncio
class TestAsStored:
    """The diff and the "nothing to change" check see the content as the
    wiki will store it."""

    async def test_a_tab_only_edit_changes_nothing(self, sign_in, wiki):
        wiki.page = PAGE | {"content": "List:\n    indented\n"}
        with pytest.raises(ToolArgumentValidationError, match="Nothing"):
            await propose(
                {"edits": [{"old": "    indented", "new": "\tindented"}]}
            )

    async def test_tabs_in_fenced_code_are_kept(self, sign_in, wiki):
        _, proposal = await propose({"content": "a\tb\n```\nc\td\n```\n"})
        assert proposal["new_source"] == "a   b\n```\nc\td\n```\n"

    async def test_the_wikis_own_normalization_is_used_when_given(
        self, sign_in, wiki, monkeypatch
    ):
        write = wiki.write

        async def normalizing(method, path, body):
            if path == "preview/":
                content = body["content"].replace(
                    "https://wiki.free.law/c/eng/x", "#eng/x"
                )
                return {"html": f"<p>{content}</p>", "content": content}
            return await write(method, path, body)

        set_wiki_write(monkeypatch, normalizing)
        _, proposal = await propose(
            {"content": "See https://wiki.free.law/c/eng/x\n"}
        )
        assert proposal["new_source"] == "See #eng/x\n"
        assert "+See #eng/x" in proposal["diff"]
        wiki.page = PAGE | {"content": "See #eng/x\n"}
        with pytest.raises(ToolArgumentValidationError, match="Nothing"):
            await propose({"content": "See https://wiki.free.law/c/eng/x\n"})

    @pytest.mark.parametrize("separator", ["\u2028", "\x0c", "\x85", "\x1c"])
    async def test_a_line_break_the_markdown_doesnt_see_shows_in_the_diff(
        self, sign_in, wiki, separator
    ):
        wiki.page = PAGE | {"content": f"Tuesdays.{separator}Never\n"}
        _, proposal = await propose(
            {"content": "Tuesdays.\nNever\n", "title": "Renamed"}
        )
        assert "+Never" in proposal["diff"]

    async def test_a_rename_alone_doesnt_send_the_content(self, sign_in, wiki):
        """Sent, it would be normalized again, and a page's mixed line
        endings would all become CRLFs."""
        wiki.page = PAGE | {"content": "# T\r\nline two\nline three\r\n"}
        _, proposal = await propose({"title": "Renamed"})
        await confirm(proposal)
        [(_, _, body)] = saves(wiki)
        assert "content" not in body
        assert body["title"] == "Renamed"


@pytest.mark.asyncio
class TestTitleSlug:
    @pytest.mark.parametrize("title", ["Привет", "日本語ページ", "!!!"])
    async def test_a_title_with_no_path_is_refused(self, sign_in, wiki, title):
        with pytest.raises(ToolArgumentValidationError) as exc:
            await WikiProposeNewPageTool().call(CREATE | {"title": title})
        assert exc.value.error_kind == "empty_slug"
        with pytest.raises(ToolArgumentValidationError):
            await propose({"title": title})
        assert wiki.writes == []

    async def test_a_title_whose_path_is_too_long_is_refused(
        self, sign_in, wiki
    ):
        with pytest.raises(ToolArgumentValidationError, match="path"):
            await WikiProposeNewPageTool().call(
                CREATE | {"title": "\ufb00" * 200}
            )

    async def test_some_ascii_is_enough(self, sign_in, wiki):
        await WikiProposeNewPageTool().call(CREATE | {"title": "C++ Привет"})


@pytest.mark.asyncio
class TestPreviewRefusals:
    @pytest.mark.parametrize("status", ["401", "403"])
    async def test_a_sign_in_the_wiki_wont_take_is_refused_up_front(
        self, sign_in, wiki, monkeypatch, status
    ):
        async def refusing(method, path, body):
            raise WikiAPIError("no", status)

        set_wiki_write(monkeypatch, refusing)
        with pytest.raises(WikiAPIError) as exc:
            await WikiProposeNewPageTool().call(CREATE)
        assert exc.value.status == status

    async def test_a_padded_data_source_url_is_measured_stripped(
        self, sign_in, wiki
    ):
        url = "https://x.test/" + "a" * 485
        result = await WikiProposeNewPageTool().call(
            CREATE | {"data_source_url": f"  {url}  "}
        )
        proposal = result.meta[PROPOSAL_META_KEY]
        assert proposal["data_source"]["data_source_url"]["new"] == url


class SlowPopSession(InMemorySession):
    """A session whose pop answers only after a pause, as Redis does, so a
    cancel can land while the proposal is on its way out."""

    async def _pop(self, key, mark=None):
        value = await super()._pop(key, mark)
        await asyncio.sleep(0.05)
        return value


@pytest.mark.asyncio
class TestCancelledTake:
    async def test_a_cancel_while_the_proposal_is_taken_keeps_it(
        self, sign_in, real_wiki
    ):
        set_session(SlowPopSession())
        _, proposal = await propose({"content": "new"})
        task = asyncio.create_task(confirm(proposal))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Nothing was sent, and the proposal is back, not marked uncertain.
        assert real_wiki.page["revision"] == 3
        assert (await confirm(proposal))["revision"] == 4

    async def test_a_put_back_that_fails_doesnt_hide_the_cancel(
        self, sign_in, real_wiki, monkeypatch, caplog
    ):
        _, proposal = await propose({"content": "new"})

        sent = asyncio.Event()

        async def hang(method, path, body):
            sent.set()
            await asyncio.sleep(60)

        async def broken(*args):
            raise RuntimeError("boom")

        set_wiki_write(monkeypatch, hang)
        monkeypatch.setattr(WikiConfirmEditTool, "put_back", broken)
        task = asyncio.create_task(confirm(proposal))
        await sent.wait()
        task.cancel()
        with (
            caplog.at_level(logging.WARNING),
            pytest.raises(asyncio.CancelledError),
        ):
            await task
        assert "put-back after a cancelled save failed" in caplog.text


class TestToken:
    @pytest.mark.parametrize(
        "token", ["x" * 32 + ":discarded", "short", "x" * 10_000, "a b" * 11]
    )
    async def test_only_a_token_the_server_made_is_taken(self, sign_in, token):
        for tool in (WikiConfirmEditTool(), WikiDiscardEditTool()):
            with pytest.raises(ToolArgumentValidationError):
                await tool.run({"token": token})

    async def test_proposals_are_made_with_tokens_the_schema_takes(
        self, sign_in, wiki
    ):
        import jsonschema

        _, proposal = await propose({"content": "new"})
        jsonschema.validate(proposal["token"], wiki_edits.TOKEN_PROPERTY)

    def test_the_key_holds_a_hash_of_the_token_shared_with_its_mark(
        self, sign_in
    ):
        token = "t" * 32
        key = session_module.wiki_edit_key(token)
        mark = session_module.wiki_edit_discarded_key(token)
        assert token not in key
        # The hash tag: what Redis Cluster places a key by.
        tag = key[key.index("{") + 1 : key.index("}")]
        assert tag == mark[mark.index("{") + 1 : mark.index("}")]
        assert tag == session_module.hmac_hex(token)


@pytest.mark.asyncio
class TestErrorEndings:
    """The view tells errors apart by how they start and end."""

    async def test_a_kept_save_that_may_have_saved_says_so(
        self, sign_in, real_wiki
    ):
        _, proposal = await propose({"content": "new"})
        real_wiki.lose_answer = WikiAPIError("Bad Gateway", "502")
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        text = str(exc.value)
        assert text.startswith(MAYBE_SAVED_MESSAGE)
        assert "Bad Gateway. " in text
        assert text.endswith(view_retry_hint())

    async def test_a_kept_save_that_cant_have_saved_doesnt(
        self, sign_in, real_wiki
    ):
        _, proposal = await propose({"content": "new"})
        real_wiki.locked = True
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert not str(exc.value).startswith(MAYBE_SAVED_MESSAGE)
        assert str(exc.value).endswith(RETRY_HINT)

    async def test_a_final_failure_says_to_propose_it_again(
        self, sign_in, real_wiki
    ):
        _, proposal = await propose({"content": "new"})
        real_wiki.someone_else_edits()
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert str(exc.value) == f"changed. {wiki_edits.PROPOSE_AGAIN}"

    def test_the_view_looks_for_how_final_failures_end(self):
        html = asset_path("html/wiki-edit.html").read_text()
        view = html.split('const PROPOSE_AGAIN = "', 1)[1].split('"', 1)[0]
        assert view == wiki_edits.PROPOSE_AGAIN
        view = html.split('const STORE_FAILED_MESSAGE = "', 1)[1].split(
            '"', 1
        )[0]
        assert view == STORE_FAILED_MESSAGE

    async def test_no_change_on_a_first_try_is_a_failure_not_a_save(
        self, sign_in, wiki, monkeypatch
    ):
        """Only after a try that may have saved it does the wiki's "the
        page already has that" mean it was saved."""
        _, proposal = await propose({"content": "new"})

        async def already(method, path, body):
            raise WikiAPIError(
                "The wiki refused the change (HTTP 400): Nothing to change: "
                "the page already has that title, content and data source.",
                "400",
                code="invalid_request",
            )

        set_wiki_write(monkeypatch, already)
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert str(exc.value).endswith(wiki_edits.PROPOSE_AGAIN)

    async def test_a_success_that_doesnt_say_where_may_have_saved(
        self, sign_in, wiki, monkeypatch
    ):
        _, proposal = await propose({"content": "new"})

        async def vague(method, path, body):
            return {"ok": True}

        set_wiki_write(monkeypatch, vague)
        with pytest.raises(WikiAPIError) as exc:
            await confirm(proposal)
        assert str(exc.value).startswith(MAYBE_SAVED_MESSAGE)

    @pytest.mark.parametrize(
        "failure",
        [ValueError("not JSON"), WikiAPIError("down", "503")],
        ids=["unreadable", "down"],
    )
    async def test_a_save_found_on_retry_is_reported_though_the_read_fails(
        self, sign_in, real_wiki, monkeypatch, failure
    ):
        _, proposal = await propose({"content": "new"})
        real_wiki.lose_answer = WikiAPIError("down", "503")
        with pytest.raises(WikiAPIError):
            await confirm(proposal)

        async def failing_get(path, **params):
            raise failure

        monkeypatch.setattr(wiki_confirm_edit, "wiki_get", failing_get)
        saved = await confirm(proposal)
        assert saved["path"] == "eng/deploys"
        assert saved["revision"] is None


@pytest.mark.asyncio
class TestUnchangedTitle:
    async def test_an_unchanged_title_with_no_ascii_is_fine(
        self, sign_in, wiki
    ):
        wiki.page["title"] = "日本語"
        _, proposal = await propose({"content": "new", "title": "日本語"})
        await confirm(proposal)
        assert "title" not in saves(wiki)[0][2]

    async def test_a_changed_title_is_sent(self, sign_in, wiki):
        _, proposal = await propose({"title": "Releases"})
        await confirm(proposal)
        assert saves(wiki)[0][2]["title"] == "Releases"

    async def test_a_title_whose_path_leaves_no_room_for_a_suffix(
        self, sign_in, wiki
    ):
        with pytest.raises(ToolArgumentValidationError, match="path"):
            await WikiProposeNewPageTool().call(CREATE | {"title": "a" * 253})
        await WikiProposeNewPageTool().call(CREATE | {"title": "a" * 252})


class TestWithLineEndingsOf:
    def test_a_page_with_lfs_keeps_them(self):
        assert wiki_edits.with_line_endings_of("a\nb\n", "a\nc\n") == "a\nc\n"

    def test_a_crlf_page_keeps_them(self):
        assert (
            wiki_edits.with_line_endings_of("a\r\nb\r\n", "a\nc\nd\n")
            == "a\r\nc\r\nd\r\n"
        )

    def test_a_mixed_page_keeps_each_kept_lines_own(self):
        stored = "one\r\ntwo\nthree\nfour\r\nfive\r\n"
        new = "one\ntwo\nTHREE\nfour\nsix\nfive\n"
        # A changed line keeps the ending of the line it replaces; an
        # added one takes the page's usual CRLF.
        assert (
            wiki_edits.with_line_endings_of(stored, new)
            == "one\r\ntwo\nTHREE\nfour\r\nsix\r\nfive\r\n"
        )

    def test_a_last_line_without_a_newline(self):
        assert (
            wiki_edits.with_line_endings_of("a\r\nb", "a\nb\nc")
            == "a\r\nb\r\nc"
        )

    async def test_an_edit_to_a_mixed_page_rewrites_only_its_lines(
        self, sign_in, wiki
    ):
        wiki.page["content"] = "one\r\ntwo\nthree\nfour\r\n"
        _, proposal = await propose(
            {"edits": [{"old": "three", "new": "THREE"}]}
        )
        await confirm(proposal)
        assert saves(wiki)[0][2]["content"] == "one\r\ntwo\nTHREE\nfour\r\n"


@pytest.mark.asyncio
class TestSize:
    async def test_a_page_too_big_for_the_wiki_is_refused(self, sign_in, wiki):
        big = "x" * wiki_edits.REQUEST_MAX_BYTES
        with pytest.raises(ToolArgumentValidationError, match="KiB"):
            await propose({"content": big})
        with pytest.raises(ToolArgumentValidationError, match="KiB"):
            await WikiProposeNewPageTool().call(CREATE | {"content": big})
        assert wiki.writes == []

    def test_its_measured_as_sent(self):
        # Each newline is two characters in JSON.
        limit = wiki_edits.REQUEST_MAX_BYTES - wiki_edits.REQUEST_ROOM_BYTES
        wiki_edits.checked_size("\n" * (limit // 2 - 1), "t")
        with pytest.raises(ToolArgumentValidationError):
            wiki_edits.checked_size("\n" * (limit // 2 + 1), "t")


@pytest.mark.asyncio
class TestPreviewBlame:
    @pytest.mark.parametrize(
        "detail, field",
        [
            ("`data_source_url`: not allowed.", "data_source_url"),
            ("`directory` must name a directory.", "directory"),
            ("`content` must be text.", "content"),
        ],
    )
    async def test_names_the_field_the_wiki_refused(
        self, sign_in, wiki, monkeypatch, detail, field
    ):
        async def refusing(method, path, body):
            raise WikiAPIError(
                f"The wiki refused the change (HTTP 400): {detail}",
                "400",
                code="invalid_request",
            )

        set_wiki_write(monkeypatch, refusing)
        with pytest.raises(ToolArgumentValidationError) as exc:
            await WikiProposeNewPageTool().call(
                CREATE | {"data_source_url": "https://x.test/d.json"}
            )
        assert exc.value.argument_names == [field]

    async def test_content_the_wiki_wont_take_is_refused_on_an_edit_too(
        self, sign_in, wiki, monkeypatch
    ):
        async def refusing(method, path, body):
            raise WikiAPIError(
                "The wiki refused the change (HTTP 400): bad content.",
                "400",
                code="invalid_request",
            )

        set_wiki_write(monkeypatch, refusing)
        with pytest.raises(ToolArgumentValidationError) as exc:
            await propose({"content": "new"})
        assert exc.value.argument_names == ["content"]

    async def test_a_missing_directory_is_refused_up_front(
        self, sign_in, wiki, monkeypatch
    ):
        async def no_directory(method, path, body):
            assert body["directory"] == "nope"
            raise WikiAPIError("not found", "404", code="not_found")

        set_wiki_write(monkeypatch, no_directory)
        with pytest.raises(WikiAPIError, match="no directory 'nope'"):
            await WikiProposeNewPageTool().call(CREATE | {"directory": "nope"})


@pytest.mark.asyncio
async def test_a_save_shows_the_normalization_it_brings_with_it(
    sign_in, wiki, monkeypatch
):
    """Every save normalizes the page, so a rename of a page whose source
    was never normalized changes its source too, and the diff shows it."""
    wiki.page["content"] = "See https://wiki.free.law/c/eng/x\n"

    async def normalizing(method, path, body):
        wiki.writes.append((method, path, body))
        if path == "preview/":
            return {
                "html": "<p>See</p>",
                "content": body["content"].replace(
                    "https://wiki.free.law/c/eng/x", "#eng/x"
                ),
            }
        return {**wiki.page, **body, "revision": 4}

    set_wiki_write(monkeypatch, normalizing)
    _, proposal = await propose({"title": "Releases"})
    assert proposal["new_source"] == "See #eng/x\n"
    assert "+See #eng/x" in proposal["diff"]


def test_a_path_that_isnt_unicode_is_refused():
    with pytest.raises(ToolArgumentValidationError, match="Unicode"):
        page_path("eng/\ud800", "wiki_propose_edit")


def test_the_write_tools_are_the_ones_that_say_so():
    from courtlistener_mcp.server.middleware import WIKI_WRITE_TOOL_NAMES

    assert {
        "wiki_propose_edit",
        "wiki_propose_new_page",
        "wiki_confirm_edit",
        "wiki_discard_edit",
    } == WIKI_WRITE_TOOL_NAMES


def test_the_views_tools_are_kept_from_chatgpts_model():
    for tool in (WikiConfirmEditTool(), WikiDiscardEditTool()):
        assert tool.meta["openai/visibility"] == "private"


@pytest.mark.asyncio
async def test_a_failed_save_sends_sentry_neither_the_page_nor_the_token(
    sign_in, wiki, monkeypatch
):
    """Sentry attaches each frame's local variables to an error event:
    the wiki tools' frames go without theirs, and the token and page text
    are scrubbed from the others (a tool's ``arguments``, say)."""
    import sentry_sdk
    from sentry_sdk.transport import Transport

    from courtlistener_mcp.exceptions import before_send, event_scrubber

    events = []

    class Capture(Transport):
        def capture_envelope(self, envelope):
            events.extend(
                item.payload.json
                for item in envelope.items
                if item.type == "event"
            )

    client = sentry_sdk.Client(
        dsn="https://key@example.test/1",
        transport=Capture,
        before_send=before_send,
        event_scrubber=event_scrubber(),
        default_integrations=False,
    )
    # Split, so the event's lines of this file's source don't hold it, and
    # the result not kept, since this frame would carry its text.
    content = "PRIVATE " + "PAGE TEXT"
    proposal = (await propose({"content": content}))[1]

    async def broken(method, path, body):
        raise RuntimeError("boom")

    set_wiki_write(monkeypatch, broken)
    try:
        await WikiConfirmEditTool().call({"token": proposal["token"]})
    except RuntimeError as exc:
        with sentry_sdk.isolation_scope() as scope:
            scope.set_client(client)
            scope.capture_exception(exc)
    client.flush()
    [event] = events
    frames = event["exception"]["values"][0]["stacktrace"]["frames"]
    modules = {frame.get("module") for frame in frames}
    assert "courtlistener_mcp.tools.wiki_confirm_edit" in modules
    for frame in frames:
        if frame.get("module", "").startswith("courtlistener_mcp.tools.wiki_"):
            assert "vars" not in frame
    sent = json.dumps(event)
    assert proposal["token"] not in sent
    assert content not in sent


def test_line_endings_are_kept_quickly_on_a_big_page():
    """Matching only the part between the lines both start and end with
    keeps a big page fast, blank lines and all."""
    import time

    stored = "".join(f"line {n}\r\n\r\n" for n in range(50_000))
    new = wiki_edits.lf(stored).replace("line 25000\n", "LINE\n")
    start = time.monotonic()
    result = wiki_edits.with_line_endings_of(stored, new)
    assert time.monotonic() - start < 2
    assert result == stored.replace("line 25000\r\n", "LINE\r\n")


def test_an_event_through_private_code_keeps_no_frame_variables():
    from courtlistener_mcp.exceptions import before_send

    event = {
        "exception": {
            "values": [
                {
                    "stacktrace": {
                        "frames": [
                            {
                                "module": "httpcore._sync",
                                "vars": {"chunk": "x"},
                            },
                            {"module": "fastmcp.server", "vars": {"c": "x"}},
                        ]
                    }
                },
                {
                    "stacktrace": {
                        "frames": [
                            {
                                "module": "courtlistener_mcp.server.middleware",
                                "vars": {"context": "x"},
                            }
                        ]
                    }
                },
            ]
        }
    }
    sent = before_send(event, {})
    for value in sent["exception"]["values"]:
        for frame in value["stacktrace"]["frames"]:
            assert "vars" not in frame


def test_other_events_keep_theirs():
    from courtlistener_mcp.exceptions import before_send

    frame = {"module": "courtlistener_mcp.tools.search", "vars": {"q": "x"}}
    event = {"exception": {"values": [{"stacktrace": {"frames": [frame]}}]}}
    assert before_send(event, {})["exception"]["values"][0]["stacktrace"][
        "frames"
    ][0]["vars"] == {"q": "x"}


def test_a_holders_quotes_cant_end_the_quote():
    detail = with_refusal_facts(
        "Someone is editing.", {"error": "locked", "locked_by": "Eve” said"}
    )
    assert detail == "The wiki user “Eve' said” is editing."


@pytest.mark.asyncio
async def test_a_preview_404_thats_not_the_wikis_isnt_a_missing_directory(
    sign_in, wiki, monkeypatch
):
    async def no_endpoint(method, path, body):
        raise WikiAPIError("Not Found", "404")

    set_wiki_write(monkeypatch, no_endpoint)
    result = await WikiProposeNewPageTool().call(CREATE)
    assert result.meta[PROPOSAL_META_KEY]["new_preview"] is None


@pytest.mark.asyncio
async def test_a_cancel_while_a_failed_save_is_put_back_keeps_it(
    sign_in, real_wiki, monkeypatch
):
    _, proposal = await propose({"content": "new"})
    real_wiki.locked = True
    putting_back = asyncio.Event()
    original = WikiConfirmEditTool.put_back

    async def slow(*args):
        putting_back.set()
        await asyncio.sleep(0.05)
        return await original(*args)

    monkeypatch.setattr(WikiConfirmEditTool, "put_back", staticmethod(slow))
    task = asyncio.create_task(confirm(proposal))
    await putting_back.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)
    real_wiki.locked = False
    assert (await confirm(proposal))["revision"] == 4

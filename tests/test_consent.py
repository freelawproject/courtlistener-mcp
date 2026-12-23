"""Approving a client after signing in, over HTTP, and the page that asks."""

import base64
import hashlib
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastmcp.server.auth.oauth_proxy.models import ClientCode
from key_value.aio.adapters.pydantic import PydanticAdapter
from starlette.testclient import TestClient

from courtlistener_mcp.auth.consent import (
    ANSWERED_SECONDS,
    APPROVAL_SECONDS,
    WEB_LINK_SCHEMES,
    AnsweredApproval,
    PendingApproval,
    consent_page,
    destination,
)
from courtlistener_mcp.auth.proxy import CourtListenerOAuthProxy
from courtlistener_mcp.auth.verifiers import OAuthTokenVerifier
from courtlistener_mcp.exceptions import drop_private_frame_variables
from courtlistener_mcp.settings import settings
from tests.test_auth import _auth_provider

CALLBACK = "https://client.example/callback"
VERIFIER = "a-verifier-that-is-long-enough-for-pkce-to-accept-it"
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
    .decode()
    .rstrip("=")
)


@pytest.fixture
def courtlistener():
    """A CourtListener that exchanges any code, for the user ``alice``."""

    class Upstream:
        fetch_token = AsyncMock(
            return_value={
                "access_token": "cl-access",
                "refresh_token": "cl-refresh",
                "expires_in": 3600,
                "scope": "openid api",
                "token_type": "Bearer",
            }
        )
        refresh_token = AsyncMock(
            return_value={
                "access_token": "cl-access-2",
                "refresh_token": "cl-refresh-2",
                "expires_in": 3600,
                "token_type": "Bearer",
            }
        )
        introspect = AsyncMock(
            return_value={"active": True, "username": "alice", "sub": "1"}
        )
        revoke = AsyncMock()

    @asynccontextmanager
    async def client(self):
        yield Upstream

    with (
        patch.object(
            CourtListenerOAuthProxy, "_upstream_oauth_client", client
        ),
        patch.object(OAuthTokenVerifier, "introspect", Upstream.introspect),
        patch.object(
            CourtListenerOAuthProxy, "_revoke_upstream", Upstream.revoke
        ),
    ):
        yield Upstream


@pytest.fixture
def server(memory_session, courtlistener):
    """The server's app, whose state every browser of a test shares."""
    from courtlistener_mcp.server.main import create_mcp_server

    app = create_mcp_server(auth=_auth_provider()).http_app(path="/")
    with TestClient(app):
        yield app


def new_browser(server) -> TestClient:
    return TestClient(
        server, base_url=settings.mcp_base_url, follow_redirects=False
    )


@pytest.fixture
def browser(server):
    return new_browser(server)


def register(browser, name="Example App", redirect_uri=CALLBACK) -> str:
    response = browser.post(
        "/register",
        json={
            "client_name": name,
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def authorize(browser, client_id, redirect_uri=CALLBACK):
    return browser.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": "client-state",
            "scope": "openid api",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
        },
    )


def query(url) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(str(url)).query).items()}


def signed_in(browser, client_id):
    """The answer to CourtListener's callback, after a sign-in there."""
    location = authorize(browser, client_id).headers["location"]
    return browser.get(
        "/auth/callback",
        params={"code": "cl-code", "state": query(location)["state"]},
    )


def consent(browser, client_id):
    """The consent page, reached by signing in."""
    return browser.get(signed_in(browser, client_id).headers["location"])


def answer(browser, page, action):
    approval = re.search(r'name="approval" value="([^"]+)"', page.text)
    assert approval, page.text
    return browser.post(
        "/consent", data={"approval": approval.group(1), "action": action}
    )


def redeem(browser, client_id, code):
    return browser.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": client_id,
            "code_verifier": VERIFIER,
        },
    )


def failing_put(model):
    """A store that can't take *model*, and is otherwise fine."""
    store = PydanticAdapter.put

    async def put(self, key, value, **kwargs):
        if isinstance(value, model):
            raise OSError
        await store(self, key, value, **kwargs)

    return put


class TestSignIn:
    def test_the_user_signs_in_first(self, browser):
        location = authorize(browser, register(browser)).headers["location"]
        assert location.startswith("https://example.test/o/authorize/?")

    def test_signing_in_sends_the_client_nothing(self, browser):
        """If a FastMCP upgrade stops calling our callback, this is what
        notices: the sign-in would go straight to the client."""
        response = signed_in(browser, register(browser))
        location = response.headers["location"]
        assert urlsplit(location).path == "/consent"
        assert "client.example" not in location
        assert set(query(location)) == {"approval"}

    def test_the_page_names_the_client_and_the_account(self, browser):
        page = consent(browser, register(browser))
        assert page.status_code == 200
        for text in ("Example App", "client.example", CALLBACK, "alice"):
            assert text in page.text
        assert page.headers["x-frame-options"] == "DENY"
        policy = page.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in policy
        assert "form-action" not in policy
        assert page.headers["referrer-policy"] == "no-referrer"

    def test_approving_gives_the_client_a_code_that_works(self, browser):
        client_id = register(browser)
        response = answer(browser, consent(browser, client_id), "approve")
        location = response.headers["location"]
        assert location.startswith(f"{CALLBACK}?")
        assert query(location)["state"] == "client-state"
        assert query(location)["iss"].startswith(settings.mcp_base_url)
        tokens = redeem(browser, client_id, query(location)["code"])
        assert tokens.status_code == 200, tokens.text
        assert tokens.json()["access_token"]

    def test_the_code_does_not_exist_until_approval(self, browser):
        """Even somebody who learned the code couldn't redeem it early."""
        client_id = register(browser)
        with patch(
            "fastmcp.server.auth.oauth_proxy.proxy.secrets.token_urlsafe",
            return_value="a-known-code",
        ):
            page = consent(browser, client_id)
        assert redeem(browser, client_id, "a-known-code").status_code != 200
        answer(browser, page, "approve")
        assert redeem(browser, client_id, "a-known-code").status_code == 200

    def test_denying_tells_the_client_and_ends_the_sign_in(
        self, browser, courtlistener
    ):
        response = answer(browser, consent(browser, register(browser)), "deny")
        location = response.headers["location"]
        assert location.startswith(f"{CALLBACK}?")
        assert query(location)["error"] == "access_denied"
        assert query(location)["state"] == "client-state"
        assert "code" not in query(location)
        courtlistener.revoke.assert_awaited_once_with("cl-refresh")

    def test_switching_accounts_starts_over_at_sign_in(
        self, browser, courtlistener
    ):
        client_id = register(browser)
        response = answer(browser, consent(browser, client_id), "switch")
        location = response.headers["location"]
        assert location.startswith("https://example.test/o/authorize/?")
        assert query(location)["prompt"] == "login"
        courtlistener.revoke.assert_awaited_once_with("cl-refresh")

        courtlistener.introspect.return_value = {
            "active": True,
            "username": "bob",
            "sub": "2",
        }
        page = browser.get(
            browser.get(
                "/auth/callback",
                params={"code": "cl-code", "state": query(location)["state"]},
            ).headers["location"]
        )
        assert "bob" in page.text
        assert "alice" not in page.text
        response = answer(browser, page, "approve")
        assert query(response.headers["location"])["state"] == "client-state"

    @pytest.mark.parametrize("action", ["approve", "deny", "switch"])
    def test_only_the_browser_that_signed_in_can_answer(
        self, server, browser, action
    ):
        page = consent(browser, register(browser))
        other = new_browser(server)
        assert other.get(page.request.url).status_code == 400
        assert "location" not in answer(other, page, action).headers
        # The user it belongs to still can.
        assert answer(browser, page, "approve").status_code == 302

    @pytest.mark.parametrize("again", ["approve", "switch"])
    def test_an_approval_is_answered_once(self, browser, again):
        page = consent(browser, register(browser))
        assert answer(browser, page, "deny").status_code == 302
        response = answer(browser, page, again)
        assert response.status_code == 400
        assert "location" not in response.headers
        assert "already answered" in browser.get(page.request.url).text

    @pytest.mark.parametrize("action", ["approve", "deny", "switch"])
    def test_a_second_click_goes_where_the_first_did(
        self, server, browser, courtlistener, action
    ):
        page = consent(browser, register(browser))
        first = answer(browser, page, action)
        revoked = courtlistener.revoke.await_count
        second = answer(browser, page, action)
        assert second.status_code == 302
        assert second.headers["location"] == first.headers["location"]
        assert courtlistener.revoke.await_count == revoked
        other = new_browser(server)
        assert "location" not in answer(other, page, action).headers
        # Nor with a cookie by the right name.
        other.cookies.update(dict.fromkeys(browser.cookies, "a-guess"))
        with patch("courtlistener_mcp.auth.consent.REPEAT_WAIT_SECONDS", 0):
            assert "location" not in answer(other, page, action).headers

    def test_a_second_click_does_not_revive_a_used_code(self, browser):
        client_id = register(browser)
        page = consent(browser, client_id)
        for expected in (200, 401):
            location = answer(browser, page, "approve").headers["location"]
            code = query(location)["code"]
            assert redeem(browser, client_id, code).status_code == expected

    def test_a_click_that_loses_the_race_gets_the_winners_redirect(
        self, browser
    ):
        """Its approval was there when it looked, and claimed by the time it
        tried to claim it."""
        page = consent(browser, register(browser))
        first = answer(browser, page, "approve")
        pending = PendingApproval.model_construct(browser_hash="")
        with (
            patch.object(
                CourtListenerOAuthProxy,
                "_pending_approval",
                AsyncMock(return_value=pending),
            ),
            patch.object(
                CourtListenerOAuthProxy, "_release", AsyncMock()
            ) as release,
        ):
            second = answer(browser, page, "approve")
        release.assert_not_awaited()
        assert second.headers["location"] == first.headers["location"]

    def test_only_one_of_two_answers_at_once_counts(
        self, server, browser, courtlistener
    ):
        """Both requests find the approval before either claims it."""
        client_id = register(browser)
        page = consent(browser, client_id)
        find = CourtListenerOAuthProxy._pending_approval
        both_found_it = threading.Barrier(2, timeout=10)

        async def find_together(self, request, approval_id):
            pending = await find(self, request, approval_id)
            both_found_it.wait()
            return pending

        def answer_from_a_tab(action):
            tab = new_browser(server)
            tab.cookies.update(browser.cookies)
            return answer(tab, page, action)

        with (
            patch.object(
                CourtListenerOAuthProxy, "_pending_approval", find_together
            ),
            ThreadPoolExecutor(2) as pool,
        ):
            approved, denied = pool.map(answer_from_a_tab, ("approve", "deny"))

        assert {approved.status_code, denied.status_code} == {302, 400}
        if approved.status_code == 302:
            courtlistener.revoke.assert_not_awaited()
            code = query(approved.headers["location"])["code"]
            assert redeem(browser, client_id, code).status_code == 200
        else:
            assert "location" not in approved.headers
            courtlistener.revoke.assert_awaited_once_with("cl-refresh")

    def test_two_connections_at_once(self, browser):
        pages = [consent(browser, register(browser)) for _ in range(2)]
        for page in pages:
            assert answer(browser, page, "approve").status_code == 302

    def test_the_cookie_is_kept_to_this_server_and_browser(self, browser):
        cookie = signed_in(browser, register(browser)).headers["set-cookie"]
        for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"):
            assert attribute.lower() in cookie.lower()
        assert "domain" not in cookie.lower()
        # Long enough for a second click on an answer given at the deadline.
        lasts = APPROVAL_SECONDS + ANSWERED_SECONDS
        assert f"max-age={lasts};" in cookie.lower()

    def test_an_abandoned_approval_is_stored_with_an_expiry(self, browser):
        with patch.object(
            PydanticAdapter,
            "put",
            autospec=True,
            side_effect=PydanticAdapter.put,
        ) as put:
            signed_in(browser, register(browser))
        (stored,) = [
            call.kwargs
            for call in put.await_args_list
            if isinstance(call.kwargs["value"], PendingApproval)
        ]
        assert stored["ttl"] == APPROVAL_SECONDS

    def test_the_page_lists_what_courtlistener_granted(
        self, browser, courtlistener
    ):
        """The client asks for less here, and the request is changed on its
        way through the browser."""
        courtlistener.fetch_token.return_value = {
            **courtlistener.fetch_token.return_value,
            "scope": "openid api wiki email profile",
        }
        page = consent(browser, register(browser))
        assert "wiki.free.law" in page.text
        assert "See your name and email address" in page.text

    @pytest.mark.parametrize(
        "redirect_uri",
        [
            "intent://client.example/cb#Intent;scheme=https;end",
            "microsoft-edge:https://client.example/cb",
            "googlechromes://client.example/cb",
        ],
    )
    def test_links_that_open_a_web_page_are_not_offered(
        self, browser, courtlistener, redirect_uri
    ):
        client_id = register(browser, redirect_uri=redirect_uri)
        location = authorize(browser, client_id, redirect_uri).headers[
            "location"
        ]
        response = browser.get(
            "/auth/callback",
            params={"code": "cl-code", "state": query(location)["state"]},
        )
        assert response.status_code == 400
        assert "location" not in response.headers
        courtlistener.revoke.assert_awaited_once_with("cl-refresh")

    @pytest.mark.parametrize("action", ["approve", "deny", "switch"])
    def test_an_answer_stands_if_it_cannot_be_recorded(
        self, browser, courtlistener, action
    ):
        """The record is only for a second click."""
        page = consent(browser, register(browser))
        with patch.object(
            PydanticAdapter, "put", failing_put(AnsweredApproval)
        ):
            response = answer(browser, page, action)
        assert response.status_code == 302
        assert courtlistener.revoke.await_count == (action != "approve")

    def test_a_form_that_cannot_be_read(self, browser):
        response = browser.post(
            "/consent",
            content=b"x",
            headers={"Content-Type": "multipart/form-data"},
        )
        assert response.status_code == 400

    def test_a_client_that_cannot_be_loaded_is_not_offered(
        self, browser, courtlistener
    ):
        location = authorize(browser, register(browser)).headers["location"]
        with patch.object(
            CourtListenerOAuthProxy, "get_client", AsyncMock(return_value=None)
        ):
            response = browser.get(
                "/auth/callback",
                params={"code": "cl-code", "state": query(location)["state"]},
            )
        assert response.status_code == 400
        courtlistener.revoke.assert_awaited_once_with("cl-refresh")

    @pytest.mark.parametrize("failing", [ClientCode, PendingApproval])
    def test_a_storage_error_gets_a_page(self, browser, failing):
        """Storing the released code, or the approval to begin with."""
        client_id = register(browser)
        page = consent(browser, client_id)
        with patch.object(PydanticAdapter, "put", failing_put(failing)):
            if failing is PendingApproval:
                response = signed_in(browser, client_id)
            else:
                response = answer(browser, page, "approve")
        assert response.status_code == 500
        assert "location" not in response.headers
        assert "text/html" in response.headers["content-type"]

    def test_an_unknown_answer_approves_nothing(self, browser):
        page = consent(browser, register(browser))
        response = answer(browser, page, "")
        assert response.status_code == 400
        assert "location" not in response.headers

    def test_an_approval_expires(self, browser):
        page = consent(browser, register(browser))
        with patch("courtlistener_mcp.auth.consent.APPROVAL_SECONDS", -1):
            assert answer(browser, page, "approve").status_code == 400

    @pytest.mark.parametrize("info", [None, {"active": True}])
    def test_an_unknown_account_is_never_offered(
        self, browser, courtlistener, info
    ):
        known = courtlistener.introspect.return_value
        courtlistener.introspect.return_value = info
        page = consent(browser, register(browser))
        assert page.status_code == 503
        assert "approve" not in page.text
        # Reloading recovers once CourtListener answers.
        courtlistener.introspect.return_value = known
        page = browser.get(page.request.url)
        assert "alice" in page.text
        assert answer(browser, page, "approve").status_code == 302

    def test_a_refusal_at_courtlistener_reaches_the_client(self, browser):
        location = authorize(browser, register(browser)).headers["location"]
        response = browser.get(
            "/auth/callback",
            params={
                "error": "access_denied",
                "state": query(location)["state"],
            },
        )
        assert response.headers["location"].startswith(f"{CALLBACK}?")
        assert query(response.headers["location"])["error"] == "access_denied"

    def test_time_spent_deciding_comes_off_the_tokens(self, browser):
        client_id = register(browser)
        page = consent(browser, client_id)
        import time

        later = time.time() + 600
        with patch(
            "courtlistener_mcp.auth.consent.time.time", return_value=later
        ):
            response = answer(browser, page, "approve")
            tokens = redeem(
                browser, client_id, query(response.headers["location"])["code"]
            )
        assert tokens.json()["expires_in"] <= 3000


def test_errors_reach_sentry_without_the_tokens_they_hold():
    frames = [
        {"module": "courtlistener_mcp.auth.consent", "vars": {"held": "x"}},
        {"module": "key_value.aio", "vars": {"value": "x"}},
    ]
    event = {"exception": {"values": [{"stacktrace": {"frames": frames}}]}}
    drop_private_frame_variables(event)
    assert not any("vars" in frame for frame in frames)


class TestPage:
    def page(self, **kwargs):
        return consent_page(
            **{
                "approval": "an-id",
                "username": "alice",
                "client_name": "Example App",
                "redirect_uri": CALLBACK,
                "scopes": ["openid", "api"],
                **kwargs,
            }
        )

    def test_escapes_what_the_client_chose(self):
        page = self.page(
            client_name="<script>alert(1)</script>",
            redirect_uri='https://client.example/"><b>',
            username="<img>",
        )
        assert "<script" not in page
        assert '"><b>' not in page
        assert "<img>" not in page

    def test_a_long_name_is_cut(self):
        page = self.page(client_name="x" * 500)
        assert "x" * 60 + "…" in page
        assert "x" * 61 not in page

    def test_a_client_without_a_name(self):
        assert "an unnamed app" in self.page(client_name=None)

    def test_lists_only_the_scopes_asked_for(self):
        page = self.page(scopes=["api"])
        assert "Search and read CourtListener" in page
        assert "wiki pages" not in page

    def test_shows_a_scope_it_has_no_words_for(self):
        assert "<li>new_scope</li>" in self.page(scopes=["new_scope"])

    @pytest.mark.parametrize(
        "scheme",
        ["cursor", "vscode", "operator", "raycast", "com.example.app"],
    )
    def test_app_links_are_not_taken_for_web_links(self, scheme):
        assert not WEB_LINK_SCHEMES.fullmatch(scheme)

    def test_invisible_characters_are_dropped_from_the_name(self):
        assert "an unnamed app" in self.page(client_name="\u200b\u202e")

    @pytest.mark.parametrize(
        ("redirect_uri", "words"),
        [
            ("https://client.example/callback", "client.example"),
            ("http://localhost:3118/callback", "An app on this device"),
            ("http://127.0.0.1:3118/", "An app on this device"),
            ("cursor://oauth/callback", "The app that opens cursor: links"),
            ("https://localhost@client.example/", "client.example"),
        ],
    )
    def test_says_who_receives_the_access(self, redirect_uri, words):
        assert destination(redirect_uri) == words

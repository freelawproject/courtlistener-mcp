"""The step that asks a signed-in user to approve an MCP client.

The page names the client, where its access goes and what it can do. It comes
after the user signs in to CourtListener, so that it can also say which
account they are giving access to: nothing reaches the client until they
approve it here."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import time
from html import escape
from string import Template
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, urlencode, urlsplit

from fastmcp.server.auth.oauth_proxy.models import (
    DEFAULT_AUTH_CODE_EXPIRY_SECONDS,
    ClientCode,
    OAuthTransaction,
)
from fastmcp.server.auth.redirect_validation import (
    build_client_redirect,
    is_loopback_host,
)
from key_value.aio.adapters.pydantic import PydanticAdapter
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from courtlistener_mcp.lib.web import render

if TYPE_CHECKING:
    from courtlistener_mcp.auth.proxy import CourtListenerOAuthProxy

logger = logging.getLogger(__name__)

# How long a user has to decide.
APPROVAL_SECONDS = 15 * 60
# How long a repeated answer gets the first one's redirect: as long as the
# code in it lasts.
ANSWERED_SECONDS = DEFAULT_AUTH_CODE_EXPIRY_SECONDS
# How long a second click waits for the first one to be dealt with.
REPEAT_WAIT_SECONDS = 5.0

# No form-action: Chrome applies it to every redirect a form leads to, and
# this one ends at the client's own address.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}

# What each scope lets a client do, in the order the page lists them.
PERMISSIONS = {
    "api": (
        "Search and read CourtListener as you, and manage your alerts, tags "
        "and document requests"
    ),
    "wiki": "Read wiki.free.law pages you can see, and save edits you approve",
    "profile": "See your name",
    "email": "See your email address",
}

MAX_NAME_LENGTH = 60

# Links that open a web page or a remote server rather than an app, so that
# naming the scheme wouldn't tell the user where their access goes.
WEB_LINK_SCHEMES = re.compile(
    r"intent|android-app|microsoft-edge(-.*)?|google-?chromes?(-.*)?"
    r"|x-safari-.*|firefox(-.*)?|brave(-https?)?|opera(-https?)?"
    r"|touch-https?|s?ftps?|smb|wss?|about|blob|view-source"
)

EXPIRED = "This request has expired. Go back to the app and connect again."
ANSWERED = (
    "You've already answered this request. If the app isn't connected, go "
    "back to it and connect again."
)
FAILED = (
    "Something went wrong on our side. Go back to the app and connect again."
)


class PendingApproval(BaseModel):
    """A finished sign-in waiting for the user to approve the client.

    ``code`` is what the client would exchange for tokens. It's kept here,
    where the token endpoint doesn't look, until the user approves."""

    client_name: str | None
    # What CourtListener granted, which can differ from what the client asked
    # for: the request to CourtListener passes through the browser.
    scopes: list[str]
    code: ClientCode
    transaction: OAuthTransaction
    browser_hash: str
    created_at: float


class AnsweredApproval(BaseModel):
    """Where the user's answer sent them, for a second click on it."""

    action: str
    location: str
    browser_hash: str


class ApproveAfterSignIn:
    """Holds each sign-in after CourtListener's callback until the user
    approves the client, in place of FastMCP's consent step.

    The browser that signed in gets a cookie, and only it can see or answer
    the request."""

    _approvals: PydanticAdapter[PendingApproval]
    _answered: PydanticAdapter[AnsweredApproval]

    def _init_approvals(self) -> None:
        self._approvals = PydanticAdapter[PendingApproval](
            key_value=self._proxy._client_storage,
            pydantic_model=PendingApproval,
            default_collection="mcp-pending-approvals",
        )
        self._answered = PydanticAdapter[AnsweredApproval](
            key_value=self._proxy._client_storage,
            pydantic_model=AnsweredApproval,
            default_collection="mcp-answered-approvals",
        )

    @property
    def _proxy(self) -> CourtListenerOAuthProxy:
        return cast("CourtListenerOAuthProxy", self)

    async def _handle_idp_callback(self, request: Request) -> Response:
        """FastMCP's callback, stopped short of the client."""
        try:
            return await self._hold_sign_in(request)
        except Exception:
            logger.exception("Could not hold a sign-in for approval")
            return error_page(FAILED, status_code=500)

    async def _hold_sign_in(self, request: Request) -> Response:
        """Whatever FastMCP answers is passed on only if it carries no code:
        an error page, or a refusal for the client."""
        state = request.query_params.get("state")
        transaction = (
            await self._proxy._transaction_store.get(key=state)
            if state
            else None
        )
        response = await super()._handle_idp_callback(request)  # type: ignore[misc]
        location = response.headers.get("location", "")
        code = parse_qs(urlsplit(location).query).get("code")
        if not code:
            return response
        held = await self._proxy._code_store.get(key=code[0])
        await self._proxy._code_store.delete(key=code[0])
        if held is None or transaction is None:
            return error_page(EXPIRED)
        client = await self._proxy.get_client(held.client_id)
        scheme = urlsplit(held.redirect_uri).scheme
        if client is None or WEB_LINK_SCHEMES.fullmatch(scheme):
            logger.warning(
                "Not offering %s for approval: %s",
                held.client_id,
                f"it redirects to a {scheme}: link" if client else "not found",
            )
            page = error_page(
                "We couldn't confirm which app is connecting. Go back to the "
                "app and connect again."
            )
            page.background = self._ending_grant(held)
            return page
        approval_id = secrets.token_urlsafe(32)
        browser_secret = secrets.token_urlsafe(32)
        await self._approvals.put(
            key=digest(approval_id),
            value=PendingApproval(
                client_name=client.client_name,
                scopes=str(held.idp_tokens.get("scope") or "").split()
                or held.scopes,
                code=held,
                transaction=transaction,
                browser_hash=digest(browser_secret),
                created_at=time.time(),
            ),
            ttl=APPROVAL_SECONDS,
        )
        base_url = str(self._proxy.base_url).rstrip("/")
        redirect = redirect_to(
            f"{base_url}/consent?{urlencode({'approval': approval_id})}"
        )
        redirect.set_cookie(
            self._approval_cookie(approval_id),
            browser_secret,
            # It also has to outlast an answer given at the last moment, for
            # a second click on it.
            max_age=APPROVAL_SECONDS + ANSWERED_SECONDS,
            secure=self._proxy._is_https,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return redirect

    async def _handle_consent(self, request: Request) -> Response:
        """Show a pending approval, or act on the user's answer to it."""
        try:
            if request.method == "POST":
                form = await request.form()
                return await self._answer(
                    request,
                    str(form.get("approval", "")),
                    str(form.get("action", "")),
                )
            return await self._approval_page(
                request, request.query_params.get("approval", "")
            )
        except HTTPException:
            # A form that can't be read: Starlette answers it.
            raise
        except Exception:
            logger.exception("Could not handle a consent request")
            return error_page(FAILED, status_code=500)

    def _browser_hash(self, request: Request, approval_id: str) -> str:
        cookie = request.cookies.get(self._approval_cookie(approval_id), "")
        return digest(cookie)

    async def _pending_approval(
        self, request: Request, approval_id: str
    ) -> PendingApproval | None:
        """The approval with this id, if this browser is the one that signed
        in for it."""
        pending = await self._approvals.get(key=digest(approval_id))
        if (
            pending is None
            or time.time() > pending.created_at + APPROVAL_SECONDS
            or not hmac.compare_digest(
                self._browser_hash(request, approval_id), pending.browser_hash
            )
        ):
            return None
        return pending

    async def _answered_approval(
        self, request: Request, approval_id: str
    ) -> AnsweredApproval | None:
        """This browser's earlier answer to the approval with this id."""
        answered = await self._answered.get(key=digest(approval_id))
        if answered is None or not hmac.compare_digest(
            self._browser_hash(request, approval_id), answered.browser_hash
        ):
            return None
        return answered

    async def _approval_page(
        self, request: Request, approval_id: str
    ) -> HTMLResponse:
        pending = await self._pending_approval(request, approval_id)
        if pending is None:
            if await self._answered_approval(request, approval_id):
                return error_page(ANSWERED, title="Already answered")
            return error_page(EXPIRED)
        info = await self._proxy.courtlistener_verifier.introspect(
            pending.code.idp_tokens["access_token"]
        )
        if info is None or not info.get("username"):
            return error_page(
                "CourtListener hasn't told us which account you signed in "
                "to. Reload this page to try again.",
                status_code=503,
            )
        return HTMLResponse(
            consent_page(
                approval=approval_id,
                username=str(info["username"]),
                client_name=pending.client_name,
                redirect_uri=pending.code.redirect_uri,
                scopes=pending.scopes,
            ),
            headers=PAGE_HEADERS,
        )

    async def _answer(
        self, request: Request, approval_id: str, action: str
    ) -> Response:
        """Act on the user's answer, once. The same answer again, from a
        second click, gets the same redirect and does nothing else."""
        if action not in ("approve", "deny", "switch"):
            return error_page(EXPIRED)
        pending = await self._pending_approval(request, approval_id)
        # Deleting it claims it, so that it's answered once.
        if pending is None or not await self._approvals.delete(
            key=digest(approval_id)
        ):
            return await self._answer_again(request, approval_id, action)
        if action == "approve":
            response = await self._release(pending)
        elif action == "switch":
            response = await self._sign_in_again(pending)
        else:
            response = self._refuse(pending)
        try:
            await self._answered.put(
                key=digest(approval_id),
                value=AnsweredApproval(
                    action=action,
                    location=response.headers["location"],
                    browser_hash=pending.browser_hash,
                ),
                ttl=ANSWERED_SECONDS,
            )
        except Exception:
            # Only a second click needs it.
            logger.exception("Could not record the answer to an approval")
        return response

    async def _answer_again(
        self, request: Request, approval_id: str, action: str
    ) -> Response:
        if self._approval_cookie(approval_id) not in request.cookies:
            return error_page(EXPIRED)
        give_up = time.monotonic() + REPEAT_WAIT_SECONDS
        wait = 0.1
        while True:
            answered = await self._answered_approval(request, approval_id)
            if answered is not None:
                break
            if time.monotonic() > give_up:
                return error_page(EXPIRED)
            await asyncio.sleep(wait)
            wait = min(wait * 2, 1)
        if answered.action != action:
            return error_page(ANSWERED, title="Already answered")
        return redirect_to(answered.location)

    async def _release(self, pending: PendingApproval) -> Response:
        """Approved: make the code redeemable, and send it to the client."""
        now = time.time()
        tokens: dict[str, Any] = dict(pending.code.idp_tokens)
        if "expires_in" in tokens:
            # The proxy counts this from when the client redeems the code.
            waited = int(now - pending.code.created_at)
            tokens["expires_in"] = max(1, int(tokens["expires_in"]) - waited)
        code = pending.code.model_copy(
            update={
                "idp_tokens": tokens,
                "created_at": now,
                "expires_at": now + DEFAULT_AUTH_CODE_EXPIRY_SECONDS,
            }
        )
        await self._proxy._code_store.put(
            key=code.code, value=code, ttl=DEFAULT_AUTH_CODE_EXPIRY_SECONDS
        )
        return self._to_client(pending, {"code": code.code})

    def _refuse(self, pending: PendingApproval) -> Response:
        """Denied: tell the client, and revoke what CourtListener issued."""
        response = self._to_client(pending, {"error": "access_denied"})
        response.background = self._ending_grant(pending.code)
        return response

    async def _sign_in_again(self, pending: PendingApproval) -> Response:
        """Another account: back to CourtListener with the same request,
        asking for its sign-in page even though the user is signed in."""
        transaction = pending.transaction
        await self._proxy._transaction_store.put(
            key=transaction.txn_id, value=transaction, ttl=APPROVAL_SECONDS
        )
        url = self._proxy._build_upstream_authorize_url(
            transaction.txn_id, transaction.model_dump()
        )
        response = redirect_to(f"{url}&prompt=login")
        response.background = self._ending_grant(pending.code)
        return response

    def _to_client(
        self, pending: PendingApproval, params: dict[str, str]
    ) -> RedirectResponse:
        return redirect_to(
            build_client_redirect(
                pending.code.redirect_uri,
                {**params, "state": pending.transaction.client_state},
                iss=str(self._proxy.issuer_url),
            )
        )

    def _ending_grant(self, code: ClientCode) -> BackgroundTask:
        """Revoke the tokens CourtListener issued for a sign-in that was
        turned down."""
        tokens = code.idp_tokens
        return BackgroundTask(
            self._proxy._revoke_upstream,
            tokens.get("refresh_token") or tokens["access_token"],
        )

    def _approval_cookie(self, approval_id: str) -> str:
        """One cookie per request, so that two at once don't collide."""
        return self._proxy._cookie_name(
            f"MCP_APPROVAL_{digest(approval_id)[:32]}"
        )


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def redirect_to(url: str) -> RedirectResponse:
    return RedirectResponse(
        url,
        status_code=302,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


def error_page(
    message: str,
    status_code: int = 400,
    title: str = "Couldn't connect to CourtListener",
) -> HTMLResponse:
    page = Template(render("html/sign-in-error.html"))
    return HTMLResponse(
        page.substitute(title=escape(title), message=escape(message)),
        status_code=status_code,
        headers=PAGE_HEADERS,
    )


def destination(redirect_uri: str) -> str:
    """Who receives the access, in words: the site a redirect URI is on, an
    app running on this device, or whichever app opens its kind of link."""
    parts = urlsplit(redirect_uri)
    if parts.scheme in ("http", "https"):
        if is_loopback_host(parts.hostname):
            return "An app on this device"
        return parts.hostname or redirect_uri
    return f"The app that opens {parts.scheme}: links"


def consent_page(
    *,
    approval: str,
    username: str,
    client_name: str | None,
    redirect_uri: str,
    scopes: list[str],
) -> str:
    """The consent page's HTML."""
    name = "".join(
        char if char.isprintable() else " " for char in client_name or ""
    )
    name = " ".join(name.split())
    if len(name) > MAX_NAME_LENGTH:
        name = f"{name[:MAX_NAME_LENGTH]}…"
    permissions = [
        text for scope, text in PERMISSIONS.items() if scope in scopes
    ]
    if {"profile", "email"} <= set(scopes):
        permissions[-2:] = ["See your name and email address"]
    # A scope this page doesn't know is still shown, so that nothing is
    # granted unseen. ``openid`` alone only confirms who the user is.
    permissions += [
        scope
        for scope in scopes
        if scope not in PERMISSIONS and scope != "openid"
    ]
    return Template(render("html/consent.html")).substitute(
        approval=escape(approval),
        username=escape(username),
        app=escape(name or "an unnamed app"),
        destination=escape(destination(redirect_uri)),
        redirect_uri=escape(redirect_uri),
        permissions="\n".join(
            f"<li>{escape(text)}</li>"
            for text in permissions or ["Confirm who you are"]
        ),
    )

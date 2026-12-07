"""Answering a duplicate refresh with the tokens its twin was issued."""

from __future__ import annotations

import base64
import hashlib
import time

from cryptography.fernet import Fernet, InvalidToken
from mcp.shared.auth import OAuthToken
from pydantic import BaseModel

# How long a rotated refresh token can fetch the tokens its rotation issued:
# long enough for a client that gave up on a slow refresh to time out, back
# off and retry. After that the old token is refused, but its grant lives on.
REFRESH_REPLAY_SECONDS = 300

# How long a duplicate waits for the refresh in flight before it gets a 503
# with Retry-After: shorter than the load balancers' 60-second idle timeout
# (AWS's default). Once the refresh finishes, the retry gets its tokens from
# the replay.
REFRESH_WAIT_SECONDS = 57
# How long a refresh holds its lock: longer than it can wait to connect to
# CourtListener and for its answer, so no duplicate reaches CourtListener
# while the first refresh still waits.
REFRESH_LOCK_SECONDS = 270


class RefreshPending(Exception):
    """A duplicate refresh found no tokens from its twin; the client should
    retry."""


class RefreshReplay(BaseModel):
    """The tokens a refresh issued, sealed with the refresh token it used."""

    client_id: str
    scopes: list[str]
    issued_at: float
    sealed: str


def _fernet(refresh_token: str) -> Fernet:
    digest = hashlib.sha256(
        b"mcp-refresh-replay:" + refresh_token.encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def seal(
    refresh_token: str, client_id: str, scopes: list[str], issued: OAuthToken
) -> RefreshReplay:
    sealed = _fernet(refresh_token).encrypt(issued.model_dump_json().encode())
    return RefreshReplay(
        client_id=client_id,
        scopes=scopes,
        issued_at=time.time(),
        sealed=sealed.decode(),
    )


def unseal(refresh_token: str, replay: RefreshReplay) -> OAuthToken | None:
    """The sealed tokens, with ``expires_in`` counted from now."""
    try:
        raw = _fernet(refresh_token).decrypt(replay.sealed.encode())
    except InvalidToken:
        return None
    issued = OAuthToken.model_validate_json(raw)
    if issued.expires_in is None:
        return issued
    elapsed = int(time.time() - replay.issued_at)
    return issued.model_copy(
        update={"expires_in": max(issued.expires_in - elapsed, 1)}
    )

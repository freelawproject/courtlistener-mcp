"""Answering a duplicate refresh with the tokens its twin was issued."""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from mcp.shared.auth import OAuthToken
from pydantic import BaseModel

# How long a rotated refresh token can fetch the tokens its rotation issued.
# FastMCP ends the grant on a replay after its own 60 seconds.
REFRESH_REPLAY_SECONDS = 60

# How long a refresh holds its token's lock, and how long a duplicate waits.
# Both must outlast UPSTREAM_TIMEOUT_SECONDS.
REFRESH_LOCK_SECONDS = 90
REFRESH_WAIT_SECONDS = 70


class RefreshReplay(BaseModel):
    """The tokens a refresh issued, sealed with the refresh token it used."""

    client_id: str
    scopes: list[str]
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
        client_id=client_id, scopes=scopes, sealed=sealed.decode()
    )


def unseal(refresh_token: str, replay: RefreshReplay) -> OAuthToken | None:
    try:
        raw = _fernet(refresh_token).decrypt(replay.sealed.encode())
    except InvalidToken:
        return None
    return OAuthToken.model_validate_json(raw)

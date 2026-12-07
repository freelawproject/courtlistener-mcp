"""The kinds of credential the server accepts, and what it caches about
a verified one."""

from enum import StrEnum
from typing import NotRequired, TypedDict


class TokenKind(StrEnum):
    """A kind of credential the server knows how to verify."""

    OAUTH = "oauth"
    API = "api_token"

    @property
    def scheme(self) -> str:
        """The ``Authorization`` scheme this kind arrives under."""
        return TOKEN_KIND_SCHEMES[self]

    @classmethod
    def from_scheme(cls, scheme: str) -> "TokenKind | None":
        """Return the kind for an ``Authorization`` scheme, or ``None``."""
        scheme = scheme.lower()
        return next((kind for kind in cls if kind.scheme == scheme), None)


TOKEN_KIND_SCHEMES = {
    TokenKind.OAUTH: "bearer",
    TokenKind.API: "token",
}


class TokenInfo(TypedDict):
    """A verified credential, as persisted in the session store."""

    user_hash: str
    scopes: NotRequired[list[str]]
    expires_at: NotRequired[int | None]

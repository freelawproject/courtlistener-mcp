"""The ``User-Agent`` the server sends to CourtListener and the wiki."""

from functools import cache
from importlib.metadata import PackageNotFoundError, version

from courtlistener.settings import get_user_agent

from courtlistener_mcp.settings import settings


@cache
def package_version() -> str:
    """The installed server version, or ``"unknown"`` outside an install."""
    try:
        return version("courtlistener-mcp")
    except PackageNotFoundError:
        return "unknown"


def mcp_user_agent(*, stdio: bool = False) -> str:
    """The server's own product token, for the SDK's ``user_agent``."""
    build = settings.git_sha
    if build in ("", "unknown"):
        build = package_version()
    origin = "stdio" if stdio else f"+{settings.mcp_base_url.rstrip('/')}"
    return (
        f"courtlistener-mcp/{build} (MCP Server; {origin}; Free Law Project)"
    )


def user_agent_header(*, stdio: bool = False) -> dict[str, str]:
    """A ``User-Agent`` header for requests made without the SDK."""
    return {"User-Agent": get_user_agent(mcp_user_agent(stdio=stdio))}

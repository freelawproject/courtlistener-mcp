import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from dotenv import load_dotenv

# Stub native-build MCP deps only when they are not installed, so
# tests that don't need them (e.g. test_auth) can still be collected.
# When the real packages ARE installed, they are used as-is.
for _mod in ("eyecite", "eyecite.models", "tiktoken"):
    try:
        __import__(_mod)
    except ImportError:
        sys.modules[_mod] = MagicMock()

load_dotenv()


@pytest.fixture
def memory_session():
    """Install a fresh in-memory session store for the test."""
    from courtlistener_mcp.session import InMemorySession, set_session

    session = InMemorySession()
    set_session(session)
    yield session
    set_session(None)


@pytest.fixture
def stdio_credential(monkeypatch):
    """Run as a stdio user, whose credential is the API token env var."""
    monkeypatch.setenv("COURTLISTENER_API_TOKEN", "test-token")


@pytest.fixture
def cl_client(monkeypatch):
    """The fake CourtListener client every tool's ``get_client`` returns."""
    from courtlistener_mcp.tools.base import MCPTool

    client = AsyncMock()
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    monkeypatch.setattr(MCPTool, "get_client", lambda self: client)
    return client

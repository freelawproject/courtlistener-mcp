"""eyecite runs in a worker thread, so a long extraction doesn't stall
the event loop."""

import asyncio
import threading
import time
from unittest.mock import patch

import pytest

from courtlistener_mcp.exceptions import ToolArgumentValidationError
from courtlistener_mcp.lib.citations import analysis, extraction
from courtlistener_mcp.lib.citations.extraction import find_citations
from courtlistener_mcp.tools import MCP_TOOLS

TEXT = (
    "Brown v. Board of Education, 347 U.S. 483 (1954). "
    "Id. at 495. See Gideon v. Wainwright, 372 U.S. 335 (1963)."
)


@pytest.mark.asyncio
async def test_extraction_runs_off_the_event_loop():
    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}
    real_get = extraction.get_citations
    real_resolve = extraction.resolve_citations

    def recording_get(text):
        seen["get"] = threading.get_ident()
        return real_get(text)

    def recording_resolve(cites):
        seen["resolve"] = threading.get_ident()
        return real_resolve(cites)

    with (
        patch.object(extraction, "get_citations", recording_get),
        patch.object(extraction, "resolve_citations", recording_resolve),
    ):
        cites, resolutions = await find_citations(TEXT)

    assert seen.keys() == {"get", "resolve"}
    assert loop_thread not in seen.values()
    assert len(cites) == 3
    assert len(resolutions) == 2


@pytest.mark.asyncio
async def test_event_loop_keeps_running_during_extraction():
    """A slow extraction leaves the loop free for other requests."""
    ticks = 0
    done = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not done.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    def slow(text):
        time.sleep(0.3)
        return []

    task = asyncio.create_task(ticker())
    with patch.object(extraction, "get_citations", slow):
        await find_citations("anything")
    done.set()
    await task
    assert ticks >= 5


@pytest.mark.asyncio
async def test_no_resolution_when_not_asked():
    cites, resolutions = await find_citations(TEXT, resolve=False)
    assert len(cites) == 3
    assert resolutions == {}


@pytest.mark.asyncio
async def test_extract_citations_tool_output():
    tool = MCP_TOOLS["extract_citations"]
    resolved = await tool.call({"text": TEXT})
    assert resolved["counts"] == {
        "occurrences": 3,
        "cases": 2,
        "statutes": 0,
        "unresolved": 0,
    }
    flat = await tool.call({"text": TEXT, "resolve": False})
    assert flat["counts"] == {"occurrences": 3}
    assert flat["citations"][0][0] == "full"
    for resolve in (True, False):
        empty = await tool.call({"text": "no cites here", "resolve": resolve})
        assert empty == {
            "counts": {"occurrences": 0},
            "notes": ["No citations found."],
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name", ["extract_citations", "analyze_citations"]
)
async def test_text_over_the_limit_is_rejected(tool_name):
    tool = MCP_TOOLS[tool_name]
    too_long = "x" * (analysis.MAX_TEXT_LENGTH + 1)
    with pytest.raises(ToolArgumentValidationError) as raised:
        await tool.call({"text": too_long})
    message = str(raised.value)
    assert "1,000,001 characters" in message
    assert "1,000,000" in message
    assert too_long not in message
    assert raised.value.argument_names == ["text"]


@pytest.mark.asyncio
async def test_text_at_the_limit_is_accepted():
    tool = MCP_TOOLS["extract_citations"]
    text = "x" * analysis.MAX_TEXT_LENGTH
    result = await tool.call({"text": text})
    assert result["counts"]["occurrences"] == 0

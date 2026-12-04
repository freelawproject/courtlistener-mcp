"""Out-of-range `chunk_index` in read_document returns a note, not an error."""

import pytest

from courtlistener_mcp.tools.read_document import ReadDocumentTool

pytestmark = pytest.mark.usefixtures("memory_session")

TEXT = "a" * 250  # 3 chunks of 100


@pytest.fixture
def read(cl_client):
    cl_client.opinions.get.return_value = {"html_with_citations": TEXT}

    async def read(**arguments):
        return await ReadDocumentTool().call(
            {"opinion_id": 1, "chunk_size": 100, **arguments}
        )

    return read


class TestOutOfRangeChunks:
    async def test_in_range_chunk_has_text_and_no_note(self, read):
        result = await read(chunk_index=2)
        assert result["text"] == "a" * 50
        assert "note" not in result

    async def test_single_index_past_end_returns_note(self, read):
        result = await read(chunk_index=5)
        assert "text" not in result
        assert result["total_chunks"] == 3
        assert "chunk_index 5 is past the end" in result["note"]
        assert "(0-2)" in result["note"]

    async def test_list_keeps_in_range_chunks(self, read):
        result = await read(chunk_index=[1, 3, 4])
        assert [c["chunk_index"] for c in result["chunks"]] == [1]
        assert result["total_chunks"] == 3
        assert "chunk_index 3, 4 are past the end" in result["note"]

    async def test_list_all_past_end_returns_no_chunks(self, read):
        result = await read(chunk_index=[7])
        assert result["chunks"] == []
        assert "note" in result

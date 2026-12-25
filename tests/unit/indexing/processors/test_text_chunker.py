"""Tests for how TextChunker sizes and labels the chunks it makes."""

from unittest.mock import create_autospec

import pytest

from family_assistant.indexing.pipeline import IndexableContent
from family_assistant.indexing.processors.text_processors import TextChunker
from family_assistant.storage.vector import Document
from family_assistant.tools.types import ToolExecutionContext


@pytest.mark.parametrize("chunk_size", [0, -1])
def test_nonpositive_chunk_size_is_refused(chunk_size: int) -> None:
    with pytest.raises(ValueError, match="chunk_size must be positive"):
        TextChunker(chunk_size=chunk_size)


@pytest.mark.asyncio
async def test_computed_metadata_wins_over_inherited_metadata() -> None:
    content = "abcdefghijklmnopqrstuvwxy"
    item = IndexableContent(
        embedding_type="content_chunk",
        source_processor="test",
        content=content,
        mime_type="text/plain",
        metadata={
            "chunk_index": 7,
            "chunk_index_offset": 100,
            "chunk_content_length": 999,
            "original_key": "content_chunk_7",
        },
    )

    original, *chunks = await TextChunker(chunk_size=10, chunk_overlap=0).process(
        [item],
        create_autospec(Document, instance=True, spec_set=True),
        None,
        create_autospec(ToolExecutionContext, instance=True, spec_set=True),
    )

    assert original is item
    assert [chunk.content for chunk in chunks] == ["abcdefghij", "klmnopqrst", "uvwxy"]
    assert [chunk.metadata for chunk in chunks] == [
        {
            "chunk_index": index,
            "chunk_content_length": length,
            "original_embedding_type": "content_chunk",
            "original_content_length": len(content),
            "original_key": "content_chunk_7",
        }
        for index, length in ((100, 10), (101, 10), (102, 5))
    ]

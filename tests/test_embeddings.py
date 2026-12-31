import uuid

from app.embeddings import cosine
from app.memory import merge_chunks
from app.models import Chunk


def chunk(text: str) -> Chunk:
    return Chunk(id=uuid.uuid4(), document_id=uuid.uuid4(), user_id=1, content=text)


def test_cosine():
    assert cosine([1, 0], [1, 0]) == 1
    assert cosine([1, 0], [0, 1]) == 0
    assert cosine([0, 0], [1, 1]) == 0


def test_merge_keeps_keyword_first_and_dedupes():
    first, second, third = chunk("a"), chunk("b"), chunk("c")
    merged = merge_chunks([first, second], [second, third], limit=3)
    assert [item.content for item in merged] == ["a", "b", "c"]


def test_merge_respects_limit():
    items = [chunk(text) for text in "abcd"]
    assert len(merge_chunks(items[:2], items, limit=3)) == 3

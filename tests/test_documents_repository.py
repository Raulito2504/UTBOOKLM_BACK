import asyncio
from types import SimpleNamespace

from src.modules.documents import repository


class _FlushRecorder:
    def __init__(self) -> None:
        self.flushed = False

    async def flush(self) -> None:
        self.flushed = True


def test_update_document_chunk_vector_id_persists_the_vector_id() -> None:
    db = _FlushRecorder()
    chunk = SimpleNamespace(vector_id=None)

    result = asyncio.run(
        repository.update_document_chunk_vector_id(db, chunk=chunk, vector_id="v-1"),
    )

    assert result.vector_id == "v-1"
    assert db.flushed


def test_list_documents_by_ids_skips_the_query_without_ids() -> None:
    result = asyncio.run(
        repository.list_documents_by_ids(None, organization_id=None, document_ids=[]),
    )

    assert result == []

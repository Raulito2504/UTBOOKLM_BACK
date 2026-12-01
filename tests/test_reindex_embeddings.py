import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from indexing_support import (
    RecordingCollection,
    RecordingEmbeddingProvider,
    chunk_factory,
    document_factory,
    use_collection,
)

from src.models import DocumentStatus
from src.modules.documents import repository
from src.modules.documents import service as documents_service
from src.scripts import reindex_embeddings
from src.scripts.reindex_embeddings import ReindexSummary, reindex_all_documents


class _Library:
    """In-memory stand-in for the documents repository."""

    def __init__(self, *documents) -> None:
        self.documents = documents
        self.events = []

    def chunks(self):
        return [chunk for document in self.documents for chunk in document.chunks]

    async def clear_all_chunk_vector_ids(self, db) -> None:
        self.events.append("cleared")
        for chunk in self.chunks():
            chunk.vector_id = None

    async def list_documents_by_status(self, db, *, status):
        return [document for document in self.documents if document.status == status]

    async def list_document_chunks(self, db, *, document_id):
        document = next(item for item in self.documents if item.id == document_id)
        return document.chunks

    async def update_document_chunk_vector_id(self, db, *, chunk, vector_id) -> None:
        self.events.append("saved")
        chunk.vector_id = vector_id


class _RejectingCollection(RecordingCollection):
    def __init__(self, rejected_document) -> None:
        super().__init__()
        self.rejected_document_id = str(rejected_document.id)

    def upsert(self, **payload) -> None:
        if any(
            metadata["document_id"] == self.rejected_document_id
            for metadata in payload["metadatas"]
        ):
            raise RuntimeError("index unavailable")
        super().upsert(**payload)


class _Database:
    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None


@pytest.fixture
def collection(monkeypatch):
    recording = RecordingCollection()
    use_collection(monkeypatch, recording)
    return recording


@pytest.fixture
def embeddings(monkeypatch):
    provider = RecordingEmbeddingProvider()
    monkeypatch.setattr(documents_service, "get_embedding_provider", lambda: provider)
    return provider


def test_ready_documents_are_reindexed_with_new_vector_ids(
    collection, embeddings, monkeypatch
) -> None:
    first, second = _ready_document(), _ready_document()
    _serve_library(monkeypatch, _Library(first, second))

    summary = _reindex()

    assert summary == ReindexSummary(reindexed=2, failed=0)
    assert [chunk.vector_id for chunk in first.chunks + second.chunks] == [
        str(chunk.id) for chunk in first.chunks + second.chunks
    ]


def test_stale_vector_ids_are_cleared_before_anything_is_saved(
    collection, embeddings, monkeypatch
) -> None:
    document = _ready_document(vector_id="stale")
    library = _Library(document)
    _serve_library(monkeypatch, library)

    _reindex()

    assert library.events == ["cleared", "saved"]


def test_documents_that_are_not_ready_are_cleared_but_not_reindexed(
    collection, embeddings, monkeypatch
) -> None:
    processing = _ready_document(status=DocumentStatus.PROCESSING, vector_id="stale")
    _serve_library(monkeypatch, _Library(processing))

    summary = _reindex()

    assert summary == ReindexSummary(reindexed=0, failed=0)
    assert processing.chunks[0].vector_id is None
    assert embeddings.calls == []


def test_a_failed_document_is_counted_and_keeps_empty_vector_ids(
    embeddings, monkeypatch
) -> None:
    broken, healthy = _ready_document(), _ready_document()
    use_collection(monkeypatch, _RejectingCollection(broken))
    _serve_library(monkeypatch, _Library(broken, healthy))

    summary = _reindex()

    assert summary == ReindexSummary(reindexed=1, failed=1)
    assert broken.chunks[0].vector_id is None
    assert healthy.chunks[0].vector_id == str(healthy.chunks[0].id)


def test_command_reindexes_inside_a_session_and_releases_the_pool(
    monkeypatch,
) -> None:
    session = object()
    received = []
    disposed = []

    @asynccontextmanager
    async def open_session():
        yield session

    async def reindex(db):
        received.append(db)
        return ReindexSummary(reindexed=1, failed=0)

    async def dispose() -> None:
        disposed.append(True)

    monkeypatch.setattr(reindex_embeddings, "get_sessionmaker", lambda: open_session)
    monkeypatch.setattr(
        reindex_embeddings, "get_engine", lambda: SimpleNamespace(dispose=dispose)
    )
    monkeypatch.setattr(reindex_embeddings, "reindex_all_documents", reindex)

    reindex_embeddings.main()

    assert received == [session]
    assert disposed == [True]


def test_clearing_vector_ids_updates_every_chunk_to_null() -> None:
    db = _StatementRecorder()

    asyncio.run(repository.clear_all_chunk_vector_ids(db))

    (statement,) = db.statements
    assert statement.is_update
    assert statement.table.name == "document_chunks"
    assert statement.whereclause is None
    assert statement.compile().params == {"vector_id": None}


class _StatementRecorder:
    def __init__(self) -> None:
        self.statements = []

    async def execute(self, statement) -> None:
        self.statements.append(statement)

    async def flush(self) -> None:
        return None


def _ready_document(*, status=DocumentStatus.READY, vector_id=None):
    document = document_factory(status=status)
    document.chunks = [chunk_factory(document.id, vector_id=vector_id)]
    return document


def _serve_library(monkeypatch, library: _Library) -> None:
    for name in (
        "clear_all_chunk_vector_ids",
        "list_documents_by_status",
        "list_document_chunks",
        "update_document_chunk_vector_id",
    ):
        monkeypatch.setattr(
            repository, name, getattr(library, name), raising=False
        )


def _reindex() -> ReindexSummary:
    return asyncio.run(reindex_all_documents(_Database()))

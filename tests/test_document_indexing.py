import asyncio
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.models import DocumentStatus
from src.modules.documents import repository, service
from src.modules.rag_chat import vector_store
from src.modules.rag_chat.chunking import TextChunk
from src.modules.rag_chat.llm_provider import FakeEmbeddingProvider


class _RecordingCollection:
    def __init__(self) -> None:
        self.upserts = []
        self.deleted_ids = []

    def upsert(self, **payload) -> None:
        self.upserts.append(payload)

    def delete(self, *, ids) -> None:
        self.deleted_ids.extend(ids)


@pytest.fixture
def collection(monkeypatch):
    recording = _RecordingCollection()
    _use_collection(monkeypatch, recording)
    monkeypatch.setattr(service, "get_embedding_provider", FakeEmbeddingProvider)
    return recording


def _use_collection(monkeypatch, collection) -> None:
    client = SimpleNamespace(collection=lambda: collection)
    monkeypatch.setattr(vector_store, "get_vector_store", lambda **_: client)


def _document():
    return SimpleNamespace(id=uuid4(), organization_id=uuid4(), file_path="notes.txt")


def _saved_chunk(document_id):
    return SimpleNamespace(
        id=uuid4(), document_id=document_id, content="hello", page_number=1
    )


def test_indexing_tags_vectors_with_the_organization(collection) -> None:
    document = _document()
    chunk = _saved_chunk(document.id)

    vector_ids = service.index_document_chunks(document, [chunk])

    assert vector_ids == [str(chunk.id)]
    metadata = collection.upserts[0]["metadatas"][0]
    assert metadata["organization_id"] == str(document.organization_id)


def test_indexing_failure_is_logged(collection, monkeypatch, caplog) -> None:
    _use_collection(monkeypatch, None)
    document = _document()

    with caplog.at_level(logging.WARNING):
        vector_ids = service.index_document_chunks(
            document, [_saved_chunk(document.id)]
        )

    assert vector_ids == []
    assert str(document.id) in caplog.text


def test_vector_store_deletes_vectors(collection) -> None:
    vector_store.get_document_vector_store().delete(["a", "b"])

    assert collection.deleted_ids == ["a", "b"]


def test_processing_saves_the_vector_id_of_each_chunk(collection, monkeypatch) -> None:
    document = _document()
    saved = []

    async def get_document(db, *, document_id):
        return document

    async def create_document_chunk(db, **fields):
        chunk = SimpleNamespace(id=uuid4(), vector_id=None, **fields)
        saved.append(chunk)
        return chunk

    async def update_document_chunk_vector_id(db, *, chunk, vector_id):
        chunk.vector_id = vector_id

    async def update_document_status(db, *, document, status):
        document.status = status

    async def do_nothing(*args, **kwargs):
        return None

    fakes = {
        "get_document": get_document,
        "get_latest_ingestion_job": do_nothing,
        "delete_document_chunks": do_nothing,
        "create_document_chunk": create_document_chunk,
        "update_document_chunk_vector_id": update_document_chunk_vector_id,
        "update_document_page_count": do_nothing,
        "update_document_status": update_document_status,
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(repository, name, fake)
    monkeypatch.setattr(
        service,
        "parse_document_text",
        lambda _: ([TextChunk(index=0, content="hello", page_number=1)], 1),
    )
    db = SimpleNamespace(commit=do_nothing)

    asyncio.run(service.process_document_job(db, document_id=document.id))

    assert document.status == DocumentStatus.READY
    assert saved[0].vector_id == str(saved[0].id)

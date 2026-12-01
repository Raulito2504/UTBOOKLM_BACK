import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from indexing_support import (
    RecordingCollection,
    RecordingEmbeddingProvider,
    chunk_factory,
    document_factory,
    use_collection,
)

from src.modules.documents import repository
from src.modules.documents import service as documents_service
from src.modules.rag_chat import service as rag_service
from src.modules.rag_chat.llm_provider import FakeEmbeddingProvider


@pytest.fixture
def provider(monkeypatch):
    recording = RecordingEmbeddingProvider()
    monkeypatch.setattr(documents_service, "get_embedding_provider", lambda: recording)
    monkeypatch.setattr(rag_service, "get_embedding_provider", lambda: recording)
    return recording


@pytest.fixture
def collection(monkeypatch):
    recording = RecordingCollection()
    use_collection(monkeypatch, recording)
    return recording


def test_indexing_an_uploaded_document_embeds_its_chunks_as_documents(
    provider, collection
) -> None:
    document = document_factory()
    chunks = [
        chunk_factory(document.id, content="first"),
        chunk_factory(document.id, content="second"),
    ]

    documents_service.index_document_chunks(document, chunks)

    assert provider.calls == [("embed_documents", ["first", "second"])]


def test_lazy_indexing_embeds_the_unindexed_chunks_as_documents(
    provider, collection, monkeypatch
) -> None:
    document = document_factory()
    indexed = chunk_factory(document.id, content="old", vector_id="v-1")
    pending = chunk_factory(document.id, content="new")
    _serve_chunks(monkeypatch, document, [indexed, pending])
    user = SimpleNamespace(organization_id=document.organization_id)

    asyncio.run(rag_service.index_document(None, current_user=user, document_id=document.id))

    assert provider.calls == [("embed_documents", ["new"])]


def test_the_question_is_embedded_as_a_query_and_used_for_the_search(
    provider, collection
) -> None:
    rag_service._search_context(
        organization_id=uuid4(),
        document_ids=[uuid4()],
        question="What is a vector?",
    )

    assert provider.calls == [("embed_query", "What is a vector?")]
    assert collection.queries[0]["query_embeddings"] == [provider.QUERY_VECTOR]


def test_fake_provider_embeds_documents_as_it_always_did() -> None:
    vectors = FakeEmbeddingProvider().embed_documents(["abc", "hello"])

    assert vectors == [[3.0, 294.0], [5.0, 532.0]]


def test_fake_provider_embeds_a_query_like_a_single_document() -> None:
    provider = FakeEmbeddingProvider()

    assert provider.embed_query("hello") == provider.embed_documents(["hello"])[0]


def _serve_chunks(monkeypatch, document, chunks) -> None:
    async def get_ready_document(db, *, current_user, document_id):
        return document

    async def list_document_chunks(db, *, document_id):
        return chunks

    async def update_document_chunk_vector_id(db, *, chunk, vector_id):
        chunk.vector_id = vector_id

    monkeypatch.setattr(rag_service, "_get_ready_document", get_ready_document)
    monkeypatch.setattr(repository, "list_document_chunks", list_document_chunks)
    monkeypatch.setattr(
        repository, "update_document_chunk_vector_id", update_document_chunk_vector_id
    )

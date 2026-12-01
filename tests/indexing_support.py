"""Fakes shared by the tests that embed and index document chunks."""

from types import SimpleNamespace
from uuid import uuid4

from src.modules.rag_chat import vector_store


class RecordingCollection:
    def __init__(self) -> None:
        self.upserts = []
        self.queries = []

    def upsert(self, **payload) -> None:
        self.upserts.append(payload)

    def query(self, **payload) -> dict:
        self.queries.append(payload)
        return {}


class RecordingEmbeddingProvider:
    """Tells which embedding method each caller uses."""

    QUERY_VECTOR = [0.5, 0.5]

    def __init__(self) -> None:
        self.calls = []

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(("embed_documents", texts))
        return [[1.0, 2.0] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        self.calls.append(("embed_query", text))
        return self.QUERY_VECTOR


def use_collection(monkeypatch, collection) -> None:
    client = SimpleNamespace(collection=lambda: collection)
    monkeypatch.setattr(vector_store, "get_vector_store", lambda **_: client)


def document_factory(**overrides):
    data = {"id": uuid4(), "organization_id": uuid4(), "file_path": "notes.txt"}
    data.update(overrides)
    return SimpleNamespace(**data)


def chunk_factory(document_id, **overrides):
    data = {
        "id": uuid4(),
        "document_id": document_id,
        "content": "hello",
        "page_number": 1,
        "vector_id": None,
    }
    data.update(overrides)
    return SimpleNamespace(**data)

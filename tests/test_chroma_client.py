import logging
from types import SimpleNamespace

import chromadb
import pytest

from src.infrastructure.vectorstore import chroma_client
from src.modules.rag_chat import vector_store


class _RecordingClient:
    def __init__(self, **options) -> None:
        self.options = options

    def get_or_create_collection(self, name):
        return SimpleNamespace(name=name, client_options=self.options)


@pytest.fixture
def clients(monkeypatch):
    monkeypatch.setattr(chromadb, "HttpClient", _RecordingClient)
    monkeypatch.setattr(chromadb, "PersistentClient", _RecordingClient)


def test_connects_to_the_chroma_server_when_a_host_is_set(clients, monkeypatch) -> None:
    _use_settings(monkeypatch, chroma_host="127.0.0.1")

    collection = chroma_client.get_vector_store().collection()

    assert collection.client_options == {"host": "127.0.0.1", "port": 8001}


def test_uses_the_local_directory_without_a_host(
    clients, monkeypatch, tmp_path
) -> None:
    _use_settings(monkeypatch, chroma_persist_dir=str(tmp_path))

    collection = chroma_client.get_vector_store().collection()

    assert collection.client_options == {"path": str(tmp_path)}


def test_unreachable_server_is_logged_and_unavailable(monkeypatch, caplog) -> None:
    def refuse_connection(**_):
        raise ValueError("Could not connect to a Chroma server")

    monkeypatch.setattr(chromadb, "HttpClient", refuse_connection)
    _use_settings(monkeypatch, chroma_host="127.0.0.1")

    with caplog.at_level(logging.WARNING):
        collection = chroma_client.get_vector_store().collection()

    assert collection is None
    assert "Chroma server" in caplog.text


def _use_settings(monkeypatch, **overrides) -> None:
    values = {"chroma_host": None, "chroma_port": 8001, "chroma_persist_dir": "unused"}
    settings = SimpleNamespace(**(values | overrides))
    monkeypatch.setattr(chroma_client, "get_settings", lambda: settings)


@pytest.mark.parametrize(
    ("embedding_provider", "expected_name"),
    [
        ("fake", "documents__fake"),
        ("openai", "documents__openai__text-embedding-3-small"),
        ("gemini", "documents__gemini__gemini-embedding-2__768"),
    ],
)
def test_collection_name_identifies_the_embedding_in_use(
    embedding_provider, expected_name
) -> None:
    settings = _embedding_settings(embedding_provider)

    assert chroma_client.embedding_collection_name(settings) == expected_name


def test_document_vector_store_uses_the_collection_of_the_embedding_in_use(
    monkeypatch,
) -> None:
    requested = []
    settings = _embedding_settings("gemini")
    monkeypatch.setattr(vector_store, "get_settings", lambda: settings)
    monkeypatch.setattr(
        vector_store,
        "get_vector_store",
        lambda **options: requested.append(options["collection_name"]),
    )

    vector_store.get_document_vector_store()

    assert requested == ["documents__gemini__gemini-embedding-2__768"]


def _embedding_settings(embedding_provider: str):
    return SimpleNamespace(
        embedding_provider=embedding_provider,
        embedding_model="text-embedding-3-small",
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=768,
        vector_store_provider="chroma",
    )

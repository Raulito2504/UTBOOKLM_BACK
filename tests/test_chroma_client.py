import logging
from types import SimpleNamespace

import chromadb
import pytest

from src.infrastructure.vectorstore import chroma_client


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

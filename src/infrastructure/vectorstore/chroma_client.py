import logging
from pathlib import Path
from typing import Any

from src.core.config import get_settings


logger = logging.getLogger(__name__)


class VectorStoreClient:
    def __init__(self, collection_name: str = "documents") -> None:
        self.collection_name = collection_name
        self._collection: Any | None = None

    def collection(self) -> Any | None:
        if self._collection is not None:
            return self._collection

        try:
            import chromadb
        except ImportError:
            return None

        settings = get_settings()
        # API and worker are separate processes: only a server keeps them in sync.
        if settings.chroma_host:
            self._collection = self._server_collection(chromadb, settings)
        else:
            self._collection = self._local_collection(chromadb, settings)
        return self._collection

    def _server_collection(self, chromadb: Any, settings: Any) -> Any | None:
        try:
            client = chromadb.HttpClient(
                host=settings.chroma_host,
                port=settings.chroma_port,
            )
            return client.get_or_create_collection(self.collection_name)
        except Exception:
            logger.warning("Could not reach the Chroma server", exc_info=True)
            return None

    def _local_collection(self, chromadb: Any, settings: Any) -> Any:
        Path(settings.chroma_persist_dir).mkdir(parents=True, exist_ok=True)
        client = chromadb.PersistentClient(path=settings.chroma_persist_dir)
        return client.get_or_create_collection(self.collection_name)

    def add_texts(
        self,
        *,
        ids: list[str],
        texts: list[str],
        metadatas: list[dict[str, Any]],
        embeddings: list[list[float]] | None = None,
    ) -> list[str]:
        collection = self.collection()
        if collection is None or not ids:
            return []

        payload: dict[str, Any] = {
            "ids": ids,
            "documents": texts,
            "metadatas": metadatas,
        }
        if embeddings is not None:
            payload["embeddings"] = embeddings
        collection.add(**payload)
        return ids

    def delete(self, ids: list[str]) -> None:
        collection = self.collection()
        if collection is not None and ids:
            collection.delete(ids=ids)


def embedding_collection_name(settings: Any) -> str:
    # Vectors of different models or dimensions must never share a collection.
    provider = settings.embedding_provider.lower()
    if provider == "openai":
        return f"documents__openai__{settings.embedding_model}"
    if provider == "gemini":
        return (
            f"documents__gemini__{settings.gemini_embedding_model}"
            f"__{settings.gemini_embedding_dimensions}"
        )
    return f"documents__{provider}"


def get_vector_store(collection_name: str = "documents") -> VectorStoreClient:
    return VectorStoreClient(collection_name=collection_name)

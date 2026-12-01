from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.core.config import Settings
from src.modules.rag_chat import llm_provider

ENV_EXAMPLE = Path(__file__).parent.parent / ".env.example"
GEMINI_ENV_NAMES = (
    "GEMINI_MODEL",
    "GEMINI_EMBEDDING_MODEL",
    "GEMINI_EMBEDDING_DIMENSIONS",
    "GEMINI_EMBEDDING_BATCH_SIZE",
    "GEMINI_EMBEDDING_MAX_RETRIES",
)


@pytest.fixture
def gemini_environment(monkeypatch):
    for name in GEMINI_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("gemini_model", "gemini-3.5-flash-lite"),
        ("gemini_embedding_model", "gemini-embedding-2"),
        ("gemini_embedding_dimensions", 768),
        ("gemini_embedding_batch_size", 100),
        ("gemini_embedding_max_retries", 3),
    ],
)
def test_gemini_defaults(gemini_environment, field, expected) -> None:
    settings = Settings(_env_file=None)

    assert getattr(settings, field) == expected


def test_gemini_embedding_limits_come_from_the_environment(
    gemini_environment, monkeypatch
) -> None:
    monkeypatch.setenv("GEMINI_EMBEDDING_DIMENSIONS", "1536")
    monkeypatch.setenv("GEMINI_EMBEDDING_BATCH_SIZE", "50")

    settings = Settings(_env_file=None)

    assert settings.gemini_embedding_dimensions == 1536
    assert settings.gemini_embedding_batch_size == 50


def test_gemini_embedding_provider_is_built_from_the_settings(monkeypatch) -> None:
    settings = SimpleNamespace(
        embedding_provider="gemini",
        google_api_key="key",
        gemini_api_key=None,
        gemini_embedding_model="gemini-embedding-2",
        gemini_embedding_dimensions=256,
        gemini_embedding_batch_size=10,
        gemini_embedding_max_retries=2,
        rag_request_timeout_seconds=5,
    )
    monkeypatch.setattr(llm_provider, "get_settings", lambda: settings)
    monkeypatch.setattr(llm_provider, "GeminiEmbeddingProvider", lambda **options: options)

    options = llm_provider.get_embedding_provider()

    assert options == {
        "api_key": "key",
        "model": "gemini-embedding-2",
        "timeout_seconds": 5,
        "dimensions": 256,
        "batch_size": 10,
        "max_retries": 2,
    }


@pytest.mark.parametrize(
    "name",
    [
        "GEMINI_EMBEDDING_BATCH_SIZE",
        "GEMINI_EMBEDDING_DIMENSIONS",
        "GEMINI_EMBEDDING_MAX_RETRIES",
    ],
)
def test_gemini_embedding_limits_must_be_positive(
    gemini_environment, monkeypatch, name
) -> None:
    monkeypatch.setenv(name, "0")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "line",
    [
        "GEMINI_MODEL=gemini-3.5-flash-lite",
        "GEMINI_EMBEDDING_MODEL=gemini-embedding-2",
        "GEMINI_EMBEDDING_DIMENSIONS=768",
        "GEMINI_EMBEDDING_BATCH_SIZE=100",
        "GEMINI_EMBEDDING_MAX_RETRIES=3",
    ],
)
def test_env_example_documents_the_gemini_settings(line) -> None:
    assert line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()

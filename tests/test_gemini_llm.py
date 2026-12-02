import httpx
import pytest
from http_support import install_fake_post

from src.modules.rag_chat.llm_provider import (
    GeminiLlmProvider,
    LlmResponse,
    ProviderRequestError,
)

API_KEY = "secret-key-123"
MODEL = "gemini-3.5-flash-lite"
GENERATE_URL = (
    "https://generativelanguage.googleapis.com/v1beta/"
    f"models/{MODEL}:generateContent"
)
ANSWER = {
    "candidates": [{"content": {"parts": [{"text": "Hola"}]}}],
    "usageMetadata": {"totalTokenCount": 12},
}


def _provider() -> GeminiLlmProvider:
    return GeminiLlmProvider(api_key=API_KEY, model=MODEL, timeout_seconds=7)


def test_prompt_is_posted_to_generate_content(monkeypatch) -> None:
    calls = install_fake_post(monkeypatch, lambda call: ANSWER)

    _provider().complete("What is a vector?")

    assert calls[0].url == GENERATE_URL
    assert calls[0].timeout == 7
    assert calls[0].json == {"contents": [{"parts": [{"text": "What is a vector?"}]}]}


def test_answer_text_and_token_usage_are_returned(monkeypatch) -> None:
    install_fake_post(monkeypatch, lambda call: ANSWER)

    response = _provider().complete("What is a vector?")

    assert response == LlmResponse(content="Hola", tokens_used=12)


def test_api_key_travels_in_a_header_and_never_in_the_url(monkeypatch) -> None:
    calls = install_fake_post(monkeypatch, lambda call: ANSWER)

    _provider().complete("What is a vector?")

    assert calls[0].headers["x-goog-api-key"] == API_KEY
    assert "key=" not in calls[0].url


def test_http_status_error_reports_the_status_code_without_the_key(
    monkeypatch,
) -> None:
    install_fake_post(
        monkeypatch,
        lambda call: httpx.Response(429, text="quota exceeded"),
    )

    with pytest.raises(ProviderRequestError) as error:
        _provider().complete("What is a vector?")

    assert "429" in str(error.value)
    assert API_KEY not in str(error.value)


def test_a_response_schema_asks_gemini_for_json_matching_it(monkeypatch) -> None:
    calls = install_fake_post(monkeypatch, lambda call: ANSWER)
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}

    _provider().complete("What is a vector?", response_schema=schema)

    assert calls[0].json["generationConfig"] == {
        "responseMimeType": "application/json",
        "responseJsonSchema": schema,
    }

import httpx
import pytest
from http_support import install_fake_post

from src.modules.rag_chat import llm_provider
from src.modules.rag_chat.llm_provider import (
    GeminiEmbeddingProvider,
    ProviderRequestError,
)

API_KEY = "secret-key-123"
MODEL = "gemini-embedding-2"
BATCH_URL = (
    "https://generativelanguage.googleapis.com/v1beta/"
    f"models/{MODEL}:batchEmbedContents"
)
DOCUMENT_PREFIX = "title: none | text: "
QUERY_PREFIX = "task: search result | query: "


def _provider(*, dimensions: int = 768, batch_size: int = 100, max_retries: int = 3):
    return GeminiEmbeddingProvider(
        api_key=API_KEY,
        model=MODEL,
        timeout_seconds=7,
        dimensions=dimensions,
        batch_size=batch_size,
        max_retries=max_retries,
    )


def _echo_numbers(call) -> dict:
    """Answer each request with the number its text ends with."""
    texts = [request["content"]["parts"][0]["text"] for request in call.json["requests"]]
    return {"embeddings": [{"values": [float(text.rsplit(" ", 1)[-1])]} for text in texts]}


def test_documents_go_in_one_batch_request_with_prefix_and_dimensions(
    monkeypatch,
) -> None:
    calls = install_fake_post(monkeypatch, _echo_numbers)

    _provider(dimensions=512).embed_documents(["1", "2"])

    assert len(calls) == 1
    assert calls[0].url == BATCH_URL
    assert calls[0].timeout == 7
    assert calls[0].json == {
        "requests": [
            {
                "model": f"models/{MODEL}",
                "content": {"parts": [{"text": f"{DOCUMENT_PREFIX}{number}"}]},
                "outputDimensionality": 512,
            }
            for number in ("1", "2")
        ],
    }


def test_documents_are_split_in_batches_of_the_configured_size(monkeypatch) -> None:
    calls = install_fake_post(monkeypatch, _echo_numbers)

    _provider(batch_size=100).embed_documents([str(number) for number in range(250)])

    assert [len(call.json["requests"]) for call in calls] == [100, 100, 50]


def test_vectors_keep_the_order_of_the_input_across_batches(monkeypatch) -> None:
    install_fake_post(monkeypatch, _echo_numbers)

    vectors = _provider(batch_size=2).embed_documents(["10", "20", "30", "40", "50"])

    assert vectors == [[10.0], [20.0], [30.0], [40.0], [50.0]]


def test_no_documents_make_no_request(monkeypatch) -> None:
    calls = install_fake_post(monkeypatch, _echo_numbers)

    assert _provider().embed_documents([]) == []
    assert calls == []


def test_query_is_prefixed_and_sent_as_a_single_request_batch(monkeypatch) -> None:
    calls = install_fake_post(monkeypatch, _echo_numbers)

    vector = _provider().embed_query("42")

    assert vector == [42.0]
    assert calls[0].url == BATCH_URL
    texts = [request["content"]["parts"][0]["text"] for request in calls[0].json["requests"]]
    assert texts == [f"{QUERY_PREFIX}42"]


def test_api_key_travels_in_a_header_and_never_in_the_url(monkeypatch) -> None:
    calls = install_fake_post(monkeypatch, _echo_numbers)

    _provider().embed_documents(["1"])

    assert calls[0].headers["x-goog-api-key"] == API_KEY
    assert "key=" not in calls[0].url


def test_fewer_embeddings_than_requests_is_a_provider_error(monkeypatch) -> None:
    install_fake_post(monkeypatch, lambda call: {"embeddings": [{"values": [1.0]}]})

    with pytest.raises(ProviderRequestError):
        _provider().embed_documents(["1", "2"])


@pytest.mark.parametrize("embedding", [{"values": []}, {}])
def test_embedding_without_values_is_a_provider_error(monkeypatch, embedding) -> None:
    install_fake_post(monkeypatch, lambda call: {"embeddings": [embedding]})

    with pytest.raises(ProviderRequestError):
        _provider().embed_documents(["1"])


def test_http_status_error_reports_the_status_code_without_the_key(
    monkeypatch,
) -> None:
    install_fake_post(
        monkeypatch,
        lambda call: httpx.Response(429, text="quota exceeded"),
    )

    with pytest.raises(ProviderRequestError) as error:
        _provider().embed_documents(["1"])

    assert "429" in str(error.value)
    assert API_KEY not in str(error.value)


def test_timeout_is_a_provider_error_without_the_key(monkeypatch) -> None:
    def time_out(call):
        raise httpx.ConnectTimeout(f"timed out calling {call.url}?key={API_KEY}")

    install_fake_post(monkeypatch, time_out)

    with pytest.raises(ProviderRequestError) as error:
        _provider().embed_documents(["1"])

    assert API_KEY not in str(error.value)


def test_rate_limited_batch_waits_the_suggested_delay_and_is_sent_again(
    monkeypatch, sleeps
) -> None:
    calls = install_fake_post(
        monkeypatch,
        _respond_in_turn(lambda call: _rate_limited("54s"), _echo_numbers),
    )

    vectors = _provider().embed_documents(["1"])

    assert vectors == [[1.0]]
    assert sleeps == [54.0]
    assert len(calls) == 2
    assert calls[0].json == calls[1].json


def test_rate_limit_that_never_clears_stops_after_the_maximum_retries(
    monkeypatch, sleeps
) -> None:
    calls = install_fake_post(monkeypatch, lambda call: _rate_limited("54s"))

    with pytest.raises(ProviderRequestError) as error:
        _provider(max_retries=2).embed_documents(["1"])

    assert "429" in str(error.value)
    assert len(calls) == 3
    assert sleeps == [54.0, 54.0]


def test_rate_limit_without_a_retry_delay_is_not_retried(monkeypatch, sleeps) -> None:
    calls = install_fake_post(
        monkeypatch,
        lambda call: httpx.Response(429, json={"error": {"code": 429}}),
    )

    with pytest.raises(ProviderRequestError):
        _provider().embed_documents(["1"])

    assert len(calls) == 1
    assert sleeps == []


def test_server_errors_are_not_retried(monkeypatch, sleeps) -> None:
    calls = install_fake_post(monkeypatch, lambda call: httpx.Response(500, text="boom"))

    with pytest.raises(ProviderRequestError):
        _provider().embed_documents(["1"])

    assert len(calls) == 1
    assert sleeps == []


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    """Seconds the provider asked to wait, without waiting."""
    waited = []
    monkeypatch.setattr(llm_provider.time, "sleep", waited.append)
    return waited


def _respond_in_turn(*responders):
    remaining = iter(responders)
    return lambda call: next(remaining)(call)


def _rate_limited(retry_delay: str) -> httpx.Response:
    retry_info = {
        "@type": "type.googleapis.com/google.rpc.RetryInfo",
        "retryDelay": retry_delay,
    }
    return httpx.Response(
        429,
        json={"error": {"code": 429, "details": [retry_info]}},
    )

from dataclasses import dataclass
import json
import re
import time
from typing import Protocol

import httpx

from src.core.config import get_settings


class ProviderConfigurationError(Exception):
    pass


class ProviderRequestError(Exception):
    pass


class ProviderRateLimitedError(ProviderRequestError):
    def __init__(self, message: str, *, retry_delay_seconds: float) -> None:
        super().__init__(message)
        self.retry_delay_seconds = retry_delay_seconds


@dataclass(frozen=True)
class LlmResponse:
    content: str
    tokens_used: int = 0


class EmbeddingProvider(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        pass

    def embed_query(self, text: str) -> list[float]:
        pass


class LlmProvider(Protocol):
    def complete(self, prompt: str, *, response_schema: dict | None = None) -> LlmResponse:
        """`response_schema`, a JSON Schema, asks for JSON that follows it when the provider supports it."""


class FakeEmbeddingProvider:
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(text)), float(sum(map(ord, text)) % 997)] for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


class FakeLlmProvider:
    def complete(self, prompt: str, *, response_schema: dict | None = None) -> LlmResponse:
        if '"flashcards"' in prompt:
            count = _extract_requested_count(prompt, default=1)
            cards = [
                {
                    "question": f"Pregunta de practica {index} basada en el contexto",
                    "answer": f"Respuesta de practica {index} basada en el contexto",
                    "difficulty": "medium",
                }
                for index in range(1, count + 1)
            ]
            return LlmResponse(
                content=json_dumps({"flashcards": cards}),
                tokens_used=len(prompt.split()),
            )
        if '"questions"' in prompt:
            count = _extract_requested_count(prompt, default=1)
            questions = [
                {
                    "question_type": "multiple_choice",
                    "prompt": f"Pregunta de practica {index} basada en el contexto",
                    "options": {
                        "A": "Respuesta correcta",
                        "B": "Distractor",
                        "C": "Distractor",
                        "D": "Distractor",
                    },
                    "correct_answer": "A",
                    "explanation": "Explicacion fake para desarrollo local.",
                }
                for index in range(1, count + 1)
            ]
            return LlmResponse(
                content=json_dumps({"questions": questions}),
                tokens_used=len(prompt.split()),
            )
        content = (
            "Respuesta fake para desarrollo local. Contexto recibido:\n\n"
            f"{prompt[:1200]}"
        )
        return LlmResponse(content=content, tokens_used=len(prompt.split()))


class OpenAIEmbeddingProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: int,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            response = httpx.post(
                "https://api.openai.com/v1/embeddings",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "input": texts},
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderRequestError(
                _http_error_message("OpenAI embeddings request failed", exc),
            ) from exc

        payload = response.json()
        data = sorted(payload.get("data", []), key=lambda item: item.get("index", 0))
        return [item["embedding"] for item in data]


class OpenAILlmProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: int,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds

    def complete(self, prompt: str, *, response_schema: dict | None = None) -> LlmResponse:
        try:
            response = httpx.post(
                "https://api.openai.com/v1/responses",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "input": prompt},
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderRequestError(
                _http_error_message("OpenAI response request failed", exc),
            ) from exc

        payload = response.json()
        usage = payload.get("usage") or {}
        output_text = payload.get("output_text")
        if output_text:
            return LlmResponse(
                content=output_text,
                tokens_used=usage.get("total_tokens", 0) or 0,
            )
        return LlmResponse(
            content=_extract_openai_text(payload),
            tokens_used=usage.get("total_tokens", 0) or 0,
        )


GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_DOCUMENT_PREFIX = "title: none | text: "
GEMINI_QUERY_PREFIX = "task: search result | query: "


class GeminiEmbeddingProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: int,
        dimensions: int,
        batch_size: int,
        max_retries: int,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.dimensions = dimensions
        self.batch_size = batch_size
        self.max_retries = max_retries

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed_prefixed(texts, GEMINI_DOCUMENT_PREFIX)

    def embed_query(self, text: str) -> list[float]:
        return self._embed_prefixed([text], GEMINI_QUERY_PREFIX)[0]

    def _embed_prefixed(self, texts: list[str], prefix: str) -> list[list[float]]:
        prefixed_texts = [f"{prefix}{text}" for text in texts]
        embeddings: list[list[float]] = []
        for start in range(0, len(prefixed_texts), self.batch_size):
            batch = prefixed_texts[start : start + self.batch_size]
            embeddings.extend(self._embed_batch(batch))
        return embeddings

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        body = {"requests": [self._embedding_request(text) for text in texts]}
        payload = self._post_waiting_out_rate_limits(body)
        return _extract_gemini_vectors(payload, expected_count=len(texts))

    def _post_waiting_out_rate_limits(self, body: dict) -> dict:
        for _ in range(self.max_retries):
            try:
                return self._post_batch(body)
            except ProviderRateLimitedError as exc:
                time.sleep(exc.retry_delay_seconds)
        return self._post_batch(body)

    def _post_batch(self, body: dict) -> dict:
        return _post_to_gemini(
            api_key=self.api_key,
            path=f"models/{self.model}:batchEmbedContents",
            body=body,
            timeout_seconds=self.timeout_seconds,
            failure="Gemini embeddings request failed",
        )

    def _embedding_request(self, text: str) -> dict:
        # The API only honours outputDimensionality at the top level of the request.
        return {
            "model": f"models/{self.model}",
            "content": {"parts": [{"text": text}]},
            "outputDimensionality": self.dimensions,
        }


class GeminiLlmProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: int,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds

    def complete(self, prompt: str, *, response_schema: dict | None = None) -> LlmResponse:
        body: dict = {"contents": [{"parts": [{"text": prompt}]}]}
        if response_schema is not None:
            body["generationConfig"] = {
                "responseMimeType": "application/json",
                "responseJsonSchema": response_schema,
            }
        payload = _post_to_gemini(
            api_key=self.api_key,
            path=f"models/{self.model}:generateContent",
            body=body,
            timeout_seconds=self.timeout_seconds,
            failure="Gemini generation request failed",
        )
        usage = payload.get("usageMetadata") or {}
        return LlmResponse(
            content=_extract_gemini_text(payload),
            tokens_used=usage.get("totalTokenCount", 0) or 0,
        )


def get_embedding_provider() -> EmbeddingProvider:
    settings = get_settings()
    provider = settings.embedding_provider.lower()
    if provider == "fake":
        return FakeEmbeddingProvider()
    if provider == "openai":
        if not settings.openai_api_key:
            raise ProviderConfigurationError("OpenAI API key is not configured")
        return OpenAIEmbeddingProvider(
            api_key=settings.openai_api_key,
            model=settings.embedding_model,
            timeout_seconds=settings.rag_request_timeout_seconds,
        )
    if provider == "gemini":
        api_key = settings.google_api_key or settings.gemini_api_key
        if not api_key:
            raise ProviderConfigurationError("Gemini API key is not configured")
        return GeminiEmbeddingProvider(
            api_key=api_key,
            model=settings.gemini_embedding_model,
            timeout_seconds=settings.rag_request_timeout_seconds,
            dimensions=settings.gemini_embedding_dimensions,
            batch_size=settings.gemini_embedding_batch_size,
            max_retries=settings.gemini_embedding_max_retries,
        )
    raise ProviderConfigurationError(f"Unsupported embedding provider: {provider}")


def _extract_requested_count(prompt: str, *, default: int) -> int:
    match = re.search(r"exactamente\s+(\d+)", prompt, flags=re.IGNORECASE)
    if match is None:
        return default
    return max(1, min(int(match.group(1)), 50))


def json_dumps(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=True)


def get_llm_provider() -> LlmProvider:
    settings = get_settings()
    provider = settings.llm_provider.lower()
    if provider == "fake":
        return FakeLlmProvider()
    if provider == "openai":
        if not settings.openai_api_key:
            raise ProviderConfigurationError("OpenAI API key is not configured")
        return OpenAILlmProvider(
            api_key=settings.openai_api_key,
            model=settings.llm_model,
            timeout_seconds=settings.rag_request_timeout_seconds,
        )
    if provider == "gemini":
        api_key = settings.google_api_key or settings.gemini_api_key
        if not api_key:
            raise ProviderConfigurationError("Gemini API key is not configured")
        return GeminiLlmProvider(
            api_key=api_key,
            model=settings.gemini_model,
            timeout_seconds=settings.rag_request_timeout_seconds,
        )
    raise ProviderConfigurationError(f"Unsupported LLM provider: {provider}")


def _extract_openai_text(payload: dict) -> str:
    parts: list[str] = []
    for output in payload.get("output", []):
        for item in output.get("content", []):
            text = item.get("text")
            if text:
                parts.append(text)
    return "\n".join(parts).strip()


def _http_error_message(prefix: str, exc: httpx.HTTPError) -> str:
    response = getattr(exc, "response", None)
    if response is None:
        return f"{prefix}: {exc.__class__.__name__}"

    body = response.text.strip().replace("\n", " ")
    if len(body) > 500:
        body = f"{body[:500]}..."
    return f"{prefix}: HTTP {response.status_code} {body}"


def _post_to_gemini(
    *,
    api_key: str,
    path: str,
    body: dict,
    timeout_seconds: int,
    failure: str,
) -> dict:
    try:
        response = httpx.post(
            f"{GEMINI_API_URL}/{path}",
            headers={"x-goog-api-key": api_key},
            json=body,
            timeout=timeout_seconds,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise _gemini_request_error(failure, exc) from exc
    return response.json()


def _gemini_request_error(prefix: str, exc: httpx.HTTPError) -> ProviderRequestError:
    message = _http_error_message(prefix, exc)
    retry_delay_seconds = _retry_delay_seconds(getattr(exc, "response", None))
    if retry_delay_seconds is None:
        return ProviderRequestError(message)
    return ProviderRateLimitedError(message, retry_delay_seconds=retry_delay_seconds)


def _retry_delay_seconds(response: httpx.Response | None) -> float | None:
    # Gemini states how long to wait in the 429 body (RetryInfo), not in a
    # Retry-After header.
    if response is None or response.status_code != 429:
        return None
    try:
        details = response.json()["error"]["details"]
        delay = next(
            detail["retryDelay"]
            for detail in details
            if detail["@type"].endswith("google.rpc.RetryInfo")
        )
        return float(re.fullmatch(r"(\d+(?:\.\d+)?)s", delay).group(1))
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return None


def _extract_gemini_vectors(payload: dict, *, expected_count: int) -> list[list[float]]:
    embeddings = payload.get("embeddings") or []
    if len(embeddings) != expected_count:
        raise ProviderRequestError("Gemini embeddings response had an unexpected size")
    vectors = [embedding.get("values") for embedding in embeddings]
    if not all(vectors):
        raise ProviderRequestError("Gemini embeddings response was empty")
    return vectors


def _extract_gemini_text(payload: dict) -> str:
    parts: list[str] = []
    for candidate in payload.get("candidates", []):
        content = candidate.get("content") or {}
        for part in content.get("parts", []):
            text = part.get("text")
            if text:
                parts.append(text)
    return "\n".join(parts).strip()

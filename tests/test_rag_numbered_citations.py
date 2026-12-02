"""Numbered citations in RAG answers (specs CN1-CN5).

The tests drive the real FastAPI app through `TestClient`. Only the boundaries
are replaced: chat and message persistence, the document repository, the
embedding provider, the vector store and the LLM provider. The service builds
the real prompt and sources from the fake search results.
"""

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from indexing_support import chunk_factory, document_factory
from rooms_support import FakeDb, user_factory

from src.api.v1.dependencies import get_current_user
from src.core.database import get_db
from src.main import app
from src.models import DocumentStatus, MessageRole
from src.modules.dashboard import service as dashboard_service
from src.modules.documents import repository as documents_repository
from src.modules.rag_chat import repository as chat_repository
from src.modules.rag_chat import service as rag_service
from src.modules.rag_chat.llm_provider import FakeEmbeddingProvider, LlmResponse
from src.modules.rag_chat.vector_store import RagSearchResult

CHAT_MESSAGES = "/api/v1/rag/chats/{chat_id}/messages"
NOTEBOOK_MESSAGES = "/api/v1/notebooks/{chat_id}/messages"

FRAGMENT_CHARS = 100
# Two fragments fit under this limit with any reasonable header, three do not.
LIMIT_FOR_TWO_FRAGMENTS = 300
LIMIT_BELOW_ONE_FRAGMENT = 50


# --- In-memory world -------------------------------------------------------


class RagDb(FakeDb):
    async def rollback(self) -> None:
        pass

    async def refresh(self, instance) -> None:
        pass


class RecordingLlmProvider:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> LlmResponse:
        self.prompts.append(prompt)
        return LlmResponse(content="Answer with a citation [1].", tokens_used=7)


class RecordingVectorStore:
    def __init__(self, results: list[RagSearchResult]) -> None:
        self.results = results

    def search(self, *, organization_id, document_ids, query_embedding, top_k):
        return self.results[:top_k]


class RagWorld:
    """A chat whose indexed document the vector store answers with `results`."""

    def __init__(self, owner) -> None:
        document = document_factory(
            organization_id=owner.organization_id,
            status=DocumentStatus.READY,
        )
        self.document = document
        self.chat = SimpleNamespace(
            id=uuid4(),
            user_id=owner.id,
            organization_id=owner.organization_id,
            document_ids=[document.id],
        )
        self.results: list[RagSearchResult] = []
        self.messages: list[SimpleNamespace] = []
        self.llm = RecordingLlmProvider()

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(chat_repository, "get_chat_session", self.get_chat_session)
        monkeypatch.setattr(
            chat_repository, "create_chat_message", self.create_chat_message
        )
        monkeypatch.setattr(chat_repository, "create_rag_query", self.ignore)
        monkeypatch.setattr(dashboard_service, "record_activity", self.ignore)
        monkeypatch.setattr(
            documents_repository,
            "get_document_by_organization",
            self.get_document_by_organization,
        )
        monkeypatch.setattr(
            documents_repository, "list_document_chunks", self.list_document_chunks
        )
        monkeypatch.setattr(
            rag_service, "get_embedding_provider", FakeEmbeddingProvider
        )
        monkeypatch.setattr(
            rag_service,
            "get_document_vector_store",
            lambda: RecordingVectorStore(self.results),
        )
        monkeypatch.setattr(rag_service, "get_llm_provider", lambda: self.llm)

    def limit_context_to(self, monkeypatch, max_chars: int) -> None:
        settings = rag_service.get_settings().model_copy(
            update={"rag_max_context_chars": max_chars}
        )
        monkeypatch.setattr(rag_service, "get_settings", lambda: settings)

    def found(self, *, count: int = 3, pages=None) -> list[RagSearchResult]:
        """Search results, each one with unique content to find it in the prompt."""
        pages = pages or [page + 10 for page in range(count)]
        self.results = [
            RagSearchResult(
                chunk_id=uuid4(),
                document_id=self.document.id,
                page_number=pages[index],
                content=fragment_text(index + 1),
                score=0.9 - index * 0.1,
            )
            for index in range(count)
        ]
        return self.results

    def assistant_messages(self) -> list[SimpleNamespace]:
        return [m for m in self.messages if m.role == MessageRole.ASSISTANT]

    # Replaced repository functions

    async def get_chat_session(self, db, *, chat_session_id, organization_id=None):
        if chat_session_id != self.chat.id:
            return None
        return self.chat

    async def create_chat_message(
        self, db, *, chat_session_id, role, content, sources=None, tokens_used=None
    ):
        message = SimpleNamespace(
            id=uuid4(),
            chat_session_id=chat_session_id,
            role=role,
            content=content,
            sources=sources,
            tokens_used=tokens_used,
            created_at=datetime.now(UTC),
        )
        self.messages.append(message)
        return message

    async def get_document_by_organization(self, db, *, document_id, organization_id):
        return self.document

    async def list_document_chunks(self, db, *, document_id):
        return [chunk_factory(document_id, vector_id="already-indexed")]

    async def ignore(self, *args, **kwargs) -> None:
        pass


def fragment_text(position: int) -> str:
    label = f"FRAGMENT-{position}-TEXT "
    return label + "x" * (FRAGMENT_CHARS - len(label))


# --- Fixtures --------------------------------------------------------------


@pytest.fixture
def owner():
    return user_factory()


@pytest.fixture
def world(monkeypatch, owner) -> RagWorld:
    world = RagWorld(owner)
    world.install(monkeypatch)
    return world


@pytest.fixture
def client(world, owner):
    app.dependency_overrides[get_db] = RagDb
    app.dependency_overrides[get_current_user] = lambda: owner
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(params=[CHAT_MESSAGES, NOTEBOOK_MESSAGES], ids=["chat", "notebook"])
def send_question(request, client, world):
    """Sends a question through each of the two routes of the same service."""

    def send(question: str = "What do mitochondria do?"):
        url = request.param.format(chat_id=world.chat.id)
        return client.post(url, json={"content": question})

    return send


# --- Prompt helpers ----------------------------------------------------------


def only_prompt(world) -> str:
    assert len(world.llm.prompts) == 1
    return world.llm.prompts[0]


def header_of(prompt: str, fragment: RagSearchResult) -> str:
    """The text on the line where the fragment's content starts, before it."""
    before_content = prompt[: prompt.index(fragment.content)]
    return before_content.splitlines()[-1]


def source_numbers(sources: list[dict]) -> list[int]:
    return [source["number"] for source in sources]


def chunk_ids(sources: list[dict]) -> list[str]:
    return [source["chunk_id"] for source in sources]


# --- CN1: numbered context ---------------------------------------------------


def test_cn1_each_fragment_is_headed_with_its_number_in_search_order(
    send_question, world
) -> None:
    fragments = world.found(count=3)

    assert send_question().status_code == 201

    prompt = only_prompt(world)
    for number, fragment in enumerate(fragments, start=1):
        assert f"[{number}]" in header_of(prompt, fragment)
    positions = [prompt.index(fragment.content) for fragment in fragments]
    assert positions == sorted(positions)


def test_cn1_header_shows_the_page_when_it_is_known(send_question, world) -> None:
    fragments = world.found(count=2, pages=[14, 3])

    assert send_question().status_code == 201

    prompt = only_prompt(world)
    assert "14" in header_of(prompt, fragments[0])
    assert re.search(r"\b3\b", header_of(prompt, fragments[1]))


def test_cn1_header_leaves_the_page_out_when_it_is_unknown(
    send_question, world
) -> None:
    fragments = world.found(count=2, pages=[14, None])

    assert send_question().status_code == 201

    header = header_of(only_prompt(world), fragments[1])
    assert "[2]" in header
    assert "None" not in header


def test_cn1_prompt_has_no_document_or_chunk_ids(send_question, world) -> None:
    fragments = world.found(count=3)

    assert send_question().status_code == 201

    prompt = only_prompt(world)
    for fragment in fragments:
        assert str(fragment.document_id) not in prompt
        assert str(fragment.chunk_id) not in prompt
    assert "document_id" not in prompt
    assert "chunk_id" not in prompt


# --- CN2: citation rule ------------------------------------------------------


def test_cn2_prompt_asks_to_cite_with_bracketed_fragment_numbers(
    send_question, world
) -> None:
    world.found(count=2)

    assert send_question().status_code == 201

    prompt = only_prompt(world)
    assert re.search(r"cit", prompt, re.IGNORECASE)
    # The fragment header is one `[1]`; the rule's example is another.
    assert prompt.count("[1]") >= 2


def test_cn2_prompt_keeps_the_existing_rules(send_question, world) -> None:
    world.found(count=2)

    assert send_question().status_code == 201

    prompt = only_prompt(world).lower()
    assert "solo" in prompt and "contexto" in prompt
    assert "suficiente" in prompt
    assert "inventes" in prompt


# --- CN3: sources are the fragments in the prompt ----------------------------


def test_cn3_sources_are_numbered_in_prompt_order(send_question, world) -> None:
    fragments = world.found(count=3)

    response = send_question()

    assert response.status_code == 201, response.text
    sources = response.json()["sources"]
    assert source_numbers(sources) == [1, 2, 3]
    assert chunk_ids(sources) == [str(fragment.chunk_id) for fragment in fragments]


def test_cn3_fragments_cut_by_the_context_limit_are_not_returned(
    send_question, world, monkeypatch
) -> None:
    fragments = world.found(count=5)
    world.limit_context_to(monkeypatch, LIMIT_FOR_TWO_FRAGMENTS)

    response = send_question()

    assert response.status_code == 201, response.text
    sources = response.json()["sources"]
    assert chunk_ids(sources) == [str(fragment.chunk_id) for fragment in fragments[:2]]
    assert source_numbers(sources) == [1, 2]


def test_cn3_fragments_cut_by_the_context_limit_are_not_stored(
    send_question, world, monkeypatch
) -> None:
    fragments = world.found(count=5)
    world.limit_context_to(monkeypatch, LIMIT_FOR_TWO_FRAGMENTS)

    response = send_question()

    assert response.status_code == 201, response.text
    (stored,) = world.assistant_messages()
    items = stored.sources["items"]
    assert chunk_ids(items) == [str(fragment.chunk_id) for fragment in fragments[:2]]
    assert source_numbers(items) == [1, 2]
    assert items == response.json()["sources"]


def test_cn3_prompt_and_sources_hold_the_same_fragments(
    send_question, world, monkeypatch
) -> None:
    fragments = world.found(count=5)
    world.limit_context_to(monkeypatch, LIMIT_FOR_TWO_FRAGMENTS)

    response = send_question()

    prompt = only_prompt(world)
    included = [fragment for fragment in fragments if fragment.content in prompt]
    assert chunk_ids(response.json()["sources"]) == [
        str(fragment.chunk_id) for fragment in included
    ]
    assert len(included) == 2


def test_cn3_response_message_carries_the_same_numbered_sources(
    send_question, world
) -> None:
    world.found(count=2)

    response = send_question()

    body = response.json()
    assert body["assistant_message"]["sources"]["items"] == body["sources"]


# --- CN4: nothing fits ---------------------------------------------------------


def test_cn4_first_fragment_over_the_limit_returns_409_rag_context_empty(
    send_question, world, monkeypatch
) -> None:
    world.found(count=3)
    world.limit_context_to(monkeypatch, LIMIT_BELOW_ONE_FRAGMENT)

    response = send_question()

    assert response.status_code == 409, response.text
    assert response.json()["error_code"] == "rag_context_empty"


def test_cn4_first_fragment_over_the_limit_does_not_call_the_llm(
    send_question, world, monkeypatch
) -> None:
    world.found(count=3)
    world.limit_context_to(monkeypatch, LIMIT_BELOW_ONE_FRAGMENT)

    send_question()

    assert world.llm.prompts == []


def test_cn4_first_fragment_over_the_limit_stores_no_assistant_message(
    send_question, world, monkeypatch
) -> None:
    world.found(count=3)
    world.limit_context_to(monkeypatch, LIMIT_BELOW_ONE_FRAGMENT)

    send_question()

    assert world.assistant_messages() == []

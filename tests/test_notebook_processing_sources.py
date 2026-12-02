"""Notebooks accept sources that are still processing (specs NP1-NP6).

The tests drive the real FastAPI app through `TestClient`. Only the boundaries
are replaced: chat and message persistence, the document repository, the
embedding provider, the vector store and the LLM provider.
"""

from collections import namedtuple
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
from src.models import DocumentStatus
from src.modules.dashboard import service as dashboard_service
from src.modules.documents import repository as documents_repository
from src.modules.rag_chat import repository as chat_repository
from src.modules.rag_chat import service as rag_service
from src.modules.rag_chat.llm_provider import FakeEmbeddingProvider, LlmResponse
from src.modules.rag_chat.vector_store import RagSearchResult

READY = DocumentStatus.READY
PROCESSING = DocumentStatus.PROCESSING
FAILED = DocumentStatus.FAILED

Route = namedtuple("Route", "method url success_status")

CREATE_ROUTES = [
    pytest.param(Route("POST", "/api/v1/notebooks", 201), id="notebook-create"),
    pytest.param(Route("POST", "/api/v1/rag/chats", 201), id="chat-create"),
]
CHANGE_SOURCES_ROUTES = [
    pytest.param(
        Route("POST", "/api/v1/notebooks/{chat_id}/sources", 200), id="notebook-add"
    ),
    pytest.param(
        Route("PATCH", "/api/v1/notebooks/{chat_id}", 200), id="notebook-patch"
    ),
    pytest.param(Route("PATCH", "/api/v1/rag/chats/{chat_id}", 200), id="chat-patch"),
]
ALL_SOURCE_ROUTES = [*CREATE_ROUTES, *CHANGE_SOURCES_ROUTES]

MESSAGE_ROUTES = ["/api/v1/rag/chats/{chat_id}/messages", "/api/v1/notebooks/{chat_id}/messages"]

GENERATE_ENDPOINTS = [
    "/api/v1/flashcards/generate",
    "/api/v1/quizzes/generate",
    "/api/v1/flashcards/quizzes/generate",
]


# --- In-memory world -------------------------------------------------------


class NotebookDb(FakeDb):
    async def rollback(self) -> None:
        pass

    async def refresh(self, instance) -> None:
        pass


class RecordingLlmProvider:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> LlmResponse:
        self.prompts.append(prompt)
        return LlmResponse(content="Answer [1].", tokens_used=7)


class SearchableDocumentsStore:
    """Answers each search with one fragment per requested document."""

    def __init__(self, world) -> None:
        self.world = world

    def search(self, *, organization_id, document_ids, query_embedding, top_k):
        self.world.searches.append(list(document_ids))
        return [
            RagSearchResult(
                chunk_id=uuid4(),
                document_id=document_id,
                page_number=1,
                content=f"Content of {document_id}",
                score=0.9,
            )
            for document_id in document_ids
        ]


class NotebookWorld:
    def __init__(self, owner) -> None:
        self.owner = owner
        self.documents: dict = {}
        self.chat = self.new_chat([])
        self.chats = {self.chat.id: self.chat}
        self.messages: list[SimpleNamespace] = []
        self.chunk_listings: list = []
        self.searches: list[list] = []
        self.llm = RecordingLlmProvider()

    def install(self, monkeypatch) -> None:
        for name in (
            "get_chat_session",
            "create_chat_session",
            "update_chat_session",
            "create_chat_message",
        ):
            monkeypatch.setattr(chat_repository, name, getattr(self, name))
        monkeypatch.setattr(chat_repository, "create_rag_query", self.ignore)
        monkeypatch.setattr(dashboard_service, "record_activity", self.ignore)
        for name in (
            "get_document_by_organization",
            "list_documents_by_ids",
            "list_document_chunks",
        ):
            monkeypatch.setattr(documents_repository, name, getattr(self, name))
        monkeypatch.setattr(rag_service, "get_embedding_provider", FakeEmbeddingProvider)
        monkeypatch.setattr(
            rag_service, "get_document_vector_store", lambda: SearchableDocumentsStore(self)
        )
        monkeypatch.setattr(rag_service, "get_llm_provider", lambda: self.llm)

    def add_document(self, status, *, organization_id=None):
        document = document_factory(
            organization_id=organization_id or self.owner.organization_id,
            title="Cell biology",
            status=status,
        )
        self.documents[document.id] = document
        return document

    def set_sources(self, *documents) -> None:
        self.chat.document_ids = [document.id for document in documents]

    def limit_documents_per_notebook_to(self, monkeypatch, limit: int) -> None:
        settings = rag_service.get_settings().model_copy(
            update={"rag_max_chat_documents": limit}
        )
        monkeypatch.setattr(rag_service, "get_settings", lambda: settings)

    def new_chat(self, document_ids, title="Notebook"):
        now = datetime.now(UTC)
        return SimpleNamespace(
            id=uuid4(),
            user_id=self.owner.id,
            organization_id=self.owner.organization_id,
            title=title,
            document_ids=list(document_ids),
            created_at=now,
            updated_at=now,
        )

    # Replaced repository functions

    async def get_chat_session(self, db, *, chat_session_id, organization_id=None):
        return self.chats.get(chat_session_id)

    async def create_chat_session(
        self, db, *, user_id, organization_id, title, document_ids=None
    ):
        chat = self.new_chat(document_ids or [], title=title)
        self.chats[chat.id] = chat
        return chat

    async def update_chat_session(
        self, db, *, chat_session, title=None, document_ids=None
    ):
        if title is not None:
            chat_session.title = title
        if document_ids is not None:
            chat_session.document_ids = document_ids
        return chat_session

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
        document = self.documents.get(document_id)
        if document is None or document.organization_id != organization_id:
            return None
        return document

    async def list_documents_by_ids(self, db, *, organization_id, document_ids):
        found = [
            await self.get_document_by_organization(
                db, document_id=document_id, organization_id=organization_id
            )
            for document_id in document_ids
        ]
        return [document for document in found if document is not None]

    async def list_document_chunks(self, db, *, document_id):
        self.chunk_listings.append(document_id)
        return [chunk_factory(document_id, vector_id="already-indexed")]

    async def ignore(self, *args, **kwargs) -> None:
        pass


# --- Fixtures --------------------------------------------------------------


@pytest.fixture
def owner():
    return user_factory()


@pytest.fixture
def world(monkeypatch, owner) -> NotebookWorld:
    world = NotebookWorld(owner)
    world.install(monkeypatch)
    return world


@pytest.fixture
def client(world, owner):
    app.dependency_overrides[get_db] = NotebookDb
    app.dependency_overrides[get_current_user] = lambda: owner
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(params=MESSAGE_ROUTES, ids=["chat", "notebook"])
def ask(request, client, world):
    """Sends a question through each of the two routes of the same service."""

    def send(question: str = "What do mitochondria do?"):
        url = request.param.format(chat_id=world.chat.id)
        return client.post(url, json={"content": question})

    return send


# --- Request and assertion helpers -----------------------------------------


def change_sources(client, world, route, documents_or_ids):
    ids = [getattr(item, "id", item) for item in documents_or_ids]
    body = {"title": "Notebook", "document_ids": [str(item) for item in ids]}
    url = route.url.format(chat_id=world.chat.id)
    return client.request(route.method, url, json=body)


def assert_error(response, *, status_code, error_code) -> None:
    assert response.status_code == status_code, response.text
    assert response.json()["error_code"] == error_code


def assert_stored_as_source(response, route, document) -> None:
    assert response.status_code == route.success_status, response.text
    assert response.json()["document_ids"] == [str(document.id)]


# --- NP1: create with a processing source ------------------------------------


@pytest.mark.parametrize("route", CREATE_ROUTES)
def test_np1_create_accepts_a_processing_document(client, world, route) -> None:
    processing = world.add_document(PROCESSING)

    response = change_sources(client, world, route, [processing])

    assert_stored_as_source(response, route, processing)


# --- NP2: add a processing source --------------------------------------------


@pytest.mark.parametrize("route", CHANGE_SOURCES_ROUTES)
def test_np2_adding_sources_accepts_a_processing_document(client, world, route) -> None:
    processing = world.add_document(PROCESSING)

    response = change_sources(client, world, route, [processing])

    assert_stored_as_source(response, route, processing)


# --- NP3: failed and unknown documents stay out ------------------------------


@pytest.mark.parametrize("route", ALL_SOURCE_ROUTES)
def test_np3_failed_document_returns_409_document_not_ready(
    client, world, route
) -> None:
    failed = world.add_document(FAILED)

    response = change_sources(client, world, route, [failed])

    assert_error(response, status_code=409, error_code="document_not_ready")
    assert world.chat.document_ids == []


@pytest.mark.parametrize("route", ALL_SOURCE_ROUTES)
def test_np3_failed_document_next_to_a_processing_one_is_still_refused(
    client, world, route
) -> None:
    processing, failed = world.add_document(PROCESSING), world.add_document(FAILED)

    response = change_sources(client, world, route, [processing, failed])

    assert_error(response, status_code=409, error_code="document_not_ready")


@pytest.mark.parametrize("route", ALL_SOURCE_ROUTES)
def test_np3_unknown_document_returns_404_document_not_found(
    client, world, route
) -> None:
    response = change_sources(client, world, route, [uuid4()])

    assert_error(response, status_code=404, error_code="document_not_found")


@pytest.mark.parametrize("route", ALL_SOURCE_ROUTES)
def test_np3_document_of_another_organization_returns_404_document_not_found(
    client, world, route
) -> None:
    foreign = world.add_document(READY, organization_id=uuid4())

    response = change_sources(client, world, route, [foreign])

    assert_error(response, status_code=404, error_code="document_not_found")


@pytest.mark.parametrize("route", ALL_SOURCE_ROUTES)
def test_np3_document_limit_keeps_its_error(client, world, monkeypatch, route) -> None:
    documents = [world.add_document(READY), world.add_document(PROCESSING)]
    world.limit_documents_per_notebook_to(monkeypatch, 1)

    response = change_sources(client, world, route, documents)

    assert_error(response, status_code=422, error_code="document_limit_exceeded")


# --- NP4: answers use the ready sources only -----------------------------------


def test_np4_only_ready_sources_are_indexed_and_searched(ask, world) -> None:
    ready, processing, failed = (
        world.add_document(READY),
        world.add_document(PROCESSING),
        world.add_document(FAILED),
    )
    world.set_sources(ready, processing, failed)

    response = ask()

    assert response.status_code == 201, response.text
    assert world.searches == [[ready.id]]
    assert world.chunk_listings == [ready.id]


def test_np4_sources_of_the_answer_are_the_ready_ones(ask, world) -> None:
    ready, processing = world.add_document(READY), world.add_document(PROCESSING)
    world.set_sources(processing, ready)

    response = ask()

    assert response.status_code == 201, response.text
    returned = [source["document_id"] for source in response.json()["sources"]]
    assert returned == [str(ready.id)]


# --- NP5: no ready source -------------------------------------------------------


def only_processing(world):
    return [world.add_document(PROCESSING)]


def only_failed(world):
    return [world.add_document(FAILED)]


def processing_and_failed(world):
    return [world.add_document(PROCESSING), world.add_document(FAILED)]


def no_sources(world):
    return []


WITHOUT_A_READY_SOURCE = [
    pytest.param(only_processing, id="only-processing"),
    pytest.param(only_failed, id="only-failed"),
    pytest.param(processing_and_failed, id="processing-and-failed"),
    pytest.param(no_sources, id="empty-notebook"),
]


@pytest.mark.parametrize("make_sources", WITHOUT_A_READY_SOURCE)
def test_np5_without_a_ready_source_returns_409_rag_context_empty(
    ask, world, make_sources
) -> None:
    world.set_sources(*make_sources(world))

    response = ask()

    assert_error(response, status_code=409, error_code="rag_context_empty")


@pytest.mark.parametrize("make_sources", WITHOUT_A_READY_SOURCE)
def test_np5_without_a_ready_source_the_llm_is_not_called(
    ask, world, make_sources
) -> None:
    world.set_sources(*make_sources(world))

    ask()

    assert world.llm.prompts == []


# --- NP6: generation still needs ready documents --------------------------------


@pytest.mark.parametrize("endpoint", GENERATE_ENDPOINTS)
def test_np6_generation_with_a_processing_document_still_returns_409(
    client, world, endpoint
) -> None:
    processing = world.add_document(PROCESSING)
    world.set_sources(processing)

    response = client.post(
        endpoint,
        json={
            "document_ids": [str(processing.id)],
            "notebook_id": str(world.chat.id),
        },
    )

    assert_error(response, status_code=409, error_code="document_not_ready")
    assert world.llm.prompts == []

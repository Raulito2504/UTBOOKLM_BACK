"""Notebook-scoped generation of flashcards and quizzes (specs NG1-NG8).

The tests drive the real FastAPI app through `TestClient`. Only the persistence
boundary (repository functions) and the LLM provider are replaced, by the
in-memory `StudyWorld`, so routing, aliases, query parameters and the service
rules are the ones under test.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from indexing_support import chunk_factory, document_factory
from rooms_support import FakeDb, user_factory

from src.api.v1.dependencies import get_current_user
from src.core.database import get_db
from src.main import app
from src.models import DocumentStatus, Exam, FlashcardDeck
from src.modules.dashboard import service as dashboard_service
from src.modules.documents import repository as documents_repository
from src.modules.flashcards import repository as flashcards_repository
from src.modules.flashcards import service as flashcards_service
from src.modules.rag_chat import repository as chat_repository
from src.modules.rag_chat.llm_provider import FakeLlmProvider

FLASHCARDS = "/api/v1/flashcards/generate"
QUIZZES = "/api/v1/quizzes/generate"
QUIZZES_ALIAS = "/api/v1/flashcards/quizzes/generate"

GENERATE_ENDPOINTS = [
    pytest.param(FLASHCARDS, "decks", id="flashcards"),
    pytest.param(QUIZZES, "exams", id="quizzes"),
    pytest.param(QUIZZES_ALIAS, "exams", id="quizzes-alias"),
]

LIST_ENDPOINTS = [
    pytest.param("/api/v1/flashcards/decks", "decks", id="decks"),
    pytest.param("/api/v1/flashcard-decks", "decks", id="decks-alias"),
    pytest.param("/api/v1/quizzes", "exams", id="quizzes"),
    pytest.param("/api/v1/flashcards/quizzes", "exams", id="quizzes-alias"),
]


# --- In-memory world -------------------------------------------------------


class StudyDb(FakeDb):
    async def rollback(self) -> None:
        pass

    async def refresh(self, instance) -> None:
        pass


class RecordingLlmProvider(FakeLlmProvider):
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def complete(self, prompt: str, *, response_schema: dict | None = None):
        self.prompts.append(prompt)
        return super().complete(prompt, response_schema=response_schema)


class StudyWorld:
    """Notebooks, documents, decks and exams behind the repository functions."""

    def __init__(self) -> None:
        self.notebooks: dict[UUID, SimpleNamespace] = {}
        self.documents: dict[UUID, SimpleNamespace] = {}
        self.decks: list[SimpleNamespace] = []
        self.exams: list[SimpleNamespace] = []
        self.llm = RecordingLlmProvider()

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(chat_repository, "get_chat_session", self.get_chat_session)
        for name in ("get_document_by_organization", "list_document_chunks"):
            monkeypatch.setattr(documents_repository, name, getattr(self, name))
        for name in (
            "create_deck",
            "create_flashcard",
            "update_deck_card_count",
            "list_decks_by_user",
            "create_exam",
            "create_exam_question",
            "list_exams_by_user",
        ):
            monkeypatch.setattr(flashcards_repository, name, getattr(self, name))
        monkeypatch.setattr(dashboard_service, "record_activity", self.record_activity)
        monkeypatch.setattr(flashcards_service, "get_llm_provider", lambda: self.llm)

    def add_document(self, owner, *, status=DocumentStatus.READY):
        document = document_factory(
            organization_id=owner.organization_id,
            title="Cell biology",
            status=status,
        )
        self.documents[document.id] = document
        return document

    def add_notebook(self, owner, *documents):
        notebook = SimpleNamespace(
            id=uuid4(),
            user_id=owner.id,
            organization_id=owner.organization_id,
            document_ids=[document.id for document in documents],
        )
        self.notebooks[notebook.id] = notebook
        return notebook

    def add_study_item(self, kind, owner, *, notebook_id, age_minutes=0):
        """A stored deck (kind 'decks') or exam (kind 'exams') of `owner`."""
        item = study_item(owner, notebook_id, age_minutes)
        getattr(self, kind).append(item)
        return item

    # Replaced repository functions

    async def get_chat_session(self, db, *, chat_session_id, organization_id=None):
        notebook = self.notebooks.get(chat_session_id)
        if notebook is None or notebook.organization_id != organization_id:
            return None
        return notebook

    async def get_document_by_organization(self, db, *, document_id, organization_id):
        document = self.documents.get(document_id)
        if document is None or document.organization_id != organization_id:
            return None
        return document

    async def list_document_chunks(self, db, *, document_id):
        return [chunk_factory(document_id, content="Mitochondria make energy.")]

    async def create_deck(self, db, *, user_id, name, document_id, document_ids, notebook_id):
        deck = study_item(SimpleNamespace(id=user_id), notebook_id, name=name)
        deck.document_id, deck.document_ids = document_id, document_ids
        self.decks.append(deck)
        return deck

    async def create_flashcard(self, db, **fields) -> None:
        pass

    async def update_deck_card_count(self, db, *, deck, card_count):
        deck.card_count = card_count
        return deck

    async def create_exam(self, db, *, user_id, title, document_id, document_ids, notebook_id):
        exam = study_item(SimpleNamespace(id=user_id), notebook_id, title=title)
        exam.document_id, exam.document_ids = document_id, document_ids
        self.exams.append(exam)
        return exam

    async def create_exam_question(self, db, **fields) -> None:
        pass

    async def list_decks_by_user(self, db, *, user_id, limit=20, offset=0, notebook_id=None):
        return newest_page(self.decks, user_id, notebook_id, limit, offset)

    async def list_exams_by_user(self, db, *, user_id, limit=20, offset=0, notebook_id=None):
        return newest_page(self.exams, user_id, notebook_id, limit, offset)

    async def record_activity(self, db, **fields) -> None:
        pass


def study_item(owner, notebook_id, age_minutes=0, **overrides):
    """A record shaped for both the deck and the exam response models."""
    data = {
        "id": uuid4(),
        "user_id": owner.id,
        "notebook_id": notebook_id,
        "name": "Deck",
        "title": "Exam",
        "document_id": None,
        "document_ids": [],
        "card_count": 1,
        "created_at": datetime.now(UTC) - timedelta(minutes=age_minutes),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def newest_page(items, user_id, notebook_id, limit, offset):
    owned = [item for item in items if item.user_id == user_id]
    if notebook_id is not None:
        owned = [item for item in owned if item.notebook_id == notebook_id]
    newest_first = sorted(owned, key=lambda item: item.created_at, reverse=True)
    return newest_first[offset : offset + limit]


# --- Fixtures --------------------------------------------------------------


@pytest.fixture
def world(monkeypatch) -> StudyWorld:
    world = StudyWorld()
    world.install(monkeypatch)
    return world


@pytest.fixture
def owner():
    return user_factory()


@pytest.fixture
def colleague(owner):
    return user_factory(organization_id=owner.organization_id)


@pytest.fixture
def outsider():
    return user_factory()


@pytest.fixture
def client(world, owner):
    app.dependency_overrides[get_db] = StudyDb
    app.dependency_overrides[get_current_user] = lambda: owner
    yield TestClient(app)
    app.dependency_overrides.clear()


# --- Foreign notebook scenarios (NG2) --------------------------------------
# Every scenario lists `document` among the notebook's sources, so the only
# reason to refuse the request is the notebook itself.


def unknown_notebook(world, document, *, colleague, outsider):
    return uuid4()


def colleague_notebook(world, document, *, colleague, outsider):
    return world.add_notebook(colleague, document).id


def other_organization_notebook(world, document, *, colleague, outsider):
    return world.add_notebook(outsider, document).id


FOREIGN_NOTEBOOKS = [
    pytest.param(unknown_notebook, id="unknown"),
    pytest.param(colleague_notebook, id="same-org-other-user"),
    pytest.param(other_organization_notebook, id="other-org"),
]


# --- Request and assertion helpers -----------------------------------------


def generate(client, endpoint, document_ids, notebook_id=None):
    body = {"document_ids": [str(document_id) for document_id in document_ids]}
    if notebook_id is not None:
        body["notebook_id"] = str(notebook_id)
    return client.post(endpoint, json=body)


def assert_error(response, *, status_code, error_code) -> None:
    assert response.status_code == status_code, response.text
    assert response.json()["error_code"] == error_code


def assert_nothing_generated(world) -> None:
    assert world.decks == []
    assert world.exams == []
    assert world.llm.prompts == []


def ids_of(response) -> list[str]:
    return [item["id"] for item in response.json()]


# --- NG1 / NG5: own notebook -----------------------------------------------


@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng1_ng5_own_notebook_with_all_sources_returns_201_with_notebook_id(
    client, world, owner, endpoint, stored
) -> None:
    first, second = world.add_document(owner), world.add_document(owner)
    notebook = world.add_notebook(owner, first, second)

    response = generate(client, endpoint, [first.id, second.id], notebook.id)

    assert response.status_code == 201, response.text
    assert response.json()["notebook_id"] == str(notebook.id)
    assert [item.notebook_id for item in getattr(world, stored)] == [notebook.id]


@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng1_ng5_own_notebook_accepts_a_subset_of_its_sources(
    client, world, owner, endpoint, stored
) -> None:
    chosen, other = world.add_document(owner), world.add_document(owner)
    notebook = world.add_notebook(owner, chosen, other)

    response = generate(client, endpoint, [chosen.id], notebook.id)

    assert response.status_code == 201, response.text
    assert response.json()["notebook_id"] == str(notebook.id)


# --- NG2 / NG5: foreign or unknown notebook --------------------------------


@pytest.mark.parametrize("make_notebook_id", FOREIGN_NOTEBOOKS)
@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng2_ng5_foreign_notebook_returns_404_and_generates_nothing(
    client, world, owner, colleague, outsider, endpoint, stored, make_notebook_id
) -> None:
    document = world.add_document(owner)
    notebook_id = make_notebook_id(
        world, document, colleague=colleague, outsider=outsider
    )

    response = generate(client, endpoint, [document.id], notebook_id)

    assert_error(response, status_code=404, error_code="notebook_not_found")
    assert_nothing_generated(world)


# --- NG3 / NG5: document outside the notebook ------------------------------


@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng3_ng5_document_outside_the_notebook_returns_422_and_generates_nothing(
    client, world, owner, endpoint, stored
) -> None:
    source, outside = world.add_document(owner), world.add_document(owner)
    notebook = world.add_notebook(owner, source)

    response = generate(client, endpoint, [source.id, outside.id], notebook.id)

    assert_error(response, status_code=422, error_code="document_not_in_notebook")
    assert_nothing_generated(world)


# --- NG4 / NG5: check order ------------------------------------------------


@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng4_notebook_is_checked_before_document_membership(
    client, world, owner, colleague, endpoint, stored
) -> None:
    document = world.add_document(owner)
    foreign = world.add_notebook(colleague)  # document is not among its sources

    response = generate(client, endpoint, [document.id], foreign.id)

    assert_error(response, status_code=404, error_code="notebook_not_found")


@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng4_membership_is_checked_before_document_existence(
    client, world, owner, endpoint, stored
) -> None:
    notebook = world.add_notebook(owner)
    missing_document_id = uuid4()

    response = generate(client, endpoint, [missing_document_id], notebook.id)

    assert_error(response, status_code=422, error_code="document_not_in_notebook")


@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng4_source_that_no_longer_exists_returns_404_document_not_found(
    client, world, owner, endpoint, stored
) -> None:
    deleted = world.add_document(owner)
    notebook = world.add_notebook(owner, deleted)
    del world.documents[deleted.id]

    response = generate(client, endpoint, [deleted.id], notebook.id)

    assert_error(response, status_code=404, error_code="document_not_found")


@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng4_source_that_is_not_ready_returns_409_document_not_ready(
    client, world, owner, endpoint, stored
) -> None:
    processing = world.add_document(owner, status=DocumentStatus.PROCESSING)
    notebook = world.add_notebook(owner, processing)

    response = generate(client, endpoint, [processing.id], notebook.id)

    assert_error(response, status_code=409, error_code="document_not_ready")
    assert_nothing_generated(world)


# --- NG6: no notebook_id ---------------------------------------------------


@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng6_without_notebook_id_generation_behaves_as_before(
    client, world, owner, endpoint, stored
) -> None:
    document = world.add_document(owner)

    response = generate(client, endpoint, [document.id])

    assert response.status_code == 201, response.text
    assert response.json()["notebook_id"] is None
    assert len(getattr(world, stored)) == 1


@pytest.mark.parametrize(("endpoint", "stored"), GENERATE_ENDPOINTS)
def test_ng6_without_notebook_id_unknown_document_still_returns_404(
    client, world, endpoint, stored
) -> None:
    response = generate(client, endpoint, [uuid4()])

    assert_error(response, status_code=404, error_code="document_not_found")


# --- NG7 / NG8: list filtered by notebook ----------------------------------


@pytest.mark.parametrize(("endpoint", "stored"), LIST_ENDPOINTS)
def test_ng7_ng8_notebook_filter_returns_only_that_notebooks_items_newest_first(
    client, world, owner, colleague, endpoint, stored
) -> None:
    notebook, other_notebook = uuid4(), uuid4()
    older = world.add_study_item(stored, owner, notebook_id=notebook, age_minutes=30)
    newer = world.add_study_item(stored, owner, notebook_id=notebook, age_minutes=5)
    world.add_study_item(stored, owner, notebook_id=other_notebook)
    world.add_study_item(stored, owner, notebook_id=None)
    world.add_study_item(stored, colleague, notebook_id=notebook)

    response = client.get(endpoint, params={"notebook_id": str(notebook)})

    assert response.status_code == 200, response.text
    assert ids_of(response) == [str(newer.id), str(older.id)]


@pytest.mark.parametrize(("endpoint", "stored"), LIST_ENDPOINTS)
def test_ng7_ng8_notebook_filter_keeps_limit_and_offset(
    client, world, owner, endpoint, stored
) -> None:
    notebook = uuid4()
    world.add_study_item(stored, owner, notebook_id=notebook, age_minutes=30)
    middle = world.add_study_item(stored, owner, notebook_id=notebook, age_minutes=20)
    world.add_study_item(stored, owner, notebook_id=notebook, age_minutes=10)
    world.add_study_item(stored, owner, notebook_id=None, age_minutes=25)
    world.add_study_item(stored, owner, notebook_id=uuid4(), age_minutes=15)

    response = client.get(
        endpoint, params={"notebook_id": str(notebook), "limit": 1, "offset": 1}
    )

    assert response.status_code == 200, response.text
    assert ids_of(response) == [str(middle.id)]


@pytest.mark.parametrize(("endpoint", "stored"), LIST_ENDPOINTS)
def test_ng7_ng8_notebook_of_another_user_lists_nothing(
    client, world, owner, colleague, endpoint, stored
) -> None:
    colleague_notebook = world.add_notebook(colleague)
    world.add_study_item(stored, colleague, notebook_id=colleague_notebook.id)
    world.add_study_item(stored, owner, notebook_id=None)

    response = client.get(
        endpoint, params={"notebook_id": str(colleague_notebook.id)}
    )

    assert response.status_code == 200, response.text
    assert response.json() == []


@pytest.mark.parametrize(("endpoint", "stored"), LIST_ENDPOINTS)
def test_ng7_ng8_without_the_parameter_lists_everything_newest_first(
    client, world, owner, colleague, endpoint, stored
) -> None:
    oldest = world.add_study_item(stored, owner, notebook_id=uuid4(), age_minutes=30)
    middle = world.add_study_item(stored, owner, notebook_id=None, age_minutes=20)
    newest = world.add_study_item(stored, owner, notebook_id=uuid4(), age_minutes=10)
    world.add_study_item(stored, colleague, notebook_id=None)

    response = client.get(endpoint)

    assert ids_of(response) == [str(newest.id), str(middle.id), str(oldest.id)]


# --- NG7 / NG8: the repository adds the filter to the query ----------------


class RecordingDb:
    """Keeps the statement the repository executes and returns no rows."""

    def __init__(self) -> None:
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=list))


REPOSITORY_LISTS = [
    pytest.param(flashcards_repository.list_decks_by_user, FlashcardDeck, id="decks"),
    pytest.param(flashcards_repository.list_exams_by_user, Exam, id="exams"),
]


@pytest.mark.parametrize(("list_by_user", "model"), REPOSITORY_LISTS)
def test_ng7_ng8_repository_filters_by_notebook_when_given(list_by_user, model) -> None:
    db, user_id, notebook_id = RecordingDb(), uuid4(), uuid4()

    asyncio.run(list_by_user(db, user_id=user_id, notebook_id=notebook_id))

    query = db.statements[0]
    assert notebook_id in query.compile().params.values()
    assert user_id in query.compile().params.values()
    assert f"{model.__tablename__}.notebook_id" in str(query.whereclause)


@pytest.mark.parametrize(("list_by_user", "model"), REPOSITORY_LISTS)
def test_ng7_ng8_repository_does_not_filter_by_notebook_when_absent(
    list_by_user, model
) -> None:
    db = RecordingDb()

    asyncio.run(list_by_user(db, user_id=uuid4()))

    assert "notebook_id" not in str(db.statements[0].whereclause)

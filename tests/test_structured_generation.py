"""Reliable generation of flashcards and quizzes (specs SG1-SG4).

Gemini used to answer in free text: invalid JSON, empty answers or prose in
true/false questions threw away the whole deck or exam. The tests drive the
real app through the in-memory `StudyWorld` and script what the model returns.
"""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from rooms_support import user_factory
from test_notebook_scoped_generation import (
    FLASHCARDS,
    QUIZZES,
    StudyDb,
    StudyWorld,
    generate,
)

from src.api.v1.dependencies import get_current_user
from src.core.database import get_db
from src.main import app
from src.modules.flashcards import repository as flashcards_repository
from src.modules.flashcards.service import (
    FLASHCARDS_RESPONSE_SCHEMA,
    quiz_response_schema,
)
from src.modules.rag_chat.llm_provider import LlmResponse


class ScriptedLlm:
    """Returns `content` and records every prompt and schema it was asked for."""

    def __init__(self, content: dict) -> None:
        self.content = json.dumps(content)
        self.prompts: list[str] = []
        self.schemas: list[dict | None] = []

    def complete(self, prompt: str, *, response_schema: dict | None = None) -> LlmResponse:
        self.prompts.append(prompt)
        self.schemas.append(response_schema)
        return LlmResponse(content=self.content)


def card(question: str, answer: str) -> dict:
    return {"question": question, "answer": answer, "difficulty": "medium"}


def true_false(answer: str) -> dict:
    return {"question_type": "true_false", "prompt": "Strategy encapsula algoritmos.", "correct_answer": answer}


def script(world, monkeypatch, content: dict) -> ScriptedLlm:
    """Makes the model answer `content` and keeps the stored quiz questions in `world.questions`."""
    world.llm = ScriptedLlm(content)
    world.questions = []

    async def create_exam_question(db, **fields) -> None:
        world.questions.append(SimpleNamespace(**fields))

    monkeypatch.setattr(flashcards_repository, "create_exam_question", create_exam_question)
    return world.llm


def generate_quiz(client, document_id, question_types):
    return client.post(
        QUIZZES,
        json={"document_ids": [str(document_id)], "question_count": 2, "question_types": question_types},
    )


@pytest.fixture
def world(monkeypatch) -> StudyWorld:
    world = StudyWorld()
    world.install(monkeypatch)
    return world


@pytest.fixture
def owner():
    return user_factory()


@pytest.fixture
def client(world, owner):
    app.dependency_overrides[get_db] = StudyDb
    app.dependency_overrides[get_current_user] = lambda: owner
    yield TestClient(app)
    app.dependency_overrides.clear()


# --- SG1: the model is asked for JSON with a schema -------------------------


def test_sg1_flashcards_ask_the_model_for_the_flashcards_schema(client, world, owner, monkeypatch) -> None:
    llm = script(world, monkeypatch, {"flashcards": [card("¿Qué es Strategy?", "Una familia de algoritmos.")]})
    document = world.add_document(owner)

    response = generate(client, FLASHCARDS, [document.id])

    assert response.status_code == 201, response.text
    assert llm.schemas == [FLASHCARDS_RESPONSE_SCHEMA]


def test_sg1_quizzes_ask_for_a_schema_limited_to_the_requested_types(client, world, owner, monkeypatch) -> None:
    llm = script(world, monkeypatch, {"questions": [true_false("true")]})
    document = world.add_document(owner)

    response = generate_quiz(client, document.id, ["true_false", "open"])

    assert response.status_code == 201, response.text
    assert llm.schemas == [quiz_response_schema(["true_false", "open"])]
    question_type = llm.schemas[0]["properties"]["questions"]["items"]["properties"]["question_type"]
    assert question_type["enum"] == ["true_false", "open"]


def test_sg1_schemas_avoid_references_gemini_does_not_resolve() -> None:
    for schema in (FLASHCARDS_RESPONSE_SCHEMA, quiz_response_schema(["multiple_choice"])):
        assert "$ref" not in json.dumps(schema)
        assert "$defs" not in json.dumps(schema)


# --- SG2: the quiz prompt shows every requested type -----------------------


def test_sg2_quiz_prompt_says_true_false_answers_are_true_or_false(client, world, owner, monkeypatch) -> None:
    llm = script(world, monkeypatch, {"questions": [true_false("true")]})
    document = world.add_document(owner)

    generate_quiz(client, document.id, ["multiple_choice", "true_false", "open"])

    assert '"question_type":"true_false"' in llm.prompts[0]
    assert '"correct_answer":"true"' in llm.prompts[0]
    assert '"question_type":"open"' in llm.prompts[0]


# --- SG3: Spanish true/false answers are understood -------------------------


@pytest.mark.parametrize(("given", "stored"), [("Verdadero", "true"), ("falso", "false"), ("TRUE", "true")])
def test_sg3_true_false_answer_in_spanish_or_any_case_is_normalized(
    client, world, owner, monkeypatch, given, stored
) -> None:
    script(world, monkeypatch, {"questions": [true_false(given)]})
    document = world.add_document(owner)

    response = generate_quiz(client, document.id, ["true_false"])

    assert response.status_code == 201, response.text
    assert [question.correct_answer for question in world.questions] == [stored]


# --- SG4: one broken item no longer discards the rest -----------------------


def test_sg4_a_card_without_answer_is_dropped_and_the_deck_keeps_the_rest(client, world, owner, monkeypatch) -> None:
    script(world, monkeypatch, {"flashcards": [card("¿Uno?", "Sí."), card("¿Dos?", ""), {"question": "¿Tres?"}]})
    document = world.add_document(owner)

    response = generate(client, FLASHCARDS, [document.id])

    assert response.status_code == 201, response.text
    assert response.json()["card_count"] == 1


def test_sg4_an_invalid_question_is_dropped_and_the_quiz_keeps_the_rest(client, world, owner, monkeypatch) -> None:
    script(world, monkeypatch, {"questions": [true_false("true"), true_false("tal vez")]})
    document = world.add_document(owner)

    response = generate_quiz(client, document.id, ["true_false"])

    assert response.status_code == 201, response.text
    assert [question.correct_answer for question in world.questions] == ["true"]


def test_sg4_when_no_item_is_valid_generation_still_fails_with_422(client, world, owner, monkeypatch) -> None:
    script(world, monkeypatch, {"flashcards": [card("¿Uno?", ""), card("¿Dos?", "")]})
    document = world.add_document(owner)

    response = generate(client, FLASHCARDS, [document.id])

    assert response.status_code == 422, response.text
    assert response.json()["error_code"] == "generated_payload_invalid"
    assert world.decks == []

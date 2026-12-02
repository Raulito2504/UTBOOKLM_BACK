import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import get_settings
from src.models import (
    ChatMessage,
    ChatSession,
    Document,
    DocumentStatus,
    MessageRole,
    User,
)
from src.modules.dashboard import service as dashboard_service
from src.modules.documents import repository as documents_repository
from src.modules.rag_chat import repository
from src.modules.rag_chat.llm_provider import (
    LlmResponse,
    ProviderConfigurationError,
    ProviderRequestError,
    get_embedding_provider,
    get_llm_provider,
)
from src.modules.rag_chat.schemas import RagSourceResponse
from src.modules.rag_chat.vector_store import (
    RagSearchResult,
    VectorStoreUnavailableError,
    get_document_vector_store,
)


class ChatNotFoundError(Exception):
    pass


class DocumentNotFoundError(Exception):
    pass


class DocumentNotReadyError(Exception):
    pass


class DocumentLimitExceededError(Exception):
    pass


class RagDependencyError(Exception):
    pass


class RagContextEmptyError(Exception):
    pass


async def create_chat(
    db: AsyncSession,
    *,
    current_user: User,
    title: str,
    document_ids: list[uuid.UUID],
) -> ChatSession:
    await _validate_documents(
        db,
        current_user=current_user,
        document_ids=document_ids,
    )
    chat = await repository.create_chat_session(
        db,
        user_id=current_user.id,
        organization_id=current_user.organization_id,
        title=title,
        document_ids=document_ids,
    )
    await dashboard_service.record_activity(
        db,
        current_user=current_user,
        activity_type="chat_created",
        metadata_json={
            "chat_id": str(chat.id),
            "document_ids": [str(document_id) for document_id in document_ids],
        },
    )
    return chat


async def list_chats(
    db: AsyncSession,
    *,
    current_user: User,
    limit: int = 20,
    offset: int = 0,
) -> list[ChatSession]:
    return await repository.list_chat_sessions(
        db,
        organization_id=current_user.organization_id,
        user_id=current_user.id,
        limit=limit,
        offset=offset,
    )


async def get_chat(
    db: AsyncSession,
    *,
    current_user: User,
    chat_id: uuid.UUID,
) -> ChatSession:
    chat = await repository.get_chat_session(
        db,
        chat_session_id=chat_id,
        organization_id=current_user.organization_id,
    )
    if chat is None or chat.user_id != current_user.id:
        raise ChatNotFoundError
    return chat


async def update_chat(
    db: AsyncSession,
    *,
    current_user: User,
    chat_id: uuid.UUID,
    title: str | None = None,
    document_ids: list[uuid.UUID] | None = None,
) -> ChatSession:
    chat = await get_chat(db, current_user=current_user, chat_id=chat_id)
    if document_ids is not None:
        await _validate_documents(
            db,
            current_user=current_user,
            document_ids=document_ids,
        )
    return await repository.update_chat_session(
        db,
        chat_session=chat,
        title=title,
        document_ids=document_ids,
    )


async def delete_chat(
    db: AsyncSession,
    *,
    current_user: User,
    chat_id: uuid.UUID,
) -> None:
    chat = await get_chat(db, current_user=current_user, chat_id=chat_id)
    await repository.delete_chat_session(db, chat_session=chat)


async def list_messages(
    db: AsyncSession,
    *,
    current_user: User,
    chat_id: uuid.UUID,
) -> list[ChatMessage]:
    chat = await get_chat(db, current_user=current_user, chat_id=chat_id)
    return await repository.list_chat_messages(db, chat_session_id=chat.id)


async def list_chat_sources(
    db: AsyncSession,
    *,
    current_user: User,
    chat_id: uuid.UUID,
) -> list[Document]:
    chat = await get_chat(db, current_user=current_user, chat_id=chat_id)
    return await documents_repository.list_documents_by_ids(
        db,
        organization_id=current_user.organization_id,
        document_ids=chat.document_ids or [],
    )


async def remove_chat_source(
    db: AsyncSession,
    *,
    current_user: User,
    chat_id: uuid.UUID,
    document_id: uuid.UUID,
) -> ChatSession:
    chat = await get_chat(db, current_user=current_user, chat_id=chat_id)
    document_ids = [
        current_document_id
        for current_document_id in chat.document_ids or []
        if current_document_id != document_id
    ]
    return await repository.update_chat_session(
        db,
        chat_session=chat,
        document_ids=document_ids,
    )


async def index_document(
    db: AsyncSession,
    *,
    current_user: User,
    document_id: uuid.UUID,
) -> int:
    document = await _get_ready_document(
        db,
        current_user=current_user,
        document_id=document_id,
    )
    chunks = await documents_repository.list_document_chunks(
        db,
        document_id=document.id,
    )
    chunks_to_index = [chunk for chunk in chunks if not chunk.vector_id]
    if not chunks_to_index:
        return 0

    try:
        embeddings = get_embedding_provider().embed_documents(
            [chunk.content for chunk in chunks_to_index],
        )
        vector_ids = get_document_vector_store().index_chunks(
            organization_id=current_user.organization_id,
            chunks=chunks_to_index,
            embeddings=embeddings,
        )
    except (
        ProviderConfigurationError,
        ProviderRequestError,
        VectorStoreUnavailableError,
    ) as exc:
        raise RagDependencyError(str(exc)) from exc

    for chunk, vector_id in zip(chunks_to_index, vector_ids, strict=True):
        await documents_repository.update_document_chunk_vector_id(
            db,
            chunk=chunk,
            vector_id=vector_id,
        )
    return len(chunks_to_index)


async def create_user_message_and_answer(
    db: AsyncSession,
    *,
    current_user: User,
    chat_id: uuid.UUID,
    question: str,
) -> tuple[ChatMessage, ChatMessage, list[RagSourceResponse]]:
    settings = get_settings()
    if len(question) > settings.rag_max_question_chars:
        question = question[: settings.rag_max_question_chars]

    chat = await get_chat(db, current_user=current_user, chat_id=chat_id)
    source_ids = await _ready_source_ids(
        db,
        current_user=current_user,
        document_ids=chat.document_ids or [],
    )
    if not source_ids:
        raise RagContextEmptyError

    await _ensure_chat_documents_indexed(
        db,
        current_user=current_user,
        document_ids=source_ids,
    )

    user_message = await repository.create_chat_message(
        db,
        chat_session_id=chat.id,
        role=MessageRole.USER,
        content=question,
    )
    search_results = _search_context(
        organization_id=current_user.organization_id,
        document_ids=source_ids,
        question=question,
    )
    fragments = _select_fragments_that_fit(search_results)
    if not fragments:
        raise RagContextEmptyError

    prompt = _build_prompt(question=question, fragments=fragments)
    try:
        llm_response = get_llm_provider().complete(prompt)
    except (ProviderConfigurationError, ProviderRequestError) as exc:
        raise RagDependencyError(str(exc)) from exc

    source_responses = [
        _source_response(result, number=number)
        for number, result in enumerate(fragments, start=1)
    ]
    sources_payload = {
        "items": [source.model_dump(mode="json") for source in source_responses],
    }
    assistant_message = await repository.create_chat_message(
        db,
        chat_session_id=chat.id,
        role=MessageRole.ASSISTANT,
        content=llm_response.content,
        sources=sources_payload,
        tokens_used=llm_response.tokens_used,
    )
    await repository.create_rag_query(
        db,
        user_id=current_user.id,
        organization_id=current_user.organization_id,
        question=question,
        document_id=chat.document_ids[0] if chat.document_ids else None,
        answer=llm_response.content,
        sources=sources_payload,
        tokens_used=llm_response.tokens_used,
    )
    await dashboard_service.record_activity(
        db,
        current_user=current_user,
        activity_type="rag_message_sent",
        metadata_json={
            "chat_id": str(chat.id),
            "user_message_id": str(user_message.id),
            "assistant_message_id": str(assistant_message.id),
            "source_count": len(source_responses),
            "tokens_used": llm_response.tokens_used,
        },
    )
    return user_message, assistant_message, source_responses


def build_answer(question: str, context: list[str]) -> LlmResponse:
    prompt = "\n".join([*context, question])
    return get_llm_provider().complete(prompt)


async def _validate_documents(
    db: AsyncSession,
    *,
    current_user: User,
    document_ids: list[uuid.UUID],
) -> list[Document]:
    settings = get_settings()
    if len(document_ids) > settings.rag_max_chat_documents:
        raise DocumentLimitExceededError

    documents: list[Document] = []
    for document_id in document_ids:
        document = await _get_attachable_document(
            db,
            current_user=current_user,
            document_id=document_id,
        )
        documents.append(document)
    return documents


async def _get_ready_document(
    db: AsyncSession,
    *,
    current_user: User,
    document_id: uuid.UUID,
) -> Document:
    return await _get_document_in_status(
        db,
        current_user=current_user,
        document_id=document_id,
        accepted_statuses={DocumentStatus.READY},
    )


async def _get_attachable_document(
    db: AsyncSession,
    *,
    current_user: User,
    document_id: uuid.UUID,
) -> Document:
    # A processing document may join a notebook: it only answers once ready.
    return await _get_document_in_status(
        db,
        current_user=current_user,
        document_id=document_id,
        accepted_statuses={DocumentStatus.READY, DocumentStatus.PROCESSING},
    )


async def _get_document_in_status(
    db: AsyncSession,
    *,
    current_user: User,
    document_id: uuid.UUID,
    accepted_statuses: set[DocumentStatus],
) -> Document:
    document = await documents_repository.get_document_by_organization(
        db,
        document_id=document_id,
        organization_id=current_user.organization_id,
    )
    if document is None:
        raise DocumentNotFoundError
    if document.status not in accepted_statuses:
        raise DocumentNotReadyError
    return document


async def _ready_source_ids(
    db: AsyncSession,
    *,
    current_user: User,
    document_ids: list[uuid.UUID],
) -> list[uuid.UUID]:
    ready_ids: list[uuid.UUID] = []
    for document_id in document_ids:
        document = await documents_repository.get_document_by_organization(
            db,
            document_id=document_id,
            organization_id=current_user.organization_id,
        )
        if document is not None and document.status == DocumentStatus.READY:
            ready_ids.append(document_id)
    return ready_ids


async def _ensure_chat_documents_indexed(
    db: AsyncSession,
    *,
    current_user: User,
    document_ids: list[uuid.UUID],
) -> None:
    for document_id in document_ids:
        await index_document(db, current_user=current_user, document_id=document_id)


def _search_context(
    *,
    organization_id: uuid.UUID,
    document_ids: list[uuid.UUID],
    question: str,
) -> list[RagSearchResult]:
    settings = get_settings()
    try:
        query_embedding = get_embedding_provider().embed_query(question)
        return get_document_vector_store().search(
            organization_id=organization_id,
            document_ids=document_ids,
            query_embedding=query_embedding,
            top_k=settings.rag_top_k,
        )
    except (
        ProviderConfigurationError,
        ProviderRequestError,
        VectorStoreUnavailableError,
    ) as exc:
        raise RagDependencyError(str(exc)) from exc


def _select_fragments_that_fit(
    search_results: list[RagSearchResult],
) -> list[RagSearchResult]:
    max_chars = get_settings().rag_max_context_chars
    selected: list[RagSearchResult] = []
    current_length = 0
    for number, result in enumerate(search_results, start=1):
        current_length += len(_fragment_text(number, result))
        if current_length > max_chars:
            break
        selected.append(result)
    return selected


def _build_prompt(*, question: str, fragments: list[RagSearchResult]) -> str:
    context = "\n\n---\n\n".join(
        _fragment_text(number, result)
        for number, result in enumerate(fragments, start=1)
    )
    return (
        "Eres el asistente de estudio de UTBookLM.\n"
        "Responde solo con la informacion encontrada en el contexto.\n"
        "Si el contexto no contiene la respuesta, di que no tienes suficiente "
        "informacion.\n"
        "No inventes fuentes, paginas ni datos.\n"
        "Cita cada afirmacion con el numero del fragmento entre corchetes, "
        "justo despues de ella, por ejemplo [1] o [1][3].\n"
        "Usa solo los numeros de los fragmentos que aparecen en el contexto.\n"
        "Usa un tono claro y util para estudiantes.\n\n"
        f"Contexto:\n{context}\n\n"
        f"Pregunta:\n{question}\n\n"
        "Respuesta:"
    )


def _fragment_text(number: int, result: RagSearchResult) -> str:
    page = f" (página {result.page_number})" if result.page_number is not None else ""
    return f"[{number}]{page}\n{result.content}"


def _source_response(result: RagSearchResult, *, number: int) -> RagSourceResponse:
    preview = " ".join(result.content.split())[:280]
    return RagSourceResponse(
        number=number,
        document_id=result.document_id,
        chunk_id=result.chunk_id,
        page_number=result.page_number,
        score=result.score,
        preview=preview,
    )

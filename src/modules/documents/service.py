import asyncio
import logging
from pathlib import Path
import uuid

from fastapi import UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import get_settings
from src.models import (
    Document,
    DocumentChunk,
    DocumentStatus,
    IngestionJob,
    JobStatus,
    User,
)
from src.modules.documents import repository
from src.modules.documents.storage import get_document_storage, validate_upload_file
from src.modules.rag_chat.llm_provider import (
    ProviderConfigurationError,
    ProviderRequestError,
    get_embedding_provider,
)
from src.modules.rag_chat.chunking import TextChunk, chunk_text
from src.modules.rag_chat.vector_store import (
    VectorStoreUnavailableError,
    get_document_vector_store,
)


logger = logging.getLogger(__name__)


class DocumentNotFoundError(Exception):
    pass


class EmptyDocumentError(Exception):
    pass


class UnsupportedDocumentError(Exception):
    pass


class DocumentParseError(Exception):
    pass


class DocumentLimitExceededError(Exception):
    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        self.message = message
        super().__init__(message)


def parse_document_text(file_path: str) -> tuple[list[TextChunk], int]:
    suffix = Path(file_path).suffix.lower()
    if suffix == ".pdf":
        chunks, page_count = parse_pdf(file_path)
    elif suffix == ".pptx":
        chunks, page_count = parse_pptx(file_path)
    elif suffix in {".md", ".txt"}:
        chunks, page_count = parse_plain_text(file_path)
    else:
        raise ValueError("Unsupported document type")
    _ensure_chunk_limit(chunks)
    return chunks, page_count


def parse_plain_text(file_path: str) -> tuple[list[TextChunk], int]:
    settings = get_settings()
    content = Path(file_path).read_bytes()
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        text = content.decode("utf-8", errors="replace")
    if len(text) > settings.document_max_text_chars:
        raise DocumentLimitExceededError(
            "text_document_too_large",
            f"Text document cannot exceed {settings.document_max_text_chars} characters",
        )
    return _chunk_text(text, page_number=1), 1


def parse_pdf(file_path: str) -> tuple[list[TextChunk], int]:
    settings = get_settings()
    try:
        import fitz
    except ImportError as exc:
        raise RuntimeError("PDF parser is not installed") from exc

    chunks: list[TextChunk] = []
    with fitz.open(file_path) as document:
        if document.page_count > settings.document_max_pages:
            raise DocumentLimitExceededError(
                "document_page_limit_exceeded",
                f"PDF cannot exceed {settings.document_max_pages} pages",
            )
        for page_index, page in enumerate(document):
            for chunk in chunk_text(page.get_text(), page_number=page_index + 1):
                chunks.append(
                    TextChunk(
                        index=len(chunks),
                        content=chunk.content,
                        page_number=chunk.page_number,
                    ),
                )
        return chunks, document.page_count


def parse_pptx(file_path: str) -> tuple[list[TextChunk], int]:
    settings = get_settings()
    try:
        from pptx import Presentation
    except ImportError as exc:
        raise RuntimeError("PPTX parser is not installed") from exc

    presentation = Presentation(file_path)
    slide_count = len(presentation.slides)
    if slide_count > settings.document_max_slides:
        raise DocumentLimitExceededError(
            "document_page_limit_exceeded",
            f"PPTX cannot exceed {settings.document_max_slides} slides",
        )
    chunks: list[TextChunk] = []
    for slide_index, slide in enumerate(presentation.slides):
        text_parts: list[str] = []
        for shape in slide.shapes:
            if hasattr(shape, "text") and shape.text:
                text_parts.append(shape.text)
        for chunk in _chunk_text("\n".join(text_parts), page_number=slide_index + 1):
            chunks.append(
                TextChunk(
                    index=len(chunks),
                    content=chunk.content,
                    page_number=chunk.page_number,
                ),
            )
    return chunks, len(presentation.slides)


def _chunk_text(text: str, *, page_number: int | None = None) -> list[TextChunk]:
    settings = get_settings()
    return chunk_text(
        text,
        chunk_size=settings.document_chunk_size,
        overlap=settings.document_chunk_overlap,
        page_number=page_number,
    )


def _ensure_chunk_limit(chunks: list[TextChunk]) -> None:
    settings = get_settings()
    if len(chunks) > settings.document_max_chunks:
        raise DocumentLimitExceededError(
            "document_chunk_limit_exceeded",
            f"Document cannot exceed {settings.document_max_chunks} chunks",
        )


async def upload_document(
    db: AsyncSession,
    *,
    current_user: User,
    file: UploadFile,
) -> tuple[Document, IngestionJob]:
    content = await file.read()
    validate_upload_file(file, len(content))

    storage = get_document_storage()
    filename = file.filename or "document"
    file_path = storage.save(content, filename)
    document = await repository.create_document(
        db,
        organization_id=current_user.organization_id,
        uploaded_by_user_id=current_user.id,
        title=Path(filename).stem or filename,
        file_path=file_path,
        original_filename=filename,
        mime_type=file.content_type,
        storage_backend="local",
        file_size_bytes=len(content),
        page_count=0,
        status=DocumentStatus.PROCESSING,
    )
    job = await repository.create_ingestion_job(
        db,
        document_id=document.id,
        original_filename=filename,
        mime_type=file.content_type,
        storage_backend="local",
    )
    await db.commit()
    if not await enqueue_document_processing(document.id):
        # No worker will ever pick it up: fail now instead of staying in processing.
        await _mark_ingestion_failed(
            db,
            document=document,
            job=job,
            error_message="Could not enqueue document processing",
        )
    return document, job


async def enqueue_document_processing(document_id: uuid.UUID) -> bool:
    from src.modules.documents.tasks import process_document

    delay = getattr(process_document, "delay", None)
    if delay is None:
        return False
    try:
        # Publishing is blocking I/O: keep it off the event loop.
        await asyncio.to_thread(delay, str(document_id))
    except Exception:
        logger.warning("Could not enqueue document %s", document_id, exc_info=True)
        return False
    return True


async def _mark_ingestion_failed(
    db: AsyncSession,
    *,
    document: Document,
    job: IngestionJob | None,
    error_message: str,
) -> None:
    await repository.update_document_status(
        db,
        document=document,
        status=DocumentStatus.FAILED,
    )
    if job is not None:
        await repository.update_ingestion_job_status(
            db,
            job=job,
            status=JobStatus.FAILED,
            error_message=error_message,
        )
    await db.commit()


async def process_document_job(
    db: AsyncSession,
    *,
    document_id: uuid.UUID,
) -> Document:
    document = await repository.get_document(db, document_id=document_id)
    if document is None:
        raise ValueError("Document not found")

    job = await repository.get_latest_ingestion_job(db, document_id=document.id)
    if job is not None:
        await repository.update_ingestion_job_status(
            db,
            job=job,
            status=JobStatus.PROCESSING,
        )

    try:
        chunks, page_count = parse_document_text(document.file_path)
        await _replace_chunks(db, document=document, chunks=chunks)
        await repository.update_document_page_count(
            db,
            document=document,
            page_count=page_count,
        )
        await repository.update_document_status(
            db,
            document=document,
            status=DocumentStatus.READY,
        )
        if job is not None:
            await repository.update_ingestion_job_status(
                db,
                job=job,
                status=JobStatus.COMPLETED,
            )
        await db.commit()
        return document
    except Exception as exc:
        await _mark_ingestion_failed(
            db,
            document=document,
            job=job,
            error_message=str(exc),
        )
        return document


async def _replace_chunks(
    db: AsyncSession,
    *,
    document: Document,
    chunks: list[TextChunk],
) -> None:
    await repository.delete_document_chunks(db, document_id=document.id)
    saved_chunks = [
        await repository.create_document_chunk(
            db,
            document_id=document.id,
            chunk_index=chunk.index,
            content=chunk.content,
            page_number=chunk.page_number,
            tokens=len(chunk.content.split()),
        )
        for chunk in chunks
    ]
    vector_ids = index_document_chunks(document, saved_chunks)
    # No ids means indexing failed; the chat indexes those chunks later.
    for chunk, vector_id in zip(saved_chunks, vector_ids):
        await repository.update_document_chunk_vector_id(
            db,
            chunk=chunk,
            vector_id=vector_id,
        )


def index_document_chunks(document: Document, chunks: list[DocumentChunk]) -> list[str]:
    if not chunks:
        return []

    try:
        embeddings = get_embedding_provider().embed_documents(
            [chunk.content for chunk in chunks],
        )
        return get_document_vector_store().index_chunks(
            organization_id=document.organization_id,
            chunks=chunks,
            embeddings=embeddings,
        )
    except (
        ProviderConfigurationError,
        ProviderRequestError,
        VectorStoreUnavailableError,
    ):
        logger.warning("Could not index document %s", document.id, exc_info=True)
        return []


async def get_document_or_none(
    db: AsyncSession,
    *,
    document_id: uuid.UUID,
    organization_id: uuid.UUID,
) -> Document | None:
    return await repository.get_document_by_organization(
        db,
        document_id=document_id,
        organization_id=organization_id,
    )


async def delete_document_with_assets(
    db: AsyncSession,
    *,
    document: Document,
) -> None:
    chunks = await repository.list_document_chunks(db, document_id=document.id)
    vector_ids = [chunk.vector_id for chunk in chunks if chunk.vector_id]
    try:
        get_document_vector_store().delete(vector_ids)
    except VectorStoreUnavailableError:
        logger.warning(
            "Could not delete vectors of document %s", document.id, exc_info=True
        )

    storage = get_document_storage()
    storage.delete(document.file_path)
    await repository.delete_document(db, document=document)
    await db.commit()

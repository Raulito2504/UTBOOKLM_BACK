"""Re-embed every ready document with the current embedding provider.

Run with `python -m src.scripts.reindex_embeddings` after changing the
embedding model or its dimensions.
"""

import asyncio
from dataclasses import dataclass
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_engine, get_sessionmaker
from src.core.logging import configure_logging
from src.models import Document, DocumentStatus
from src.modules.documents import repository, service


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReindexSummary:
    reindexed: int
    failed: int


def main() -> None:
    summary = asyncio.run(_run_in_session())
    logger.info(
        "Reindex finished: %s reindexed, %s failed", summary.reindexed, summary.failed
    )


async def reindex_all_documents(db: AsyncSession) -> ReindexSummary:
    await repository.clear_all_chunk_vector_ids(db)
    await db.commit()

    documents = await repository.list_documents_by_status(
        db,
        status=DocumentStatus.READY,
    )
    outcomes = [await _reindex_document(db, document) for document in documents]
    reindexed = outcomes.count(True)
    return ReindexSummary(reindexed=reindexed, failed=len(outcomes) - reindexed)


async def _run_in_session() -> ReindexSummary:
    try:
        async with get_sessionmaker()() as db:
            return await reindex_all_documents(db)
    finally:
        # The pooled connections cannot outlive this event loop.
        await get_engine().dispose()


async def _reindex_document(db: AsyncSession, document: Document) -> bool:
    chunks = await repository.list_document_chunks(db, document_id=document.id)
    vector_ids = service.index_document_chunks(document, chunks)
    if chunks and not vector_ids:
        # The chunks keep no vector id, so the chat indexes them lazily later.
        logger.warning("Could not reindex document %s", document.id)
        return False

    for chunk, vector_id in zip(chunks, vector_ids):
        await repository.update_document_chunk_vector_id(
            db,
            chunk=chunk,
            vector_id=vector_id,
        )
    await db.commit()
    logger.info("Reindexed document %s", document.id)
    return True


if __name__ == "__main__":
    configure_logging()
    main()

import asyncio
import logging
import threading
from types import SimpleNamespace
from uuid import uuid4

from src.core.celery_app import celery_app
from src.models import DocumentStatus, JobStatus
from src.modules.documents import repository, service, tasks


def test_enqueue_does_not_run_on_the_event_loop_thread(monkeypatch) -> None:
    publishing_threads = []
    _use_delay(monkeypatch, lambda _: publishing_threads.append(threading.get_ident()))

    asyncio.run(service.enqueue_document_processing(uuid4()))

    assert len(publishing_threads) == 1
    assert publishing_threads[0] != threading.get_ident()


def _use_delay(monkeypatch, delay) -> None:
    monkeypatch.setattr(tasks, "process_document", SimpleNamespace(delay=delay))


def test_enqueue_failure_is_logged(monkeypatch, caplog) -> None:
    def refuse_connection(_):
        raise ConnectionError("broker down")

    _use_delay(monkeypatch, refuse_connection)
    document_id = uuid4()

    with caplog.at_level(logging.WARNING):
        asyncio.run(service.enqueue_document_processing(document_id))

    assert str(document_id) in caplog.text


def test_celery_does_not_wait_for_a_result_backend() -> None:
    assert celery_app.conf.task_ignore_result is True


def test_enqueue_reports_whether_the_task_was_published(monkeypatch) -> None:
    _use_delay(monkeypatch, lambda _: None)

    assert asyncio.run(service.enqueue_document_processing(uuid4())) is True


def test_enqueue_reports_a_broker_failure(monkeypatch) -> None:
    def refuse_connection(_):
        raise ConnectionError("broker down")

    _use_delay(monkeypatch, refuse_connection)

    assert asyncio.run(service.enqueue_document_processing(uuid4())) is False


def test_enqueue_reports_a_missing_task_queue(monkeypatch) -> None:
    monkeypatch.setattr(tasks, "process_document", lambda _: None)

    assert asyncio.run(service.enqueue_document_processing(uuid4())) is False


def test_upload_keeps_document_processing_when_enqueued(monkeypatch) -> None:
    db = _upload_with_enqueue_result(monkeypatch, enqueued=True)

    assert db.document.status == DocumentStatus.PROCESSING
    assert db.job.status == JobStatus.PENDING


def test_upload_fails_document_when_it_cannot_be_enqueued(monkeypatch) -> None:
    db = _upload_with_enqueue_result(monkeypatch, enqueued=False)

    assert db.document.status == DocumentStatus.FAILED
    assert db.job.status == JobStatus.FAILED
    assert db.job.error_message == "Could not enqueue document processing"
    assert db.job.finished_at is not None
    assert db.commits == 2


class _FakeUploadSession:
    def __init__(self) -> None:
        self.commits = 0
        self.document = SimpleNamespace(id=uuid4(), status=DocumentStatus.PROCESSING)
        self.job = SimpleNamespace(
            id=uuid4(), status=JobStatus.PENDING, error_message=None, finished_at=None
        )

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


def _upload_with_enqueue_result(monkeypatch, *, enqueued: bool) -> _FakeUploadSession:
    db = _FakeUploadSession()

    async def create_document(_db, **_fields):
        return db.document

    async def create_ingestion_job(_db, **_fields):
        return db.job

    async def enqueue(_document_id):
        return enqueued

    monkeypatch.setattr(service, "validate_upload_file", lambda *_: None)
    monkeypatch.setattr(
        service,
        "get_document_storage",
        lambda: SimpleNamespace(save=lambda *_: "storage/documents/notes.txt"),
    )
    monkeypatch.setattr(repository, "create_document", create_document)
    monkeypatch.setattr(repository, "create_ingestion_job", create_ingestion_job)
    monkeypatch.setattr(service, "enqueue_document_processing", enqueue)

    file = SimpleNamespace(filename="notes.txt", content_type="text/plain")
    file.read = _async_value(b"hello")
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    asyncio.run(service.upload_document(db, current_user=user, file=file))
    return db


def _async_value(value):
    async def read():
        return value

    return read

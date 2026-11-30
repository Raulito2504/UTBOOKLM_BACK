import asyncio
import logging
import threading
from types import SimpleNamespace
from uuid import uuid4

from src.core.celery_app import celery_app
from src.modules.documents import service, tasks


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

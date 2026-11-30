import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from src.modules.documents import tasks


class _LoopRecordingEngine:
    def __init__(self) -> None:
        self.job_loops = []
        self.dispose_loops = []

    async def dispose(self) -> None:
        self.dispose_loops.append(asyncio.get_running_loop())


@pytest.fixture
def engine(monkeypatch):
    recording = _LoopRecordingEngine()

    @asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(tasks, "get_sessionmaker", lambda: session)
    monkeypatch.setattr(tasks, "get_engine", lambda: recording, raising=False)
    return recording


def test_each_task_releases_the_pool_on_its_own_loop(engine, monkeypatch) -> None:
    async def process(db, *, document_id):
        engine.job_loops.append(asyncio.get_running_loop())

    monkeypatch.setattr(tasks, "process_document_job", process)

    tasks.process_document(str(uuid4()))
    tasks.process_document(str(uuid4()))

    assert len(engine.job_loops) == 2
    assert engine.dispose_loops == engine.job_loops


def test_failed_task_also_releases_the_pool(engine, monkeypatch) -> None:
    async def fail(db, *, document_id):
        raise ValueError("Document not found")

    monkeypatch.setattr(tasks, "process_document_job", fail)

    with pytest.raises(ValueError):
        tasks.process_document(str(uuid4()))

    assert len(engine.dispose_loops) == 1

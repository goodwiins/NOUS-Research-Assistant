"""Graph indexing task failures must not log private entity content."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.tasks import processing_tasks as pt

pytestmark = pytest.mark.unit


def test_graph_indexing_failure_omits_private_entity_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    private_name = "private-entity-marker"
    job = MagicMock()
    job.parameters = {"document_id": "doc-1"}
    document = SimpleNamespace(id="doc-1")
    entity = SimpleNamespace(id="entity-1", name=private_name)
    db = MagicMock()
    db.query.return_value.filter.return_value.first.side_effect = [job, document]
    db.query.return_value.filter.return_value.all.return_value = [entity]
    db.commit.side_effect = [None, RuntimeError(private_name), None]
    monkeypatch.setattr(pt, "SessionLocal", lambda: db)

    with (
        caplog.at_level(logging.ERROR, logger=pt.logger.name),
        pytest.raises(RuntimeError, match="Graph indexing failed") as exc,
    ):
        pt.index_in_graph.run("job-1")

    assert private_name not in caplog.text
    assert private_name not in str(exc.value)
    assert exc.value.__suppress_context__ is True
    job.fail_job.assert_called_once_with("Graph indexing failed")


def test_processing_task_failure_logs_omit_private_exception_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    private_name = "private-entity-marker"
    db = MagicMock()
    monkeypatch.setattr(pt, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        pt,
        "end_processing_job",
        MagicMock(side_effect=RuntimeError(private_name)),
    )

    with caplog.at_level(logging.ERROR, logger=pt.logger.name):
        pt.ProcessingTask().on_failure(
            RuntimeError(private_name), "task-1", ("job-1",), {}, None
        )

    assert private_name not in caplog.text
    assert "Task task-1 failed (RuntimeError)" in caplog.text
    assert "Failed to update job status (RuntimeError)" in caplog.text
    db.close.assert_called_once()

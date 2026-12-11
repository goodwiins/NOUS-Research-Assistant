"""Regression: extract_entities task surfaces ExtractionResult.error.

A timeout that skips chunks sets ExtractionResult.error while still returning
the entities found so far. The task previously reported only entities_extracted,
hiding the partial extraction. It must surface the error in the job result.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.unit
def test_extract_entities_reports_partial_on_extraction_error(
    caplog: pytest.LogCaptureFixture,
):
    from src.tasks.processing_tasks import extract_entities

    job = MagicMock()
    job.parameters = {"document_id": "doc-1"}
    document = SimpleNamespace(
        id="doc-1", content_text="some text", organization_id="org-1"
    )

    db = MagicMock()
    db.query.return_value.filter.return_value.first.side_effect = [job, document]

    service = MagicMock()
    private_name = "private-entity-marker"
    service.extract_entities = AsyncMock(
        return_value=SimpleNamespace(
            entities=[], relationships=[], error=f"timeout near {private_name}"
        )
    )

    with (
        patch("src.tasks.processing_tasks.SessionLocal", return_value=db),
        patch(
            "src.tasks.processing_tasks.LLMEntityExtractionService",
            return_value=service,
        ),
    ):
        with caplog.at_level(logging.WARNING, logger="src.tasks.processing_tasks"):
            extract_entities.run("job-1")

    result = job.complete_job.call_args.kwargs["result"]
    assert result["partial"] is True
    assert result["extraction_error"] == f"timeout near {private_name}"
    assert result["entities_extracted"] == 0
    assert private_name not in caplog.text


@pytest.mark.unit
def test_extract_entities_failure_omits_private_exception_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.tasks.processing_tasks import extract_entities

    private_name = "private-entity-marker"
    job = MagicMock()
    job.parameters = {"document_id": "doc-1"}
    document = SimpleNamespace(
        id="doc-1", content_text=f"About {private_name}", organization_id="org-1"
    )
    db = MagicMock()
    db.query.return_value.filter.return_value.first.side_effect = [job, document]
    service = MagicMock()
    service.extract_entities = AsyncMock(side_effect=RuntimeError(private_name))

    with (
        patch("src.tasks.processing_tasks.SessionLocal", return_value=db),
        patch(
            "src.tasks.processing_tasks.LLMEntityExtractionService",
            return_value=service,
        ),
        caplog.at_level(logging.ERROR, logger="src.tasks.processing_tasks"),
        pytest.raises(RuntimeError, match="Entity extraction failed"),
    ):
        extract_entities.run("job-1")

    assert private_name not in caplog.text
    job.fail_job.assert_called_once_with("Entity extraction failed")

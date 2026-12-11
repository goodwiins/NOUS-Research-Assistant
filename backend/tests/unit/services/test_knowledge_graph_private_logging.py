"""Private document entities must stay out of graph indexing logs (GOO-936)."""

from __future__ import annotations

import contextlib
import logging
from types import SimpleNamespace
from typing import Any, Iterator, cast
from unittest.mock import MagicMock

import pytest

from src.models.entity import Entity
from src.models.graph import BatchEntityRequest, CreateEntityRequest, EntityType
from src.models.processing import ProcessingJob
from src.services.knowledge_graph.knowledge_graph_service import KnowledgeGraphService
from src.services.processing import entity_extraction_service as ees
from src.services.processing import multimodal_processing_service as mps
from tests.unit.services.test_multimodal_entity_step import _real_doc, _svc
from tests.unit.services.test_multimodal_kg_failures import ADA, BABBAGE, _spacy

pytestmark = pytest.mark.unit


def _graph_service(*, failure: Exception | None = None) -> KnowledgeGraphService:
    service = KnowledgeGraphService()
    session = MagicMock()
    session.run.return_value.single.return_value = {"resolved_id": "opaque-entity-id"}
    if failure:
        session.run.side_effect = failure

    @contextlib.contextmanager
    def _session(database: str = "neo4j") -> Iterator[Any]:
        yield session

    service.get_session = _session  # type: ignore[method-assign]
    return service


@pytest.mark.parametrize("failure", [False, True])
def test_graph_service_never_logs_private_entity_name_or_error_text(
    caplog: pytest.LogCaptureFixture, failure: bool
) -> None:
    private_name = "private-entity-marker"
    error = RuntimeError(f"driver rejected {private_name}") if failure else None
    service = _graph_service(failure=error)
    request = CreateEntityRequest(name=private_name, entity_type=EntityType.PERSON)

    with caplog.at_level(logging.INFO):
        if failure:
            with pytest.raises(RuntimeError):
                service.create_entity(request)
        else:
            service.create_entity(request)

    assert private_name not in caplog.text
    if failure:
        assert "Error creating entity" in caplog.text
    else:
        assert "opaque-entity-id" in caplog.text


def test_graph_batch_and_adapter_errors_do_not_log_private_entity_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    private_name = "private-entity-marker"
    service = _graph_service()
    request = CreateEntityRequest(name=private_name, entity_type=EntityType.PERSON)
    tx = MagicMock()
    tx.run.side_effect = RuntimeError(f"driver rejected {private_name}")
    service.create_entity = MagicMock(  # type: ignore[method-assign]
        side_effect=RuntimeError(f"driver rejected {private_name}")
    )

    with caplog.at_level(logging.WARNING):
        assert service._batch_merge_entities(tx, [request]) is None
        assert service.create_entity_node(private_name, "person") is None

    assert private_name not in caplog.text
    assert "RuntimeError" in caplog.text


def test_graph_batch_outer_error_does_not_log_private_entity_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    private_name = "private-entity-marker"
    service = _graph_service(failure=RuntimeError(f"driver rejected {private_name}"))

    @contextlib.contextmanager
    def _broken_session(database: str = "neo4j") -> Iterator[Any]:
        raise RuntimeError(f"driver rejected {private_name}")
        yield  # pragma: no cover

    service.get_session = _broken_session  # type: ignore[method-assign]
    request = CreateEntityRequest(name=private_name, entity_type=EntityType.PERSON)

    with caplog.at_level(logging.ERROR):
        service.create_entities_batch(BatchEntityRequest(entities=[request]))

    assert private_name not in caplog.text
    assert "Error in batch processing: RuntimeError" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_private_document_graph_step_never_logs_entity_names(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: bool,
) -> None:
    from src.services.knowledge_graph import knowledge_graph_service as kgs
    from src.services.processing import entity_extraction_service as ees

    relationship = {
        "source_entity": ADA,
        "target_entity": BABBAGE,
        "relationship_type": "knows",
    }
    monkeypatch.setattr(ees, "EntityExtractionService", _spacy([relationship]))
    if failure:
        create_entity = MagicMock(
            side_effect=RuntimeError(f"driver rejected {ADA.name}")
        )
    else:
        create_entity = MagicMock(side_effect=lambda request: MagicMock(id="opaque-id"))
    monkeypatch.setattr(kgs.knowledge_graph_service, "create_entity", create_entity)
    monkeypatch.setattr(kgs.knowledge_graph_service, "create_relationship", MagicMock())

    with caplog.at_level(logging.INFO, logger=mps.logger.name):
        await _svc()._store_in_knowledge_graph(_real_doc(), ProcessingJob())

    assert ADA.name not in caplog.text
    assert BABBAGE.name not in caplog.text


def test_spacy_entity_failure_log_omits_private_content(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    private_name = "private-entity-marker"
    service = object.__new__(ees.EntityExtractionService)
    spacy_entity = MagicMock(text=private_name, label_="PERSON")
    monkeypatch.setattr(
        service,
        "_calculate_entity_confidence",
        MagicMock(side_effect=RuntimeError(private_name)),
    )

    with caplog.at_level(logging.ERROR, logger=ees.logger.name):
        assert service._create_entity_from_spacy(_real_doc(), spacy_entity) is None

    assert private_name not in caplog.text


def test_spacy_relationship_failure_log_omits_private_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    private_name = "private-entity-marker"
    service = object.__new__(ees.EntityExtractionService)
    entity = cast(
        Entity,
        SimpleNamespace(
            properties=MagicMock(get=MagicMock(side_effect=RuntimeError(private_name)))
        ),
    )

    with caplog.at_level(logging.ERROR, logger=ees.logger.name):
        assert (
            service._analyze_entity_relationship(
                SimpleNamespace(start_char=0), entity, entity
            )
            is None
        )

    assert private_name not in caplog.text

"""HTTP graph writes must carry document-edit authority into the graph service."""

from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import MagicMock, patch

import pytest

from src.core.database import get_db_sync
from src.core.dependencies import get_current_user
from src.models.document import Document
from src.models.user import UserRole


@pytest.fixture
def graph_db() -> MagicMock:
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [("owned",)]
    return db


@pytest.fixture(autouse=True)
def _graph_actor(test_app: Any, mock_user: Any, graph_db: MagicMock) -> Iterator[None]:
    mock_user.role = UserRole.USER
    test_app.dependency_overrides[get_current_user] = lambda: mock_user
    test_app.dependency_overrides[get_db_sync] = lambda: graph_db
    try:
        yield
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)
        test_app.dependency_overrides.pop(get_db_sync, None)


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("put", "/api/v1/knowledge-graph/entities/shared", {"name": "changed"}),
        ("delete", "/api/v1/knowledge-graph/entities/shared", None),
    ],
)
def test_member_entity_mutation_passes_only_owned_document_ids(
    method: str,
    path: str,
    payload: dict[str, str] | None,
    test_client: Any,
    mock_user: Any,
) -> None:
    with patch(
        "src.api.search.knowledge_graph.knowledge_graph_service."
        + ("update_entity" if method == "put" else "delete_entity"),
        return_value=None if method == "put" else False,
    ) as mutation:
        response = (
            getattr(test_client, method)(path, json=payload)
            if payload
            else (getattr(test_client, method)(path))
        )
    assert response.status_code == 404
    assert mutation.call_args.kwargs["editable_document_ids"] == ["owned"]
    assert mutation.call_args.kwargs["organization_id"] == str(
        mock_user.organization_id
    )


def test_admin_may_delete_source_less_org_entity(
    test_client: Any, mock_user: Any
) -> None:
    mock_user.role = UserRole.ADMIN
    with patch(
        "src.api.search.knowledge_graph.knowledge_graph_service.delete_entity",
        return_value=True,
    ) as mutation:
        response = test_client.delete("/api/v1/knowledge-graph/entities/curated")
    assert response.status_code == 200
    assert mutation.call_args.kwargs["editable_document_ids"] is None


@pytest.mark.parametrize(
    "path,payload",
    [
        (
            "/api/v1/knowledge-graph/entities",
            {
                "name": "Shared",
                "entity_type": "PERSON",
                "source_document_id": "coworker",
            },
        ),
        (
            "/api/v1/knowledge-graph/batch",
            {
                "entities": [
                    {
                        "name": "Shared",
                        "entity_type": "PERSON",
                        "source_document_id": "coworker",
                    }
                ]
            },
        ),
        (
            "/api/v1/knowledge-graph/relationships",
            {
                "source_entity_id": "a",
                "target_entity_id": "b",
                "relationship_type": "RELATED_TO",
                "source_document_id": "coworker",
            },
        ),
    ],
)
def test_member_cannot_write_against_coworker_document(
    path: str, payload: dict[str, Any], test_client: Any
) -> None:
    with (
        patch(
            "src.api.search.knowledge_graph.knowledge_graph_service.create_entity"
        ) as single,
        patch(
            "src.api.search.knowledge_graph.knowledge_graph_service.create_entities_batch"
        ) as batch,
        patch(
            "src.api.search.knowledge_graph.knowledge_graph_service.create_relationship"
        ) as relationship,
    ):
        response = test_client.post(path, json=payload)
    assert response.status_code == 403
    single.assert_not_called()
    batch.assert_not_called()
    relationship.assert_not_called()


def test_batch_maps_shared_node_denial_to_403(test_client: Any) -> None:
    payload = {
        "entities": [
            {"name": "Shared", "entity_type": "PERSON", "source_document_id": "owned"}
        ]
    }
    from src.services.knowledge_graph.mutation_access import (
        GraphMutationPermissionError,
    )

    with patch(
        "src.api.search.knowledge_graph.knowledge_graph_service.create_entities_batch",
        side_effect=GraphMutationPermissionError("coworker shares this node"),
    ):
        response = test_client.post("/api/v1/knowledge-graph/batch", json=payload)
    assert response.status_code == 403
    assert "coworker" not in str(response.json())


def _document_query(db: MagicMock, document_id: str) -> None:
    id_query = MagicMock()
    id_query.filter.return_value.all.return_value = [("owned",)]
    document_query = MagicMock()
    document_query.filter.return_value.all.return_value = [
        SimpleNamespace(id=document_id)
    ]
    document_query.filter.return_value.first.return_value = SimpleNamespace(
        id=document_id, content_text="Example text"
    )
    db.query.side_effect = lambda model: (
        document_query if model is Document else id_query
    )


def test_extraction_job_rejects_coworker_document_before_publish(
    test_client: Any, graph_db: MagicMock
) -> None:
    _document_query(graph_db, "coworker")
    with patch(
        "src.api.search.knowledge_graph.kg_extract_entities_job.apply_async"
    ) as publish:
        response = test_client.post(
            "/api/v1/knowledge-graph/extraction-jobs",
            json={"document_ids": ["coworker"]},
        )
    assert response.status_code == 403
    publish.assert_not_called()


def test_sync_extraction_rejects_coworker_document_before_neo4j(
    test_client: Any, graph_db: MagicMock
) -> None:
    _document_query(graph_db, "coworker")
    with patch("src.api.search.knowledge_graph.EntityExtractionService") as extractor:
        response = test_client.post(
            "/api/v1/knowledge-graph/documents/coworker/extract-entities"
        )
    assert response.status_code == 403
    extractor.assert_not_called()

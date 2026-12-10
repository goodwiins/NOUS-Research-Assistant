"""Unit tests for knowledge-graph merge job tenant validation."""

from unittest.mock import MagicMock, patch

import pytest

from src.core.database import get_db_sync
from src.core.dependencies import get_current_user


@pytest.fixture
def mock_sync_db():
    db = MagicMock()
    db.add = MagicMock()
    db.commit = MagicMock()
    db.refresh = MagicMock()
    return db


@pytest.fixture(autouse=True)
def _override_dependencies(test_app, mock_user, mock_sync_db):
    def override_get_current_user():
        return mock_user

    def override_get_db_sync():
        yield mock_sync_db

    test_app.dependency_overrides[get_current_user] = override_get_current_user
    test_app.dependency_overrides[get_db_sync] = override_get_db_sync
    try:
        with patch(
            "src.api.search.knowledge_graph.knowledge_graph_service.can_mutate_entity",
            return_value=True,
        ):
            yield
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)
        test_app.dependency_overrides.pop(get_db_sync, None)


def _set_doc_query_results(db, doc_ids):
    query = MagicMock()
    filtered = MagicMock()
    # The endpoint expects tuples from the query, e.g., db.query(Document.id).filter(...).all()
    # which returns [(doc_id,), (doc_id,), ...]
    filtered.all.return_value = [(doc_id,) for doc_id in doc_ids]
    query.filter.return_value = filtered
    db.query.return_value = query


@patch("src.api.search.knowledge_graph.kg_merge_entities_job.apply_async")
@patch("src.api.search.knowledge_graph.knowledge_graph_service.get_entity")
def test_create_merge_job_rejects_cross_tenant_entities(
    mock_get_entity,
    mock_apply_async,
    test_client,
    mock_sync_db,
):
    payload = {
        "groups": [
            {
                "entities": [
                    {"id": "entity-1", "name": "A"},
                    {"id": "entity-2", "name": "B"},
                ],
                "suggested_primary": "entity-1",
            }
        ]
    }
    mock_get_entity.side_effect = [
        MagicMock(source_document_id="doc-org"),
        MagicMock(source_document_id="doc-foreign"),
    ]
    _set_doc_query_results(mock_sync_db, ["doc-org"])

    response = test_client.post("/api/v1/knowledge-graph/merge-jobs", json=payload)

    assert response.status_code == 403
    mock_apply_async.assert_not_called()


@patch("src.api.search.knowledge_graph.kg_merge_entities_job.apply_async")
@patch("src.api.search.knowledge_graph.knowledge_graph_service.get_entity")
def test_create_merge_job_accepts_entities_from_same_tenant(
    mock_get_entity,
    mock_apply_async,
    test_client,
    mock_sync_db,
):
    payload = {
        "groups": [
            {
                "entities": [
                    {"id": "entity-1", "name": "A"},
                    {"id": "entity-2", "name": "B"},
                ],
                "suggested_primary": "entity-1",
            }
        ]
    }
    mock_get_entity.side_effect = [
        MagicMock(source_document_id="doc-1"),
        MagicMock(source_document_id="doc-2"),
    ]
    # For the "accepts" test, we want to simulate that NONE of the source documents
    # belong to a DIFFERENT organization. Thus, the cross-org query should return an empty list.
    _set_doc_query_results(mock_sync_db, [])
    mock_apply_async.return_value = MagicMock(id="task-123")

    response = test_client.post("/api/v1/knowledge-graph/merge-jobs", json=payload)

    assert response.status_code == 202
    body = response.json()
    assert "job_id" in body
    assert body["status"] == "queued"
    mock_apply_async.assert_called_once()


@patch("src.api.search.knowledge_graph.kg_merge_entities_job.apply_async")
@patch("src.api.search.knowledge_graph.knowledge_graph_service.get_entity")
def test_create_merge_job_404_when_entity_outside_org_scope(
    mock_get_entity,
    mock_apply_async,
    test_client,
    mock_sync_db,
):
    """get_entity is now scoped to org docs, so an entity not in the caller's
    org (including a NULL-source orphan that previously bypassed the cross-org
    check) resolves to None -> 404, never queued."""
    payload = {
        "groups": [
            {
                "entities": [{"id": "entity-x", "name": "A"}],
                "suggested_primary": "entity-x",
            }
        ]
    }
    mock_get_entity.return_value = None  # scoped miss
    _set_doc_query_results(mock_sync_db, ["doc-org"])

    response = test_client.post("/api/v1/knowledge-graph/merge-jobs", json=payload)

    assert response.status_code == 404
    mock_apply_async.assert_not_called()


@patch("src.api.search.knowledge_graph.kg_merge_entities_job.apply_async")
@patch("src.api.search.knowledge_graph.knowledge_graph_service.get_entity")
def test_create_merge_job_scopes_get_entity_by_organization_id(
    mock_get_entity,
    mock_apply_async,
    test_client,
    mock_sync_db,
    mock_user,
):
    """Org-owned orphan entities should be resolved by organization_id.

    A doc-id list scope misses entities whose source_document_id is NULL, even
    when the entity belongs to the caller's org.
    """
    payload = {
        "groups": [
            {
                "entities": [
                    {"id": "entity-1", "name": "A"},
                    {"id": "entity-2", "name": "B"},
                ],
                "suggested_primary": "entity-1",
            }
        ]
    }
    mock_get_entity.side_effect = [
        MagicMock(source_document_id=None),
        MagicMock(source_document_id=None),
    ]
    _set_doc_query_results(mock_sync_db, [])
    mock_apply_async.return_value = MagicMock(id="task-123")

    response = test_client.post("/api/v1/knowledge-graph/merge-jobs", json=payload)

    assert response.status_code == 202
    for call in mock_get_entity.call_args_list:
        assert call.kwargs.get("organization_id") == str(mock_user.organization_id)
        assert "source_document_ids" not in call.kwargs


@patch("src.api.search.knowledge_graph.kg_merge_entities_job.apply_async")
def test_create_merge_job_rejects_orgless_caller(
    mock_apply_async,
    test_client,
    mock_user,
):
    mock_user.organization_id = None

    payload = {
        "groups": [
            {
                "entities": [{"id": "e1", "name": "A"}],
                "suggested_primary": "e1",
            }
        ]
    }

    response = test_client.post("/api/v1/knowledge-graph/merge-jobs", json=payload)

    assert response.status_code == 403
    mock_apply_async.assert_not_called()


@patch("src.api.search.knowledge_graph.kg_merge_entities_job.apply_async")
@patch("src.api.search.knowledge_graph.knowledge_graph_service.can_mutate_entity")
@patch("src.api.search.knowledge_graph.knowledge_graph_service.get_entity")
def test_merge_job_rejects_uneditable_shared_participant_before_publish(
    mock_get_entity, mock_can_mutate, mock_apply_async, test_client, mock_sync_db
):
    mock_get_entity.return_value = MagicMock(source_document_id="owned")
    mock_can_mutate.return_value = False
    _set_doc_query_results(mock_sync_db, ["owned"])

    response = test_client.post(
        "/api/v1/knowledge-graph/merge-jobs",
        json={
            "groups": [
                {
                    "suggested_primary": "primary",
                    "entities": [
                        {"id": "primary", "name": "P"},
                        {"id": "duplicate", "name": "D"},
                    ],
                }
            ]
        },
    )

    assert response.status_code == 403
    mock_can_mutate.assert_called()
    mock_apply_async.assert_not_called()

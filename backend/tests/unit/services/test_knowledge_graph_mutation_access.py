"""Regression coverage for shared-node graph mutation authority."""

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Iterator, cast
from unittest.mock import MagicMock

import pytest

from src.models.graph import (
    BatchEntityRequest,
    CreateEntityRequest,
    CreateRelationshipRequest,
    EntityType,
    RelationshipType,
    UpdateEntityRequest,
)
from src.models.user import User, UserRole
from src.services.knowledge_graph.knowledge_graph_service import (
    KnowledgeGraphService,
    RelationshipScopeError,
)
from src.services.knowledge_graph.mutation_access import (
    GraphMutationPermissionError,
    editable_graph_document_ids,
    require_editable_graph_documents,
)


@pytest.fixture
def graph_session(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[KnowledgeGraphService, MagicMock]:
    service = KnowledgeGraphService()
    session = MagicMock()

    @contextmanager
    def use_session() -> Iterator[MagicMock]:
        yield session

    monkeypatch.setattr(service, "get_session", use_session)
    return service, session


def _entity(document_id: str | None = "owned") -> CreateEntityRequest:
    return CreateEntityRequest(
        name="Shared",
        entity_type=EntityType.PERSON,
        source_document_id=document_id,
        organization_id="org",
        position=None,
        context=None,
    )


def _relationship(document_id: str | None = "owned") -> CreateRelationshipRequest:
    return CreateRelationshipRequest(
        source_entity_id="source",
        target_entity_id="target",
        relationship_type=RelationshipType.RELATED_TO,
        source_document_id=document_id,
        organization_id="org",
        context=None,
    )


def test_document_authority_excludes_coworker_and_deleted_memberships() -> None:
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [("owned",)]
    member = cast(
        User,
        SimpleNamespace(
            id="user",
            organization_id="org",
            is_active=True,
            is_deleted=False,
            role=UserRole.USER,
        ),
    )

    allowed = editable_graph_document_ids(db, member, "org")

    assert allowed == ["owned"]
    require_editable_graph_documents(["owned"], allowed)
    with pytest.raises(GraphMutationPermissionError):
        require_editable_graph_documents(["owned", "coworker"], allowed)
    with pytest.raises(GraphMutationPermissionError):
        require_editable_graph_documents([], allowed)
    foreign_member = cast(
        User,
        SimpleNamespace(
            id="user",
            organization_id="other-org",
            is_active=True,
            is_deleted=False,
            role=UserRole.USER,
        ),
    )
    with pytest.raises(GraphMutationPermissionError):
        editable_graph_document_ids(db, foreign_member, "org")
    deleted_member = cast(
        User,
        SimpleNamespace(
            id="user",
            organization_id="org",
            is_active=True,
            is_deleted=True,
            role=UserRole.USER,
        ),
    )
    with pytest.raises(GraphMutationPermissionError):
        editable_graph_document_ids(db, deleted_member, "org")


def test_admin_can_edit_org_graph_without_document_membership() -> None:
    db = MagicMock()
    admin = cast(
        User,
        SimpleNamespace(
            id="admin",
            organization_id="org",
            is_active=True,
            is_deleted=False,
            role=UserRole.ADMIN,
        ),
    )
    assert editable_graph_document_ids(db, admin, "org") is None
    db.query.assert_not_called()


def test_update_and_delete_require_all_shared_node_documents(
    graph_session: tuple[KnowledgeGraphService, MagicMock],
) -> None:
    service, session = graph_session
    session.run.return_value.single.side_effect = [None, {"deleted_count": 0}]

    assert (
        service.update_entity(
            "shared",
            UpdateEntityRequest(name="changed", confidence_score=None, metadata=None),
            organization_id="org",
            editable_document_ids=["owned"],
        )
        is None
    )
    assert not service.delete_entity(
        "shared", organization_id="org", editable_document_ids=["owned"]
    )
    for call in session.run.call_args_list:
        query, params = call.args
        assert "e.organization_id = $organization_id" in query
        assert "all(doc_id IN coalesce(e.document_ids" in query
        assert "size(coalesce(e.document_ids" in query
        assert params["editable_document_ids"] == ["owned"]
    assert "SET e.name = $name" in session.run.call_args_list[0].args[0]
    delete_query = session.run.call_args_list[1].args[0]
    assert "DETACH DELETE e" in delete_query
    assert "NOT EXISTS {" in delete_query
    assert "MATCH (e)-[incident]-(other)" in delete_query
    assert "incident.source_document_id IN $editable_document_ids" in delete_query
    assert "all(doc_id IN coalesce(other.document_ids" in delete_query
    assert "other.organization_id <> $organization_id" in delete_query


def test_empty_update_cannot_return_an_unauthorized_entity(
    graph_session: tuple[KnowledgeGraphService, MagicMock],
) -> None:
    service, session = graph_session
    session.run.return_value.single.return_value = None
    assert (
        service.update_entity(
            "shared",
            UpdateEntityRequest(name=None, confidence_score=None, metadata=None),
            organization_id="org",
            editable_document_ids=["owned"],
        )
        is None
    )
    query = session.run.call_args.args[0]
    assert "all(doc_id IN coalesce(e.document_ids" in query
    assert "SET " not in query


def test_merge_preflight_keeps_existing_org_stamp_requirement(
    graph_session: tuple[KnowledgeGraphService, MagicMock],
) -> None:
    service, session = graph_session
    session.run.return_value.single.side_effect = [{"permitted": 0}, {"permitted": 1}]

    assert not service.can_mutate_entity("legacy-null-org", "org", ["owned"])
    assert service.can_mutate_entity("curated-org-node", "org", None)

    first_query, first_params = session.run.call_args_list[0].args
    assert "e.organization_id = $organization_id" in first_query
    assert "e.organization_id IS NULL" not in first_query
    assert first_params["editable_document_ids"] == ["owned"]


def test_single_entity_upsert_rejects_existing_coworker_node(
    graph_session: tuple[KnowledgeGraphService, MagicMock],
) -> None:
    service, session = graph_session
    session.run.return_value.single.return_value = None
    with pytest.raises(GraphMutationPermissionError):
        service.create_entity(_entity(), editable_document_ids=["owned"])
    query, params = session.run.call_args.args
    assert query.index("OPTIONAL MATCH (existing:Entity") < query.index(
        "MERGE (e:Entity"
    )
    assert "all(doc_id IN coalesce(existing.document_ids" in query
    assert params["editable_document_ids"] == ["owned"]
    with pytest.raises(GraphMutationPermissionError):
        service.create_entity(_entity(None), editable_document_ids=["owned"])


def test_batch_upsert_rolls_back_when_any_shared_node_is_uneditable(
    graph_session: tuple[KnowledgeGraphService, MagicMock],
) -> None:
    service, session = graph_session
    tx = MagicMock()
    tx.run.return_value = [{"idx": 0, "id": "first"}]
    entities = [
        _entity(),
        CreateEntityRequest(
            name="Coworker",
            entity_type=EntityType.PERSON,
            source_document_id="owned",
            organization_id="org",
            position=None,
            context=None,
        ),
    ]
    with pytest.raises(GraphMutationPermissionError):
        service._batch_merge_entities(tx, entities, editable_document_ids=["owned"])
    query, params = tx.run.call_args.args
    assert query.index("OPTIONAL MATCH (existing:Entity") < query.index(
        "CALL apoc.merge.node"
    )
    assert params["editable_document_ids"] == ["owned"]


def test_batch_permission_failure_propagates_instead_of_partial_success(
    graph_session: tuple[KnowledgeGraphService, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, session = graph_session
    monkeypatch.setattr(
        service,
        "_batch_merge_entities",
        MagicMock(side_effect=GraphMutationPermissionError("denied")),
    )
    with pytest.raises(GraphMutationPermissionError):
        service.create_entities_batch(
            BatchEntityRequest(entities=[_entity()], document_id=None),
            editable_document_ids=["owned"],
        )
    session.begin_transaction.assert_called_once()


def test_relationship_writes_check_edge_and_both_endpoints(
    graph_session: tuple[KnowledgeGraphService, MagicMock],
) -> None:
    service, session = graph_session
    session.run.return_value.single.side_effect = [None, {"deleted_count": 0}]
    with pytest.raises(RelationshipScopeError):
        service.create_relationship(_relationship(), editable_document_ids=["owned"])
    assert not service.delete_relationship(
        "edge", organization_id="org", editable_document_ids=["owned"]
    )
    create_query, create_params = session.run.call_args_list[0].args
    delete_query, delete_params = session.run.call_args_list[1].args
    for query in (create_query, delete_query):
        assert "all(doc_id IN coalesce(source.document_ids" in query
        assert "all(doc_id IN coalesce(target.document_ids" in query
    assert "r.source_document_id IN $editable_document_ids" in delete_query
    assert create_params["editable_document_ids"] == ["owned"]
    assert delete_params["editable_document_ids"] == ["owned"]

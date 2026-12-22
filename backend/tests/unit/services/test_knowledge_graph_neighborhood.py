from unittest.mock import MagicMock, patch


def _doc_member(alias: str) -> str:
    """Document-list membership for an Entity alias (GOO-495): the creator
    stamp OR any id in the shared ``document_ids`` reference list."""
    return (
        f"({alias}.source_document_id IN $source_document_ids"
        f" OR any(doc_id IN coalesce({alias}.document_ids, [])"
        " WHERE doc_id IN $source_document_ids))"
    )


def test_get_neighborhood_preserves_relationship_type_and_direction() -> None:
    from src.models.graph import RelationshipType
    from src.services.knowledge_graph.knowledge_graph_service import (
        KnowledgeGraphService,
    )

    session = MagicMock()
    session.__enter__.return_value = session
    session.run.return_value = [
        {
            "related": {
                "id": "marcus-chen",
                "name": "Marcus Chen",
                "type": "PERSON",
            },
            "path_rels": [
                {
                    "label": "WORKS_FOR",
                    "source_entity_id": "marcus-chen",
                    "target_entity_id": "nova-research-institute",
                    "strength": 0.9,
                    "confidence": 0.8,
                }
            ],
            "path_node_ids": ["nova-research-institute", "marcus-chen"],
        },
        {
            "related": {
                "id": "fault-tolerant-survey",
                "name": "Fault-Tolerant Quantum Computing Survey",
                "type": "RESEARCH",
            },
            "path_rels": [
                {
                    "label": "CITED",
                    "source_entity_id": "fault-tolerant-survey",
                    "target_entity_id": "quantum-error-correction",
                    "strength": 0.9,
                    "confidence": 0.8,
                }
            ],
            "path_node_ids": [
                "quantum-error-correction",
                "fault-tolerant-survey",
            ],
        },
    ]

    with patch.object(KnowledgeGraphService, "get_session", return_value=session):
        response = KnowledgeGraphService().get_neighborhood(
            "nova-research-institute", organization_id="org-1"
        )

    query = session.run.call_args.args[0]
    assert "coalesce(rel.type, type(rel))" in query
    assert "startNode(rel).id" in query
    assert "endNode(rel).id" in query
    assert "all(n IN nodes(path) WHERE (n.organization_id = $organization_id))" in query
    relationships = {
        (
            relationship.source_entity_id,
            relationship.relationship_type,
            relationship.target_entity_id,
        )
        for relationship in response["relationships"]
    }
    assert (
        "marcus-chen",
        RelationshipType.WORKS_FOR,
        "nova-research-institute",
    ) in relationships
    assert (
        "fault-tolerant-survey",
        RelationshipType.CITED,
        "quantum-error-correction",
    ) in relationships


def test_get_neighborhood_scopes_source_document_intermediates() -> None:
    from src.services.knowledge_graph.knowledge_graph_service import (
        KnowledgeGraphService,
    )

    session = MagicMock()
    session.__enter__.return_value = session
    session.run.side_effect = [
        [
            {
                "related": {
                    "id": "target",
                    "name": "Target",
                    "type": "PERSON",
                },
                "path_rels": [],
                "path_node_ids": ["start", "intermediate", "target"],
            }
        ],
        [
            {
                "n": {
                    "id": "intermediate",
                    "name": "Intermediate",
                    "type": "CONCEPT",
                }
            }
        ],
    ]

    with patch.object(KnowledgeGraphService, "get_session", return_value=session):
        response = KnowledgeGraphService().get_neighborhood(
            "start", source_document_ids=["doc-1"]
        )

    traversal_query, traversal_params = session.run.call_args_list[0].args
    assert f"all(n IN nodes(path) WHERE ({_doc_member('n')}))" in traversal_query
    assert traversal_params["source_document_ids"] == ["doc-1"]

    refetch_query, refetch_params = session.run.call_args_list[1].args
    assert _doc_member("n") in refetch_query
    assert refetch_params == {
        "ids": ["intermediate"],
        "source_document_ids": ["doc-1"],
    }
    assert {entity.id for entity in response["entities"]} == {"target", "intermediate"}


def test_get_neighborhood_combines_scopes_for_intermediate_refetch() -> None:
    from src.services.knowledge_graph.knowledge_graph_service import (
        KnowledgeGraphService,
    )

    session = MagicMock()
    session.__enter__.return_value = session
    session.run.side_effect = [
        [
            {
                "related": {"id": "target", "name": "Target", "type": "PERSON"},
                "path_rels": [],
                "path_node_ids": ["start", "intermediate", "target"],
            }
        ],
        [],
    ]

    with patch.object(KnowledgeGraphService, "get_session", return_value=session):
        KnowledgeGraphService().get_neighborhood(
            "start",
            source_document_ids=["doc-legacy"],
            organization_id="org-1",
        )

    # A stamped foreign-org intermediate cannot pass via document membership.
    # NULL-org legacy intermediates can still pass when the document matches.
    combined = (
        "(n.organization_id = $organization_id OR "
        f"(n.organization_id IS NULL AND {_doc_member('n')}))"
    )
    traversal_query, traversal_params = session.run.call_args_list[0].args
    assert f"all(n IN nodes(path) WHERE {combined})" in traversal_query
    assert traversal_params["organization_id"] == "org-1"
    assert traversal_params["source_document_ids"] == ["doc-legacy"]

    refetch_query, refetch_params = session.run.call_args_list[1].args
    assert combined in refetch_query
    assert refetch_params == {
        "ids": ["intermediate"],
        "organization_id": "org-1",
        "source_document_ids": ["doc-legacy"],
    }


def test_find_related_entities_guards_intermediate_path_nodes() -> None:
    from src.services.knowledge_graph.knowledge_graph_service import (
        KnowledgeGraphService,
    )

    session = MagicMock()
    session.__enter__.return_value = session
    session.run.return_value = []
    with patch.object(KnowledgeGraphService, "get_session", return_value=session):
        assert (
            KnowledgeGraphService().find_related_entities(
                "start", source_document_ids=["doc-1"], organization_id="org-1"
            )
            == []
        )

    query, params = session.run.call_args.args
    assert "MATCH path = (start)-[r:RELATED_TO*1..2]-(related:Entity)" in query
    guarded_node = (
        "(n.organization_id = $organization_id OR "
        f"(n.organization_id IS NULL AND {_doc_member('n')}))"
    )
    assert f"all(n IN nodes(path) WHERE {guarded_node})" in query
    assert params["organization_id"] == "org-1"
    assert params["source_document_ids"] == ["doc-1"]

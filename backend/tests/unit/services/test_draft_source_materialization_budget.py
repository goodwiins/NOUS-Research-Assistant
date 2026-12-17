"""Bound the database bytes and CPU input for project draft sources."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from src.services.research.draft_generation_service import DraftGenerationService

pytestmark = pytest.mark.unit


def test_fifty_large_sources_are_truncated_in_sql_before_python() -> None:
    project_id, workspace_id, org_id, owner_id = (uuid4() for _ in range(4))
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        for statement in (
            "CREATE TABLE users (id TEXT PRIMARY KEY, organization_id TEXT)",
            "CREATE TABLE workspaces (id TEXT PRIMARY KEY, owner_id TEXT, organization_id TEXT, is_deleted BOOLEAN)",
            "CREATE TABLE collections (id TEXT PRIMARY KEY, workspace_id TEXT, is_deleted BOOLEAN)",
            "CREATE TABLE collection_documents (document_id TEXT, collection_id TEXT, is_deleted BOOLEAN)",
            "CREATE TABLE documents (id TEXT PRIMARY KEY, title TEXT, document_metadata TEXT, content_text TEXT, content_summary TEXT, organization_id TEXT, is_deleted BOOLEAN)",
        ):
            connection.execute(text(statement))
        connection.execute(
            text("INSERT INTO users VALUES (:id, :org)"),
            {"id": str(owner_id), "org": str(org_id)},
        )
        connection.execute(
            text("INSERT INTO workspaces VALUES (:id, :owner, :org, 0)"),
            {"id": str(workspace_id), "owner": str(owner_id), "org": str(org_id)},
        )
        connection.execute(
            text("INSERT INTO collections VALUES (:id, :workspace, 0)"),
            {"id": str(project_id), "workspace": str(workspace_id)},
        )
        huge_text = "relevant early evidence. " + "x" * 1_000_000 + "LATE SECRET"
        for index in range(50):
            document_id = uuid4()
            connection.execute(
                text(
                    "INSERT INTO documents VALUES (:id, :title, :metadata, :body, :summary, :org, 0)"
                ),
                {
                    "id": str(document_id),
                    "title": f"Source {index}",
                    "metadata": ('{"doi":"10.1000/kept"}' if index == 0 else "{}"),
                    "body": huge_text,
                    "summary": "summary " * 10_000,
                    "org": str(org_id),
                },
            )
            connection.execute(
                text("INSERT INTO collection_documents VALUES (:id, :project, 0)"),
                {"id": str(document_id), "project": str(project_id)},
            )

        # The bounded projection must retain the canonical live, same-org
        # membership predicate, including for rows that carry source text.
        forbidden_ids = []
        for index, (document_org, document_deleted, membership_deleted) in enumerate(
            ((uuid4(), 0, 0), (org_id, 1, 0), (org_id, 0, 1))
        ):
            document_id = uuid4()
            forbidden_ids.append(str(document_id))
            connection.execute(
                text(
                    "INSERT INTO documents VALUES (:id, :title, '{}', :body, :summary, :org, :deleted)"
                ),
                {
                    "id": str(document_id),
                    "title": f"Forbidden source {index}",
                    "body": "PRIVATE SOURCE BODY",
                    "summary": "PRIVATE SOURCE SUMMARY",
                    "org": str(document_org),
                    "deleted": document_deleted,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO collection_documents VALUES (:id, :project, :deleted)"
                ),
                {
                    "id": str(document_id),
                    "project": str(project_id),
                    "deleted": membership_deleted,
                },
            )

    with Session(engine) as session:
        statement = DraftGenerationService._bounded_project_documents_query(
            project_id, None
        )
        sql = str(statement)
        assert "substr(documents.content_text" in sql
        assert "substr(documents.content_summary" in sql
        assert ", documents.content_text," not in sql
        rows = session.execute(statement).all()

    assert len(rows) == 50
    assert not {str(row[0]) for row in rows}.intersection(forbidden_ids)
    documents = DraftGenerationService._bounded_documents(rows)
    assert any(doc.document_metadata == {"doi": "10.1000/kept"} for doc in documents)
    assert all(len(doc.content_text) == 32_000 for doc in documents)
    assert all(len(doc.content_summary) == 8_000 for doc in documents)
    assert all("LATE SECRET" not in doc.content_text for doc in documents)
    prompt = DraftGenerationService._build_document_context(
        documents, queries=["relevant early evidence"]
    )
    assert "relevant early evidence" in prompt
    assert "[Doc 50]" in prompt
    assert len(prompt) <= DraftGenerationService._DOCUMENT_CONTEXT_BUDGET

    # A live source with a megabyte of JSON must return only a size flag,
    # never its metadata payload. Its unlisted keys are dropped (BD-6).
    oversized_id = uuid4()
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO documents VALUES (:id, 'Oversized', :metadata, 'body', 'summary', :org, 0)"
            ),
            {
                "id": str(oversized_id),
                "metadata": '{"private":"' + "M" * 1_000_000 + '"}',
                "org": str(org_id),
            },
        )
        connection.execute(
            text("INSERT INTO collection_documents VALUES (:id, :project, 0)"),
            {"id": str(oversized_id), "project": str(project_id)},
        )
    with Session(engine) as session:
        rows = session.execute(
            DraftGenerationService._bounded_project_documents_query(
                project_id, [oversized_id]
            )
        ).all()
    assert len(rows) == 1
    assert rows[0][2] is None
    assert rows[0][3] is True
    assert "M" * 100 not in repr(rows)
    (reduced,) = DraftGenerationService._bounded_documents(rows)
    assert reduced.id == oversized_id
    assert reduced.document_metadata == {}


def _single_source_engine(metadata: str) -> tuple[Any, UUID, UUID]:
    project_id, workspace_id, org_id, owner_id, document_id = (
        uuid4() for _ in range(5)
    )
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        for statement in (
            "CREATE TABLE users (id TEXT PRIMARY KEY, organization_id TEXT)",
            "CREATE TABLE workspaces (id TEXT PRIMARY KEY, owner_id TEXT, organization_id TEXT, is_deleted BOOLEAN)",
            "CREATE TABLE collections (id TEXT PRIMARY KEY, workspace_id TEXT, is_deleted BOOLEAN)",
            "CREATE TABLE collection_documents (document_id TEXT, collection_id TEXT, is_deleted BOOLEAN)",
            "CREATE TABLE documents (id TEXT PRIMARY KEY, title TEXT, document_metadata TEXT, content_text TEXT, content_summary TEXT, organization_id TEXT, is_deleted BOOLEAN)",
        ):
            connection.execute(text(statement))
        connection.execute(
            text("INSERT INTO users VALUES (:id, :org)"),
            {"id": str(owner_id), "org": str(org_id)},
        )
        connection.execute(
            text("INSERT INTO workspaces VALUES (:id, :owner, :org, 0)"),
            {"id": str(workspace_id), "owner": str(owner_id), "org": str(org_id)},
        )
        connection.execute(
            text("INSERT INTO collections VALUES (:id, :workspace, 0)"),
            {"id": str(project_id), "workspace": str(workspace_id)},
        )
        connection.execute(
            text(
                "INSERT INTO documents VALUES (:id, 'Paper', :metadata, 'body', 'summary', :org, 0)"
            ),
            {"id": str(document_id), "metadata": metadata, "org": str(org_id)},
        )
        connection.execute(
            text("INSERT INTO collection_documents VALUES (:id, :project, 0)"),
            {"id": str(document_id), "project": str(project_id)},
        )
    return engine, project_id, document_id


def _bounded_source_metadata(metadata: dict[str, Any]) -> Any:
    engine, project_id, document_id = _single_source_engine(json.dumps(metadata))
    with Session(engine) as session:
        rows = session.execute(
            DraftGenerationService._bounded_project_documents_query(
                project_id, [document_id]
            )
        ).all()
    (document,) = DraftGenerationService._bounded_documents(rows)
    assert document.id == document_id
    return document.document_metadata


def test_oversized_source_metadata_is_reduced_to_essential_fields() -> None:
    # An arXiv record with a collaboration-sized author list once made every
    # draft and revision for its project fail after the task was accepted.
    metadata = {
        "doi": "10.1000/kept",
        "arxiv_id": "2401.00001",
        "retracted": True,
        "authors": [f"Author Number {index}" for index in range(5_000)],
        "abstract": "A" * 20_000,
        "affiliations": ["Lab"] * 5_000,
        "url": "U" * 2_000,  # One value over its own bound is dropped too.
    }
    assert len(json.dumps(metadata)) > DraftGenerationService._MAX_SOURCE_METADATA_CHARS

    reduced = _bounded_source_metadata(metadata)

    assert len(json.dumps(reduced)) <= DraftGenerationService._MAX_SOURCE_METADATA_CHARS
    assert reduced == {
        "doi": "10.1000/kept",
        "arxiv_id": "2401.00001",
        "retracted": True,
        "authors": [f"Author Number {index}" for index in range(20)],
    }


def test_oversized_source_keeps_a_marked_prefix_of_a_long_correction_notice() -> None:
    # Dropping the notice would make the citation verifier report a corrected
    # source as ``unknown``. The full notice must still stay in the database.
    from src.models.document import Document
    from src.services.research.citation_verification_service import (
        CitationVerificationService,
    )

    bound = DraftGenerationService._MAX_SOURCE_METADATA_VALUE_CHARS
    notice = "Corrected: " + "table 2 values were transposed. " * 100
    assert len(notice) > bound
    metadata = {
        "doi": "10.1000/kept",
        "correction_notice": notice,
        "corrected_by": "10.1000/short-erratum",
        "correction": {"note": "N" * 2_000},
        "abstract": "A" * 20_000,
    }
    assert len(json.dumps(metadata)) > DraftGenerationService._MAX_SOURCE_METADATA_CHARS

    reduced = _bounded_source_metadata(metadata)

    assert len(json.dumps(reduced)) <= DraftGenerationService._MAX_SOURCE_METADATA_CHARS
    assert reduced["doi"] == "10.1000/kept"
    assert reduced["corrected_by"] == "10.1000/short-erratum"
    assert reduced["correction_notice"] == notice[:bound] + "…"
    assert reduced["correction"].startswith('{"note"')
    assert reduced["correction"].endswith("…")
    assert len(reduced["correction"]) == bound + 1
    assert "abstract" not in reduced

    # Over the bound only in its JSON encoding (every quote is escaped): the
    # decoded text fits, so it is complete and must not be marked as cut.
    quoted = '"' * 400
    assert len(json.dumps(quoted)) > bound
    whole = _bounded_source_metadata({"corrected_by": quoted, "abstract": "A" * 20_000})
    assert whole["corrected_by"] == quoted

    observation = CitationVerificationService._publication_observation(
        Document(document_metadata={"correction_notice": reduced["correction_notice"]})
    )
    assert observation["observation_status"] == "corrected"


def test_reduced_metadata_over_the_cap_drops_authors_before_a_correction_notice() -> (
    None
):
    # Every complete value at its bound, twenty authors at theirs, and two
    # correction values whose kept prefixes grow sixfold when re-encoded
    # (control characters). The cap then needs a victim: trailing authors,
    # never the notice the citation verifier reads.
    # Guard: the ``while authors and over_cap()`` loop in
    # ``_reduced_source_metadata``
    # (backend/src/services/research/draft_generation_service.py:862-865).
    # Mutation check: delete that loop; ``correction_notice`` is then dropped
    # and this test fails with ``KeyError``.
    #   pytest -q backend/tests/unit/services/test_draft_source_materialization_budget.py \
    #     -k drops_authors_before
    service = DraftGenerationService
    bound = service._MAX_SOURCE_METADATA_VALUE_CHARS
    complete = {
        key: "x" * (bound - 2)
        for key in service._SOURCE_METADATA_FALLBACK_KEYS
        if key not in service._SOURCE_METADATA_PREFIX_KEYS
    }
    authors = [
        f"{index:02d}" + "a" * (service._MAX_SOURCE_METADATA_AUTHOR_CHARS - 4)
        for index in range(service._MAX_SOURCE_METADATA_AUTHORS)
    ]
    notice = "\x01" * (bound + 100)
    metadata = {
        **complete,
        "authors": authors,
        "corrected_by": notice,
        "correction_notice": notice,
        "abstract": "A" * 20_000,
    }

    reduced = _bounded_source_metadata(metadata)

    assert len(json.dumps(reduced, ensure_ascii=False)) <= (
        service._MAX_SOURCE_METADATA_CHARS
    )
    assert reduced["corrected_by"] == notice[:bound] + "…"
    assert reduced["correction_notice"] == notice[:bound] + "…"
    assert {key: reduced[key] for key in complete} == complete
    kept = reduced["authors"]
    assert 0 < len(kept) < len(authors)
    assert kept == authors[: len(kept)]


def test_source_metadata_under_the_cap_is_unchanged() -> None:
    metadata = {
        "doi": "10.1000/kept",
        "authors": ["A. Author", "B. Author"],
        "abstract": "short abstract",
        "custom": {"nested": [1, 2, 3]},
    }

    assert _bounded_source_metadata(metadata) == metadata


def test_bounded_source_query_keeps_project_and_tenant_predicates() -> None:
    statement = DraftGenerationService._bounded_project_documents_query(uuid4(), None)
    sql = str(statement)
    assert "collection_documents" in sql
    assert "documents.organization_id" in sql
    assert "collections.is_deleted" in sql
    assert "documents.is_deleted" in sql

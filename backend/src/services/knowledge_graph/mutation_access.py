"""Document-edit authority for user-initiated knowledge graph writes."""

from collections.abc import Sequence
from typing import Any, Optional

from src.models.document import Document
from src.models.user import User, UserRole


class GraphMutationPermissionError(PermissionError):
    """The caller cannot change every document represented by a graph write."""


def editable_graph_document_ids(
    db: Any, user: User, organization_id: str
) -> Optional[list[str]]:
    """Return all live documents the caller may edit in this organization.

    ``None`` means an administrator may edit the organization's graph. For an
    ordinary member, the complete ID list is passed to Neo4j so its write
    predicate can check *every* document on a shared node atomically. Missing
    or deleted documents are deliberately absent and therefore fail closed.
    """
    if (
        user is None
        or not user.is_active
        or user.is_deleted is True
        or user.organization_id is None
        or str(user.organization_id) != str(organization_id)
    ):
        raise GraphMutationPermissionError("Graph mutation is not permitted")
    if user.role == UserRole.ADMIN:
        return None
    return [
        str(document_id)
        for (document_id,) in db.query(Document.id)
        .filter(
            Document.organization_id == organization_id,
            Document.uploaded_by_user_id == user.id,
            Document.is_deleted == False,  # noqa: E712
        )
        .all()
    ]


def require_editable_graph_documents(
    document_ids: Sequence[Optional[str]], editable_document_ids: Optional[list[str]]
) -> None:
    """Reject missing provenance or any non-owned source for a member write."""
    if editable_document_ids is None:
        return
    allowed = set(editable_document_ids)
    if not document_ids or any(
        not doc_id or str(doc_id) not in allowed for doc_id in document_ids
    ):
        raise GraphMutationPermissionError("Graph mutation is not permitted")

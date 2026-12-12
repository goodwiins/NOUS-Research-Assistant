"""Tenant-scoped document source loading and claim excerpt selection."""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypedDict, cast
from uuid import UUID

from sqlalchemy import case, func
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from src.models.document import Document, ProcessingStatus

MAX_EXCERPT_CHARS = 12_000
WINDOW_STEP_CHARS = MAX_EXCERPT_CHARS // 2
MAX_EVIDENCE_SOURCE_CHARS = 256 * 1024

_CLAIM_TERM_PATTERN = re.compile(r"\w{3,}", re.UNICODE)


def current_content_hash(content_text: str | None) -> str | None:
    """Return the UTF-8 hash of the current extracted document text."""
    if content_text is None or not content_text.strip():
        return None
    return hashlib.sha256(content_text.encode("utf-8")).hexdigest()


class ClassifierSource(TypedDict):
    source_id: UUID
    excerpt: str
    content_hash: str


@dataclass(frozen=True)
class EvidenceSource:
    source_id: UUID
    title: str
    excerpt: str
    content_hash: str

    @property
    def revision(self) -> str:
        return f"{self.source_id}:{self.content_hash}"

    def classifier_input(self) -> ClassifierSource:
        return {
            "source_id": self.source_id,
            "excerpt": self.excerpt,
            "content_hash": self.content_hash,
        }


@dataclass(frozen=True)
class EvidenceSourceSet:
    sources: tuple[EvidenceSource, ...]
    withdrawn_source_ids: tuple[str, ...]

    @property
    def revisions(self) -> list[str]:
        active = [source.revision for source in self.sources]
        withdrawn = [
            f"{source_id}:withdrawn" for source_id in self.withdrawn_source_ids
        ]
        return active + withdrawn


class ClaimExcerptSelector:
    """Select the highest-scoring bounded source window for a claim."""

    def select(self, claim: str, content: str) -> str:
        terms = _CLAIM_TERM_PATTERN.findall(claim.casefold())
        best_start = 0
        best_score = -1

        for start in range(0, len(content), WINDOW_STEP_CHARS):
            window = content[start : start + MAX_EXCERPT_CHARS]
            folded_window = window.casefold()
            score = sum(term in folded_window for term in terms)
            if score > best_score:
                best_start = start
                best_score = score

        return content[best_start : best_start + MAX_EXCERPT_CHARS]


class EvidenceSourceError(ValueError):
    """Base error for source-boundary validation failures."""


class DuplicateSourceIdsError(EvidenceSourceError):
    """Raised when a caller repeats a source ID."""


class SourceSetNotFoundError(EvidenceSourceError):
    """Raised when the requested source set is not visible to the tenant."""


class SourceNotReadyError(EvidenceSourceError):
    """Raised when an active source has not produced usable content."""


class NoActiveSourcesError(EvidenceSourceError):
    """Raised when every requested source has been withdrawn."""


class SourceTooLargeError(EvidenceSourceError):
    """Raised before materializing extracted text too large for classification."""


@dataclass(frozen=True)
class _SourceState:
    organization_id: UUID | None
    is_deleted: bool
    processing_status: ProcessingStatus
    bounded_length: int | None


class EvidenceSourceLoader:
    """Load caller-selected documents within one organization boundary."""

    def __init__(self, selector: ClaimExcerptSelector | None = None) -> None:
        self._selector = selector or ClaimExcerptSelector()

    def load(
        self,
        db: Session,
        *,
        organization_id: UUID | None,
        source_ids: Sequence[UUID],
        claim: str,
    ) -> EvidenceSourceSet:
        if organization_id is None:
            raise SourceSetNotFoundError("Requested source set was not found")

        requested_ids = tuple(source_ids)
        if len(set(requested_ids)) != len(requested_ids):
            raise DuplicateSourceIdsError("Source IDs must be unique")

        bounded_length: ColumnElement[int] = func.length(
            func.substr(Document.content_text, 1, MAX_EVIDENCE_SOURCE_CHARS + 1)
        )
        if db.get_bind().dialect.name == "sqlite":
            # SQLite length() stops at an embedded NUL, even when the text
            # after it is much larger than the limit. Reject NUL-containing
            # text before either projection can return the full value.
            bounded_length = case(
                (
                    func.instr(Document.content_text, func.char(0)) > 0,
                    MAX_EVIDENCE_SOURCE_CHARS + 1,
                ),
                else_=bounded_length,
            )
        # Select only metadata and a bounded length for active rows. Withdrawn
        # rows remain usable as retractions without reading their old text.
        # PostgreSQL holds these rows through the text projection below.
        preflight_rows = (
            db.query(
                Document.id,
                Document.organization_id,
                Document.is_deleted,
                Document.processing_status,
                case(
                    (Document.is_deleted.is_(False), bounded_length), else_=None
                ).label("bounded_length"),
            )
            .filter(
                Document.id.in_(requested_ids),
                Document.organization_id == organization_id,
            )
            .with_for_update(read=True)
            .all()
        )
        states = {
            cast(UUID, source_id): _SourceState(
                organization_id=cast(UUID | None, row_org),
                is_deleted=bool(is_deleted),
                processing_status=cast(ProcessingStatus, processing_status),
                bounded_length=cast(int | None, size),
            )
            for source_id, row_org, is_deleted, processing_status, size in preflight_rows
        }
        if set(states) != set(requested_ids) or any(
            state.organization_id != organization_id for state in states.values()
        ):
            raise SourceSetNotFoundError("Requested source set was not found")

        withdrawn_source_ids = tuple(
            str(source_id)
            for source_id in requested_ids
            if states[source_id].is_deleted
        )
        active_ids = [
            source_id for source_id in requested_ids if not states[source_id].is_deleted
        ]
        for source_id in active_ids:
            size = states[source_id].bounded_length
            if size is not None and size > MAX_EVIDENCE_SOURCE_CHARS:
                raise SourceTooLargeError("Evidence source text exceeds analysis limit")
        if not active_ids:
            raise NoActiveSourcesError("No active sources remain")
        if any(
            states[source_id].processing_status != ProcessingStatus.COMPLETED
            for source_id in active_ids
        ):
            raise SourceNotReadyError("One or more sources are not ready")

        # The CASE keeps even a non-locking test database from returning large
        # text if a row changes between the two statements. Project no other
        # potentially unbounded Document fields into the application.
        active_rows = (
            db.query(
                Document.id,
                Document.title,
                Document.processing_status,
                bounded_length.label("bounded_length"),
                case(
                    (
                        bounded_length <= MAX_EVIDENCE_SOURCE_CHARS,
                        Document.content_text,
                    ),
                    else_=None,
                ).label("content_text"),
            )
            .filter(
                Document.id.in_(active_ids),
                Document.organization_id == organization_id,
                Document.is_deleted.is_(False),
            )
            .all()
        )
        active_by_id = {
            cast(UUID, source_id): (
                cast(str, title),
                cast(ProcessingStatus, processing_status),
                size,
                cast(str | None, content),
            )
            for source_id, title, processing_status, size, content in active_rows
        }
        if set(active_by_id) != set(active_ids):
            raise SourceSetNotFoundError("Requested source set was not found")
        sources = []
        for source_id in active_ids:
            title, processing_status, size, content = active_by_id[source_id]
            if processing_status != ProcessingStatus.COMPLETED:
                raise SourceNotReadyError("One or more sources are not ready")
            if size is not None and size > MAX_EVIDENCE_SOURCE_CHARS:
                raise SourceTooLargeError("Evidence source text exceeds analysis limit")
            sources.append(self._build_source(source_id, title, content, claim))
        return EvidenceSourceSet(
            sources=tuple(sources),
            withdrawn_source_ids=withdrawn_source_ids,
        )

    def _build_source(
        self, source_id: UUID, title: str, content: str | None, claim: str
    ) -> EvidenceSource:
        if content is None or not content.strip():
            raise SourceNotReadyError("One or more sources are not ready")

        content_hash = current_content_hash(content)
        if content_hash is None:
            raise SourceNotReadyError("One or more sources are not ready")

        return EvidenceSource(
            source_id=source_id,
            title=title,
            excerpt=self._selector.select(claim, content),
            content_hash=content_hash,
        )

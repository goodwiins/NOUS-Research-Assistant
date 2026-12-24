"""Agent execution wire models shared by the API router and the service layer.

Moved verbatim from ``src.api.agent.execute`` (audit B5/C4-fold): the graph
runner (``agent_execution_service``) builds these payloads for the job store,
so they must live where the service layer can import them without inverting
the dependency direction (services must never import ``src.api`` — enforced by
``tests/unit/test_import_direction.py``). ``execute.py`` re-exports every name
here, so ``from src.api.agent.execute import AgentExecuteRequest`` keeps
resolving for existing callers.

Router-only schemas (job start/status, confirmation, thread listing) stay in
``execute.py`` — nothing below the API layer needs them.
"""

import json
from typing import Annotated, Any, Dict, List, Literal, Optional, get_args
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from src.services.agent._sanitize import sanitize_page_context
from src.services.agent._uuid import UUID_STRICT_PATTERN
from src.services.agent.reasoning import ReasoningEffort, validate_reasoning_override
from src.services.search.page_filter import MAX_RERANK_PAGES, PageFilterFallbackReason

StrictUUIDString = Annotated[str, StringConstraints(pattern=UUID_STRICT_PATTERN)]
PdfPageIndex = Annotated[int, Field(strict=True, ge=0)]


def validate_pdf_page_range(value: tuple[int, int]) -> tuple[int, int]:
    """Ascending inclusive range no wider than one page-selection batch."""
    first, last = value
    if last < first:
        raise ValueError("PDF page selection must be in ascending order")
    if last - first >= MAX_RERANK_PAGES:
        raise ValueError(
            f"PDF page selection may span at most {MAX_RERANK_PAGES} pages"
        )
    return value


PdfPageRange = Annotated[
    tuple[PdfPageIndex, PdfPageIndex], AfterValidator(validate_pdf_page_range)
]


class AgentMessage(BaseModel):
    role: Literal["user", "assistant"] = Field(
        ..., description="Message role: user or assistant"
    )
    content: str = Field(..., max_length=32000, description="Message content")
    client_message_id: Optional[UUID] = Field(
        default=None,
        description=(
            "Client-supplied idempotency key. Only honored for role='user'; "
            "ignored otherwise. Used to dedupe retries without a server-side SELECT."
        ),
    )

    @field_validator("client_message_id")
    @classmethod
    def _only_for_user(cls, v: Optional[UUID], info) -> Optional[UUID]:
        if v is not None and info.data.get("role") != "user":
            raise ValueError("client_message_id only valid on user messages")
        return v


# R8-D4: page context is copied into the job cache (L1 + Redis) and the
# Celery message, so it is bounded at the wire. String caps stay at or below
# the sanitizer's 400-char field cap, which keeps a sanitized copy valid here.
# Metadata is sanitized (strings truncated, keys/depth capped) before the 8 KB
# bound applies, so a long project description is trimmed rather than
# rejected; only a payload past the raw ceiling or the nesting cap is a 422.
PAGE_CONTEXT_METADATA_MAX_BYTES = 8192
PAGE_CONTEXT_METADATA_MAX_RAW_BYTES = 256 * 1024
PAGE_CONTEXT_METADATA_MAX_DEPTH = 8


def _json_size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), default=str).encode("utf-8"))


def _nested_deeper_than(value: Any, limit: int) -> bool:
    """True when containers nest more than *limit* levels below *value*.

    Recursion stops at *limit*, so a hostile payload cannot exhaust the stack.
    """
    if isinstance(value, dict):
        children: Any = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return False
    if limit == 0:
        return True
    return any(_nested_deeper_than(child, limit - 1) for child in children)


class PageContextRequest(BaseModel):
    type: str = Field(default="unknown", max_length=64, description="Page context type")
    workspace_id: Optional[UUID] = Field(
        default=None,
        description="Active chat workspace for durable thread creation",
    )
    project_id: Optional[str] = Field(
        default=None, max_length=255, description="Project ID if on project page"
    )
    project_name: Optional[str] = Field(
        default=None, max_length=255, description="Project name for display"
    )
    label: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Current page label (e.g., 'Documents', 'Notes')",
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Free-form page metadata, sanitized on receipt (long strings "
            "truncated, keys and depth capped). Rejected above 256 KB raw, 8 "
            "levels of nesting, or 8 KB once sanitized."
        ),
    )

    @field_validator("metadata")
    @classmethod
    def _bounded_metadata(
        cls, value: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        if value is None:
            return value
        if _nested_deeper_than(value, PAGE_CONTEXT_METADATA_MAX_DEPTH):
            raise ValueError("metadata is nested too deeply")
        if _json_size(value) > PAGE_CONTEXT_METADATA_MAX_RAW_BYTES:
            raise ValueError("metadata is too large")
        # Same pass (and depth) _page_context_to_dict applies; idempotent.
        cleaned = sanitize_page_context({"metadata": value})["metadata"]
        if _json_size(cleaned) > PAGE_CONTEXT_METADATA_MAX_BYTES:
            raise ValueError("metadata is too large")
        return cleaned


SupportedModel = Literal[
    "", "model-router", "gpt-5-mini", "gpt-5.6-luna", "gpt-6-luna", "gpt-6.2-sol"
]
SUPPORTED_MODELS: frozenset[str] = frozenset(
    value for value in get_args(SupportedModel) if isinstance(value, str)
)


class AgentExecuteRequest(BaseModel):
    execution_provider: Literal["nous", "codex"] = "nous"
    device_id: Optional[UUID] = None
    workspace_id: Optional[UUID] = None

    @model_validator(mode="after")
    def _external_binding_required(self) -> "AgentExecuteRequest":
        if self.execution_provider == "codex" and not (
            self.device_id and self.workspace_id and self.thread_id
        ):
            raise ValueError(
                "External execution requires device, workspace, and thread"
            )
        return self

    messages: List[AgentMessage] = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Conversation messages; at least one must have role='user'",
        json_schema_extra={
            "contains": {
                "properties": {"role": {"const": "user"}},
                "required": ["role"],
                "type": "object",
            },
            "minContains": 1,
        },
    )
    page_context: PageContextRequest = Field(default_factory=PageContextRequest)
    model: SupportedModel = Field(
        default="",
        description=(
            "Chat model. Direct IDs must match the server setting. Empty uses the "
            "server-configured deployment. See SUPPORTED_MODELS for the allow-list."
        ),
    )
    use_rag: bool = Field(default=True)
    reasoning_effort: Optional[ReasoningEffort] = Field(
        default=None,
        description=(
            "Per-turn answer reasoning override for document-only NOUS "
            "execution. Requires the configured Responses API. Null retains "
            "server defaults; supported values are low, medium, and high."
        ),
    )
    document_only: bool = Field(
        default=False,
        description=(
            "Answer from attached document context only. Disables agent tools "
            "and prevents fallback to project or organization retrieval."
        ),
    )
    max_context_docs: int = Field(default=5, ge=1, le=10)

    @model_validator(mode="after")
    def _reasoning_capability(self) -> "AgentExecuteRequest":
        from src.core.config import get_settings
        from src.core.direct_openai import DIRECT_MODELS

        if self.model in DIRECT_MODELS:
            settings = get_settings()
            if (
                settings.NOUS_LLM_PROVIDER != "openai"
                or self.model != settings.OPENAI_AGENT_MODEL
            ):
                raise ValueError("Direct model is not enabled on this server")
        validate_reasoning_override(
            self.reasoning_effort, model=self.model, document_only=self.document_only
        )
        return self

    thread_id: Optional[StrictUUIDString] = None
    branch_document_id: Optional[UUID] = Field(
        default=None,
        description="Opt into PDF-bound message branches; requires the streaming API.",
    )
    parent_message_id: Optional[UUID] = Field(
        default=None,
        description="Canonical branch parent; null starts a new root in a PDF-bound chat.",
    )

    @model_validator(mode="after")
    def _branch_scope(self) -> "AgentExecuteRequest":
        if self.branch_document_id is None:
            if self.parent_message_id is not None:
                raise ValueError("A branch parent requires a branch document")
            return self
        if self.execution_provider != "nous":
            raise ValueError("Message branches require NOUS execution")
        if (
            not self.attachment_ids
            or self.attachment_ids[0] != self.branch_document_id
            or len(set(self.attachment_ids)) != len(self.attachment_ids)
        ):
            raise ValueError("A message branch requires its bound PDF attachment")
        if self.supersedes_client_message_id is not None:
            raise ValueError("Branching cannot supersede linear history")
        return self

    supersedes_client_message_id: Optional[UUID] = Field(
        default=None,
        description=(
            "Edit-and-resend: the client_message_id of the USER turn being "
            "edited. The server tombstones that turn and everything after it in "
            "the thread atomically with persisting the new user turn, and drops "
            "the superseded messages from the LangGraph checkpoint. The edited "
            "turn itself must arrive as the normal last user message with a "
            "FRESH client_message_id — reusing the old one would be silently "
            "dropped by the ON CONFLICT dedup."
        ),
    )

    attachment_ids: Optional[List[UUID]] = Field(
        default=None,
        max_length=10,
        description=(
            "Document ids to attach to this user turn. The documents are "
            "uploaded separately (POST /documents) and referenced here, so the "
            "stream body never carries file bytes. Ids the caller's "
            "organization does not own are dropped server-side, not rejected — "
            "a mixed batch still attaches the owned ones."
        ),
    )

    selection_page_range: Optional[PdfPageRange] = Field(
        default=None,
        description=(
            "Inclusive zero-based physical PDF page indices for a single attached "
            "document. Restricts attachment context to those pages; it is separate "
            "from automatic relevance ranking. Omitted on an unscoped follow-up."
        ),
    )

    page_filter_model: Optional[Literal["cohere"]] = Field(
        default=None,
        description=(
            "Explicitly enable the configured Cohere PDF page filter for one "
            "attached document. Explicit page selection takes precedence."
        ),
    )

    @model_validator(mode="after")
    def _single_document_page_selection(self) -> "AgentExecuteRequest":
        if self.document_only and self.execution_provider != "nous":
            raise ValueError("Document-only context requires NOUS execution")
        if self.page_filter_model is not None:
            if self.execution_provider != "nous":
                raise ValueError("PDF page filtering requires NOUS execution")
            if (
                self.branch_document_id is None
                and self.attachment_ids is not None
                and len(self.attachment_ids) != 1
            ):
                raise ValueError("PDF page filtering requires one attached document")
        selection = self.selection_page_range
        if selection is None:
            return self
        if self.execution_provider != "nous":
            raise ValueError("PDF page selection requires NOUS execution")
        if (
            self.branch_document_id is None
            and self.attachment_ids is not None
            and len(self.attachment_ids) != 1
        ):
            raise ValueError("PDF page selection requires one attached document")
        return self

    @model_validator(mode="after")
    def _edit_carries_a_fresh_cmid(self) -> "AgentExecuteRequest":
        """Reject an edit whose replacement reuses the superseded turn's key.

        Reusing the key is not a harmless no-op: the replacement INSERT hits the
        ``(thread_id, client_message_id)`` ON CONFLICT DO NOTHING and dedups
        onto the very row being edited, so the tombstone pass would then mark
        its own replacement superseded — the turn disappears from every reader.
        422 at the edge is the only place this is cheap to see.
        """
        last_user = next((m for m in reversed(self.messages) if m.role == "user"), None)
        if last_user is None:
            raise ValueError("messages must include a user message")
        supersedes = self.supersedes_client_message_id
        if supersedes is None:
            return self
        if (
            last_user.client_message_id is not None
            and last_user.client_message_id == supersedes
        ):
            raise ValueError("edited turn must carry a fresh client_message_id")
        return self


class RetrievedContextResponse(BaseModel):
    document_id: Optional[str] = None
    title: str
    content: str
    score: float
    # Provenance of `score`: "upstream" (DO KB native), "rank_proxy"
    # (synthetic 1.0 - 0.05*rank), or "cohere" (reranked). None on the
    # legacy hybrid path, which reports raw relevance only.
    score_source: Optional[str] = None
    chunk_id: Optional[str] = None
    chunk_index: Optional[int] = None
    page_number: Optional[int] = None


class PageFilterTiming(BaseModel):
    average: float = Field(ge=0, allow_inf_nan=False)
    min: float = Field(ge=0, allow_inf_nan=False)
    max: float = Field(ge=0, allow_inf_nan=False)
    count: int = Field(ge=0)


class PageFilterPriority(BaseModel):
    page: int = Field(strict=True, ge=1)
    score: float = Field(allow_inf_nan=False)


class PageFilterResponse(BaseModel):
    """Bounded public projection; provider configuration never crosses the wire."""

    document_id: UUID
    accepted_pages: List[Annotated[int, Field(strict=True, ge=1)]] = Field(
        max_length=100
    )
    total_pages: int = Field(strict=True, ge=0)
    short_circuited: bool
    model: Optional[str] = Field(default=None, max_length=128)
    timing_ms: Optional[PageFilterTiming] = None
    priorities: List[PageFilterPriority] = Field(default_factory=list, max_length=100)
    selection_page_range: Optional[PdfPageRange] = None
    fallback: Optional[PageFilterFallbackReason] = Field(
        default=None,
        description=(
            "Set when page ranking did not run or returned nothing and the "
            "context is a keyword excerpt of the whole document instead."
        ),
    )


class RagContextPayload(BaseModel):
    """Cumulative SSE data; source rows retain their heterogeneous provenance."""

    contexts: List[Dict[str, Any]]
    page_filter: Optional[PageFilterResponse] = None


class ToolExecutionResponse(BaseModel):
    id: str
    tool_name: str
    tool_display_name: str
    args: Dict[str, Any]
    status: str
    result: Optional[Any] = None
    error: Optional[str] = None
    duration_ms: Optional[int] = None


class AgentExecuteResponse(BaseModel):
    message: AgentMessage
    model: str
    usage: Dict[str, int]
    finish_reason: str
    timestamp: str
    rag_enabled: bool = False
    retrieved_contexts: Optional[List[RetrievedContextResponse]] = None
    page_filter: Optional[PageFilterResponse] = None
    tool_executions: Optional[List[ToolExecutionResponse]] = None
    thread_id: str = ""
    conversation_id: str = ""

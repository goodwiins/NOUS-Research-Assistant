"""
Database models for the multimodal RAG system
"""

# A/B Testing models (import after User and Organization to avoid circular dependencies)
from .ab_testing import (
    Experiment,
    ExperimentAssignment,
    ExperimentMetric,
    ExperimentSegment,
    ExperimentStatus,
    ExperimentType,
    Variant,
)
from .agent_hitl_audit import AgentHitlAudit
from .agent_outbox import AgentOutbox
from .agent_run import AgentRun
from .agent_run_event import AgentRunEvent
from .agent_runtime_snapshot import AgentRuntimeSnapshot
from .agent_tool_receipt import AgentToolOperation, AgentToolReceipt
from .analytics_event import AnalyticsEvent, EventSeverity, EventType
from .arxiv_paper import ArxivPaper

# Audit models
from .audit import (
    AuditEvent,
    AuditEventType,
    AuditSeverity,
    ComplianceReport,
    DataRetentionPolicy,
    SecurityIncident,
)
from .base import Base, BaseModel
from .chat_message import ChatMessage, MessageRole
from .citation import Citation

# Research Assistant models
from .citation_relationship import CitationRelationship
from .collection import Collection, CollectionDocument
from .conversation import Conversation
from .document import Document, DocumentType, ProcessingStatus
from .document_embedding import DocumentEmbedding

# Enhanced document processing models
from .document_processing import (
    ContentType,
    DocumentAccessLog,
    DocumentQualityMetrics,
    DocumentVersion,
    MultimodalContent,
    ProcessingHistory,
    ProcessingStage,
    QualityMetricType,
)

# Model import order below is dependency-sensitive (notably evaluation models
# must follow User and Organization), so keep it explicit rather than allowing
# isort to move imports across those boundaries.
# isort: off
from .draft_citation import DraftCitation
from .draft_review import DraftReview

# Encrypted user models
from .encrypted_user import (
    EncryptedOrganizationProfile,
    EncryptedUserProfile,
    EncryptionAuditLog,
)
from .entity import Entity, EntityType, ExtractionMethod, entity_relationships
from .extraction_matrix import (
    ExtractionAcceptedValue,
    ExtractionCell,
    ExtractionFormVersion,
    ExtractionMatrix,
    ExtractionObservation,
    MatrixExtractionPair,
    MatrixExtractionRun,
)
from .integrity_score import IntegrityScore
from .research_pipeline import ResearchPipeline
from .draft_release import DraftRelease
from .research_appraisal import AppraisalAssessment
from .research_evidence_table import (
    EvidenceContradiction,
    EvidenceTableVersion,
    OutcomeCertaintyAssessment,
)
from .draft_task_result import DraftTaskResult
from .generated_draft import GeneratedDraft
from .message_attachment import MessageAttachment
from .organization import Organization, StorageTier
from .performance_log import MetricCategory, PerformanceLevel, PerformanceLog

# Permission and role models
from .permission import (
    Permission,
    PermissionCategory,
    PermissionScope,
    Role,
    UserRoleAssignment,
)
from .processing import JobPriority, JobStatus, JobType, ProcessingJob
from .project_memory import ProjectMemory
from .project_note import ProjectNote
from .project_skill import (
    ProjectSkill,
    ProjectSkillChangeRequest,
    ProjectSkillVersion,
    ProjectSkillVersionScan,
)
from .project_thread import ProjectThread, ProjectThreadLinkType
from .quality import EvaluationType, MetricScope, MetricType, QualityMetric
from .quality_metrics import SearchSession
from .search import SearchQuery, SearchResult, SearchType
from .thread import Thread, ThreadStatus
from .user import User, UserRole

# Analytics models (import after base models to avoid circular dependencies)
from .user_session import SessionStatus, UserSession

# Evaluation models (import after User and Organization to avoid circular dependencies)
from .evaluation import (
    EvaluationComparison,
    EvaluationDataset,
    EvaluationJob,
    EvaluationMetric,
    EvaluationReport,
    EvaluationStatus,
    EvaluationThreshold,
)

# Research Engine models
from .research_blueprint import ResearchBlueprint
from .research_decision import ResearchDecisionEvent, ResearchDecisionStream
from .research_protocol import (
    ProtocolDeviation,
    ProtocolRegistrationOperation,
    ResearchProtocol,
    ResearchProtocolVersion,
    ResearchQuestion,
    ResearchQuestionVersion,
)
from .research_fulltext import ResearchFulltextAttempt, ResearchFulltextRequest
from .research_import import ResearchImportReceipt, ResearchImportRecord
from .research_project import ResearchProject
from .research_project_role import ResearchProjectRole, ResearchProjectRoleAssignment
from .research_report import (
    ResearchReport,
    ResearchReportIdentifier,
    ResearchReportObservation,
    ResearchStudy,
)
from .research_synthesis import SynthesisResult
from .research_experiment import (
    ResearchFigure,
    ResearchRunArtifact,
    ResearchRunManifest,
)
from .research_rerun import ExperimentRerun, ExperimentRerunAttempt
from .manuscript_release import ManuscriptRelease
from .research_deposit import (
    ArchiveDepositApproval,
    ArchiveDepositAttempt,
    ArchiveDepositOutbox,
)
from .research_search_update import (
    ResearchSearchExecution,
    ResearchSearchExecutionAttempt,
    ResearchSearchExecutionResult,
    ResearchSearchSchedule,
)
from .research_review_version import ResearchReviewReleaseLink, ResearchReviewVersion
from .manuscript_statements import (
    ManuscriptStatementApproval,
    ManuscriptStatementSet,
    OrcidAuthentication,
    VenueCheck,
)
from .peer_review import (
    PeerReviewComment,
    PeerReviewDecision,
    PeerReviewResponse,
    PeerReviewReviewer,
    PeerReviewRound,
)
from .research_claim import (
    ResearchClaim,
    ResearchClaimAssessment,
    ResearchClaimEvidenceLink,
    ResearchClaimStanceObservation,
    ResearchClaimVersion,
)
from .research_run import ResearchRun, RunStatus
from .research_source import ResearchSource
from .research_stage_review import ResearchStageReview
from .research_step import ExecutionMode, ResearchStep, StepType
from .screening import (
    ScreeningAssignment,
    ScreeningObservation,
    ScreeningQueue,
    ScreeningResolution,
    ScreeningSuggestion,
)

# Evaluation models (must import after User/Organization for monkey-patched relationships)
from .evaluation import (
    EvaluationComparison,
    EvaluationDataset,
    EvaluationJob,
    EvaluationMetric,
    EvaluationReport,
    EvaluationStatus,
    EvaluationThreshold,
)

# Thread-centric chat models (Terminal Observatory)
from .workspace import Workspace, WorkspaceMember, WorkspaceRole

# isort: on

# Export all models for easy importing
__all__ = [
    # Base classes
    "Base",
    "AgentHitlAudit",
    "AgentOutbox",
    "AgentRun",
    "AgentRunEvent",
    "AgentToolReceipt",
    "AgentToolOperation",
    "AgentRuntimeSnapshot",
    "BaseModel",
    "ArxivPaper",
    # User models
    "User",
    "UserRole",
    # Organization models
    "Organization",
    "StorageTier",
    # Document models
    "Document",
    "DocumentType",
    "ProcessingStatus",
    # Entity models
    "Entity",
    "EntityType",
    "ExtractionMethod",
    "entity_relationships",
    # Search models
    "SearchQuery",
    "SearchResult",
    "SearchType",
    "SearchSession",
    # Processing models
    "ProcessingJob",
    "JobType",
    "JobStatus",
    "JobPriority",
    # Quality models
    "QualityMetric",
    "MetricType",
    "EvaluationType",
    "MetricScope",
    # Thread-centric chat models (Terminal Observatory)
    "Workspace",
    "WorkspaceMember",
    "WorkspaceRole",
    "Conversation",
    "Thread",
    "ThreadStatus",
    "ChatMessage",
    "MessageRole",
    "Collection",
    "CollectionDocument",
    "Citation",
    "MessageAttachment",
    # Research Assistant models
    "CitationRelationship",
    "ProjectMemory",
    "ProjectNote",
    "ProjectSkill",
    "ProjectSkillVersion",
    "ProjectSkillChangeRequest",
    "ProjectSkillVersionScan",
    "GeneratedDraft",
    "DraftRelease",
    "AppraisalAssessment",
    "EvidenceContradiction",
    "EvidenceTableVersion",
    "OutcomeCertaintyAssessment",
    "DraftTaskResult",
    "DraftCitation",
    "DraftReview",
    "ProjectThread",
    "ProjectThreadLinkType",
    "ResearchProjectRole",
    "ResearchProjectRoleAssignment",
    # Permission and role models
    "Permission",
    "Role",
    "UserRoleAssignment",
    "PermissionCategory",
    "PermissionScope",
    # Encrypted user models
    "EncryptedUserProfile",
    "EncryptedOrganizationProfile",
    "EncryptionAuditLog",
    # Audit models
    "AuditEvent",
    "ComplianceReport",
    "DataRetentionPolicy",
    "SecurityIncident",
    "AuditEventType",
    "AuditSeverity",
    # Analytics models
    "UserSession",
    "SessionStatus",
    "AnalyticsEvent",
    "EventType",
    "EventSeverity",
    "PerformanceLog",
    "MetricCategory",
    "PerformanceLevel",
    # Enhanced document processing models
    "ProcessingHistory",
    "ProcessingStage",
    "DocumentVersion",
    "DocumentEmbedding",
    "MultimodalContent",
    "ContentType",
    "DocumentQualityMetrics",
    "QualityMetricType",
    "DocumentAccessLog",
    # A/B Testing models
    "Experiment",
    "ExperimentStatus",
    "ExperimentType",
    "Variant",
    "ExperimentAssignment",
    "ExperimentMetric",
    "ExperimentSegment",
    # Extraction Matrix models
    "ExtractionMatrix",
    "ExtractionCell",
    "ExtractionFormVersion",
    "ExtractionObservation",
    "ExtractionAcceptedValue",
    # Versioned claims (GOO-306)
    "SynthesisResult",
    "ResearchRunManifest",
    "ResearchRunArtifact",
    "ResearchFigure",
    "ExperimentRerun",
    "ExperimentRerunAttempt",
    "PeerReviewRound",
    "PeerReviewReviewer",
    "PeerReviewComment",
    "PeerReviewResponse",
    "PeerReviewDecision",
    "ManuscriptRelease",
    "ManuscriptStatementSet",
    "ManuscriptStatementApproval",
    "OrcidAuthentication",
    "VenueCheck",
    "ArchiveDepositApproval",
    "ArchiveDepositAttempt",
    "ArchiveDepositOutbox",
    "ResearchSearchSchedule",
    "ResearchSearchExecution",
    "ResearchSearchExecutionAttempt",
    "ResearchSearchExecutionResult",
    "ResearchReviewVersion",
    "ResearchReviewReleaseLink",
    "ResearchClaim",
    "ResearchClaimVersion",
    "ResearchClaimEvidenceLink",
    "ResearchClaimStanceObservation",
    "ResearchClaimAssessment",
    # Integrity Score models
    "IntegrityScore",
    # Research Engine models
    "ResearchProject",
    "ResearchDecisionEvent",
    "ResearchDecisionStream",
    "ResearchQuestion",
    "ResearchQuestionVersion",
    "ResearchProtocol",
    "ResearchProtocolVersion",
    "ProtocolDeviation",
    "ProtocolRegistrationOperation",
    "ResearchBlueprint",
    "ResearchRun",
    "RunStatus",
    "ResearchStep",
    "StepType",
    "ExecutionMode",
    "ResearchSource",
    "ResearchStageReview",
    "ResearchFulltextRequest",
    "ResearchFulltextAttempt",
    "ResearchImportReceipt",
    "ResearchImportRecord",
    "ResearchReport",
    "ResearchReportIdentifier",
    "ResearchReportObservation",
    "ResearchStudy",
    "ScreeningQueue",
    "ScreeningAssignment",
    "ScreeningObservation",
    "ScreeningSuggestion",
    "ScreeningResolution",
    # Research Pipeline
    "ResearchPipeline",
    # Evaluation models
    "EvaluationJob",
    "EvaluationMetric",
    "EvaluationDataset",
    "EvaluationThreshold",
    "EvaluationComparison",
    "EvaluationReport",
    "EvaluationStatus",
]

from .api_key import APIKey, APIKeyUsageLog  # R6-L12

__all__ += ["APIKey", "APIKeyUsageLog"]

from .search_feedback import SearchFeedback  # R6-L5

__all__ += ["SearchFeedback"]

# R6-F8: stance_classifications is queried by src/api/evidence/router.py (mounted
# in src/main.py) but was never imported here, so it stayed out of Base.metadata
# and no provisioning path — create_all or the model baseline — ever created it.
from .evidence import StanceClassificationModel, StanceEnum  # noqa: E402

__all__ += ["StanceClassificationModel", "StanceEnum"]

from .artifact import (
    Artifact,
    ArtifactLifecycleOutbox,
    ArtifactReference,
    ArtifactUpload,
    ArtifactVersion,
)
from .artifact_share import ArtifactShare, ArtifactShareAudience
from .bridge_device import BridgeDevice, WorkspaceBinding
from .harness_session import HarnessNativeRequest, HarnessSession
from .integration_context_selection import IntegrationContextSelection
from .integration_grant import IntegrationGrant, IntegrationGrantRequest
from .integration_handoff import IntegrationHandoff
from .native_artifact_intent import NativeArtifactIntent
from .tool_action import IntegrationToolAction

# GOO-686: register the realtime/WebSocket status tables on Base.metadata so
# the r6h3 model baseline creates them and the `alembic check` drift gate
# compares them (ws01_websocket_status_tables backfills existing DBs). Only
# the model classes are exported; the module's Priority / UpdateType /
# ConnectionStatus enums are deliberately left out of this namespace.
from .websocket_status import (  # noqa: E402
    ConnectionEvent,
    NotificationTemplate,
    StatusUpdate,
    WebSocketConnection,
)

__all__ += [
    "ConnectionEvent",
    "NotificationTemplate",
    "StatusUpdate",
    "WebSocketConnection",
]

__all__ += [
    "HarnessSession",
    "BridgeDevice",
    "WorkspaceBinding",
    "IntegrationGrant",
    "IntegrationGrantRequest",
    "IntegrationContextSelection",
    "IntegrationHandoff",
    "IntegrationToolAction",
    "Artifact",
    "ArtifactVersion",
    "ArtifactUpload",
    "ArtifactReference",
    "ArtifactLifecycleOutbox",
    "ArtifactShare",
    "ArtifactShareAudience",
    "NativeArtifactIntent",
]

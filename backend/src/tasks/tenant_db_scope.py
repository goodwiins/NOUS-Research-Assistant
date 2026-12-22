"""Tenant row-level security scope for Celery tasks (GOO-455).

A Celery task has no HTTP request, so it has no organization. With the
tenant DB context on and a table's enforcement on (``src/core/tenant_rls.py``),
a task that touches that table reads and writes none of its rows unless it
either enters ``db_tenant_scope(org)`` itself or is listed here.

Every entry names one task (its registered Celery name) and why it may span
organizations. Each of them reads ``documents``, ``threads``,
``chat_messages`` or ``agent_runs`` by an id taken from a trusted queue row,
or sweeps every tenant on a beat schedule. A ``task_prerun``
handler enters the exemption before the task body runs and a ``task_postrun``
handler leaves it; ``run_async`` and ``asyncio.run`` carry it into the task's
coroutine. Tasks not listed get no scope. ``run_agent_job`` is not listed:
it scopes itself to the run owner's organization, and exempts only its claim
and fail writes (``_JOB_ID_EXEMPTION`` in ``agent_run_tasks.py``).

Narrowing an entry to an organization scope is safe at any time; widening
the list needs the same review as any other cross-tenant read.
"""

from __future__ import annotations

import contextvars
from typing import Any, Dict, Mapping, Optional

from celery.signals import task_postrun, task_prerun

from src.core.tenant_rls import (
    DbTenantScope,
    enter_tenant_rls_exempt,
    reset_db_tenant_scope,
)

_PIPELINE = "document pipeline stage: loads the document named by its ProcessingJob"

CELERY_TENANT_RLS_EXEMPT_TASKS: Mapping[str, str] = {
    # src/tasks/processing_tasks.py
    "process_document_ingestion": _PIPELINE,
    "extract_text_content": _PIPELINE,
    "extract_entities": _PIPELINE,
    "generate_embeddings": _PIPELINE,
    "index_in_graph": _PIPELINE,
    "kg_extract_entities_job": _PIPELINE,
    "kg_merge_entities_job": _PIPELINE,
    "src.tasks.processing_tasks.sweep_stuck_processing_jobs": (
        "beat sweep: repairs stuck documents of every organization"
    ),
    # src/tasks/reconcile_jobs.py
    "src.tasks.reconcile_jobs.reconcile_lost_processing_jobs": (
        "beat sweep: ends lost processing jobs and their documents, all organizations"
    ),
    # src/tasks/reconcile_tasks.py
    "src.tasks.reconcile_tasks.reconcile_satellite_indexes": (
        "beat sweep: counts and redrives search/KB indexes over every organization"
    ),
    # src/tasks/bedrock_sync_tasks.py
    "src.tasks.bedrock_sync_tasks.bedrock_kb_sync_tick": (
        "beat tick: syncs the shared Bedrock KB queue, documents of every organization"
    ),
    # src/tasks/document_embedding_tasks.py
    "src.tasks.document_embedding_tasks.embed_documents": (
        "embeds the queued document ids; filters by the payload organization"
    ),
    "src.tasks.document_embedding_tasks.backfill_document_embeddings": (
        "operator backfill: organization optional, None means every organization"
    ),
    # src/tasks/document_processing_tasks.py
    "src.tasks.document_processing_tasks.retry_failed_processing": _PIPELINE,
    "src.tasks.document_processing_tasks.generate_processing_report": (
        "beat report: aggregates documents of every organization"
    ),
    # src/tasks/evaluation_tasks.py (hybrid search for the job's organization)
    "src.tasks.evaluation_tasks.run_rag_triad_evaluation": (
        "evaluation job: searches the organization stored on its EvaluationJob"
    ),
    "src.tasks.evaluation_tasks.run_batch_evaluation": (
        "evaluation job: searches the organization stored on its EvaluationJob"
    ),
    "src.tasks.evaluation_tasks.run_real_time_evaluation": (
        "evaluation job: searches the organization stored on its EvaluationJob"
    ),
    "src.tasks.evaluation_tasks.run_comparison_evaluation": (
        "evaluation job: searches the organization stored on its EvaluationJob"
    ),
    # src/tasks/research_tasks.py
    "src.tasks.research_tasks.run_extraction_matrix": (
        "matrix extraction: reads the project's documents, organization from its run row"
    ),
    # src/tasks/integration_action_tasks.py
    "src.tasks.integration_action_tasks.drain_integration_actions": (
        "beat drain: actions of every organization in one batch, each row carries its org"
    ),
    # src/tasks/search_update_tasks.py
    "src.tasks.search_update_tasks.tick": (
        "beat tick: runs saved-search connectors of every organization"
    ),
    # src/tasks/arxiv_paper_tasks.py
    "src.tasks.arxiv_paper_tasks.import_recent": (
        "arXiv import: creates and reads documents for the payload organization"
    ),
    # Threads, chat messages and agent runs (tr02_tenant_rls_chat_runs).
    # src/tasks/agent_run_tasks.py
    "src.tasks.agent_run_tasks.sweep_stale_agent_runs": (
        "beat sweep: reaps stale agent runs of every organization"
    ),
    # src/tasks/harness_dispatch.py
    "src.tasks.harness_dispatch.dispatch_harness": (
        "beat dispatch: claims and reconciles harness runs of every organization"
    ),
    # src/tasks/artifact_tasks.py
    "src.tasks.artifact_tasks.drain_artifacts": (
        "beat drain: artifact outbox rows of every organization, each names its run"
    ),
    # src/tasks/retention_tasks.py
    "src.tasks.retention_tasks.purge_soft_deleted_threads": (
        "retention purge: hard-deletes soft-deleted threads of every organization"
    ),
    # src/tasks/summarize_thread_task.py
    "tasks.summarize_thread": (
        "summarizes the one thread its payload names; threads cross organizations"
    ),
}

_tokens: Dict[str, contextvars.Token[Optional[DbTenantScope]]] = {}


def _on_task_prerun(
    task_id: Optional[str] = None, task: Any = None, **_kwargs: Any
) -> None:
    name = getattr(task, "name", None)
    reason = CELERY_TENANT_RLS_EXEMPT_TASKS.get(name or "")
    if reason is None or task_id is None:
        return
    _tokens[task_id] = enter_tenant_rls_exempt(f"celery {name}: {reason}")


def _on_task_postrun(task_id: Optional[str] = None, **_kwargs: Any) -> None:
    token = _tokens.pop(task_id or "", None)
    if token is None:
        return
    reset_db_tenant_scope(token)


def connect_signals() -> None:
    task_prerun.connect(_on_task_prerun, weak=False, dispatch_uid="tenant_rls_prerun")
    task_postrun.connect(
        _on_task_postrun, weak=False, dispatch_uid="tenant_rls_postrun"
    )


__all__ = ["CELERY_TENANT_RLS_EXEMPT_TASKS", "connect_signals"]

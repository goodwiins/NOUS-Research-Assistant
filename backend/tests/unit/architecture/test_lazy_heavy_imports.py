"""The web process and the Celery app must start without the ML stack (GOO-1181).

torch, transformers, sentence-transformers, spaCy and OpenCV cost seconds of
import time and hundreds of MB, and most processes never use them. They are
imported at their point of use. Each check runs in a fresh interpreter, because
the test process itself may already have loaded them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from packaging.version import Version

pytestmark = pytest.mark.unit

_BACKEND = Path(__file__).resolve().parents[3]
_HEAVY = ("torch", "transformers", "sentence_transformers", "spacy", "cv2")

# langchain-core imported transformers (and so torch) at module level before the
# release requirements.txt asks for. In an environment older than that floor,
# hide transformers so the check still covers this repository's own imports.
_HIDE_TRANSFORMERS = (
    "import sys; sys.modules['transformers'] = None\n"
    if Version(version("langchain-core")) < Version("1.8.4")
    else ""
)

_LOAD_WORKER = (
    "from src.tasks.celery_app import celery_app\n"
    "celery_app.loader.import_default_modules()\n"
)

# Every task the worker registers from this repository. A task missing here is
# rejected by the worker as unregistered, so a change must be deliberate.
_TASK_NAMES = {
    "extract_entities",
    "extract_text_content",
    "generate_embeddings",
    "index_in_graph",
    "kg_extract_entities_job",
    "kg_merge_entities_job",
    "process_document_ingestion",
    "src.tasks.agent_run_tasks.run_agent_job",
    "src.tasks.agent_run_tasks.sweep_stale_agent_runs",
    "src.tasks.artifact_tasks.drain_artifacts",
    "src.tasks.artifact_tasks.sweep_artifact_uploads",
    "src.tasks.arxiv_paper_tasks.import_recent",
    "src.tasks.bedrock_sync_tasks.bedrock_kb_sync_tick",
    "src.tasks.deposit_tasks.drain_deposits",
    "src.tasks.document_embedding_tasks.backfill_document_embeddings",
    "src.tasks.document_embedding_tasks.embed_documents",
    "src.tasks.document_processing_tasks.cleanup_processing_artifacts",
    "src.tasks.document_processing_tasks.generate_processing_report",
    "src.tasks.document_processing_tasks.health_check",
    "src.tasks.document_processing_tasks.retry_failed_processing",
    "src.tasks.evaluation_tasks.cleanup_old_evaluations",
    "src.tasks.evaluation_tasks.generate_evaluation_report",
    "src.tasks.evaluation_tasks.run_batch_evaluation",
    "src.tasks.evaluation_tasks.run_comparison_evaluation",
    "src.tasks.evaluation_tasks.run_rag_triad_evaluation",
    "src.tasks.evaluation_tasks.run_real_time_evaluation",
    "src.tasks.harness_dispatch.dispatch_harness",
    "src.tasks.integration_action_tasks.drain_integration_actions",
    "src.tasks.integration_action_tasks.sweep_stale_actions",
    "src.tasks.processing_tasks.cleanup_old_jobs",
    "src.tasks.processing_tasks.sweep_stuck_processing_jobs",
    "src.tasks.reconcile_jobs.reconcile_lost_processing_jobs",
    "src.tasks.reconcile_tasks.reconcile_satellite_indexes",
    "src.tasks.research_run_tasks.execute_experiment_rerun",
    "src.tasks.research_run_tasks.sweep_expired_reruns",
    "src.tasks.research_run_tasks.sweep_stale_research_runs",
    "src.tasks.research_tasks.reconcile_matrix_extractions",
    "src.tasks.research_tasks.run_extraction_matrix",
    "src.tasks.retention_tasks.purge_append_only_events",
    "src.tasks.retention_tasks.purge_soft_deleted_threads",
    "src.tasks.retention_tasks.purge_synthetic_threads",
    "src.tasks.search_update_tasks.tick",
    "tasks.summarize_thread",
    "tasks.summarize_thread_on_resolve",
}


def _run(code: str) -> object:
    """Run ``code`` in a fresh interpreter and return the JSON it prints last."""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_BACKEND,
        env={**os.environ, "PYTHONPATH": str(_BACKEND)},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    parsed: object = json.loads(result.stdout.splitlines()[-1])
    return parsed


@pytest.mark.parametrize(
    "load",
    [
        pytest.param("import src.main\n", id="web"),
        pytest.param("import src.tasks.celery_app\n", id="celery-app"),
        pytest.param(_LOAD_WORKER, id="celery-worker-and-beat"),
    ],
)
def test_start_does_not_import_the_ml_stack(load: str) -> None:
    loaded = _run(
        f"{_HIDE_TRANSFORMERS}{load}"
        "import json, sys\n"
        f"print(json.dumps([m for m in {_HEAVY!r} if sys.modules.get(m)]))"
    )
    assert loaded == []


def test_enqueue_binds_the_app_without_loading_task_modules() -> None:
    """The web path needs the bound app: some tasks use ``celery.current_app``."""
    state = _run(
        "import src.tasks.enqueue\n"
        "import json, sys\n"
        "from celery import current_app\n"
        "print(json.dumps([current_app.main, "
        "[m for m in current_app.conf.include if m in sys.modules]]))"
    )
    assert state == ["nous", []]


def test_worker_registers_exactly_the_recorded_tasks() -> None:
    registered = _run(
        f"{_LOAD_WORKER}"
        "import json\n"
        "print(json.dumps([t for t in celery_app.tasks "
        "if not t.startswith('celery.')]))"
    )
    assert isinstance(registered, list)
    assert set(registered) == _TASK_NAMES

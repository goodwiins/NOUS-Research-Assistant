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

# For the cases that load langchain-core.
_needs_lazy_langchain = pytest.mark.skipif(
    Version(version("langchain-core")) < Version("1.8.4"),
    reason=(
        "langchain-core is older than the requirements.txt floor (1.8.4) and "
        "imports transformers, and so torch, at module level itself"
    ),
)

# Resolve the app the way `celery -A src.tasks.celery_app` does. The worker
# healthcheck (`... inspect ping`) does this and no more, once a minute.
_CLI_FIND_APP = (
    "from celery.bin.celery import find_app\n"
    "app = find_app('src.tasks.celery_app')\n"
    "assert app.main == 'nous', app\n"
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
        pytest.param("import src.main\n", id="web", marks=_needs_lazy_langchain),
        pytest.param("import src.tasks.celery_app\n", id="celery-app"),
        pytest.param(_CLI_FIND_APP, id="celery-cli-probe"),
        pytest.param(
            _LOAD_WORKER, id="celery-worker-and-beat", marks=_needs_lazy_langchain
        ),
    ],
)
def test_start_does_not_import_the_ml_stack(load: str) -> None:
    loaded = _run(
        f"{load}"
        "import json, sys\n"
        f"print(json.dumps([m for m in {_HEAVY!r} if m in sys.modules]))"
    )
    assert loaded == []


@pytest.mark.parametrize(
    "load",
    [
        pytest.param("import src.tasks.enqueue\n", id="web-enqueue"),
        pytest.param(_CLI_FIND_APP, id="celery-cli-probe"),
    ],
)
def test_the_app_loads_without_its_task_modules(load: str) -> None:
    loaded = _run(
        f"{load}"
        "import json, sys\n"
        "from src.tasks.celery_app import celery_app\n"
        "assert celery_app.conf.include\n"
        "print(json.dumps([m for m in celery_app.conf.include if m in sys.modules]))"
    )
    assert loaded == []


def test_tasks_bind_to_the_app_when_first_imported_on_another_thread() -> None:
    """``celery.current_app`` is thread-local: a task module that registers on it
    binds to Celery's default app and broker when a worker thread imports it first.
    """
    owners = _run(
        "import src.tasks.enqueue\n"
        "import importlib, json, sys, threading\n"
        "from celery import Task\n"
        "from src.tasks.celery_app import celery_app\n"
        "for name in celery_app.conf.include:\n"
        "    thread = threading.Thread(target=importlib.import_module, args=(name,))\n"
        "    thread.start()\n"
        "    thread.join()\n"
        "print(json.dumps({\n"
        "    task.name: [task.app.main, task.app is celery_app,\n"
        "                task.app.conf.broker_url == celery_app.conf.broker_url]\n"
        "    for name in celery_app.conf.include\n"
        "    for task in list(vars(sys.modules[name]).values())\n"
        "    if isinstance(task, Task)\n"
        "}))"
    )
    assert isinstance(owners, dict)
    assert set(owners) == _TASK_NAMES
    wrong = {name: owner for name, owner in owners.items() if owner[0] != "nous"}
    assert wrong == {}
    assert all(owner == ["nous", True, True] for owner in owners.values())


def test_worker_registers_exactly_the_recorded_tasks() -> None:
    registered = _run(
        f"{_LOAD_WORKER}"
        "import json\n"
        "print(json.dumps([t for t in celery_app.tasks "
        "if not t.startswith('celery.')]))"
    )
    assert isinstance(registered, list)
    assert set(registered) == _TASK_NAMES

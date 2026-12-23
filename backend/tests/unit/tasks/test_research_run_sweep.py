"""GOO-1184: the stale research-run sweep must execute and record its reason.

The sweep named a column ``ResearchRun`` does not have, so every pass that had
to run failed to compile and no stale run was ever swept. These tests execute
the real statements on in-memory SQLite.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from structlog.testing import capture_logs

import src.models  # noqa: F401 - registers every mapper and foreign-key target
from src.models.research_run import ResearchRun, RunStatus
from src.tasks import research_run_tasks

pytestmark = pytest.mark.unit

STALE = timedelta(hours=3)
FRESH = timedelta(minutes=5)


def _set_sweepers(monkeypatch: pytest.MonkeyPatch, *, enabled: bool) -> None:
    monkeypatch.setattr(
        research_run_tasks,
        "get_settings",
        lambda: SimpleNamespace(SWEEPERS_ENABLED=enabled),
    )


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    ResearchRun.__table__.create(engine)  # type: ignore[attr-defined]
    sessions = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(research_run_tasks, "SessionLocal", sessions)
    _set_sweepers(monkeypatch, enabled=True)
    yield sessions
    engine.dispose()


def _seed(factory: Any, status: RunStatus, age: timedelta, **fields: Any) -> UUID:
    run_id = uuid4()
    with factory() as db:
        db.add(
            ResearchRun(
                id=run_id,
                blueprint_id=uuid4(),
                blueprint_version=1,
                status=status.value,
                updated_at=datetime.utcnow() - age,
                **fields,
            )
        )
        db.commit()
    return run_id


def _snapshot(factory: Any, run_id: UUID) -> dict[str, Any]:
    with factory() as db:
        return dict(db.get(ResearchRun, run_id).to_dict())


def test_stale_running_run_is_failed_with_its_reason_in_the_manifest(
    factory: Any,
) -> None:
    run_id = _seed(
        factory,
        RunStatus.RUNNING,
        STALE,
        reproducibility_manifest={
            "parameters_override": {"limit": 5},
            "_pause_requested": True,
            "user_pause": {"step_index": 0},
        },
    )

    assert research_run_tasks.sweep_stale_research_runs() == {"swept": 1}

    run = _snapshot(factory, run_id)
    assert run["status"] == RunStatus.FAILED.value
    assert run["completed_at"] is not None
    manifest = run["reproducibility_manifest"]
    assert manifest.pop("failure").startswith("Swept as stale: RUNNING")
    # Earlier manifest content survives; the pending pause does not.
    assert manifest == {"parameters_override": {"limit": 5}, "final_status": "failed"}


@pytest.mark.parametrize("fields", [{}, {"reproducibility_manifest": None}])
def test_stale_run_without_a_manifest_still_gets_a_reason(
    factory: Any, fields: dict[str, Any]
) -> None:
    """An unset manifest is SQL NULL; an explicit None is stored as JSON null."""
    run_id = _seed(factory, RunStatus.RUNNING, STALE, **fields)

    assert research_run_tasks.sweep_stale_research_runs() == {"swept": 1}

    manifest = _snapshot(factory, run_id)["reproducibility_manifest"]
    assert manifest["final_status"] == "failed"
    assert manifest["failure"].startswith("Swept as stale")


@pytest.mark.parametrize("stored", [[None, {"_pause_requested": True}], "corrupt"])
def test_non_object_manifest_does_not_block_the_batch(
    factory: Any, stored: Any
) -> None:
    odd = _seed(factory, RunStatus.RUNNING, STALE, reproducibility_manifest=stored)
    others = [
        _seed(factory, RunStatus.RUNNING, STALE + timedelta(hours=offset))
        for offset in (-0.5, 1)
    ]

    assert research_run_tasks.sweep_stale_research_runs() == {"swept": 3}

    for run_id in [odd, *others]:
        run = _snapshot(factory, run_id)
        assert run["status"] == RunStatus.FAILED.value
        assert set(run["reproducibility_manifest"]) == {"final_status", "failure"}


def test_disabled_sweepers_leave_stale_runs_alone(
    factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _seed(factory, RunStatus.RUNNING, STALE)
    before = _snapshot(factory, run_id)
    _set_sweepers(monkeypatch, enabled=False)

    result = research_run_tasks.sweep_stale_research_runs()

    # Same shape as sweep_stale_agent_runs and sweep_stuck_processing_jobs.
    assert result == {"skipped": "sweepers-disabled"}
    assert _snapshot(factory, run_id) == before


def test_sweep_logs_run_ids_without_manifest_content(factory: Any) -> None:
    run_id = _seed(
        factory,
        RunStatus.RUNNING,
        STALE,
        reproducibility_manifest={"parameters_override": {"q": "private-topic"}},
    )

    with capture_logs() as logs:
        research_run_tasks.sweep_stale_research_runs()

    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    assert [entry["run_ids"] for entry in warnings] == [[str(run_id)]]
    assert "private-topic" not in str(logs)


def test_one_pass_sweeps_the_oldest_batch_and_the_next_takes_the_rest(
    factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(research_run_tasks, "SWEEP_BATCH_SIZE", 2)
    # Seeded newest first, so insertion order cannot pass for age order.
    newest, middle, oldest = [
        _seed(factory, RunStatus.RUNNING, timedelta(hours=hours)) for hours in (3, 4, 5)
    ]

    def statuses() -> list[str]:
        return [_snapshot(factory, r)["status"] for r in (oldest, middle, newest)]

    assert research_run_tasks.sweep_stale_research_runs() == {"swept": 2}
    assert statuses() == ["failed", "failed", "running"]

    assert research_run_tasks.sweep_stale_research_runs() == {"swept": 1}
    assert statuses() == ["failed", "failed", "failed"]


def test_fresh_and_not_running_runs_are_untouched(factory: Any) -> None:
    _seed(factory, RunStatus.RUNNING, STALE)
    kept = [_seed(factory, RunStatus.RUNNING, FRESH)] + [
        _seed(factory, status, STALE)
        for status in RunStatus
        if status is not RunStatus.RUNNING
    ]
    before = [_snapshot(factory, run_id) for run_id in kept]

    assert research_run_tasks.sweep_stale_research_runs() == {"swept": 1}

    assert [_snapshot(factory, run_id) for run_id in kept] == before


def test_sweep_locks_the_rows_it_fails(factory: Any) -> None:
    """SQLite drops the lock clause, so check it as PostgreSQL renders it: the
    lock is what keeps a run that ends meanwhile from being overwritten.

    This checks the statement only. The behaviour, with its mutation check, is
    in test_research_run_sweep_postgres.py. Guard:
    backend/src/tasks/research_run_tasks.py:50.
    """
    statements: list[str] = []

    def record(state: Any) -> None:
        statements.append(str(state.statement.compile(dialect=postgresql.dialect())))

    event.listen(Session, "do_orm_execute", record)
    try:
        research_run_tasks.sweep_stale_research_runs()
    finally:
        event.remove(Session, "do_orm_execute", record)

    assert len(statements) == 1
    assert statements[0].endswith("FOR UPDATE SKIP LOCKED")

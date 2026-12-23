"""GOO-1184: the stale research-run sweep must execute and record its reason.

The sweep named a column ``ResearchRun`` does not have, so every pass that had
to run failed to compile and no stale run was ever swept. These tests execute
the real statements on in-memory SQLite.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import src.models  # noqa: F401 - registers every mapper and foreign-key target
from src.models.research_run import ResearchRun, RunStatus
from src.tasks import research_run_tasks

pytestmark = pytest.mark.unit

STALE = timedelta(hours=3)
FRESH = timedelta(minutes=5)


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    ResearchRun.__table__.create(engine)  # type: ignore[attr-defined]
    sessions = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(research_run_tasks, "SessionLocal", sessions)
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
    lock is what keeps a run that ends meanwhile from being overwritten."""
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

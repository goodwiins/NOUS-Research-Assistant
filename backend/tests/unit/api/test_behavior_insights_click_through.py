"""/insights ``click_through_rates.by_search_type`` is a click-through rate.

It held each type's average response time (a placeholder). It is now the
share of that type's searches with at least one click, the same definition
as ``overall``, and ``None`` when nothing was measured (GOO-761).

The rest of ``get_behavioral_insights`` uses Postgres-only SQL, so the session
runs only the search-types query, on sqlite, and answers every other
statement empty. test_behavior_insights_postgres.py covers the real SQL.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.pool import StaticPool

from src.services.quality import user_behavior_service as svc_mod
from src.services.quality.user_behavior_service import UserBehaviorService

pytestmark = pytest.mark.unit

ORG_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

_DDL = [
    "CREATE TABLE search_sessions (id TEXT PRIMARY KEY, organization_id TEXT)",
    "CREATE TABLE search_events (id TEXT PRIMARY KEY, session_id TEXT,"
    " organization_id TEXT, search_type TEXT, response_time FLOAT,"
    " clicked_results INTEGER, created_at TIMESTAMP)",
]
_ROWS = [
    "INSERT INTO search_sessions VALUES ('s-a', :a)",
    # fulltext: 4 searches, 3 clicked (one twice): 0.75
    "INSERT INTO search_events VALUES"
    " ('f1', 's-a', :a, 'fulltext', 200, 2, :t),"
    " ('f2', 's-a', :a, 'fulltext', 200, 1, :t),"
    " ('f3', 's-a', :a, 'fulltext', 200, 0, :t),"
    " ('f4', 's-a', :a, 'fulltext', 200, 1, :t)",
    # semantic: 2 searches, none clicked: 0.0, not None
    "INSERT INTO search_events VALUES"
    " ('m1', 's-a', :a, 'semantic', 500, 0, :t),"
    " ('m2', 's-a', :a, 'semantic', 500, 0, :t)",
    # hybrid: 1 search, clicked: 1.0
    "INSERT INTO search_events VALUES ('h1', 's-a', :a, 'hybrid', 300, 1, :t)",
]


class _SearchTypesSession:
    """Runs the search-types query on ``conn``; every other statement is
    answered empty, like _RecordingSession in the tenancy tests."""

    def __init__(self, conn: Connection | None, rows: list[Any] | None = None):
        self.conn = conn
        self.rows = rows

    def execute(self, statement: Any, params: Any = None) -> Any:
        if "GROUP BY e.search_type" in str(statement):
            if self.conn is not None:
                return self.conn.execute(statement, params)
            rows = self.rows or []
            return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: None)
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

    def close(self) -> None:
        pass


def _patch(monkeypatch: pytest.MonkeyPatch, session: _SearchTypesSession) -> None:
    def get_db_sync() -> Iterator[Any]:
        yield session

    monkeypatch.setattr(svc_mod, "get_db_sync", get_db_sync)


async def test_by_search_type_is_the_share_of_clicked_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        for ddl in _DDL:
            conn.execute(text(ddl))
        for sql in _ROWS:
            conn.execute(
                text(sql), {"a": ORG_A, "t": datetime.utcnow() - timedelta(hours=1)}
            )

    with engine.connect() as conn:
        _patch(monkeypatch, _SearchTypesSession(conn))
        insights = await UserBehaviorService().get_behavioral_insights(ORG_A)

    assert insights["click_through_rates"]["by_search_type"] == {
        "fulltext": 0.75,
        "semantic": 0.0,
        "hybrid": 1.0,
    }
    assert insights["search_types_distribution"] == {
        "fulltext": {"count": 4, "avg_response_time": 200.0},
        "semantic": {"count": 2, "avg_response_time": 500.0},
        "hybrid": {"count": 1, "avg_response_time": 300.0},
    }


async def test_an_unmeasured_click_through_rate_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GOO-761: a NULL average is no measurement, not a 0 rate."""
    row = SimpleNamespace(
        search_type="semantic", count=0, avg_response_time=None, click_through_rate=None
    )
    _patch(monkeypatch, _SearchTypesSession(None, [row]))

    insights = await UserBehaviorService().get_behavioral_insights(ORG_A)

    assert insights["click_through_rates"]["by_search_type"] == {"semantic": None}

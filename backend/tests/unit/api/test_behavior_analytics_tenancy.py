"""Cross-org isolation for behavior analytics (review of GOO-644 / #2207).

Once ``POST /events`` works, a client-supplied ``search_query_id`` (no FK on
``search_events``) could point an org-B event at an org-A search query, and
org-A content-usage analytics joined events only through ``search_queries``,
so it counted org-B activity. Closed on both sides:

* write: ``track_search_event`` rejects a ``search_query_id`` that is malformed
  (422) or not in the caller's org (404), and the session lookup is scoped;
* read: ``_query_content_usage`` and the /insights top-documents query
  (``_query_top_documents``) filter events, sessions and queries by org.

The write-side service tests run against real tables (GOO-677): a mock that
returns a row for any filter can't catch a dropped org predicate.

``POST /sessions`` also returned another user's session for a reused token;
it now derives a caller-bound server ID for every candidate the caller does not own.
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Iterator, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.quality import user_behavior as ub
from src.models.quality_metrics import SearchEvent, SearchSession
from src.models.search import SearchQuery, SearchType
from src.models.user import User, UserRole
from src.schemas.quality_metrics import AnalyticsExportRequest
from src.services.quality import user_behavior_service as svc_mod
from src.services.quality.user_behavior_service import UserBehaviorService

pytestmark = pytest.mark.unit

ORG_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
ORG_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
# Ids start with a letter on purpose: SQLite gives a column typed UUID numeric
# affinity, so an all-digit hex id would read back as a float.
USER_A = "a1111111-1111-1111-1111-111111111111"
USER_B = "b2222222-2222-2222-2222-222222222222"
QUERY_A = "aaaaaaaa-0000-0000-0000-00000000000a"
QUERY_B = "bbbbbbbb-0000-0000-0000-00000000000b"
EVENT: dict[str, Any] = {
    "session_id": "tok",
    "query": "q",
    "search_type": "fulltext",
    "results_count": 1,
    "response_time": 10.0,
}


def _caller(user: str, org: str) -> Any:
    return SimpleNamespace(id=user, role=UserRole.ADMIN, organization_id=org)


# ---- read side: real SQL against a minimal schema ---------------------------

_DDL = [
    "CREATE TABLE documents (id TEXT PRIMARY KEY, title TEXT, organization_id TEXT)",
    "CREATE TABLE search_queries (id TEXT PRIMARY KEY, organization_id TEXT)",
    "CREATE TABLE search_results (id TEXT PRIMARY KEY, document_id TEXT,"
    " search_query_id TEXT)",
    "CREATE TABLE search_sessions (id TEXT PRIMARY KEY, user_id TEXT,"
    " organization_id TEXT)",
    "CREATE TABLE search_events (id TEXT PRIMARY KEY, session_id TEXT,"
    " search_query_id TEXT, user_id TEXT, organization_id TEXT,"
    " clicked_results INTEGER, results_count INTEGER, created_at TIMESTAMP)",
]


@pytest.fixture
def db() -> Iterator[Session]:
    # One shared in-memory connection usable from any thread: the export route
    # runs _query_content_usage in a worker thread (asyncio.to_thread).
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        for ddl in _DDL:
            conn.execute(text(ddl))
    session = sessionmaker(bind=engine)()
    now = datetime.utcnow()
    rows: list[tuple[str, dict[str, Any]]] = [
        ("INSERT INTO documents VALUES ('doc-a', 'A paper', :a)", {}),
        ("INSERT INTO search_queries VALUES ('q-a', :a)", {}),
        ("INSERT INTO search_results VALUES ('r-a', 'doc-a', 'q-a')", {}),
        ("INSERT INTO search_sessions VALUES ('s-a', :ua, :a)", {}),
        ("INSERT INTO search_sessions VALUES ('s-b', :ub, :b)", {}),
        # one legitimate org-A event ...
        (
            "INSERT INTO search_events VALUES"
            " ('e-a', 's-a', 'q-a', :ua, :a, 1, 3, :t)",
            {},
        ),
        # ... and two org-B events forged onto org-A's search query
        (
            "INSERT INTO search_events VALUES"
            " ('e-b1', 's-b', 'q-a', :ub, :b, 1, 3, :t)",
            {},
        ),
        (
            "INSERT INTO search_events VALUES"
            " ('e-b2', 's-b', 'q-a', :ub, :b, 1, 3, :t)",
            {},
        ),
        # an older org-A document, used only by the export-window tests
        ("INSERT INTO documents VALUES ('doc-old', 'Old paper', :a)", {}),
        ("INSERT INTO search_queries VALUES ('q-old', :a)", {}),
        ("INSERT INTO search_results VALUES ('r-old', 'doc-old', 'q-old')", {}),
        (
            "INSERT INTO search_events VALUES"
            " ('e-old', 's-a', 'q-old', :ua, :a, 0, 2, :old)",
            {},
        ),
    ]
    params = {
        "a": ORG_A,
        "b": ORG_B,
        "ua": USER_A,
        "ub": USER_B,
        "t": now,
        "old": now - timedelta(days=20),
    }
    for sql, extra in rows:
        session.execute(text(sql), {**params, **extra})
    session.commit()
    yield session
    session.close()


def test_org_b_events_do_not_reach_org_a_content_usage(db: Session) -> None:
    rows = ub._query_content_usage(db, ORG_A, days_back=7, limit=10)

    assert len(rows) == 1
    row = rows[0]
    assert row["document_id"] == "doc-a"
    assert row["access_count"] == 1  # only USER_A, not the org-B user
    assert row["search_appearances"] == 1
    assert row["total_clicks"] == 1


def test_org_b_sees_nothing_of_org_a_documents(db: Session) -> None:
    assert ub._query_content_usage(db, ORG_B, days_back=7, limit=10) == []


def _top_documents(db: Session, org: str) -> list[Any]:
    now = datetime.utcnow()
    return svc_mod._query_top_documents(
        db, org, now - timedelta(days=7), now + timedelta(minutes=1)
    )


def test_insights_top_documents_ignore_forged_org_b_events(db: Session) -> None:
    rows = _top_documents(db, ORG_A)

    assert [(r.id, r.unique_users, r.access_count) for r in rows] == [
        ("doc-a", 1, 1)  # USER_A's one event, not the two forged org-B ones
    ]


def test_insights_top_documents_for_org_b_are_empty(db: Session) -> None:
    assert _top_documents(db, ORG_B) == []


# ---- write side: service, against real tables -------------------------------


@pytest.fixture
def orm_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    """Real search_sessions / search_queries / search_events tables, two orgs.

    Each org has its own session token and search query. ``get_db_sync`` hands
    the service a fresh session per call, like production.
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models: tuple[Any, ...] = (SearchSession, SearchQuery, SearchEvent)
    for model in models:
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    with factory() as seed:
        for user, org, token in ((USER_A, ORG_A, "tok-a"), (USER_B, ORG_B, "tok-b")):
            seed.add(
                SearchSession(
                    session_id=token,
                    user_id=uuid.UUID(user),
                    organization_id=uuid.UUID(org),
                )
            )
        for qid, user, org in ((QUERY_A, USER_A, ORG_A), (QUERY_B, USER_B, ORG_B)):
            seed.add(
                SearchQuery(
                    id=uuid.UUID(qid),
                    query_text="q",
                    search_type=SearchType.KEYWORD,
                    user_id=uuid.UUID(user),
                    organization_id=uuid.UUID(org),
                )
            )
        seed.commit()

    def get_db_sync() -> Iterator[Session]:
        yield factory()

    monkeypatch.setattr(svc_mod, "get_db_sync", get_db_sync)
    yield factory
    engine.dispose()


def _track(token: str, user: str, org: str, query_id: str) -> Any:
    return UserBehaviorService().track_search_event(
        **{**EVENT, "session_id": token},
        user_id=user,
        organization_id=org,
        search_query_id=query_id,
    )


def _events(factory: sessionmaker[Session]) -> list[SearchEvent]:
    with factory() as s:
        return list(s.query(SearchEvent).all())


async def test_foreign_search_query_id_writes_nothing(
    orm_db: sessionmaker[Session],
) -> None:
    # Org B's own session, but org A's search query: must not be planted.
    event = await _track("tok-b", USER_B, ORG_B, QUERY_A)

    assert event is None
    assert _events(orm_db) == []
    with orm_db() as s:
        session = s.query(SearchSession).filter_by(session_id="tok-b").one()
        assert session.search_count == 0


async def test_own_search_query_id_is_recorded_in_own_org(
    orm_db: sessionmaker[Session],
) -> None:
    event = await _track("tok-b", USER_B, ORG_B, QUERY_B)

    assert event is not None
    [stored] = _events(orm_db)
    assert stored.search_query_id == uuid.UUID(QUERY_B)
    assert stored.organization_id == uuid.UUID(ORG_B)
    with orm_db() as s:
        session = s.query(SearchSession).filter_by(session_id="tok-b").one()
        assert stored.session_id == session.id
        assert session.search_count == 1


async def test_another_orgs_session_token_writes_nothing(
    orm_db: sessionmaker[Session],
) -> None:
    # Org B caller presenting org A's session token (and org A's query).
    assert await _track("tok-a", USER_B, ORG_B, QUERY_A) is None
    assert _events(orm_db) == []


async def test_malformed_search_query_id_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_db = MagicMock()
    monkeypatch.setattr(svc_mod, "get_db_sync", get_db)

    with pytest.raises(ValueError):
        await UserBehaviorService().track_search_event(
            **EVENT,
            user_id=USER_A,
            organization_id=ORG_A,
            search_query_id="not-a-uuid",
        )
    get_db.assert_not_called()


# ---- write side: routes -----------------------------------------------------


async def test_events_route_malformed_ids_are_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ub.user_behavior_service,
        "track_search_event",
        AsyncMock(side_effect=ValueError("badly formed hexadecimal UUID string")),
    )
    with pytest.raises(HTTPException) as ei:
        await ub.track_search_event(
            event_data={**EVENT, "search_query_id": "nope"},
            current_user=_caller(USER_A, ORG_A),
        )
    assert ei.value.status_code == 422
    assert "hexadecimal" not in str(ei.value.detail)  # no raw exception text


def _sessions_db(existing: Any) -> MagicMock:
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = existing
    return db


@pytest.mark.parametrize("other_org", [ORG_A, ORG_B])
def test_foreign_and_unused_session_candidates_have_same_response(
    other_org: str,
) -> None:
    other = SimpleNamespace(
        session_id="tok",
        user_id=uuid.UUID(USER_B),
        organization_id=uuid.UUID(other_org),
    )
    generated_id = ub._caller_session_id(_caller(USER_A, ORG_A), "tok")
    created_at = datetime(2026, 12, 10)

    def create_with(existing: Any) -> tuple[dict[str, str], MagicMock]:
        db = _sessions_db(existing)
        db.refresh.side_effect = lambda session: setattr(
            session, "created_at", created_at
        )
        response = ub.create_search_session(
            session_data={"session_id": "tok"},
            current_user=_caller(USER_A, ORG_A),
            db=db,
        )
        return response, db

    foreign_response, foreign_db = create_with(other)
    unused_response, unused_db = create_with(None)

    assert (
        foreign_response
        == unused_response
        == {
            "session_id": generated_id,
            "status": "created",
            "created_at": created_at.isoformat(),
        }
    )
    assert generated_id != "tok"
    assert len(generated_id) == 64
    assert generated_id != ub._caller_session_id(_caller(USER_B, other_org), "tok")
    assert foreign_db.add.call_args.args[0].session_id == generated_id
    assert unused_db.add.call_args.args[0].session_id == generated_id
    foreign_db.commit.assert_called_once()
    unused_db.commit.assert_called_once()


def test_create_session_returns_callers_own_existing_session() -> None:
    mine = SimpleNamespace(
        session_id="tok",
        user_id=uuid.UUID(USER_A),
        organization_id=uuid.UUID(ORG_A),
    )
    resp = ub.create_search_session(
        session_data={"session_id": "tok"},
        current_user=_caller(USER_A, ORG_A),
        db=_sessions_db(mine),
    )
    assert resp == {"session_id": "tok", "status": "existing"}


# Mutation verified: disabling the derived-ID ownership lookup at
# backend/src/api/quality/user_behavior.py:161 changes a retry from `existing`
# to `created`; restoring the guard passes.
# Run from backend/: pytest -q tests/unit/api/test_behavior_analytics_tenancy.py::test_create_session_retry_uses_the_same_caller_bound_id
def test_create_session_retry_uses_the_same_caller_bound_id() -> None:
    generated_id = ub._caller_session_id(_caller(USER_A, ORG_A), "tok")
    mine = SimpleNamespace(
        session_id=generated_id,
        user_id=uuid.UUID(USER_A),
        organization_id=uuid.UUID(ORG_A),
    )
    db = _sessions_db(None)
    db.query.return_value.filter.return_value.first.side_effect = [None, mine]
    db.refresh.side_effect = lambda session: setattr(
        session, "created_at", datetime(2026, 12, 10)
    )

    response = ub.create_search_session(
        session_data={"session_id": "tok"},
        current_user=_caller(USER_A, ORG_A),
        db=db,
    )

    assert response == {"session_id": generated_id, "status": "existing"}
    assert db.query.call_count == 2
    db.add.assert_not_called()


def test_create_session_foreign_candidate_survives_global_unique_constraint() -> None:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SearchSession.__table__.create(engine)
    caller = cast(
        User, SimpleNamespace(id=uuid.UUID(USER_A), organization_id=uuid.UUID(ORG_A))
    )
    with Session(engine) as db:
        db.add(
            SearchSession(
                session_id="tok",
                user_id=uuid.UUID(USER_B),
                organization_id=uuid.UUID(ORG_B),
            )
        )
        db.commit()

        created = ub.create_search_session(
            session_data={"session_id": "tok"}, current_user=caller, db=db
        )
        retried = ub.create_search_session(
            session_data={"session_id": "tok"}, current_user=caller, db=db
        )

        assert created["status"] == "created"
        assert created["session_id"] != "tok"
        assert retried == {"session_id": created["session_id"], "status": "existing"}
        assert db.query(SearchSession).count() == 2
        assert db.query(SearchSession).filter_by(session_id="tok").one().user_id == (
            uuid.UUID(USER_B)
        )
    engine.dispose()


def test_create_session_missing_token_is_422() -> None:
    with pytest.raises(HTTPException) as ei:
        ub.create_search_session(
            session_data={},
            current_user=_caller(USER_A, ORG_A),
            db=_sessions_db(None),
        )
    assert ei.value.status_code == 422


def test_create_session_rejects_overlong_candidate_before_query() -> None:
    db = _sessions_db(None)
    with pytest.raises(HTTPException) as ei:
        ub.create_search_session(
            session_data={"session_id": "x" * 101},
            current_user=_caller(USER_A, ORG_A),
            db=db,
        )
    assert ei.value.status_code == 422
    db.query.assert_not_called()


def test_cutoff_uses_days_back() -> None:
    # Guard the window the read helper applies (shared by both routes).
    db = MagicMock()
    db.execute.return_value.fetchall.return_value = []
    ub._query_content_usage(db, ORG_A, days_back=3, limit=5)
    params = db.execute.call_args.args[1]
    assert params["org_id"] == ORG_A
    assert datetime.utcnow() - params["cutoff_date"] >= timedelta(days=3) - timedelta(
        seconds=5
    )


# ---- export honours its date window (GOO-677 / API2B-2) ---------------------


def _export(data_type: str, start: datetime, end: datetime, fmt: str) -> Any:
    return AnalyticsExportRequest(
        data_type=data_type,
        start_date=start,
        end_date=end,
        format=fmt,
        filters=None,
        include_metadata=True,
    )


async def test_export_content_usage_uses_start_and_end_date(db: Session) -> None:
    now = datetime.utcnow()
    resp = await ub.export_behavior_data(
        export_request=_export(
            "content_usage", now - timedelta(days=30), now - timedelta(days=10), "json"
        ),
        background_tasks=BackgroundTasks(),
        current_user=_caller(USER_A, ORG_A),
        db=db,
    )

    # Only the 20-day-old event is inside [start, end); today's doc-a is not.
    assert [r["document_id"] for r in resp["data"]["content_usage"]] == ["doc-old"]
    assert resp["format"] == "json"


async def test_export_content_usage_as_csv(db: Session) -> None:
    now = datetime.utcnow()
    resp = await ub.export_behavior_data(
        export_request=_export(
            "content_usage", now - timedelta(days=30), now - timedelta(days=10), "csv"
        ),
        background_tasks=BackgroundTasks(),
        current_user=_caller(USER_A, ORG_A),
        db=db,
    )

    assert resp["format"] == "csv"
    rows = list(csv.DictReader(io.StringIO(resp["data"]["content_usage"])))
    assert [r["document_id"] for r in rows] == ["doc-old"]
    assert rows[0]["title"] == "Old paper"


# ---- one foreign row per table: every org predicate is load-bearing (GOO-691)
#
# The fixtures above put a forged event *and* its session in org B, so the
# event and session predicates cover for each other and the document / query
# predicates are never exercised. Each case below adds one chain whose only
# foreign row is in the named table, so dropping that one predicate fails.


def _engine() -> Any:
    return create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


def _seed(engine: Any, ddl: list[str], rows: list[str], **params: Any) -> None:
    with engine.begin() as conn:
        for statement in ddl:
            conn.execute(text(statement))
        for statement in rows:
            conn.execute(text(statement), params)


_TOP_DOCS_BASE = [
    "INSERT INTO documents VALUES ('doc-a', 'A paper', :a)",
    "INSERT INTO search_queries VALUES ('q-a', :a)",
    "INSERT INTO search_results VALUES ('r-a', 'doc-a', 'q-a')",
    "INSERT INTO search_sessions VALUES ('s-a', :ua, :a)",
    "INSERT INTO search_events VALUES ('e-a', 's-a', 'q-a', :ua, :a, 1, 3, :t)",
]
_TOP_DOCS_FOREIGN = {
    # an org-A query lists an org-B document
    "documents": [
        "INSERT INTO documents VALUES ('doc-x', 'B paper', :b)",
        "INSERT INTO search_results VALUES ('r-x', 'doc-x', 'q-a')",
    ],
    # an org-A event points at an org-B query that lists an org-A document
    "search_queries": [
        "INSERT INTO search_queries VALUES ('q-x', :b)",
        "INSERT INTO search_results VALUES ('r-x', 'doc-a', 'q-x')",
        "INSERT INTO search_events VALUES ('e-x', 's-a', 'q-x', :ua, :a, 1, 3, :t)",
    ],
    # an org-B event on an org-A session and query
    "search_events": [
        "INSERT INTO search_events VALUES ('e-x', 's-a', 'q-a', :ua, :b, 1, 3, :t)",
    ],
    # an org-A event on an org-B session
    "search_sessions": [
        "INSERT INTO search_sessions VALUES ('s-x', :ub, :b)",
        "INSERT INTO search_events VALUES ('e-x', 's-x', 'q-a', :ub, :a, 1, 3, :t)",
    ],
}


@pytest.mark.parametrize("foreign_table", sorted(_TOP_DOCS_FOREIGN))
def test_top_documents_ignore_a_single_foreign_row(foreign_table: str) -> None:
    engine = _engine()
    _seed(
        engine,
        _DDL,
        _TOP_DOCS_BASE + _TOP_DOCS_FOREIGN[foreign_table],
        a=ORG_A,
        b=ORG_B,
        ua=USER_A,
        ub=USER_B,
        t=datetime.utcnow(),
    )
    db = sessionmaker(bind=engine)()

    rows = _top_documents(db, ORG_A)

    assert [(r.id, r.unique_users, r.access_count) for r in rows] == [("doc-a", 1, 1)]


_PATTERNS_DDL = [
    "CREATE TABLE users (id TEXT PRIMARY KEY, first_name TEXT, last_name TEXT,"
    " organization_id TEXT)",
    "CREATE TABLE search_sessions (id TEXT PRIMARY KEY, user_id TEXT,"
    " organization_id TEXT, start_time TIMESTAMP)",
    "CREATE TABLE search_events (id TEXT PRIMARY KEY, session_id TEXT,"
    " organization_id TEXT, response_time FLOAT, clicked_results INTEGER,"
    " user_rating FLOAT)",
]
_PATTERNS_BASE = [
    "INSERT INTO users VALUES (:ua, 'Ada', 'A', :a)",
    "INSERT INTO users VALUES (:ub, 'Bo', 'B', :b)",
    "INSERT INTO search_sessions VALUES ('s-a', :ua, :a, :inside)",
    "INSERT INTO search_events VALUES ('e-a', 's-a', :a, 100, 1, 4)",
]
_PATTERNS_FOREIGN = {
    # an org-B user owns an org-A session
    "users": [
        "INSERT INTO search_sessions VALUES ('s-x', :ub, :a, :inside)",
        "INSERT INTO search_events VALUES ('e-x', 's-x', :a, 100, 1, 4)",
    ],
    # USER_A's session filed under org B
    "search_sessions": [
        "INSERT INTO search_sessions VALUES ('s-x', :ua, :b, :inside)",
        "INSERT INTO search_events VALUES ('e-x', 's-x', :a, 100, 1, 4)",
    ],
    # an org-B event on USER_A's org-A session
    "search_events": [
        "INSERT INTO search_events VALUES ('e-x', 's-a', :b, 100, 1, 4)",
    ],
    # a session just before the window ...
    "before_start": [
        "INSERT INTO search_sessions VALUES ('s-x', :ua, :a, :before)",
        "INSERT INTO search_events VALUES ('e-x', 's-x', :a, 100, 1, 4)",
    ],
    # ... and one exactly at its exclusive end
    "at_end": [
        "INSERT INTO search_sessions VALUES ('s-x', :ua, :a, :end)",
        "INSERT INTO search_events VALUES ('e-x', 's-x', :a, 100, 1, 4)",
    ],
}
_WINDOW_START = datetime(2026, 11, 1)
_WINDOW_END = datetime(2026, 11, 8)


@pytest.mark.parametrize("case", sorted(_PATTERNS_FOREIGN))
async def test_behavior_patterns_ignore_a_single_foreign_or_out_of_window_row(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine()
    _seed(
        engine,
        _PATTERNS_DDL,
        _PATTERNS_BASE + _PATTERNS_FOREIGN[case],
        a=ORG_A,
        b=ORG_B,
        ua=USER_A,
        ub=USER_B,
        inside=datetime(2026, 11, 3),
        before=_WINDOW_START - timedelta(seconds=1),
        end=_WINDOW_END,
    )
    factory = sessionmaker(bind=engine)

    def get_db_sync() -> Iterator[Session]:
        yield factory()

    monkeypatch.setattr(svc_mod, "get_db_sync", get_db_sync)

    patterns = await UserBehaviorService().identify_behavior_patterns(
        ORG_A, min_sessions=1, start_date=_WINDOW_START, end_date=_WINDOW_END
    )

    users = [
        (u["user_id"], u["session_count"], u["search_count"])
        for rows in patterns.values()
        for u in rows
    ]
    assert users == [(USER_A, 1, 1)]


# ---- every query that reads search_events filters the event's org (GOO-691)
#
# The /insights and trends queries use Postgres-only SQL, so the behaviour is
# proven in test_behavior_insights_postgres.py; this runs everywhere and pins
# the predicate (inside the ON clause for LEFT JOINs, so sessions without
# events still count).


class _RecordingSession:
    def __init__(self, statements: list[str]) -> None:
        self.statements = statements

    def execute(self, statement: Any, params: Any = None) -> Any:
        self.statements.append(str(statement))
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

    def close(self) -> None:
        pass


def _event_queries(statements: list[str]) -> list[str]:
    return [" ".join(s.split()) for s in statements if "search_events e" in s]


async def _record(
    monkeypatch: pytest.MonkeyPatch, call: Any, *args: Any, **kwargs: Any
) -> list[str]:
    statements: list[str] = []

    def get_db_sync() -> Iterator[Any]:
        yield _RecordingSession(statements)

    monkeypatch.setattr(svc_mod, "get_db_sync", get_db_sync)
    await call(*args, **kwargs)
    return _event_queries(statements)


def _assert_event_org_filtered(queries: list[str]) -> None:
    assert queries
    for sql in queries:
        if "LEFT JOIN search_events e" in sql:
            assert (
                "LEFT JOIN search_events e ON s.id = e.session_id"
                " AND e.organization_id = :org_id" in sql
            ), sql
        else:
            assert "e.organization_id = :org_id" in sql, sql


async def test_insights_queries_filter_the_event_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = UserBehaviorService()
    queries = await _record(monkeypatch, service.get_behavioral_insights, ORG_A)

    assert len(queries) >= 7  # engagement, queries, types, hours, docs, ...
    _assert_event_org_filtered(queries)


async def test_trends_queries_filter_the_event_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = UserBehaviorService()
    queries = await _record(monkeypatch, service.get_behavior_trends, ORG_A)

    _assert_event_org_filtered(queries)

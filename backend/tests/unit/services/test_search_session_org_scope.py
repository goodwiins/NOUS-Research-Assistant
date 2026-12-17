"""track_search_session / record_search_event must scope by the caller's org.

session_id is globally unique (SearchSession.session_id String unique=True), so
looking it up by session_id alone let a caller mutate another tenant's session
(bump updated_at / search_count / response-time counters). Both lookups are now
org-scoped; track_search_session additionally rejects a session_id owned by a
different org rather than colliding on the unique insert.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit

from src.services.quality import quality_metrics_service as qms_mod

svc = qms_mod.quality_metrics_service


class _Query:
    """Minimal chainable stub: records the filter clause count, returns preset."""

    def __init__(self, result):
        self._result = result
        self.filters = None

    def filter(self, *clauses):
        self.filters = clauses
        return self

    def first(self):
        return self._result


def _db(query_results):
    """db.query(...) returns successive _Query stubs from query_results."""
    db = MagicMock()
    db.queries = [_Query(r) for r in query_results]
    db.query.side_effect = db.queries
    return db


async def test_track_updates_only_own_org_session(monkeypatch):
    own = MagicMock(user_id="u")  # org-scoped lookup finds the caller's own session
    db = _db([object(), own])
    monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([db]))
    await svc.track_search_session(
        session_id="s1", user_id="u", organization_id="org-A"
    )
    assert own.updated_at is not None
    db.commit.assert_called_once()


async def test_track_rejects_session_owned_by_other_org(monkeypatch):
    # User belongs to org, org-scoped lookup misses, unscoped lookup conflicts.
    db = _db([object(), None, object()])
    monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([db]))
    with pytest.raises(ValueError):
        await svc.track_search_session(
            session_id="foreign", user_id="u", organization_id="org-A"
        )
    db.add.assert_not_called()
    db.commit.assert_not_called()


async def test_track_creates_when_truly_new(monkeypatch):
    # User belongs to org; neither an org-owned nor foreign session exists.
    db = _db([object(), None, None])
    monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([db]))
    await svc.track_search_session(
        session_id="brand-new", user_id="u", organization_id="org-A"
    )
    db.add.assert_called_once()
    assert db.add.call_args.args[0].user_id == "u"
    db.commit.assert_called_once()


async def test_track_rejects_user_outside_session_organization(monkeypatch):
    db = _db([None])  # User.id + User.organization_id lookup misses.
    monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([db]))
    with pytest.raises(ValueError, match="outside organization"):
        await svc.track_search_session(
            session_id="new", user_id="foreign-user", organization_id="org-A"
        )
    db.add.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_called_once()
    member_predicates = " ".join(map(str, db.queries[0].filters))
    assert "users.id" in member_predicates
    assert "users.organization_id" in member_predicates
    assert "users.is_active" in member_predicates
    assert "users.is_deleted" in member_predicates


async def test_track_rejects_session_owned_by_another_user_in_same_org(monkeypatch):
    peer_session = MagicMock(user_id="peer")
    db = _db([object(), peer_session])
    monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([db]))
    with pytest.raises(ValueError, match="another user"):
        await svc.track_search_session(
            session_id="peer-session", user_id="caller", organization_id="org-A"
        )
    db.add.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_called_once()


async def test_record_event_rejects_foreign_session_before_insert(monkeypatch):
    # The public session token must resolve inside the caller's organization.
    db = _db([None])  # org-scoped session lookup returns None
    monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([db]))
    with pytest.raises(ValueError, match="not found"):
        await svc.record_search_event(
            session_id="foreign",
            query="q",
            search_type="hybrid",
            results_count=1,
            response_time=1.0,
            user_id="u",
            organization_id="org-A",
        )
    db.add.assert_not_called()
    db.commit.assert_not_called()


async def test_record_event_links_owner_and_database_session_id(monkeypatch):
    session = MagicMock(id="row-uuid", user_id="u", search_count=0)
    session.total_response_time = 0.0
    db = _db([session])
    monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([db]))
    await svc.record_search_event(
        session_id="public-session-token",
        query="q",
        search_type="hybrid",
        results_count=1,
        response_time=12.5,
        user_id="u",
        organization_id="org-A",
    )
    event = db.add.call_args.args[0]
    assert event.session_id == "row-uuid"
    assert session.search_count == 1
    assert session.avg_response_time == 12.5
    db.add.assert_called_once()
    db.commit.assert_called_once()


async def test_record_event_rejects_another_user_on_existing_session(monkeypatch):
    db = _db([MagicMock(user_id="peer")])
    monkeypatch.setattr(qms_mod, "get_db_sync", lambda: iter([db]))
    with pytest.raises(ValueError, match="another user"):
        await svc.record_search_event(
            session_id="peer-session",
            query="q",
            search_type="hybrid",
            results_count=1,
            response_time=1.0,
            user_id="caller",
            organization_id="org-A",
        )
    db.add.assert_not_called()
    db.commit.assert_not_called()

"""GOO-807: per-user behavior metrics report a user with no timed search as a
null average response time, not 0 ms, and a measured 0 stays 0."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, List

import pytest

from src.services.quality.user_behavior_service import (
    BehaviorPattern,
    UserBehaviorMetrics,
    UserBehaviorService,
    _measured,
)

pytestmark = pytest.mark.unit

USER = "11111111-1111-1111-1111-111111111111"


def _session() -> SimpleNamespace:
    start = datetime(2026, 11, 20, 12, 0, 0)
    return SimpleNamespace(start_time=start, end_time=start + timedelta(minutes=2))


def _event(response_time: float) -> SimpleNamespace:
    return SimpleNamespace(
        response_time=response_time,
        clicked_results=1,
        results_count=5,
        query="q",
        search_type="hybrid",
        user_rating=None,
    )


def _metrics(sessions: List[Any], events: List[Any]) -> UserBehaviorMetrics:
    return UserBehaviorService()._calculate_behavior_metrics(USER, sessions, events, 30)


def test_measured_keeps_zero_and_none() -> None:
    assert _measured(0.0) == 0.0
    assert _measured(0.0) is not None
    assert _measured(None) is None


def test_sessions_without_searches_have_no_average() -> None:
    metrics = _metrics([_session()], [])

    assert metrics.avg_response_time is None
    assert metrics.behavior_pattern is BehaviorPattern.CASUAL_USER


def test_empty_metrics_have_no_average() -> None:
    metrics = UserBehaviorService()._create_empty_behavior_metrics(USER)

    assert metrics.avg_response_time is None


def test_searches_timed_at_zero_average_zero() -> None:
    metrics = _metrics([_session()], [_event(0.0), _event(0.0)])

    assert metrics.avg_response_time == 0.0
    assert metrics.avg_response_time is not None


@pytest.mark.parametrize("search_count", [0, 25])
def test_classification_skips_response_time_rules_without_data(
    search_count: int,
) -> None:
    # click_rate > 0.7 would make a fast user EFFICIENT_USER; with no timed
    # search both response-time rules are skipped and CASUAL_USER applies.
    pattern = UserBehaviorService()._classify_user_behavior(
        session_count=3,
        search_count=search_count,
        avg_response_time=None,
        click_rate=0.9,
        avg_rating=None,
    )

    assert pattern is BehaviorPattern.CASUAL_USER

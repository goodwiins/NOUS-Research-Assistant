"""The graph diagram endpoint must not return internal exception text."""

import logging
from unittest.mock import patch

import pytest

from src.services.agent.visualization import get_graph_mermaid

_INTERNAL_DETAIL = "graph build failed at /srv/app/internal_module.py:42 on host db-7"


def _raise_internal_error() -> None:
    raise RuntimeError(_INTERNAL_DETAIL)


def test_graph_mermaid_failure_returns_generic_label(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        patch(
            "src.services.agent.graph.build_agent_graph",
            side_effect=_raise_internal_error,
        ),
        caplog.at_level(logging.ERROR, logger="src.services.agent.visualization"),
    ):
        diagram = get_graph_mermaid()

    assert diagram == 'graph TD\n  error["Failed to generate graph"]'
    assert "internal_module.py" not in diagram
    assert "db-7" not in diagram
    # The detail stays available to operators in the server log.
    assert any(
        record.exc_info and _INTERNAL_DETAIL in str(record.exc_info[1])
        for record in caplog.records
    )

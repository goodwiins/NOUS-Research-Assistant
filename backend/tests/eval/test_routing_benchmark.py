"""Contracts for the local and LangSmith routing benchmark."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.eval.routing_benchmark import (
    Row,
    dataset_examples,
    examples,
    predict,
    score,
    summarize,
)


@pytest.mark.parametrize(
    "row",
    [row for row in examples() if row["inputs"]["stage"] == "policy"],
    ids=lambda r: r["inputs"]["case_id"],
)
def test_fast_path_policy(row: Row) -> None:
    actual = predict(row["inputs"])
    assert actual["route"] == row["outputs"]["route"], actual


def test_dataset_contract() -> None:
    rows = examples()
    assert len({r["id"] for r in rows}) == len(rows)
    assert len({r["inputs"]["case_id"] for r in rows}) == len(rows)
    assert [r["id"] for r in rows] == [r["id"] for r in examples()]
    assert not any("messages" in row["inputs"] for row in rows)


@pytest.mark.parametrize("expected, scored", [(None, False), ([], True)])
def test_no_tool_reference_differs_from_no_tools(
    expected: list[str] | None, scored: bool
) -> None:
    result = score(
        {"stage": "graph"},
        {"intent": "general", "tool_calls": ["unexpected"]},
        {"intent": "general", "expected_tools": expected},
    )
    scores = {s["key"]: s["score"] for s in result["results"]}
    assert scores == (
        {"intent_match": 1, "tool_subset_match": 0} if scored else {"intent_match": 1}
    )


def test_incomplete_or_drifted_dataset_is_never_overwritten() -> None:
    rows = examples()[:2]
    client = Mock()
    bad_data: list[list[Row]] = [
        [],
        [rows[0]] * 2,
        [rows[0], {**rows[1], "outputs": {}}],
    ]
    for data in bad_data:
        client.list_examples.return_value = [SimpleNamespace(**r) for r in data]
        with pytest.raises(ValueError):
            dataset_examples(client, rows)
    client.create_examples.assert_not_called()


def test_reports_wrong_route_missing_and_duplicate_results() -> None:
    rows = examples()[:2]
    wrong = {**rows[0], "prediction": {"route": "graph"}}
    bad_results: list[list[Row]] = [[], [wrong], [wrong, wrong]]
    for results in bad_results:
        with pytest.raises(ValueError):
            summarize(rows, results)
    result = summarize(rows, [wrong, {**rows[1], "prediction": {"route": "graph"}}])
    assert result["metrics"]["route_match"] == {"passed": 1, "scored": 2}
    assert result["failures"][0]["case"] == "hello_rag"

"""Offline checks for the live research runner and trace audit."""

import json
import os
import unittest
from typing import Any
from unittest.mock import patch

import calibration
import deep_dev


class DeepAgentTests(unittest.TestCase):
    def test_dev_only(self) -> None:
        settings = dict(
            ENVIRONMENT="dev",
            LANGSMITH_PROJECT=deep_dev.PROJECT,
            LANGSMITH_ENDPOINT=deep_dev.ENDPOINT,
            LANGSMITH_WORKSPACE_ID=deep_dev.WORKSPACE,
            LANGSMITH_TRACING="true",
        )
        with patch.dict(os.environ, settings, clear=True):
            deep_dev.require_dev()
            for key in (*settings, "LANGCHAIN_PROJECT", "LANGSMITH_AGENT_ID"):
                with self.subTest(key=key), patch.dict(os.environ, {key: "production"}):
                    with self.assertRaises(RuntimeError):
                        deep_dev.require_dev()

    def test_single_numeric_score_and_categorical_verdicts(self) -> None:
        status = deep_dev.score_status
        self.assertEqual(status("a", dict(n=1, avg=1, min=0, max=0)), "pass")
        self.assertEqual(status("a", dict(values={"pass": 1})), "pass")
        skip = dict(values={"not_applicable": 1})
        self.assertEqual(status("nous selected page scope", skip), "skip")
        for stats in (
            skip,
            {},
            dict(n=1, avg=0),
            dict(n=2, avg=1),
            dict(n=1, avg=1, errors=1),
            dict(values={"fail": 1}),
        ):
            self.assertEqual(status("rag_groundedness", stats), "issue")

    def test_real_child_evidence_is_required(self) -> None:
        ids, question = deep_dev.CASES["retrieval"]
        root = calibration.graph(question, "Result [Doc 1]")
        m = calibration.message
        root["outputs"]["messages"][1:1] = [
            m(
                "ai",
                tool_calls=[
                    {
                        "id": "c",
                        "name": "task",
                        "args": {"subagent_type": "paper-reader"},
                    }
                ],
            ),
            m("tool", "Result", tool_call_id="c"),
        ]
        root["outputs"]["retrieved_contexts"] = [
            dict(
                source=ids[0],
                title="wrapped\ntitle",
                abstract="paper text",
                content="wrapped\ntitle\npaper text",
            )
        ]

        def row(
            uid: str, parent: str | None, kind: str, name: str, **extra: Any
        ) -> dict[str, Any]:
            return dict(
                run_id=uid,
                trace_id="root",
                parent_run_id=parent,
                run_type=kind,
                name=name,
                custom_metadata=dict(
                    runtime="deepagents",
                    case="retrieval",
                    synthetic=True,
                    thread_id="t",
                ),
                end_time="2026-01-01",
                **extra,
            )

        parent = row("root", None, "chain", deep_dev.ROOT, outputs=root["outputs"])
        read = row(
            "read",
            "child",
            "tool",
            "read_papers",
            outputs={"output": {"content": "wrapped\ntitle\npaper text"}},
        )
        evidence = {
            "retrieved_papers": [
                dict(
                    source=ids[0],
                    label="[Doc 1]",
                    title="wrapped\ntitle",
                    abstract="paper text",
                )
            ]
        }
        tool = dict(type="tool", tool_call_id="c", content=json.dumps(evidence))
        inputs = {"messages": [[{"kwargs": {"type": "human"}}, {"kwargs": tool}]]}
        rows = [
            parent,
            row(
                "task", "root", "tool", "task", inputs={"subagent_type": "paper-reader"}
            ),
            row("child", "task", "chain", "paper-reader"),
            read,
            row(
                "model",
                "root",
                "llm",
                "model",
                inputs=inputs,
                start_time="2026-01-02",
                token_usage={"total_tokens": 20},
            ),
            row("reader", "child", "llm", "model", token_usage={"total_tokens": 30}),
        ]
        self.assertIs(deep_dev.verify_trace("root", rows), parent)
        for field in (
            {"content": "summary only"},
            {"content": "{}"},
            {"tool_call_id": "another"},
        ):
            with patch.dict(tool, field), self.assertRaises(ValueError):
                deep_dev.verify_trace("root", rows)
        for model_change in (dict(inputs={}), dict(start_time="2025-01-01")):
            with patch.dict(rows[-2], model_change), self.assertRaises(ValueError):
                deep_dev.verify_trace("root", rows)
        for change in (
            dict(parent_run_id="root"),
            dict(outputs={"output": {"content": "other"}}),
            dict(error="timeout"),
            dict(trace_id="other"),
            dict(parent_run_id="read"),
        ):
            with self.subTest(change=change), patch.dict(read, change):
                with self.assertRaises(ValueError):
                    deep_dev.verify_trace("root", rows)
        with self.assertRaises(ValueError):
            deep_dev.verify_trace("root", rows[:-1])

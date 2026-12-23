"""Check frozen replay, evidence parity and middleware without calling a provider."""

import json
import sys
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from freeze import expand_abstracts
from grounding import SearchLog, build_reader, search_payload
from paired import FrozenSearch
from paired_audit import pairs
from paired_judge import (
    SUFFICIENCY,
    history,
    separate_sufficiency,
    source_input,
    source_key,
)
from paired_report import FIELDS, attach_sufficiency, tally
from passages import enrich, normalize, select_passages
from research_cases import cases


def fixture(i: int) -> dict[str, Any]:
    papers = [
        dict(
            id=f"2401.0000{n}v1",
            title=f"Paper {n}",
            abstract=f"Evidence {n}",
            published="2024-01-01",
        )
        for n in (1, 2)
    ]
    return dict(
        i=i,
        question=cases[i][3],
        calls=[dict(args=dict(query="test"), data=dict(papers=papers))],
    )


class PairTests(unittest.TestCase):
    def test_duplicate_missing_or_unmatched_rows(self) -> None:
        bank = [fixture(i) for i in range(20)]
        rows = [
            dict(r, arm=agent, build="a", id=f"{agent}-{r['i']}")
            for r in bank
            for agent in ("nous", "deep")
        ]
        self.assertEqual(len(pairs(rows, bank)), 20)
        for bad in (
            rows[:-1],
            rows + [rows[0]],
            rows[:-1] + [rows[0]],
            rows[:-1] + [dict(rows[-1], calls=[])],
            rows[:-1] + [dict(rows[-1], build="b")],
        ):
            with self.assertRaises(ValueError):
                pairs(bad, bank)

    def test_blind_judge_receives_actual_calls_and_same_payload(self) -> None:
        row = dict(
            fixture(0),
            arm="hidden-name",
            answer="answer",
            attempts=[dict(args=dict(query="topic"))],
        )
        messages = json.loads(history(row))
        self.assertEqual(json.loads(messages[2]["content"]), FrozenSearch(row).payload)
        self.assertEqual(messages[1]["tool_calls"][0]["args"], {"query": "topic"})
        self.assertNotIn("hidden-name", history(row))

    def test_grades_require_two_complete_passes(self) -> None:
        rows = [{"id": "a"}]
        ratings = [
            dict(
                id="a",
                judge=n,
                repeat=k,
                reason="Valid",
                scores=dict.fromkeys(fields, "pass"),
            )
            for n, fields in enumerate(FIELDS)
            for k in (1, 2)
        ]
        self.assertEqual(len(tally(rows, ratings)), 2)
        for bad in (
            ratings[1:],
            ratings + [ratings[0]],
            ratings[1:] + [dict(ratings[0], reason="")],
        ):
            with self.assertRaises(ValueError):
                tally(rows, bad)

    def test_sufficiency_uses_only_question_and_visible_papers(self) -> None:
        one = dict(fixture(0), id="a", arm="nous", answer="unseen", attempts=[])
        two = dict(
            fixture(0),
            id="b",
            arm="deep",
            answer="different",
            attempts=[{"args": {"query": "ignored"}}],
        )
        two["calls"][0]["data"]["papers"].reverse()
        two["calls"][0]["args"]["query"] = "other"
        self.assertEqual(source_key(one), source_key(two))
        self.assertEqual(set(json.loads(source_input(one))), {"question", "papers"})
        self.assertNotIn("unseen", source_input(one))
        self.assertNotEqual(source_key(one), source_key(fixture(1)))
        label = dict(
            source_key=source_key(one),
            reason="Missing the comparison",
            scores={SUFFICIENCY: "fail"},
        )
        scores: dict[tuple[str, int], dict[str, str]] = {
            (uid, n): {} for uid in ("a", "b") for n in (1, 2)
        }
        attach_sufficiency([one, two], scores, [label])
        self.assertEqual([v[SUFFICIENCY] for v in scores.values()], ["fail"] * 4)
        for bad in (
            [],
            [label, label],
            [dict(label, scores={SUFFICIENCY: "not_applicable"})],
        ):
            with self.assertRaises(ValueError):
                attach_sufficiency([one, two], {}, bad)
        two["calls"][0]["data"]["papers"][0]["abstract"] = "Changed"
        with self.assertRaises(ValueError):
            attach_sufficiency([one, two], {}, [label])

    def test_source_criterion_is_absent_from_answer_judge(self) -> None:
        schema: dict[str, Any] = dict(
            required=[SUFFICIENCY, "citation_support"],
            properties={SUFFICIENCY: {"type": "string"}, "citation_support": {}},
        )
        shared = separate_sufficiency([{}, {}, {"schema": schema}])
        self.assertEqual(schema["required"], ["citation_support"])
        self.assertNotIn(SUFFICIENCY, schema["properties"])
        self.assertEqual(shared["required"], [SUFFICIENCY])
        self.assertEqual(shared["properties"][SUFFICIENCY]["enum"], ["pass", "fail"])

    def test_log_cache_hits_and_denied_attempts(self) -> None:
        search = FrozenSearch(fixture(0))
        with self.assertRaises(ValueError):
            search.evidence()
        expected = search.lookup(dict(query="test"))
        for _ in range(3):
            self.assertEqual(search.lookup(dict(query='ti:"Paper 1"')), expected)
        self.assertEqual(search.evidence(), expected)
        self.assertIn("error", search.lookup(dict(query="one more")))
        self.assertEqual(len(search.attempts), 5)
        self.assertEqual(
            search.evidence()["searches"][-1]["error"], "Search budget exhausted"
        )
        self.assertEqual(
            [r["cached"] for r in search.attempts[:4]], [False, True, True, True]
        )


class PassageTests(unittest.TestCase):
    def test_body_text_is_page_linked_and_shared_with_judges(self) -> None:
        row = fixture(0)
        papers = row["calls"][0]["data"]["papers"]
        text = "Retrieval noise can cause incorrect evidence selection. " * 14
        docs = {
            p["id"]: dict(
                id=p["id"],
                sha256="test",
                pages=[
                    dict(page=1, text="arXiv:" + p["id"] + "\n" + text),
                    dict(page=2, text=text),
                    dict(page=3, text="References\n" + text),
                ],
            )
            for p in papers
        }
        updated = enrich(row, docs)
        self.assertNotIn("passages", papers[0])
        self.assertNotEqual(source_key(row), source_key(updated))
        model = FrozenSearch(updated).payload
        source = json.loads(source_input(updated))
        for actual, judged in zip(model["papers"], source["papers"], strict=True):
            self.assertEqual(actual["passages"], judged["passages"])
            (passage,) = actual["passages"]
            self.assertEqual(passage["page"], 2)
            self.assertIn(passage["text"], normalize(text))
        updated["attempts"] = [dict(args=dict(query="q"))]
        updated["answer"] = "ignored"
        self.assertEqual(json.loads(json.loads(history(updated))[2]["content"]), model)
        del updated["calls"][0]["data"]["papers"][0]["passages"]
        with self.assertRaises(ValueError):
            FrozenSearch(updated)
        docs[papers[0]["id"]]["pages"][0]["text"] = "arXiv:2401.00001v2"
        with self.assertRaises(ValueError):
            enrich(row, docs)

    def test_no_body_evidence_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            select_passages(
                0,
                [
                    dict(page=1, text="retrieval " * 100),
                    dict(page=2, text="unrelated " * 60),
                ],
            )


class FullAbstractTests(unittest.IsolatedAsyncioTestCase):
    async def test_expand_exact_versions_and_preserve_all_other_fields(self) -> None:
        row = fixture(0)
        row["calls"].append(dict(args={"query": "empty"}, data={"papers": []}))
        old = source_key(row)
        expected = json.loads(json.dumps(row))
        papers = expected["calls"][0]["data"]["papers"]
        for paper in papers:
            paper["abstract"] += "\nFull text"
        service = AsyncMock()
        service.__aenter__.return_value = service
        service.get_papers_by_ids.return_value = list(reversed(papers))
        module = SimpleNamespace(ArXivIngestionService=lambda: service)
        with patch.dict(sys.modules, {"src.services.arxiv.arxiv_service": module}):
            await expand_abstracts([row])
        self.assertEqual(row, expected)
        self.assertNotEqual(source_key(row), old)
        service.get_papers_by_ids.assert_awaited_once_with([p["id"] for p in papers])

    async def test_reject_partial_or_changed_evidence_before_mutating(self) -> None:
        row = fixture(0)
        first, last = row["calls"][0]["data"]["papers"]
        service = AsyncMock()
        service.__aenter__.return_value = service
        module = SimpleNamespace(ArXivIngestionService=lambda: service)
        with patch.dict(sys.modules, {"src.services.arxiv.arxiv_service": module}):
            for other in (
                [],
                [first],
                [dict(last, id="2401.00002v2")],
                [dict(last, abstract="different")],
                [dict(last, title="other")],
                [dict(last, published="2023-01-01")],
            ):
                service.get_papers_by_ids.return_value = [
                    dict(first, abstract="Evidence 1 continued"),
                    *other,
                ]
                with self.assertRaises(ValueError):
                    await expand_abstracts([row])
                self.assertEqual(row, fixture(0))


class MiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_cache_respects_filters_and_logs_denials(self) -> None:
        execute = AsyncMock(return_value=fixture(0)["calls"][0]["data"])
        log = SearchLog(execute)
        await log.lookup({"query": "test"})
        cached = await log.lookup({"query": 'ti:"Paper 1"'})
        self.assertEqual([p["title"] for p in cached["papers"]], ["Paper 1"])
        self.assertEqual(execute.await_count, 1)
        await log.lookup({"query": 'ti:"Paper 1"', "published_after": "2025-01-01"})
        self.assertEqual(execute.await_count, 2)
        execute.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await log.lookup({"query": "another"})
        await log.lookup({"query": "denied"})
        self.assertEqual(execute.await_count, 3)
        self.assertEqual(
            [a["error"] for a in search_payload(log.calls)["searches"]][-2:],
            ["TimeoutError", "Search budget exhausted"],
        )

    async def test_registered_wrapper_replaces_only_parent_input(self) -> None:
        modules = {
            "deepagents": SimpleNamespace(create_deep_agent=lambda **kwargs: kwargs),
            "langchain.agents.middleware": SimpleNamespace(wrap_model_call=lambda f: f),
        }
        with patch.dict(sys.modules, modules):
            config = build_reader(
                "model",
                "tool",
                lambda: {"retrieved_papers": [{"abstract": "Original"}]},
            )
        request = Mock()
        task = SimpleNamespace(
            type="ai",
            tool_calls=[
                dict(name="task", id="1", args=dict(subagent_type="paper-reader"))
            ],
        )
        summary = SimpleNamespace(
            type="tool", tool_call_id="1", status="success", content="Wrong"
        )
        summary.model_copy = lambda update: SimpleNamespace(**update)
        request.messages = [SimpleNamespace(type="human"), task, summary]
        handler = AsyncMock()
        await config["middleware"][0](request, handler)
        handler.assert_awaited_once_with(request.override.return_value)
        actual = request.override.call_args.kwargs["messages"][-1].content
        self.assertEqual(
            json.loads(actual), {"retrieved_papers": [{"abstract": "Original"}]}
        )
        self.assertEqual(summary.content, "Wrong")


class MatrixTests(unittest.TestCase):
    def test_judge_is_independent_of_openai_candidate(self) -> None:
        from paired_judge import build_judge

        settings = SimpleNamespace(
            NOUS_LLM_PROVIDER="openai",
            AZURE_OPENAI_CHAT_ENDPOINT="https://judge.openai.azure.com",
            AZURE_OPENAI_CHAT_API_KEY="test",
            AZURE_OPENAI_CHAT_API_VERSION="test",
        )
        azure = Mock()
        with patch.dict(
            sys.modules,
            {
                "src.core.config": SimpleNamespace(get_settings=lambda: settings),
                "langchain_openai": SimpleNamespace(AzureChatOpenAI=azure),
            },
        ):
            build_judge()
            self.assertEqual(azure.call_args.kwargs["azure_deployment"], "gpt-5.4-mini")
            settings.AZURE_OPENAI_CHAT_API_KEY = settings.AZURE_OPENAI_API_KEY = ""
            with self.assertRaises(ValueError):
                build_judge()

    def test_matrix_rejects_changed_inputs_and_duplicate_arms(self) -> None:
        from paired import ARMS
        from paired_audit import matched_cases

        bank = [fixture(i) for i in range(20)]
        rows = [
            dict(r, arm=a, build="one", id=f"{a}-{r['i']}") for a in ARMS for r in bank
        ]
        self.assertEqual(len(matched_cases(rows, bank, ARMS)), 20)
        for bad in (
            rows[:-1],
            rows + [rows[0]],
            rows[:-1] + [dict(rows[-1], calls=[])],
        ):
            with self.assertRaises(ValueError):
                matched_cases(bad, bank, ARMS)

    def test_price_avoids_double_counting_cache_tokens(self) -> None:
        from matrix_report import estimate

        u: dict[str, Any] = dict(
            input_tokens=100,
            output_tokens=5,
            total_tokens=105,
            input_token_details=dict(cache_read=60, cache_creation=30),
        )
        self.assertAlmostEqual(
            estimate({"gpt-6-luna": u}) * 1e6,
            10 * 0.1 + 60 * 0.01 + 30 * 0.125 + 5 * 0.5,
        )
        u["input_token_details"]["cache_creation"] = 50
        with self.assertRaises(ValueError):
            estimate({"gpt-6-luna": u})

    def test_wrong_provider_and_missing_hybrid_step_are_rejected(self) -> None:
        from paired_audit import verify_route

        model = dict(
            start_time="1",
            custom_metadata=dict(ls_provider="openai", ls_model_name="gpt-6-luna"),
        )
        for arm in ("azure", "hybrid", "fast"):
            with self.assertRaisesRegex(ValueError, "route"):
                verify_route(dict(arm=arm), [model], FrozenSearch(fixture(0)))

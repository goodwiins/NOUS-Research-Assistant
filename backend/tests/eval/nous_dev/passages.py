"""Add page-linked body passages only where the frozen abstracts fell short."""

import asyncio
import hashlib
import json
import logging
import re
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

from deep_dev import require_dev
from paired_judge import SUFFICIENCY, source_key
from research_cases import cases

# Query expansions for the research aspects in research_cases.py, by question.
# No answer text, judge rationale or model identity is used to rank passages.
ASPECTS = {
    1: "grounding hallucination irrelevant noise mismatch incorrect failure limitation inaccurate error misleading retrieval selection",
    5: "assumption distribution stationary probabilistic prediction multiscale intermittent uncertainty seasonality forecasting horizon",
    6: "heterogeneity heterogeneous non-iid communication bandwidth overhead compression transmitted quantization clients bits",
    8: "query queries candidate representation similarity embedding encoder ranking matching modality fusion index",
    9: "retrieval indexing inverted latency effectiveness efficiency mrr recall top-k ranking token query sparse dense",
    11: "inference acceleration speedup compression throughput flops parameter latency student pruning efficiency runtime accuracy",
    13: "unlabeled representation pretext contrastive masked pretraining reconstruction augmentation objective encoder transfer downstream",
    14: "structured table row column cell question answer context reasoning schema evidence extraction retrieval",
    15: "latency runtime seconds throughput sampling inference speed hardware gpu steps nfe batch milliseconds",
    16: "statistically significance significant confidence interval bootstrap variance standard deviation p-value trials seeds",
    17: "energy kwh electricity power carbon watt gpu training hours consumption emissions hardware",
    18: "evaluation benchmark dataset corpus test set bleu wmt baselines translation results english german",
    19: "retention longitudinal causal causality online randomized engagement users feedback long-term experiment intervention",
    20: "latency real-time smartphone device mobile inference runtime speed memory hardware streaming rtf deployment decoding parameters wer recognition",
}


def normalize(text: str) -> str:
    return " ".join(text.split())


def select_passages(index: int, pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank overlapping body windows, keeping up to two distinct PDF pages."""
    topic = cases[index][3].split(" Use only")[0].lower()
    query = set(re.findall(r"[a-z]{5,}", topic)) - set(
        "arxiv search relevant papers compare choose their across years requested explain comparison results".split()
    )
    aspect = ASPECTS.get(index + 1, " ".join(sorted(query))).split()
    ranked = []
    bibliography = False
    for page in pages:
        number = page["page"]
        if number == 1:
            continue
        lines = []
        for line in page["text"].splitlines():
            if re.fullmatch(
                r"(?i)\s*(?:\d+\.?\s*)?(?:references|bibliography)\s*", line
            ):
                bibliography = True
            elif re.match(r"^(?:Appendix\b|[A-Z]\s+[A-Z][a-z]+\s)", line):
                bibliography = False
            if not bibliography:
                lines.append(line)
        # Never splice text across a skipped section.
        original = normalize(page["text"])
        words = normalize(" ".join(lines)).split()
        best = None
        for start in range(0, len(words), 48):
            text = " ".join(words[start : start + 116])
            if len(text) < 210 or text not in original or len(text) > 1300:
                continue
            if (
                any(not ch.isprintable() for ch in text)
                or sum(ch.isalpha() for ch in text) < len(text) * 0.57
            ):
                continue
            low = text.lower()
            hits = sum(bool(re.search(r"\b" + re.escape(term), low)) for term in aspect)
            if not hits:
                continue
            topical = len(query.intersection(re.findall(r"[a-z]+", low)))
            specific = sum(
                bool(re.search(r"\b" + re.escape(term), low)) for term in aspect[:5]
            )
            score = 4 * hits + 4 * specific + min(topical, 5)
            if best is None or score > best[0]:
                best = (score, number, text)
        if best:
            ranked.append(best)
    if not ranked:
        raise ValueError(f"No relevant body passage for case {index+1}")
    return [
        dict(page=n, text=text)
        for _, n, text in sorted(ranked, key=lambda v: (-v[0], v[1]))[:2]
    ]


def enrich(row: dict[str, Any], documents: dict[str, dict[str, Any]]) -> dict[str, Any]:
    result = deepcopy(row)
    for call in result["calls"]:
        for paper in call["data"].get("papers", []):
            document = documents[paper["id"]]
            first = normalize(document["pages"][0]["text"]).lower()
            stamps = re.findall(r"arxiv:\s*(\d{4}\.\d{4,5}v\d+)", first)
            matches = (
                paper["id"] in stamps
                if stamps
                else normalize(paper["title"]).lower() in first
            )
            if document["id"] != paper["id"] or not matches:
                raise ValueError("Wrong arXiv version")
            paper["passages"] = select_passages(row["i"], document["pages"])
            paper["pdf_sha256"] = document["sha256"]
    return result


async def main(directory: Path, output: Path) -> None:
    require_dev()
    logging.disable(logging.CRITICAL)
    from langsmith import tracing_context

    from src.services.arxiv.arxiv_service import ArXivIngestionService

    def read(name: str) -> list[dict[str, Any]]:
        return [
            json.loads(line) for line in (directory / name).read_text().splitlines()
        ]

    rows = read("frozen.jsonl")
    grades = read("sufficiency.jsonl")
    if any(
        p.get("passages")
        for r in rows
        for c in r["calls"]
        for p in c["data"].get("papers", [])
    ):
        raise ValueError("Expected an abstract-only baseline")
    labels = {s["source_key"]: s["scores"][SUFFICIENCY] for s in grades}
    if (
        len(labels) != len(grades)
        or set(labels) != {source_key(r) for r in rows}
        or set(labels.values()) - {"pass", "fail"}
        or sorted(r["i"] for r in rows) != list(range(len(cases)))
    ):
        raise ValueError("Expected complete matching baseline evidence and labels")
    output.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory() as cache,
        tracing_context(enabled=False),
        (output / "targets.jsonl").open("w") as targets,
    ):
        async with ArXivIngestionService({"arxiv_download_dir": cache}) as service:
            for row in rows:
                if labels[source_key(row)] == "fail":
                    documents = {}
                    for call in row["calls"]:
                        for paper in call["data"].get("papers", []):
                            uid = paper["id"]
                            raw = await service.download_paper_pdf(uid)
                            if not raw:
                                raise ValueError(f"Missing PDF for {uid}")
                            record = await service.extract_pdf_content(raw)
                            documents[uid] = dict(
                                id=uid,
                                sha256=hashlib.sha256(raw).hexdigest(),
                                pages=record["page_texts"],
                            )
                            await asyncio.sleep(3.1)
                    row = enrich(row, documents)
                    print(json.dumps(row, ensure_ascii=False), file=targets)
                print(json.dumps(row, ensure_ascii=False), flush=True)
    # Persist unchanged labels separately so only the new source sets need grading.
    with (output / "controls.jsonl").open("w") as controls:
        for item in grades:
            if labels[item["source_key"]] == "pass":
                print(json.dumps(item), file=controls)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))

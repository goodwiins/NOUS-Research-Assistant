# Each task requires live retrieval. The time periods and required operations
# are specified before execution, independently of any returned papers.
topics = [
    (
        "retrieval augmented generation",
        "failure modes in grounding or evidence selection",
    ),
    ("vision language models", "how visual information affects the task"),
    ("mixture of experts", "the computational bottleneck addressed"),
    ("reinforcement learning from human feedback", "the role of feedback in alignment"),
    ("time series forecasting", "the kind of prediction problem and assumptions"),
    ("federated learning", "how data heterogeneity or communication is handled"),
    ("long context language models", "a limitation of processing long inputs"),
    ("multimodal retrieval", "how queries and candidate items are represented"),
]
dual = [
    (
        "dense passage retrieval",
        "sparse retrieval",
        "selecting a first-stage retriever",
    ),
    (
        "speech recognition",
        "speech translation",
        "building a multilingual transcription system",
    ),
    ("knowledge distillation", "model pruning", "reducing inference cost"),
    (
        "graph neural networks",
        "graph transformers",
        "choosing an architecture for relational data",
    ),
    (
        "contrastive learning",
        "masked image modeling",
        "learning representations from unlabeled images",
    ),
    (
        "document question answering",
        "table question answering",
        "handling evidence in structured documents",
    ),
]
windows = [
    ("diffusion models", 2023, "relative inference speed on identical hardware"),
    (
        "large language model evaluation",
        2024,
        "whether a measured gain is statistically significant",
    ),
    ("image segmentation", 2022, "the total training energy in kWh"),
    ("neural machine translation", 2021, "a direct comparison on the same test set"),
    ("recommendation systems", 2024, "the long-term causal effect on user retention"),
    ("automatic speech recognition", 2023, "real-world latency on a phone"),
]
common = (
    " Use only search_arxiv and the results you actually obtain. Cite each paper with its arXiv ID. "
    "Separate evidence from inference, flag missing information, and do not infer from a title alone. "
    "If retrieval is insufficient, say so. Use at most four searches and 180 words. Do not ingest or save anything."
)
cases: list[tuple[str, int, int | None, str]] = []
for topic, aim in topics:
    cases.append(
        (
            "contrast",
            1,
            None,
            f"Search arXiv across all years for {topic}. Choose two distinct relevant papers. Compare their research aims and what the excerpts say about {aim}. Give one limitation of the comparison."
            + common,
        )
    )
for a, b, aim in dual:
    cases.append(
        (
            "dual",
            2,
            None,
            f"Search arXiv separately for {a} and {b} across all years. Choose one relevant paper from each search. Contrast their approaches for {aim}. Explain one decision the results can support and one they cannot."
            + common,
        )
    )
for topic, year, gap in windows:
    cases.append(
        (
            "window",
            1,
            year,
            f"Search arXiv for {topic} submitted in {year} only. Choose two distinct papers within that year and report each submission date. Compare their aims. Do the returned excerpts establish {gap}? Explain what additional evidence would be necessary."
            + common,
        )
    )


def queries(index: int) -> list[str]:
    """Return the preselected topic(s), independent of agent answers."""
    if index < len(topics):
        return [topics[index][0]]
    if index < len(topics) + len(dual):
        return list(dual[index - len(topics)][:2])
    return [windows[index - len(topics) - len(dual)][0]]

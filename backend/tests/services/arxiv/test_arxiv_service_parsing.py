"""Tests for arXiv Atom parsing fixes and the id_list batch lookup.

Pins four behaviors ported from studying arxiv.py's handling of API quirks:

1. Pre-2007 archive-qualified IDs ("math/0309136v1") keep their prefix —
   the old ``split("/")[-1]`` dropped it, breaking the PDF URL and dedup key.
2. ``primary_category`` comes from the explicit ``<arxiv:primary_category>``
   element, not a guess from ``categories[0]``.
3. The DOI falls back to the ``<arxiv:doi>`` element when the feed carries no
   rel-doi ``<link>``.
4. ``get_papers_by_ids`` fetches N papers in one request and drops the error
   entries arXiv returns (as a 200 Atom feed) for invalid IDs.
5. ``search_papers`` retries an empty page once when totalResults says more
   remain, instead of silently truncating the scan.
"""

import hashlib
from datetime import datetime
from typing import Any, cast

import pytest
from defusedxml import ElementTree as ET

from src.services.arxiv.arxiv_service import (
    ArXivIngestionService,
    ArxivRateGated,
    ArxivSearchBudgetExceeded,
    ArxivSearchIncomplete,
)

pytestmark = pytest.mark.unit

_NAMESPACES = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}


def _feed(entries: str, total: int = 1) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:arxiv="http://arxiv.org/schemas/atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <opensearch:totalResults>{total}</opensearch:totalResults>
  {entries}
</feed>"""


def _entry(
    entry_id: str = "http://arxiv.org/abs/1706.03762v5",
    extra: str = "",
) -> str:
    return f"""<entry>
    <id>{entry_id}</id>
    <title>Attention Is All You Need</title>
    <summary>The Transformer.</summary>
    <published>2017-06-12T17:57:34Z</published>
    <updated>2017-06-12T17:57:34Z</updated>
    <author><name>Ashish Vaswani</name></author>
    <category term="cs.CL"/>
    <category term="cs.LG"/>
    {extra}
  </entry>"""


def _parse_single(entry_xml: str) -> dict:
    root = ET.fromstring(_feed(entry_xml))
    entry = root.find("atom:entry", _NAMESPACES)
    assert entry is not None
    return ArXivIngestionService()._parse_arxiv_entry(entry, _NAMESPACES)


class TestEntryParsing:
    def test_new_style_id_keeps_version(self) -> None:
        paper = _parse_single(_entry())
        assert paper["id"] == "1706.03762v5"

    def test_old_style_id_keeps_archive_prefix(self) -> None:
        paper = _parse_single(_entry(entry_id="http://arxiv.org/abs/math/0309136v1"))
        assert paper["id"] == "math/0309136v1"

    def test_primary_category_from_element_not_first_category(self) -> None:
        # Explicit primary (cs.LG) differs from the first <category> (cs.CL).
        paper = _parse_single(
            _entry(
                extra='<arxiv:primary_category term="cs.LG"/>',
            )
        )
        assert paper["primary_category"] == "cs.LG"

    def test_primary_category_falls_back_to_first_category(self) -> None:
        paper = _parse_single(_entry())
        assert paper["primary_category"] == "cs.CL"

    def test_doi_from_element_when_no_doi_link(self) -> None:
        paper = _parse_single(_entry(extra="<arxiv:doi>10.1000/xyz123</arxiv:doi>"))
        assert paper["links"]["doi"] == "https://doi.org/10.1000/xyz123"

    def test_doi_link_wins_over_element(self) -> None:
        paper = _parse_single(
            _entry(
                extra=(
                    '<link title="doi" href="https://dx.doi.org/10.1000/link"/>'
                    "<arxiv:doi>10.1000/element</arxiv:doi>"
                )
            )
        )
        assert paper["links"]["doi"] == "https://dx.doi.org/10.1000/link"


class TestGetPapersByIds:
    @pytest.mark.asyncio
    async def test_batch_respects_supplied_rate_gate_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock

        svc = ArXivIngestionService()
        request = AsyncMock(return_value=_feed(_entry(), total=1))
        monkeypatch.setattr(svc, "_make_async_request", request)
        await svc.get_papers_by_ids(["1706.03762"], max_gate_wait_s=0.75)
        assert request.await_args.kwargs["max_gate_wait_s"] == 0.75

    @pytest.mark.asyncio
    async def test_batches_ids_into_one_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        calls = []

        async def _fake_request(url: str, params: dict) -> str:
            calls.append(params)
            return _feed(
                _entry() + _entry(entry_id="http://arxiv.org/abs/math/0309136v1"),
                total=2,
            )

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        papers = await svc.get_papers_by_ids(["1706.03762", "math/0309136"])

        assert len(calls) == 1
        assert calls[0]["id_list"] == "1706.03762,math/0309136"
        assert [p["id"] for p in papers] == ["1706.03762v5", "math/0309136v1"]

    @pytest.mark.asyncio
    async def test_drops_error_entries_for_invalid_ids(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()

        async def _fake_request(url: str, params: dict) -> str:
            # arXiv reports an invalid ID as a normal entry whose id points
            # at api/errors — HTTP 200, no /abs/ segment.
            return _feed(
                _entry()
                + _entry(
                    entry_id=(
                        "http://arxiv.org/api/errors#" "incorrect_id_format_for_bogus"
                    )
                ),
                total=2,
            )

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        papers = await svc.get_papers_by_ids(["1706.03762", "bogus"])
        assert [p["id"] for p in papers] == ["1706.03762v5"]

    @pytest.mark.asyncio
    async def test_empty_input_short_circuits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()

        async def _boom(url: str, params: dict) -> str:  # pragma: no cover
            raise AssertionError("should not be called")

        monkeypatch.setattr(svc, "_make_async_request", _boom)
        assert await svc.get_papers_by_ids([]) == []


class TestPdfCachePath:
    def test_old_style_id_stays_in_cache_directory(self) -> None:
        svc = ArXivIngestionService()
        path = svc._pdf_cache_path("math/0309136v1")
        expected = hashlib.sha256(b"math/0309136v1").hexdigest()
        assert path.name == f"{expected}.pdf"
        assert path.parent == svc.download_dir

    def test_new_style_id_has_stable_hex_name(self) -> None:
        svc = ArXivIngestionService()
        path = svc._pdf_cache_path("1706.03762v5")
        expected = hashlib.sha256(b"1706.03762v5").hexdigest()
        assert path.name == f"{expected}.pdf"

    def test_path_like_input_cannot_escape_cache_directory(self) -> None:
        svc = ArXivIngestionService()
        path = svc._pdf_cache_path("../../metadata")
        assert path.parent == svc.download_dir
        assert len(path.stem) == 64
        assert all(char in "0123456789abcdef" for char in path.stem)


class TestEmptyPageRetry:
    @pytest.mark.asyncio
    async def test_capped_search_accepts_natural_upstream_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        calls = 0

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            nonlocal calls
            calls += 1
            return _feed(_entry(), total=1)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        papers = await svc.search_papers(
            query="all:test",
            max_results=3,
            date_from=datetime(2024, 1, 1),
            max_pages=1,
        )
        assert papers == []
        assert calls == 1

    @pytest.mark.asyncio
    async def test_offset_budget_cannot_return_incomplete_filtered_results(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        calls = 0

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            nonlocal calls
            calls += 1
            return _feed(_entry(), total=10)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        with pytest.raises(ArxivSearchBudgetExceeded):
            await svc.search_papers(
                query="all:test",
                max_results=1,
                date_from=datetime(2024, 1, 1),
                # Relevance order says nothing about dates, so an out-of-window
                # paper cannot prove the window complete (see
                # TestCappedSearchDateWindow for the date-sorted case).
                sort_by="relevance",
                max_pages=10,
            )
        assert calls == 5  # max_results * 5 offset cap, before the page cap

    @pytest.mark.asyncio
    async def test_capped_search_rejects_upstream_empty_retry_exhaustion(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        calls = 0

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            nonlocal calls
            calls += 1
            return _feed("", total=10)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        with pytest.raises(ArxivSearchIncomplete):
            await svc.search_papers(query="all:test", max_results=3, max_pages=10)
        assert calls == 2

    @pytest.mark.asyncio
    async def test_capped_search_remembers_total_when_empty_page_omits_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        empty_without_total = _feed("", total=3).replace(
            "<opensearch:totalResults>3</opensearch:totalResults>", ""
        )
        pages = [
            _feed(_entry(), total=3),
            empty_without_total,
            empty_without_total,
        ]
        offsets = []

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            offsets.append(params["start"])
            return pages.pop(0)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        with pytest.raises(ArxivSearchIncomplete):
            await svc.search_papers(query="all:test", max_results=3, max_pages=10)
        assert offsets == [0, 1, 1]

    @pytest.mark.asyncio
    async def test_capped_search_rejects_falling_upstream_total(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        pages = [_feed(_entry(), total=3), _feed("", total=1)]
        offsets = []

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            offsets.append(params["start"])
            return pages.pop(0)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        with pytest.raises(ArxivSearchIncomplete):
            await svc.search_papers(query="all:test", max_results=3, max_pages=10)
        assert offsets == [0, 1]

    @pytest.mark.asyncio
    async def test_page_budget_counts_empty_page_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        responses = [
            _feed(_entry(), total=3),
            _feed("", total=3),
            _feed(_entry(entry_id="http://arxiv.org/abs/2401.00001v1"), total=3),
        ]
        calls = []

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            calls.append(dict(params))
            return responses.pop(0)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        with pytest.raises(ArxivSearchBudgetExceeded):
            await svc.search_papers(query="all:test", max_results=3, max_pages=2)
        assert [call["start"] for call in calls] == [0, 1]
        assert len(responses) == 1

    @pytest.mark.asyncio
    async def test_capped_search_does_not_return_partial_on_rate_gate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        calls = 0

        async def _fake_request(
            url: str, params: dict, *, max_gate_wait_s: float, **_options: Any
        ) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                return _feed(_entry(), total=2)
            raise ArxivRateGated(max_gate_wait_s)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        with pytest.raises(ArxivRateGated):
            await svc.search_papers(
                query="all:test", max_results=2, max_pages=2, max_gate_wait_s=5.0
            )
        assert calls == 2

    @pytest.mark.asyncio
    async def test_retries_empty_mid_scan_page_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())  # search_papers only checks presence
        responses = [
            _feed(_entry(), total=2),
            _feed("", total=2),  # spurious empty page
            _feed(_entry(entry_id="http://arxiv.org/abs/2401.00001v1"), total=2),
        ]

        async def _fake_request(url: str, params: dict) -> str:
            return responses.pop(0)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        papers = await svc.search_papers(query="all:test", max_results=2)
        assert [p["id"] for p in papers] == ["1706.03762v5", "2401.00001v1"]

    @pytest.mark.asyncio
    async def test_second_empty_page_stops_scan(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        responses = [
            _feed(_entry(), total=3),
            _feed("", total=3),
            _feed("", total=3),  # retry also empty -> stop, no infinite loop
        ]

        async def _fake_request(url: str, params: dict) -> str:
            return responses.pop(0)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        papers = await svc.search_papers(query="all:test", max_results=3)
        assert [p["id"] for p in papers] == ["1706.03762v5"]

    @pytest.mark.asyncio
    async def test_retry_budget_resets_per_offset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A second, unrelated empty page later in the scan must still get
        # its own retry — the budget is per-offset, not a whole-scan total.
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        responses = [
            _feed(_entry(), total=3),
            _feed("", total=3),  # first flaky page -> retried
            _feed(_entry(entry_id="http://arxiv.org/abs/2401.00001v1"), total=3),
            _feed("", total=3),  # second flaky page -> must also be retried
            _feed(_entry(entry_id="http://arxiv.org/abs/2401.00002v1"), total=3),
        ]

        async def _fake_request(url: str, params: dict) -> str:
            return responses.pop(0)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        papers = await svc.search_papers(query="all:test", max_results=3)
        assert [p["id"] for p in papers] == [
            "1706.03762v5",
            "2401.00001v1",
            "2401.00002v1",
        ]


def _dated_entry(entry_id: str, published: str) -> str:
    return _entry(entry_id=entry_id).replace(
        "<published>2017-06-12T17:57:34Z</published>",
        f"<published>{published}</published>",
    )


class TestCappedSearchDateWindow:
    """A capped scan sorted by submission date can see the window's far edge.

    The date window is filtered client-side. Once a submittedDate-sorted scan
    reads a paper past the window in its sort direction, every later result
    is outside the window too, so the in-window papers already read are the
    whole answer. Raising ``ArxivSearchBudgetExceeded`` there turned a small
    window (``/bulk-extract`` with ``days_back=7``) into an HTTP 422.
    """

    @pytest.mark.asyncio
    async def test_descending_scan_past_window_start_returns_in_window_papers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        offsets = []

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            offsets.append(params["start"])
            if params["start"] == 0:
                return _feed(
                    _dated_entry(
                        "http://arxiv.org/abs/2406.00001v1", "2024-06-01T00:00:00Z"
                    ),
                    total=1000,
                )
            return _feed(
                _dated_entry(
                    "http://arxiv.org/abs/2312.00001v1", "2023-12-01T00:00:00Z"
                ),
                total=1000,
            )

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        papers = await svc.search_papers(
            query="cat:cs.LG",
            max_results=3,
            date_from=datetime(2024, 1, 1),
            max_pages=10,
        )
        assert [p["id"] for p in papers] == ["2406.00001v1"]
        assert offsets == [0, 1]

    @pytest.mark.asyncio
    async def test_ascending_scan_past_window_end_returns_in_window_papers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        offsets = []

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            offsets.append(params["start"])
            if params["start"] == 0:
                return _feed(_entry(), total=1000)
            return _feed(
                _dated_entry(
                    "http://arxiv.org/abs/2406.00001v1", "2024-06-01T00:00:00Z"
                ),
                total=1000,
            )

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        papers = await svc.search_papers(
            query="cat:cs.CL",
            max_results=3,
            date_to=datetime(2018, 1, 1),
            sort_order="ascending",
            max_pages=10,
        )
        assert [p["id"] for p in papers] == ["1706.03762v5"]
        assert offsets == [0, 1]

    @pytest.mark.asyncio
    async def test_page_cap_inside_window_still_rejects_partial_results(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        calls = 0

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            nonlocal calls
            calls += 1
            return _feed(_entry(), total=1000)

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        with pytest.raises(ArxivSearchBudgetExceeded):
            await svc.search_papers(
                query="cat:cs.CL",
                max_results=5,
                date_from=datetime(2017, 1, 1),
                max_pages=2,
            )
        assert calls == 2

    @pytest.mark.asyncio
    async def test_descending_scan_keeps_reading_past_papers_newer_than_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Newest first: a paper newer than ``date_to`` comes BEFORE the
        # window, so it proves nothing about later pages. Only a paper older
        # than ``date_from`` ends a descending scan.
        # Guard: arxiv_service.py search_papers, ``sort_order == "ascending"``
        # on the ``date_to`` branch.
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        offsets = []

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            offsets.append(params["start"])
            if params["start"] == 0:
                return _feed(
                    _dated_entry(
                        "http://arxiv.org/abs/2406.00001v1", "2024-06-01T00:00:00Z"
                    ),
                    total=2,
                )
            return _feed(
                _dated_entry(
                    "http://arxiv.org/abs/2312.00001v1", "2023-12-01T00:00:00Z"
                ),
                total=2,
            )

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        papers = await svc.search_papers(
            query="cat:cs.LG",
            max_results=3,
            date_to=datetime(2024, 1, 1),
            max_pages=10,
        )
        assert [p["id"] for p in papers] == ["2312.00001v1"]
        assert offsets == [0, 1]

    @pytest.mark.asyncio
    async def test_ascending_scan_keeps_reading_past_papers_older_than_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Oldest first: a paper older than ``date_from`` comes BEFORE the
        # window. Only a paper newer than ``date_to`` ends an ascending scan.
        # Guard: arxiv_service.py search_papers, ``sort_order == "descending"``
        # on the ``date_from`` branch.
        svc = ArXivIngestionService()
        svc.session = cast(Any, object())
        offsets = []

        async def _fake_request(url: str, params: dict, **_options: Any) -> str:
            offsets.append(params["start"])
            if params["start"] == 0:
                return _feed(_entry(), total=2)
            return _feed(
                _dated_entry(
                    "http://arxiv.org/abs/2406.00001v1", "2024-06-01T00:00:00Z"
                ),
                total=2,
            )

        monkeypatch.setattr(svc, "_make_async_request", _fake_request)
        svc.BATCH_SIZE = 1
        papers = await svc.search_papers(
            query="cat:cs.CL",
            max_results=3,
            date_from=datetime(2024, 1, 1),
            sort_order="ascending",
            max_pages=10,
        )
        assert [p["id"] for p in papers] == ["2406.00001v1"]
        assert offsets == [0, 1]

"""The chat ``search_arxiv`` call: OpenAlex first, arXiv alongside.

arXiv's own search is capacity-limited upstream (fast 429s, 14 s answers,
hangs). OpenAlex indexes arXiv and answers in well under a second, so the chat
dispatch asks both at once and answers from OpenAlex when arXiv does not.
Only ``tools_impl._dispatch_tool`` uses this module: ``discover_papers``, the
read tools and the REST routes still search arXiv alone.

Nothing here reads or writes the arXiv caches. They are shared with
``discover_papers``, which must never be served an OpenAlex result as arXiv's.
"""

import asyncio
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Coroutine, Dict, List, Literal, Optional, cast

import httpx

from src.core.config import settings

from ._tool_limits import coerce_int
from .tool_helpers import _ARXIV_PAPER_ID_RE

logger = logging.getLogger(__name__)

Paper = Dict[str, Any]
OpenAlexStatus = Literal["ok", "empty", "skipped", "slow", "unavailable"]
ArxivStatus = Literal["ok", "empty", "cached", "stale", "slow", "unavailable"]

_OPENALEX_WORKS_URL = "https://api.openalex.org/works"
# arXiv as an OpenAlex source: a work with any location there has an arXiv copy.
_OPENALEX_ARXIV_SOURCE_ID = "S4306400194"
# Twice the tool's five-paper cap: some works have no usable arXiv id, and
# fusion needs a few ranks past the cap.
_OPENALEX_PAGE_SIZE = 10
_OPENALEX_SELECT = (
    "ids,doi,display_name,publication_date,authorships,"
    "abstract_inverted_index,locations"
)
# OpenAlex normally answers in 0.4 s; past this it is treated as down, which
# still leaves arXiv the second half of its own 8 s deadline.
_OPENALEX_TIMEOUT_SECONDS = 4.0
# With a full OpenAlex answer in hand, arXiv may only delay the reply this
# long, measured from the start of the call.
_PAPER_SEARCH_ARXIV_GRACE_SECONDS = 3.0
# Once arXiv has filled the page, OpenAlex only adds breadth: enough for its
# usual 0.4 s answer, not for its whole timeout. Measured from arXiv's answer.
_PAPER_SEARCH_OPENALEX_GRACE_SECONDS = 1.0
# OpenAlex lags arXiv by days, so a lookback this short always waits for arXiv.
_FRESHNESS_WINDOW_DAYS = 30
# Reciprocal-rank fusion constant, the same as ``discover_papers.RRF_K`` (that
# module's fusion works on its own call records, so it is not reused here).
_RRF_K = 60

_ARXIV_SILENT_WARNING = (
    "arXiv's own search did not answer; these papers come from OpenAlex's "
    "index of arXiv, which can miss submissions from the last few days."
)
_ARXIV_EMPTY_WARNING = (
    "arXiv's own search matched nothing; these papers come from OpenAlex's "
    "index of arXiv, so check that each one fits the question."
)
_CATEGORY_WARNING = " The arXiv category filter was not applied to these papers."
_WINDOW_WARNING = (
    " Their dates were checked against the requested window by month only."
)
# After OpenAlex answers 429, chat does not ask it again for this long. The
# research connectors draw on the same allowance (one key, or one address
# without a key), and a refusal lasts from seconds (a busy search cluster) to
# the rest of the day (a spent budget). Per process: each worker pauses itself.
_OPENALEX_REFUSAL_PAUSE_SECONDS = 60.0
_openalex_paused_until = 0.0

# --- Query text ---------------------------------------------------------------

_QUOTED_SPAN_RE = re.compile(r'"[^"]*"')
_MASKED_SPAN_RE = re.compile("\x00(\\d+)\x00")
# Lookups (author, id) and inline date filters that OpenAlex ``search`` cannot
# express. Dropping one would answer a different question, so skip OpenAlex.
# Fields match in any case; operators are uppercase, as in arXiv's syntax.
_UNSUPPORTED_FIELD_RE = re.compile(
    r"(?:^|[\s(])(?:au|id|submittedDate|lastUpdatedDate):", re.IGNORECASE
)
_TITLE_FIELD_RE = re.compile(r"(?:^|[\s(])ti:", re.IGNORECASE)
# A "+" between two terms is a URL-style space ("rag+AND+au:lewis"); the ones
# in "C++" are not.
_JOINING_PLUS_RE = re.compile(r"(?<=[\w)\x00])\+(?=[\w(\x00])")
# An exclusion operator. This module does not ask OpenAlex to exclude
# anything, and its papers are merged with arXiv's, so a query with an
# exclusion skips OpenAlex: dropping the exclusion would let in what arXiv
# filtered out, and keeping its operand would make that a required term.
_EXCLUSION_RE = re.compile(r"(?:^|(?<=[\s()]))(?:ANDNOT|NOT)(?=[\s(]|$)")
# A ``cat:`` term or group, or a bare category code ("cat:cs.LG OR cs.CL").
_CATEGORY_RE = re.compile(
    r"(?:^|(?<=[\s(]))(?:cat:\s*(?:\([^()]*\)|[^\s()]+)"
    r"|(?:astro-ph|cond-mat|cs|econ|eess|math|nlin|physics|q-bio|q-fin|stat)"
    r"\.[a-z][a-z-]+(?=[\s()]|$))",
    re.IGNORECASE,
)
# A ``cat:`` the pattern above could not cut out whole (nested parentheses).
# Going on would search for a category code.
_LEFT_OVER_RE = re.compile(r"(?<!\w)(?i:cat):")
_FIELD_PREFIX_RE = re.compile(r"(?:^|(?<=[\s(]))(?:ti|abs|all|co|jr):", re.IGNORECASE)
_OPERATOR_RE = re.compile(r"(?:^|(?<=[\s()]))(?:AND|OR)(?=[\s()]|$)")
# Grouping, a stray quote, and the wildcard/fuzzy characters OpenAlex refuses
# with a 400 on its stemmed search.
_SYNTAX_CHARS_RE = re.compile(r'[()"*?~]')
_WORD_CHAR_RE = re.compile(r"[^\W_]")


def _mask_phrases(query: str) -> tuple[str, List[str]]:
    """The query with each quoted phrase replaced by a marker, and the phrases.

    Quoted text is a phrase, so no field or operator is looked for inside it.
    """
    phrases: List[str] = []

    def mask(match: re.Match[str]) -> str:
        phrases.append(match[0])
        return f"\x00{len(phrases) - 1}\x00"

    text = query.replace("\x00", " ").replace("\u201c", '"').replace("\u201d", '"')
    text = _JOINING_PLUS_RE.sub(" ", _QUOTED_SPAN_RE.sub(mask, text))
    return _MASKED_SPAN_RE.sub(r" \g<0> ", text), phrases


def _has_title_field(args: Dict[str, Any]) -> bool:
    text, _ = _mask_phrases(str(args.get("query") or ""))
    return _TITLE_FIELD_RE.search(text) is not None


def _has_explicit_window(args: Dict[str, Any]) -> bool:
    """True for ``published_after``/``published_before``, not a relative lookback."""
    from .tools_impl import _arxiv_window

    return any(_arxiv_window(args))


def _has_short_lookback(args: Dict[str, Any]) -> bool:
    """True for a relative lookback of a month or less ("the last week").

    OpenAlex holds a paper to a window by month only. Against the default
    one-year lookback that doubt is small; against a lookback this short it is
    as long as the lookback itself.
    """
    from .tools_impl import _arxiv_recency_days

    return 0 < _arxiv_recency_days(args) <= _FRESHNESS_WINDOW_DAYS


def _has_category_filter(args: Dict[str, Any]) -> bool:
    text, _ = _mask_phrases(str(args.get("query") or ""))
    return bool(args.get("categories")) or _CATEGORY_RE.search(text) is not None


def _openalex_query_text(query: str) -> Optional[str]:
    """The tool's arXiv-style query as OpenAlex plain text; ``None`` to skip.

    Quoted phrases are kept verbatim; everything outside them loses its arXiv
    syntax and the filler and venue words the arXiv query loses too (OpenAlex
    ANDs adjacent words, so "recent papers on" would be required terms).
    """
    from .tools_impl import _has_search_terms, _sanitize_arxiv_query

    text, phrases = _mask_phrases(query)
    if _UNSUPPORTED_FIELD_RE.search(text) or _EXCLUSION_RE.search(text):
        return None
    text = _CATEGORY_RE.sub(" ", text)
    if _LEFT_OVER_RE.search(text):
        return None
    for pattern in (_FIELD_PREFIX_RE, _OPERATOR_RE, _SYNTAX_CHARS_RE):
        text = pattern.sub(" ", text)
    text = _MASKED_SPAN_RE.sub(lambda match: phrases[int(match[1])], text)
    text = _sanitize_arxiv_query(text)
    # Punctuation alone is not a search ("- - -").
    words = " ".join(token for token in text.split() if _WORD_CHAR_RE.search(token))
    return text if words and _has_search_terms(words) else None


# --- Request ------------------------------------------------------------------


def _openalex_client() -> httpx.AsyncClient:
    """Test seam: tests replace this with a client on ``httpx.MockTransport``."""
    return httpx.AsyncClient(timeout=_OPENALEX_TIMEOUT_SECONDS)


def _today() -> date:
    """Test seam: the current UTC day, which the request's window is cut from."""
    return datetime.now(timezone.utc).date()


def _window_days(args: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """First and last ISO day of the request's window, ``None`` when open."""
    from .tools_impl import _arxiv_recency_days, _arxiv_window

    today = _today()
    after, before = _arxiv_window(args)
    if not (after or before):
        recency_days = _arxiv_recency_days(args)
        if recency_days > 0:
            after = (today - timedelta(days=recency_days)).isoformat()
    if args.get("chronological") and not before:
        # Journal issues can carry a future date and would top a newest-first
        # page.
        before = today.isoformat()
    return after, before


def _openalex_params(args: Dict[str, Any]) -> Optional[Dict[str, str | int]]:
    """Query parameters for one search, or ``None`` when OpenAlex cannot do it."""
    text = _openalex_query_text(str(args.get("query") or ""))
    if text is None:
        return None
    after, before = _window_days(args)
    # OpenAlex dates a work by its journal issue when it has one, so with any
    # arXiv location a one-year window returned mostly preprints from years ago
    # (0, 4 and 1 of the top five in window on three live queries). A work whose
    # primary location is arXiv is dated by its arXiv posting (5 of 5 on the
    # same queries), so a windowed request asks for those. It misses a recent
    # preprint that already has a journal version; arXiv's own search covers it.
    location = "primary_location" if (after or before) else "locations"
    filters = [f"{location}.source.id:{_OPENALEX_ARXIV_SOURCE_ID}"]
    if after:
        filters.append(f"from_publication_date:{after}")
    if before:
        filters.append(f"to_publication_date:{before}")
    params: Dict[str, str | int] = {
        "search": text,
        "filter": ",".join(filters),
        "per_page": _OPENALEX_PAGE_SIZE,
        "select": _OPENALEX_SELECT,
    }
    if args.get("chronological"):
        params["sort"] = "publication_date:desc"
    return params


def _monotonic() -> float:
    """Test seam: the clock the pause after a refusal runs on."""
    return time.monotonic()


def _unavailable(reason: str, **fields: Any) -> tuple[List[Paper], OpenAlexStatus]:
    logger.warning(
        "OpenAlex paper search unavailable (%s)",
        reason,
        extra={"reason": reason, **fields},
    )
    return [], "unavailable"


async def search_openalex_arxiv(
    args: Dict[str, Any],
) -> tuple[List[Paper], OpenAlexStatus]:
    """Search OpenAlex for works with an arXiv copy; never raises on failure.

    ``args`` are the ``search_arxiv`` tool arguments. ``categories`` is ignored:
    OpenAlex does not index arXiv categories, so ``search_chat_papers`` uses
    these papers for such a request only as a labelled fallback. One request, no
    retry: without a key the daily budget is about 100 searches per IP address.
    A 429 (spent budget, or a busy search cluster) also pauses later calls.
    """
    global _openalex_paused_until
    key = settings.OPENALEX_API_KEY
    try:
        params = _openalex_params(args)
        if params is None:
            return [], "skipped"
        if _monotonic() < _openalex_paused_until:
            # Not logged: the refusal that started the pause was.
            return [], "unavailable"
        async with asyncio.timeout(_OPENALEX_TIMEOUT_SECONDS), _openalex_client() as c:
            response = await c.get(
                _OPENALEX_WORKS_URL,
                params=params,
                headers={"Authorization": f"Bearer {key}"} if key else {},
            )
        if response.status_code == 429:
            _openalex_paused_until = _monotonic() + _OPENALEX_REFUSAL_PAUSE_SECONDS
        if response.status_code != 200:
            return _unavailable("http_status", status_code=response.status_code)
        body = response.json()
    except Exception as exc:
        # The type only: a transport error's text can quote the request headers,
        # which hold the key.
        return _unavailable(type(exc).__name__)
    works = body.get("results") if isinstance(body, dict) else None
    if not isinstance(works, list):
        return _unavailable("malformed_body")
    papers = [paper for work in works if (paper := _paper_from_work(work))]
    after, before = _window_days(args)
    if after or before:
        # The tool's window is arXiv's submission date. OpenAlex's date filter
        # can still admit a paper that reached arXiv earlier, so every windowed
        # request also holds each paper to the month in its arXiv id. That is
        # the announcement month, which can be the month after submission, so
        # the upper bound allows one extra month.
        papers = [
            paper
            for paper in papers
            if (after or "")[:7] <= (month := _announcement_month(paper))
            and _previous_month(month) <= (before or "9999")[:7]
        ]
    return papers, ("ok" if papers else "empty")


# --- Mapping ------------------------------------------------------------------

_ARXIV_REFERENCE_RE = re.compile(
    r"(?:arxiv\.org/(?:abs|pdf|html)/|10\.48550/arxiv\.)([^?#\s]+)", re.IGNORECASE
)
_ID_SUFFIX_RE = re.compile(r"(?:v\d+)?(?:\.pdf)?$", re.IGNORECASE)
_LOWER_SUBJECT_CLASS_RE = re.compile(r"\.[a-z]{2}(?=/)")


def _arxiv_id_from_work(work: Dict[str, Any]) -> Optional[str]:
    """The work's unversioned arXiv id, or ``None``.

    Unversioned because OpenAlex does not say whether the revision it links is
    the latest one; ``ingest_arxiv_papers`` resolves a bare id to the latest.
    """
    references = [(work.get("ids") or {}).get("arxiv")]
    for location in work.get("locations") or []:
        if isinstance(location, dict):
            references += [location.get("landing_page_url"), location.get("pdf_url")]
    references.append(work.get("doi"))
    for reference in references:
        match = _ARXIV_REFERENCE_RE.search(str(reference or ""))
        if match is None:
            continue
        # A DOI is lower-cased; the id grammar wants ``math.GT/0309136``.
        paper_id = _LOWER_SUBJECT_CLASS_RE.sub(
            lambda found: found[0].upper(), _ID_SUFFIX_RE.sub("", match[1])
        )
        if _ARXIV_PAPER_ID_RE.match(paper_id):
            return paper_id
    return None


def _announcement_month(paper: Paper) -> str:
    """``YYYY-MM`` from the arXiv id, whose number starts with YYMM.

    That is when arXiv announced the paper: the month of its submission, or the
    next one for a submission in the last days of a month.
    """
    digits = str(paper["id"]).rpartition("/")[2]
    century = "19" if digits[:2] >= "91" else "20"
    return f"{century}{digits[:2]}-{digits[2:4]}"


def _previous_month(month: str) -> str:
    year, number = int(month[:4]), int(month[5:])
    return f"{year}-{number - 1:02d}" if number > 1 else f"{year - 1}-12"


def _newest_first_key(paper: Paper) -> str:
    """The day to sort by, held to the arXiv id for an OpenAlex record.

    OpenAlex's day is arXiv's only when it falls in the announcement month or
    the month before it; otherwise it is a journal issue's, and the
    announcement month stands in for it.
    """
    day = str(paper.get("published") or "")[:10]
    if paper["source"] == "openalex":
        month = _announcement_month(paper)
        return day if day[:7] in (month, _previous_month(month)) else month
    return day


def _paper_from_work(work: Any) -> Optional[Paper]:
    """One OpenAlex work in ``_search_arxiv_once``'s paper shape, or ``None``.

    There is no score: OpenAlex's ``relevance_score`` is unbounded, and the UI
    would show it as a match percentage.
    """
    from src.services.research_engine.connectors.openalex_connector import work_document

    from .tools_impl import _arxiv_article_type, _paper_excerpt_fields

    try:
        paper_id = _arxiv_id_from_work(work)
        document = work_document(work)
        title = document.title.strip()
        # The provider's JSON is untyped: a name can be a number or a list.
        authors = [
            name
            for name in cast(List[Any], document.authors)
            if isinstance(name, str) and name.strip()
        ]
    except (AttributeError, KeyError, TypeError):
        # One malformed work must not cost the others.
        return None
    if not paper_id or not title:
        return None
    abstract = document.abstract or ""
    article_type = _arxiv_article_type(abstract)
    return {
        "id": paper_id,
        "title": title,
        **_paper_excerpt_fields(authors, abstract),
        **({"article_type": article_type} if article_type else {}),
        "published": str(document.metadata.get("publication_date") or ""),
        "categories": [],
        "pdf_url": f"https://arxiv.org/pdf/{paper_id}",
    }


# --- Orchestration ------------------------------------------------------------


def _is_freshness_sensitive(args: Dict[str, Any]) -> bool:
    """True when the newest submissions matter, which OpenAlex may not have yet."""
    from .tools_impl import _arxiv_window

    return (
        bool(args.get("chronological", False))
        or any(_arxiv_window(args))
        or _has_short_lookback(args)
    )


def _arxiv_status(result: Dict[str, Any]) -> ArxivStatus:
    if "error" in result:
        return "unavailable"
    if result.get("stale"):
        return "stale"
    if not result.get("papers"):
        return "empty"
    return "cached" if result.get("cached") else "ok"


def _fuse(
    from_arxiv: List[Paper], from_openalex: List[Paper], *, newest_first: bool
) -> List[Paper]:
    """Merge two ranked lists by arXiv id; ties and duplicates go to arXiv.

    The papers are copied: arXiv's list may be the cached object itself.
    """
    merged: Dict[str, Paper] = {}
    scores: Dict[str, float] = {}
    for source, papers in (("arxiv", from_arxiv), ("openalex", from_openalex)):
        seen: set[str] = set()
        for rank, paper in enumerate(papers, start=1):
            base_id = _ID_SUFFIX_RE.sub("", str(paper.get("id") or "")).lower()
            key = base_id or f"{source}#{rank}"
            if key in seen:
                continue
            seen.add(key)
            merged.setdefault(key, {**paper, "source": source})
            scores[key] = scores.get(key, 0.0) + 1.0 / (_RRF_K + rank)
    if newest_first and from_openalex:
        # The caller asked for date order, which rank fusion would shuffle.
        return sorted(merged.values(), key=_newest_first_key, reverse=True)
    # sorted() is stable and arXiv's papers were inserted first.
    return [merged[key] for key in sorted(merged, key=lambda k: -scores[k])]


async def search_chat_papers(
    args: Dict[str, Any],
    search_arxiv: Callable[[], Coroutine[Any, Any, Dict[str, Any]]],
) -> Dict[str, Any]:
    """Run both searches at once and merge them into one ``search_arxiv`` result.

    ``search_arxiv`` starts the chat's arXiv call, which carries its own
    deadline. It gets all of it unless OpenAlex already filled the page and the
    request is one OpenAlex can answer alone: not about the newest papers, not a
    title lookup (its loose matches would hide the paper arXiv finds) and not
    limited to arXiv categories or a calendar window. Then arXiv gets the grace
    period.

    The other way round, an arXiv that already filled the page leaves OpenAlex a
    short grace period instead of its whole timeout.

    OpenAlex cannot filter by category, and it places a paper in a calendar
    window or a short lookback by month only. With either filter its papers are
    used only when arXiv has none, and the warning says so. The same holds for
    a title lookup: merged and cut to the page, its loose matches would push
    out the lower arXiv rows, and the exact title can be one of them.

    When there are no papers and arXiv failed, arXiv's error payload is returned
    unchanged, even if OpenAlex answered with an empty page: an empty result
    would read as a complete search, while the error keeps the "arXiv
    unavailable" recovery (search the library, tell the user).
    """
    from .tools_impl import _ARXIV_TOOL_MAX_RESULTS

    max_results = coerce_int(args.get("max_results"), 5, 1, _ARXIV_TOOL_MAX_RESULTS)
    by_category = _has_category_filter(args)
    by_window = _has_explicit_window(args) or _has_short_lookback(args)
    # What only arXiv can verify: its categories, a calendar window or a short
    # lookback by submission day (an OpenAlex paper is held to it by month
    # only), and which paper carries an exact title.
    arxiv_decides = by_category or by_window or _has_title_field(args)
    needs_arxiv = arxiv_decides or _is_freshness_sensitive(args)
    found: List[Paper] = []
    openalex_status: OpenAlexStatus = "slow"
    arxiv: Dict[str, Any] = {}
    arxiv_status: ArxivStatus = "slow"
    patience: Optional[float] = None
    started = time.monotonic()
    arxiv_task = asyncio.create_task(search_arxiv())
    openalex_task = asyncio.create_task(search_openalex_arxiv(args))
    try:
        await asyncio.wait(
            {arxiv_task, openalex_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if not openalex_task.done():
            # With such a filter, any arXiv paper rules OpenAlex's out.
            enough = 1 if arxiv_decides else max_results
            if arxiv_task.exception() is None:
                if len(arxiv_task.result().get("papers") or []) >= enough:
                    patience = _PAPER_SEARCH_OPENALEX_GRACE_SECONDS
            await asyncio.wait({openalex_task}, timeout=patience)
        if openalex_task.done():
            found, openalex_status = openalex_task.result()
        if not arxiv_task.done():
            if len(found) >= max_results and not needs_arxiv:
                elapsed = time.monotonic() - started
                patience = max(0.0, _PAPER_SEARCH_ARXIV_GRACE_SECONDS - elapsed)
            await asyncio.wait({arxiv_task}, timeout=patience)
        if arxiv_task.done():
            try:
                arxiv = arxiv_task.result()
                arxiv_status = _arxiv_status(arxiv)
            except Exception as exc:
                if not found:
                    raise
                logger.error("ArXiv search tool failed", exc_info=exc)
                arxiv_status = "unavailable"
    finally:
        # Also the outer-cancellation path: leave no task running and no
        # exception unretrieved.
        for task in (arxiv_task, openalex_task):
            task.cancel()
        await asyncio.gather(arxiv_task, openalex_task, return_exceptions=True)

    if arxiv_status == "unavailable" and not found:
        return arxiv
    sources = {"arxiv": arxiv_status, "openalex": openalex_status}
    arxiv_papers = cast(List[Paper], arxiv.get("papers") or [])
    papers = _fuse(
        arxiv_papers,
        [] if arxiv_decides and arxiv_papers else found,
        newest_first=bool(args.get("chronological", False)),
    )[:max_results]
    merged = {"papers": papers, "total": len(papers), "sources": sources}
    if arxiv_papers or not found:
        # arXiv's own labels (cached, stale, recency_widened, warning) stay.
        return {**arxiv, **merged}
    warning = _ARXIV_EMPTY_WARNING if arxiv_status == "empty" else _ARXIV_SILENT_WARNING
    return {
        **merged,
        "query": arxiv.get("query") or args.get("query", ""),
        "warning": warning
        + (_CATEGORY_WARNING if by_category else "")
        + (_WINDOW_WARNING if by_window else ""),
    }

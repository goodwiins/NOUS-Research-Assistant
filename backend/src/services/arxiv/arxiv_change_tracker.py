"""
ArXiv Change Tracking Service

This service tracks changes to arXiv papers and updates the database
when new papers are added or existing papers are modified.
"""

import asyncio
import copy
import hashlib
import json
import logging
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Tuple, cast

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_async_session, get_db
from src.models.document import Document
from src.services.arxiv.arxiv_kg_integration import ArXivKnowledgeGraphIntegration
from src.services.arxiv.arxiv_service import ArXivIngestionService
from src.services.arxiv.papers import is_withdrawal_notice
from src.services.knowledge_graph import KnowledgeGraphService

logger = logging.getLogger(__name__)

# Serializes concurrent writes to the on-disk state file. Multiple category
# scans can run at once (API + cron); a naive open("w") interleaves their
# writes and corrupts the JSON.
_STATE_LOCK = threading.RLock()


@dataclass
class ChangeRecord:
    """Record of a change to an arXiv paper"""

    paper_id: str
    change_type: str  # 'new', 'updated', 'deleted'
    old_hash: Optional[str]
    new_hash: str
    change_date: datetime
    fields_changed: List[str]
    metadata: Dict[str, Any]
    # Pre-image of org_state[paper_id]["paper_metadata"] before detect_changes
    # overwrote it, for "updated" changes only. apply_changes' failure path
    # (_revert_change_state) needs this to restore the full metadata snapshot
    # (not just "hash"), otherwise a retried scan compares the current paper
    # against the *new* (already-written) metadata and finds no diff — the
    # failed change is silently dropped instead of re-emitted.
    old_paper_metadata: Optional[Dict[str, Any]] = None


class BudgetedChanges(List[ChangeRecord]):
    """Changes kept by a scan budget, with the number it deferred.

    The count travels with the result, never on the tracker: concurrent
    requests share one tracker instance.
    """

    def __init__(self, changes: List[ChangeRecord], deferred: int) -> None:
        super().__init__(changes)
        self.deferred = deferred


# Per-category page size for the change scan. A page this full means arXiv
# had more results, so the scan is truncated (no deletion evidence).
_SCAN_PAGE_SIZE = 20
# An admitted scan may search multiple categories, but must only fetch,
# ingest, and run optional KG work for this many changed papers.
MAX_APPLIED_CHANGES_PER_SCAN = 10


def _parse_arxiv_datetime(value: Any) -> Optional[datetime]:
    """An arXiv timestamp (``2024-01-02T03:04:05Z``) as an aware datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _reports_withdrawn(paper: Dict[str, Any]) -> bool:
    """True when arXiv's own record carries the withdrawal notice."""
    text = " ".join(str(paper.get(k) or "") for k in ("comment", "abstract"))
    return is_withdrawal_notice(text)


class ArXivChangeTracker:
    """
    Tracks changes to arXiv papers and updates the database accordingly.

    Features:
    - Detects new papers
    - Identifies updated papers based on hash comparison
    - Tracks papers missing from search results with consecutive miss counting
    - Only marks papers as deleted after DELETION_MISS_THRESHOLD consecutive misses
    - Maintains audit trail of all changes
    - Automatically updates database and knowledge graph
    """

    # Papers must be absent from search results for this many consecutive
    # tracking runs before being marked as deleted. ArXiv search results are
    # paginated and time-windowed, so a paper falling out of the top results
    # does not mean it was removed from ArXiv.
    DELETION_MISS_THRESHOLD = 3

    def __init__(self):
        self.state_file = Path("data/arxiv_change_state.json")
        self.state_file.parent.mkdir(exist_ok=True)
        # Tracking state is partitioned per organization under the "__orgs__"
        # key: self.state["__orgs__"][str(org_id)] = {paper_id: {...}}. A single
        # global dict leaked one tenant's papers into another's history/stats.
        self.state: Dict[str, Any] = {}
        self.load_state()

    def _org_state(self, organization_id: Any) -> Dict[str, Dict]:
        """Return the (mutable) per-organization tracking sub-dict, creating it
        if absent. Every read/write of paper state must go through this so that
        tenants never see each other's papers."""
        return self.state.setdefault("__orgs__", {}).setdefault(
            str(organization_id), {}
        )

    _REDIS_KEY = "arxiv:tracker:state"
    _REDIS_LOCK_KEY = "arxiv:tracker:state:lock"

    @contextmanager
    def _state_update_lock(self):
        """Serialize tracker read/modify/write cycles across worker pods.

        The file lock protects threads in one process; the Redis lock extends
        that guarantee to the shared state mirror. If Redis is unavailable we
        retain the local/file fallback rather than making tracking unavailable.
        """
        redis_lock = None
        redis_locked = False
        with _STATE_LOCK:
            try:
                import redis as _redis

                from src.core.config import settings

                client = _redis.from_url(settings.REDIS_URL, decode_responses=True)
                redis_lock = client.lock(
                    self._REDIS_LOCK_KEY,
                    timeout=120,
                    blocking_timeout=30,
                )
                redis_locked = bool(redis_lock.acquire(blocking=True))
            except Exception as exc:
                logger.debug("Redis tracker lock unavailable: %s", exc)

            try:
                yield redis_locked
            finally:
                if redis_locked and redis_lock is not None:
                    try:
                        redis_lock.release()
                    except Exception as exc:
                        logger.debug("Redis tracker lock release failed: %s", exc)

    def _redis_get_state(self) -> Optional[dict]:
        """Read shared tracker state from Redis (multi-pod truth, R2-L4)."""
        try:
            import redis as _redis

            from src.core.config import settings

            client = _redis.from_url(settings.REDIS_URL, decode_responses=True)
            raw = client.get(self._REDIS_KEY)
            return json.loads(raw) if raw else None
        except Exception:
            return None

    def _redis_set_state(self) -> None:
        try:
            import redis as _redis

            from src.core.config import settings

            client = _redis.from_url(settings.REDIS_URL, decode_responses=True)
            client.set(
                self._REDIS_KEY,
                json.dumps(self.state, default=str),
                ex=90 * 24 * 3600,
            )
        except Exception as e:
            logger.debug(f"Redis state mirror unavailable: {e}")

    def load_state(self):
        """Load tracking state — Redis first (shared across pods), file fallback."""
        shared = self._redis_get_state()
        if isinstance(shared, dict):
            self.state = shared
            logger.info(
                "Loaded tracking state from Redis for "
                f"{len(self.state.get('__orgs__', {}))} organizations"
            )
            return
        if self.state_file.exists():
            try:
                with open(self.state_file, "r") as f:
                    loaded = json.load(f)
                # Tolerate empty / legacy (flat, un-partitioned) files without
                # crashing. Legacy per-paper keys are simply ignored — new reads
                # go through the "__orgs__" partition.
                self.state = loaded if isinstance(loaded, dict) else {}
                org_count = len(self.state.get("__orgs__", {}))
                logger.info(f"Loaded tracking state for {org_count} organizations")
            except Exception as e:
                logger.error(f"Failed to load state: {e}")
                self.state = {}
        else:
            logger.info("No previous state found, starting fresh")

    def _save_state_unlocked(self):
        """Write current tracking state while the caller owns update locks."""
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                dir=str(self.state_file.parent), suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(self.state, f, indent=2, default=str)
                os.replace(tmp_path, self.state_file)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
            self._redis_set_state()
            logger.debug("Saved tracking state")
        except Exception as e:
            logger.error(f"Failed to save state: {e}")

    def save_state(self):
        """Save current tracking state to file and Redis atomically.

        Writes to a temp file in the same directory then ``os.replace`` (atomic
        on POSIX) under a module-level lock. The Redis lock additionally
        serializes the shared read/modify/write cycle across pods.
        """
        with self._state_update_lock():
            self._save_state_unlocked()

    def record_paper_state(self, paper: Dict[str, Any], organization_id: Any) -> None:
        """Record a manually ingested paper without overwriting another scan."""
        with self._state_update_lock():
            shared = self._redis_get_state()
            if isinstance(shared, dict):
                self.state = shared
            self._org_state(organization_id)[paper["id"]] = {
                "hash": self.compute_paper_hash(paper),
                "last_seen": datetime.utcnow().isoformat(),
                "paper_metadata": {
                    "title": paper.get("title", ""),
                    "authors": paper.get("authors", [])[:5],
                    "primary_category": paper.get("primary_category"),
                },
            }
            self._save_state_unlocked()

    def compute_paper_hash(self, paper: Dict[str, Any]) -> str:
        """Compute hash of paper metadata to detect changes"""
        # Fields to include in hash (exclude dynamic fields like last_updated)
        fields_to_hash = [
            "title",
            "abstract",
            "authors",
            "categories",
            "primary_category",
            "published",
            "doi",
        ]

        hash_data = {}
        for field in fields_to_hash:
            if field in paper:
                # Sort lists to ensure consistent hashing
                if isinstance(paper[field], list):
                    hash_data[field] = sorted(paper[field])
                else:
                    hash_data[field] = paper[field]

        # Convert to JSON and compute hash
        data_str = json.dumps(hash_data, sort_keys=True)
        return hashlib.sha256(data_str.encode()).hexdigest()

    def detect_changes(
        self,
        papers: List[Dict[str, Any]],
        organization_id: Any,
        tracked_categories: Optional[Set[str]] = None,
        commit: bool = True,
        scan_truncated: bool = False,
        window_start: Optional[datetime] = None,
        max_changes: Optional[int] = None,
    ) -> List[ChangeRecord]:
        """Detect changes under the shared tracker state lock.

        The result is a ``BudgetedChanges`` list whose ``deferred`` attribute
        counts the changes ``max_changes`` held back for a later scan.
        """
        if not commit:
            changes = self._detect_changes_unlocked(
                papers,
                organization_id,
                tracked_categories=tracked_categories,
                commit=False,
                scan_truncated=scan_truncated,
                window_start=window_start,
            )
            # Dry runs still confirm deletion candidates against arXiv. Limit
            # those outbound lookups even though no state will be persisted.
            if max_changes is None:
                return BudgetedChanges(changes, deferred=0)
            return BudgetedChanges(
                changes[:max_changes], deferred=max(len(changes) - max_changes, 0)
            )

        with self._state_update_lock():
            # Redis is the cross-pod source of truth. Reload it while holding
            # the lock so this process never computes against a stale mirror.
            shared = self._redis_get_state()
            if isinstance(shared, dict):
                self.state = shared
            changes = self._detect_changes_unlocked(
                papers,
                organization_id,
                tracked_categories=tracked_categories,
                commit=True,
                scan_truncated=scan_truncated,
                window_start=window_start,
            )
            deferred = 0
            if max_changes is not None and len(changes) > max_changes:
                # Rotate the candidate window across scans. A persistently
                # failing new-paper ingest must not keep later updates and
                # deletions behind the cap forever.
                cursors = self.state.get("__scan_cursors__")
                if not isinstance(cursors, dict):
                    cursors = {}
                    self.state["__scan_cursors__"] = cursors
                cursor = cursors.get(str(organization_id), 0)
                start = cursor % len(changes) if isinstance(cursor, int) else 0
                ordered = changes[start:] + changes[:start]
                # Detection stamps the new hashes before apply_changes runs.
                # Restore deferred records while the same state lock is held;
                # otherwise the next scan would mistake unprocessed papers for
                # successfully ingested ones.
                for change in ordered[max_changes:]:
                    self._revert_change_state(organization_id, change)
                deferred = len(changes) - max_changes
                logger.info(
                    "Deferred %s arXiv changes beyond per-scan budget of %s",
                    deferred,
                    max_changes,
                )
                cursors[str(organization_id)] = (start + max_changes) % len(changes)
                changes = ordered[:max_changes]
            # Persist the read/modify/write as one locked operation. apply_changes
            # may later revert failed records and save the corrected state.
            self._save_state_unlocked()
            return BudgetedChanges(changes, deferred=deferred)

    def _detect_changes_unlocked(
        self,
        papers: List[Dict[str, Any]],
        organization_id: Any,
        tracked_categories: Optional[Set[str]] = None,
        commit: bool = True,
        scan_truncated: bool = False,
        window_start: Optional[datetime] = None,
    ) -> List[ChangeRecord]:
        """
        Detect changes between current papers and stored state, scoped to a
        single organization.

        Args:
            papers: Papers returned by the current (partial, per-category,
                date-windowed) arXiv scan.
            organization_id: Tenant whose tracking state to compare against.
            tracked_categories: The set of arXiv categories actually scanned in
                this run. When provided, a stored paper missing from ``papers``
                is only considered a deletion candidate if its stored
                ``primary_category`` is within this set — papers from other
                categories (or outside the date window) are simply not
                observable by this scan and must NOT be treated as deleted.
            commit: When False (dry run), operate on a deep copy of the org
                state and do NOT mutate ``self.state`` / persist anything.
            scan_truncated: True when the arXiv result page was capped —
                absence from a truncated scan is NOT deletion evidence, so
                deletion detection is skipped this round (R2-M1: papers
                sliding below the top-N cut were accumulating misses toward
                a false "deleted" verdict).

            window_start: Start of the scan's submission-date window. A
                stored paper submitted before it (or with no stored date) is
                not observable by this scan, so its absence is no evidence.

        A "deleted" record is only a candidate: ``track_category_changes``
        keeps it only if arXiv reports the paper withdrawn
        (``_confirm_deletions``).

        Returns:
            List of change records
        """
        changes: List[ChangeRecord] = []

        if commit:
            org_state = self._org_state(organization_id)
        else:
            # Dry run: never touch the live state.
            existing = self.state.get("__orgs__", {}).get(str(organization_id), {})
            org_state = copy.deepcopy(existing)

        current_ids = {paper["id"] for paper in papers}
        stored_ids = set(org_state.keys())

        # Find new papers
        new_ids = current_ids - stored_ids
        for paper in papers:
            if paper["id"] in new_ids:
                new_hash = self.compute_paper_hash(paper)
                change = ChangeRecord(
                    paper_id=paper["id"],
                    change_type="new",
                    old_hash=None,
                    new_hash=new_hash,
                    change_date=datetime.now(timezone.utc),
                    fields_changed=["all"],
                    metadata={"title": paper.get("title", "")},
                )
                changes.append(change)

                # Add to state
                org_state[paper["id"]] = {
                    "hash": new_hash,
                    "last_seen": datetime.now(timezone.utc).isoformat(),
                    "paper_metadata": {
                        "title": paper.get("title", ""),
                        "authors": paper.get("authors", [])[
                            :5
                        ],  # Store first 5 authors
                        "primary_category": paper.get("primary_category"),
                        # Submission date: the windowed scan filters on it,
                        # so only a paper inside the window can be "missing".
                        "published": paper.get("published"),
                        # sha256 only (not the full abstract) to keep the state
                        # file small; enough to detect abstract-only edits.
                        "abstract_hash": hashlib.sha256(
                            (paper.get("abstract") or "").encode()
                        ).hexdigest(),
                    },
                }

        # Find updated papers (also resets miss_count since paper is still visible)
        common_ids = current_ids & stored_ids
        for paper in papers:
            if paper["id"] in common_ids:
                # Paper is still in results — reset miss count
                org_state[paper["id"]]["miss_count"] = 0
                if "deleted" in org_state[paper["id"]]:
                    del org_state[paper["id"]]["deleted"]

                new_hash = self.compute_paper_hash(paper)
                old_hash = org_state[paper["id"]]["hash"]

                # Always update last_seen
                org_state[paper["id"]]["last_seen"] = datetime.now(
                    timezone.utc
                ).isoformat()
                # Backfill the submission date for rows stored before it
                # was tracked; the deletion check needs it.
                if paper.get("published"):
                    metadata = org_state[paper["id"]].setdefault("paper_metadata", {})
                    metadata["published"] = paper.get("published")

                if new_hash != old_hash:
                    # Determine what changed
                    fields_changed = []
                    stored_metadata = org_state[paper["id"]].get("paper_metadata", {})

                    # Compare key fields
                    if paper.get("title", "") != stored_metadata.get("title", ""):
                        fields_changed.append("title")
                    if sorted(paper.get("authors", [])) != sorted(
                        stored_metadata.get("authors", [])
                    ):
                        fields_changed.append("authors")
                    if paper.get("primary_category", "") != stored_metadata.get(
                        "primary_category", ""
                    ):
                        fields_changed.append("category")
                    new_abstract_hash = hashlib.sha256(
                        (paper.get("abstract") or "").encode()
                    ).hexdigest()
                    if new_abstract_hash != stored_metadata.get("abstract_hash", ""):
                        fields_changed.append("abstract")

                    change = ChangeRecord(
                        paper_id=paper["id"],
                        change_type="updated",
                        old_hash=old_hash,
                        new_hash=new_hash,
                        change_date=datetime.now(timezone.utc),
                        fields_changed=fields_changed,
                        metadata={
                            "title": paper.get("title", ""),
                            "changes_detected": len(fields_changed),
                        },
                        old_paper_metadata=dict(stored_metadata),
                    )
                    changes.append(change)

                    # Update state
                    org_state[paper["id"]]["hash"] = new_hash
                    org_state[paper["id"]]["paper_metadata"] = {
                        "title": paper.get("title", ""),
                        "authors": paper.get("authors", [])[:5],
                        "primary_category": paper.get("primary_category"),
                        # Submission date: the windowed scan filters on it,
                        # so only a paper inside the window can be "missing".
                        "published": paper.get("published"),
                        "abstract_hash": new_abstract_hash,
                    }

        # Track missing papers — increment miss_count instead of instant deletion.
        # Only mark as deleted after DELETION_MISS_THRESHOLD consecutive misses.
        #
        # The scan is a partial, date-windowed, per-category query, so a stored
        # paper absent from `papers` is NOT necessarily deleted — it may simply
        # belong to a category we didn't scan or fall outside the date window.
        # When `tracked_categories` is given, only papers whose stored
        # primary_category is in that set are observable enough to be deletion
        # candidates.
        if scan_truncated:
            # Reset miss counters for everything observed, then stop: an
            # unobserved paper in a truncated window tells us nothing.
            for paper_id in stored_ids & current_ids:
                org_state[paper_id].pop("miss_count", None)
            logger.info(
                "deletion detection skipped (scan truncated) organization_id=%s",
                organization_id,
            )
            return changes

        for paper_id in sorted(stored_ids & current_ids):
            org_state[paper_id].pop("miss_count", None)
        for paper_id in sorted(stored_ids - current_ids):
            data = org_state[paper_id]
            if "deleted" in data:
                # Already deleted, skip
                continue

            if tracked_categories is not None:
                stored_category = (data.get("paper_metadata", {}) or {}).get(
                    "primary_category"
                )
                if stored_category not in tracked_categories:
                    # Not covered by this scan — cannot conclude deletion.
                    continue

            if window_start is not None:
                published = _parse_arxiv_datetime(
                    (data.get("paper_metadata", {}) or {}).get("published")
                )
                if published is None or published < window_start:
                    # Outside (or not known to be inside) the date window:
                    # it is absent because the query cannot return it.
                    data.pop("miss_count", None)
                    continue

            miss_count = data.get("miss_count", 0) + 1
            data["miss_count"] = miss_count

            if miss_count >= self.DELETION_MISS_THRESHOLD:
                change = ChangeRecord(
                    paper_id=paper_id,
                    change_type="deleted",
                    old_hash=data["hash"],
                    new_hash="",
                    change_date=datetime.now(timezone.utc),
                    fields_changed=[],
                    metadata=data.get("paper_metadata", {}),
                )
                changes.append(change)

                # Mark as deleted in state (keep record)
                data["deleted"] = datetime.now(timezone.utc).isoformat()
                logger.info(
                    f"Paper {paper_id} marked deleted after {miss_count} consecutive misses"
                )
            else:
                logger.debug(
                    f"Paper {paper_id} missing from results "
                    f"({miss_count}/{self.DELETION_MISS_THRESHOLD} misses)"
                )

        return changes

    async def apply_changes(
        self,
        changes: List[ChangeRecord],
        organization_id: Any,
        user_id: Optional[Any] = None,
        update_kg: bool = True,
    ) -> Dict[str, int]:
        """
        Apply changes to database and knowledge graph, scoped to a tenant.

        Args:
            changes: Detected change records to apply.
            organization_id: Tenant owning every created/updated Document.
            user_id: User to attribute created documents to (uploaded_by).
            update_kg: Whether to sync the knowledge graph.

        Returns:
            Summary of applied changes
        """
        summary = {"new": 0, "updated": 0, "deleted": 0, "errors": 0}
        failed_changes: List[ChangeRecord] = []

        async with get_async_session() as db:
            for change in changes:
                try:
                    if change.change_type == "new":
                        # Handle new paper
                        paper = await self._fetch_paper_details(change.paper_id)
                        if paper:
                            await self._ingest_new_paper(
                                paper, organization_id, user_id, update_kg
                            )
                            summary["new"] += 1
                            logger.info(f"Added new paper: {change.paper_id}")
                        else:
                            summary["errors"] += 1
                            failed_changes.append(change)

                    elif change.change_type == "updated":
                        # Handle updated paper
                        paper = await self._fetch_paper_details(change.paper_id)
                        if paper:
                            await self._update_existing_paper(
                                db, paper, change.fields_changed, organization_id
                            )
                            if update_kg:
                                await self._update_knowledge_graph(
                                    paper, organization_id
                                )
                            summary["updated"] += 1
                            logger.info(
                                f"Updated paper: {change.paper_id}, changed fields: {change.fields_changed}"
                            )
                        else:
                            summary["errors"] += 1
                            failed_changes.append(change)

                    elif change.change_type == "deleted":
                        # Handle deleted paper
                        await self._mark_paper_deleted(
                            db, change.paper_id, organization_id
                        )
                        summary["deleted"] += 1
                        logger.info(f"Marked paper as deleted: {change.paper_id}")

                except Exception as e:
                    summary["errors"] += 1
                    failed_changes.append(change)
                    logger.error(f"Error applying change for {change.paper_id}: {e}")

        # Detection already saved successful changes. Merge only failed-paper
        # corrections into the latest shared state so another worker's scan
        # cursor and paper updates are not overwritten by this older snapshot.
        if failed_changes:
            with self._state_update_lock():
                shared = self._redis_get_state()
                if isinstance(shared, dict):
                    self.state = shared
                org_state = self.state.get("__orgs__", {}).get(str(organization_id), {})
                corrected = False
                for change in failed_changes:
                    current = org_state.get(change.paper_id)
                    if not isinstance(current, dict):
                        continue
                    expected_hash = (
                        change.old_hash
                        if change.change_type == "deleted"
                        else change.new_hash
                    )
                    if current.get("hash") != expected_hash:
                        continue
                    self._revert_change_state(organization_id, change)
                    corrected = True
                if corrected:
                    self._save_state_unlocked()

        return summary

    def _revert_change_state(self, organization_id: Any, change: ChangeRecord):
        """Undo detect_changes' state write for a change that failed to apply.

        detect_changes stamps the new hash into state BEFORE apply runs, and
        apply_changes ends with save_state() regardless of per-paper failures.
        Without this revert, a transient failure (arXiv 429 was the observed
        case, Sentry JAVASCRIPT-NEXTJS-48/49) persisted the new hash anyway, so
        the next scan saw "no change" and the paper was silently never
        ingested/updated. Reverting makes the next scan re-emit the change.
        """
        org_state = self._org_state(organization_id)
        data = org_state.get(change.paper_id)
        if data is None:
            return
        if change.change_type == "new":
            org_state.pop(change.paper_id, None)
        elif change.change_type == "updated" and change.old_hash:
            data["hash"] = change.old_hash
            # Also restore the pre-image paper_metadata (title/authors/
            # category/abstract_hash) detect_changes already overwrote —
            # otherwise a retry compares the paper against its own new
            # metadata, finds no diff, and the change is lost instead of
            # re-emitted (Codex review, PR #1452).
            if change.old_paper_metadata is not None:
                data["paper_metadata"] = change.old_paper_metadata
        elif change.change_type == "deleted":
            # Keep miss_count at threshold so the next scan re-emits deletion.
            data.pop("deleted", None)

    async def _fetch_paper_details(self, paper_id: str) -> Optional[Dict[str, Any]]:
        """Fetch full paper details from arXiv"""
        try:
            async with ArXivIngestionService() as service:
                results = await service.search_papers(
                    query=f"id:{paper_id}", max_results=1
                )
                return results[0] if results else None
        except Exception as e:
            # arXiv 429s are expected transients (retried on the next scan via
            # _revert_change_state) — warning, not Sentry-error spam.
            log = logger.warning if "429" in str(e) else logger.error
            log(f"Failed to fetch paper {paper_id}: {e}")
            return None

    @staticmethod
    def _paper_metadata(paper: Dict[str, Any]) -> Dict[str, Any]:
        """Build the document_metadata payload for an arXiv paper.

        Keep the arXiv id in metadata for API compatibility; durable ingest
        also writes the canonical ``Document.arxiv_id`` key.
        """
        return {
            "arxiv_id": paper["id"],
            "source": "arxiv",
            "authors": paper.get("authors", []),
            "categories": paper.get("categories", []),
            "primary_category": paper.get("primary_category"),
            "published": paper.get("published"),
            "doi": paper.get("doi"),
            "arxiv_url": paper.get("arxiv_url"),
            "pdf_url": paper.get("pdf_url"),
        }

    # Marker matching the "\n# Content Preview\n\n" section arxiv_service's
    # _ingest_single_paper appends after extracting PDF text.
    _CONTENT_PREVIEW_MARKER = "\n# Content Preview\n\n"

    @classmethod
    def _compose_content_text(
        cls, paper: Dict[str, Any], existing_text: Optional[str]
    ) -> str:
        """Rebuild content_text for an abstract revision without discarding
        the richer text normal ingestion builds (Abstract/Authors/Categories
        sections, plus any PDF-extracted "# Content Preview" — see
        ArXivIngestionService._ingest_single_paper). A bare
        ``doc.content_text = paper["abstract"]`` overwrite would silently
        delete that PDF preview on every abstract-only revision (Codex
        review, PR #1452).
        """
        parts = [f"# Abstract\n\n{paper.get('abstract', '') or ''}"]
        if paper.get("authors"):
            parts.append(f"\n# Authors\n\n{', '.join(paper['authors'])}")
        if paper.get("categories"):
            parts.append(f"\n# Categories\n\n{', '.join(paper['categories'])}")

        if existing_text:
            idx = existing_text.find(cls._CONTENT_PREVIEW_MARKER)
            if idx != -1:
                parts.append(existing_text[idx:])

        return "\n".join(parts)

    @staticmethod
    def _paper_lookup_stmt(paper_id: str, organization_id: Any):
        """Tenant-scoped lookup supporting canonical and legacy arXiv rows."""
        return (
            select(Document)
            .where(
                Document.organization_id == organization_id,
                or_(
                    Document.arxiv_id == paper_id,
                    # .as_string(), NOT .astext — document_metadata is generic
                    # sqlalchemy.JSON; its comparator has no astext.
                    Document.document_metadata["arxiv_id"].as_string() == paper_id,
                ),
                Document.is_deleted.is_(False),
            )
            .order_by(Document.arxiv_id.is_not(None).desc(), Document.created_at)
            .limit(1)
        )

    async def _ingest_new_paper(
        self,
        paper: Dict[str, Any],
        organization_id: Any,
        user_id: Optional[Any],
        update_kg: bool,
    ):
        """Ingest a new paper into the database (tenant-scoped)."""
        from src.services.arxiv.persistence import persist_arxiv_documents

        source_document = SimpleNamespace(
            title=paper.get("title", "") or "",
            content_text=paper.get("abstract", "") or "",
            content_summary=None,
            document_metadata=self._paper_metadata(paper),
        )
        persisted = await persist_arxiv_documents(
            [source_document], user_id=user_id, organization_id=organization_id
        )
        if not persisted.document_ids:
            reason = persisted.failed_papers.get(
                paper["id"], "durable persistence returned no document"
            )
            raise RuntimeError(f"arXiv {paper['id']} ingest failed: {reason}")

        if update_kg:
            try:
                logger.info(f"Adding paper {paper['id']} to knowledge graph...")
                async with ArXivKnowledgeGraphIntegration() as kg:
                    result = await kg.process_paper_kg_integration(
                        paper, organization_id=str(organization_id)
                    )
                    if result:
                        logger.info(
                            f"Successfully added {paper['id']} to KG with {len(result.get('entities', []))} entities"
                        )
                    else:
                        logger.warning(
                            f"No result returned from KG integration for {paper['id']}"
                        )
            except Exception as e:
                logger.error(
                    f"Failed to add paper {paper['id']} to KG: {e}", exc_info=True
                )

    async def _update_existing_paper(
        self,
        db: AsyncSession,
        paper: Dict[str, Any],
        changed_fields: List[str],
        organization_id: Any,
    ):
        """Update an existing paper in the database (tenant-scoped)."""
        result = await db.execute(self._paper_lookup_stmt(paper["id"], organization_id))
        doc = result.scalar_one_or_none()

        if doc:
            force_update = "force_update" in changed_fields
            text_changed = force_update or bool(
                {"title", "abstract"}.intersection(changed_fields)
            )
            if force_update or "title" in changed_fields:
                doc.title = paper.get("title", doc.title) or doc.title
            if force_update or "abstract" in changed_fields:
                doc.content_text = self._compose_content_text(paper, doc.content_text)
            doc.arxiv_id = paper["id"]

            # Copy-update-reassign so SQLAlchemy detects the JSON mutation.
            md = dict(doc.document_metadata or {})
            md.update(
                {
                    "arxiv_id": paper["id"],
                    "authors": paper.get("authors", []),
                    "categories": paper.get("categories", []),
                    "primary_category": paper.get("primary_category"),
                    "published": paper.get("published"),
                    "doi": paper.get("doi"),
                    "last_updated": datetime.now(timezone.utc).isoformat(),
                }
            )
            doc.document_metadata = md

            if text_changed:
                # R2-M2: content changed but the stored checksum (and the S3
                # PDF artifact from the original revision) did not — every
                # later reuse path trusted a stale checksum. Recompute from
                # the new text and flag the binary artifact as stale so the
                # repair path re-fetches it instead of trusting it.
                import hashlib as _hl

                doc.checksum_sha256 = _hl.sha256(
                    (doc.content_text or "").encode("utf-8")
                ).hexdigest()
                md["source_pdf_stale"] = True

                from src.services.search.fulltext_search_service import (
                    fulltext_search_service,
                )

                await fulltext_search_service.async_update_document_search_vectors(
                    [str(doc.id)], db
                )
                logger.warning(
                    f"arxiv revision marked source PDF stale: "
                    f"{paper['id']} (document {doc.id})"
                )
            await db.commit()

    async def _update_knowledge_graph(
        self, paper: Dict[str, Any], organization_id: Any
    ):
        """Update knowledge graph with changed paper (tenant-scoped)."""
        try:
            async with ArXivKnowledgeGraphIntegration() as kg:
                # Extract new entities and relationships
                await kg.process_paper_kg_integration(
                    paper, organization_id=str(organization_id)
                )
        except Exception as e:
            logger.warning(f"Failed to update KG for paper {paper['id']}: {e}")

    async def _mark_paper_deleted(
        self, db: AsyncSession, paper_id: str, organization_id: Any
    ):
        """Soft-mark a paper as deleted in the database (tenant-scoped).

        There is no "deleted" ProcessingStatus — record the soft-delete via a
        metadata flag and leave processing_status untouched.
        """
        result = await db.execute(self._paper_lookup_stmt(paper_id, organization_id))
        doc = result.scalar_one_or_none()

        if doc:
            # Copy-update-reassign so SQLAlchemy detects the JSON mutation.
            md = dict(doc.document_metadata or {})
            md["deleted"] = True
            md["deleted_date"] = datetime.now(timezone.utc).isoformat()
            doc.document_metadata = md
            await db.commit()

    async def _confirm_deletions(
        self, changes: List[ChangeRecord], organization_id: Any, commit: bool
    ) -> List[ChangeRecord]:
        """Keep a "deleted" candidate only if arXiv reports it withdrawn.

        Missing from a scan is never enough: arXiv does not delete papers, it
        withdraws them and says so. A paper the id lookup still returns
        without a withdrawal notice is live (its miss count is reset); a
        failed lookup leaves the candidate for the next scan.
        """
        kept: List[ChangeRecord] = []
        rejected: List[Tuple[ChangeRecord, bool]] = []
        for change in changes:
            if change.change_type != "deleted":
                kept.append(change)
                continue
            details = await self._fetch_paper_details(change.paper_id)
            if details is not None and _reports_withdrawn(details):
                kept.append(change)
            else:
                rejected.append((change, details is not None))

        if rejected and commit:
            with self._state_update_lock():
                shared = self._redis_get_state()
                if isinstance(shared, dict):
                    self.state = shared
                org_state = self._org_state(organization_id)
                for change, still_live in rejected:
                    self._revert_change_state(organization_id, change)
                    if still_live and change.paper_id in org_state:
                        org_state[change.paper_id].pop("miss_count", None)
                self._save_state_unlocked()
        for change, still_live in rejected:
            logger.info(
                "Paper %s missing from scan but not withdrawn (%s); not deleted",
                change.paper_id,
                "still on arXiv" if still_live else "lookup failed, retry later",
            )
        return kept

    async def track_category_changes(
        self,
        categories: List[str],
        organization_id: Any,
        user_id: Optional[Any] = None,
        days_back: int = 7,
        update_db: bool = True,
    ) -> Dict[str, Any]:
        """
        Track changes for specific categories over a time period, scoped to a
        single organization.

        Args:
            categories: List of arXiv categories to track
            organization_id: Tenant owning tracking state + created documents
            user_id: User to attribute created documents to
            days_back: How many days back to look for changes
            update_db: Whether to apply changes to database

        Returns:
            Change tracking summary
        """
        logger.info(f"Tracking changes for categories: {categories}")

        # Search for papers in categories
        all_papers = []
        window_start = datetime.now(timezone.utc) - timedelta(days=days_back)
        scan_truncated = False
        async with ArXivIngestionService() as service:
            for category in categories:
                papers = await service.search_papers(
                    query=f"cat:{category}",
                    max_results=_SCAN_PAGE_SIZE,
                    date_from=window_start,
                )
                # A full page means arXiv had more: absence is no evidence.
                if len(papers) >= _SCAN_PAGE_SIZE:
                    scan_truncated = True
                all_papers.extend(papers)
                logger.info(f"Found {len(papers)} papers in {category}")

        # Remove duplicates
        seen_ids = set()
        unique_papers = []
        for paper in all_papers:
            if paper["id"] not in seen_ids:
                seen_ids.add(paper["id"])
                unique_papers.append(paper)

        logger.info(f"Total unique papers: {len(unique_papers)}")

        # Detect changes — restrict deletion candidates to the scanned
        # categories, and never mutate persisted state on a dry run.
        budgeted = self.detect_changes(
            unique_papers,
            organization_id=organization_id,
            tracked_categories=set(categories),
            commit=update_db,
            scan_truncated=scan_truncated,
            window_start=window_start,
            max_changes=MAX_APPLIED_CHANGES_PER_SCAN,
        )
        # Only report the budget as exhausted when it deferred work; decide
        # before deletion confirmation can drop candidates.
        budget_exhausted = cast(BudgetedChanges, budgeted).deferred > 0
        changes = await self._confirm_deletions(
            budgeted, organization_id, commit=update_db
        )

        # Group changes by type
        changes_by_type = {}
        for change in changes:
            if change.change_type not in changes_by_type:
                changes_by_type[change.change_type] = []
            changes_by_type[change.change_type].append(change)

        logger.info(
            f"Detected changes: {len(changes_by_type.get('new', []))} new, "
            f"{len(changes_by_type.get('updated', []))} updated, "
            f"{len(changes_by_type.get('deleted', []))} deleted"
        )

        # Apply changes if requested
        if update_db and changes:
            summary = await self.apply_changes(
                changes,
                organization_id=organization_id,
                user_id=user_id,
                update_kg=True,
            )
            logger.info(f"Applied changes: {summary}")
        else:
            summary = {
                "new": len(changes_by_type.get("new", [])),
                "updated": len(changes_by_type.get("updated", [])),
                "deleted": len(changes_by_type.get("deleted", [])),
                "errors": 0,
            }

        return {
            "categories": categories,
            "period_days": days_back,
            "papers_found": len(unique_papers),
            "changes_detected": len(changes),
            "change_budget": MAX_APPLIED_CHANGES_PER_SCAN,
            "budget_exhausted": budget_exhausted,
            "changes_by_type": changes_by_type,
            "applied": update_db,
            "summary": summary,
        }

    async def get_change_history(
        self, organization_id: Any, paper_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Get change history for papers within a single organization.

        Args:
            organization_id: Tenant whose tracking state to read
            paper_id: Specific paper ID to get history for, or None for all

        Returns:
            List of change records
        """
        changes = []

        org_state = self.state.get("__orgs__", {}).get(str(organization_id), {})
        for pid, data in org_state.items():
            if paper_id and pid != paper_id:
                continue

            record = {
                "paper_id": pid,
                "current_hash": data.get("hash", ""),
                "last_seen": data.get("last_seen", ""),
                "deleted": bool(data.get("deleted", False)),
                "miss_count": data.get("miss_count", 0),
                "metadata": data.get("paper_metadata", {}),
            }
            changes.append(record)

        return changes

    async def cleanup_old_state(self, organization_id: Any, days: int = 90):
        """Clean up state records for papers not seen in specified days,
        scoped to a single organization."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)

        with self._state_update_lock():
            shared = self._redis_get_state()
            if isinstance(shared, dict):
                self.state = shared
            org_state = self._org_state(organization_id)
            to_remove = []
            for paper_id, data in org_state.items():
                last_seen = datetime.fromisoformat(data["last_seen"])
                # Convert last_seen to timezone-aware if it's naive
                if last_seen.tzinfo is None:
                    last_seen = last_seen.replace(tzinfo=timezone.utc)
                if last_seen < cutoff and not data.get("deleted"):
                    to_remove.append(paper_id)

            for paper_id in to_remove:
                del org_state[paper_id]
                logger.info(f"Removed stale state for {paper_id}")

            if to_remove:
                self._save_state_unlocked()

        return len(to_remove)


# Singleton instance
change_tracker = ArXivChangeTracker()


async def track_arxiv_changes(
    organization_id: Any,
    user_id: Optional[Any] = None,
    categories: List[str] = None,
    days_back: int = 1,
):
    """
    Convenience function to track arXiv changes for a single organization.

    Args:
        organization_id: Tenant owning tracking state + created documents
        user_id: User to attribute created documents to
        categories: Categories to track (defaults to popular categories)
        days_back: Days to look back for changes
    """
    if categories is None:
        categories = ["cs.AI", "cs.LG", "cs.CV", "quant-ph", "stat.ML"]

    return await change_tracker.track_category_changes(
        categories,
        organization_id=organization_id,
        user_id=user_id,
        days_back=days_back,
    )

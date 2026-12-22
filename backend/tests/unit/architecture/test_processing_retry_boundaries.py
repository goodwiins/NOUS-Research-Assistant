"""``POST /processing/retry`` keeps its transaction in a service (GOO-1087).

The admin retry used to select candidates, reserve quota, take row locks,
mutate jobs and commit/roll back inline in ``api/documents/processing.py``.
GOO-1087 moved that transaction into
``services/processing/job_retry_service.py``. This guard pins both halves:

* the ``retry_failed_jobs`` handler makes no transaction call
  (``commit``/``rollback``/``flush``/``refresh``/``begin``/``begin_nested``)
  and takes no row lock; it validates the request and maps errors only;
* the service still takes the GOO-1060 lock order on every retried job: the
  live actor/organization SHARE lock, then ``Document`` FOR UPDATE, then
  ``ProcessingJob`` FOR UPDATE, read from the order the locking queries are
  awaited.

The handler check finds ``.with_for_update()`` calls only; it does not see a
lock taken through a helper such as ``lock_live_processing_actor``.

The real-PostgreSQL race proofs live in
``tests/integration/test_trigger_batch_start_postgres.py`` and
``tests/integration/test_processing_publication_postgres.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import cast

import pytest

pytestmark = pytest.mark.unit

SRC = Path(__file__).resolve().parents[3] / "src"
ROUTER = SRC / "api" / "documents" / "processing.py"
SERVICE = SRC / "services" / "processing" / "job_retry_service.py"
TXN_METHODS = frozenset(
    {"commit", "rollback", "flush", "refresh", "begin", "begin_nested"}
)


def _functions(path: Path) -> dict[str, ast.AsyncFunctionDef]:
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    return {
        node.name: node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
    }


def _attribute_calls(node: ast.AST, names: frozenset[str]) -> list[str]:
    return [
        f"line {call.lineno}: .{call.func.attr}()"
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr in names
    ]


def _lock_label(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name) and func.id == "lock_live_processing_actor":
        return "actor"
    if isinstance(func, ast.Attribute) and func.attr == "with_for_update":
        target = next((kw.value for kw in call.keywords if kw.arg == "of"), None)
        return target.id if isinstance(target, ast.Name) else "?"
    return None


def _lock_sequence(loop: ast.For) -> list[str]:
    """Return the loop's locks in the order their awaits run.

    A row lock is taken when its query executes, not when the statement is
    built, so the order is read from the awaits. Each lock must sit inline in
    the awaited call: a ``.with_for_update()`` statement built outside an await
    could run in a different order than it is written, so it fails the guard.
    """
    awaited: list[tuple[int, int, str]] = []
    inline: set[int] = set()
    for node in ast.walk(loop):
        if not isinstance(node, ast.Await):
            continue
        for call in ast.walk(node.value):
            if isinstance(call, ast.Call) and _lock_label(call) is not None:
                inline.add(id(call))
                label = _lock_label(call)
                awaited.append((call.lineno, call.col_offset, cast(str, label)))
    detached = [
        f"line {call.lineno}: {_lock_label(call)}"
        for call in ast.walk(loop)
        if isinstance(call, ast.Call)
        and _lock_label(call) is not None
        and id(call) not in inline
    ]
    assert not detached, (
        f"lock statements built outside an awaited call ({detached}); keep each "
        "lock inline in the await that executes it so its order is checkable."
    )
    return [label for *_position, label in sorted(awaited)]


def test_retry_handler_makes_no_transaction_call() -> None:
    handler = _functions(ROUTER).get("retry_failed_jobs")
    assert handler is not None, (
        f"{ROUTER} no longer defines retry_failed_jobs(); point this guard at "
        "the handler's new name rather than dropping it."
    )
    calls = _attribute_calls(handler, TXN_METHODS | {"with_for_update"})
    assert not calls, (
        f"retry_failed_jobs() in {ROUTER} owns a transaction call or row lock "
        f"({calls}); job_retry_service owns them, the router is transport only."
    )


def test_retry_service_keeps_actor_document_job_lock_order() -> None:
    body = _functions(SERVICE).get("_retry_failed_processing_jobs")
    assert body is not None, f"{SERVICE} no longer defines the retry body"
    loops = [node for node in ast.walk(body) if isinstance(node, ast.For)]
    assert len(loops) == 1, "expected exactly one per-job retry loop"
    assert _lock_sequence(loops[0]) == ["actor", "Document", "ProcessingJob"]
    assert _attribute_calls(
        loops[0], frozenset({"commit"})
    ), "each retried job must commit its mutation inside the service"


def test_guard_sees_an_inline_commit_and_lock_order() -> None:
    """The scans must catch the patterns the extraction removed."""
    handler = ast.parse(
        "async def h(db):\n"
        "    for j in js:\n"
        "        await db.execute(q.with_for_update(of=ProcessingJob))\n"
        "        await lock_live_processing_actor(db)\n"
        "        await db.commit()\n"
    ).body[0]
    assert isinstance(handler, ast.AsyncFunctionDef)
    assert _attribute_calls(handler, TXN_METHODS) == ["line 5: .commit()"]
    loop = handler.body[0]
    assert isinstance(loop, ast.For)
    assert _lock_sequence(loop) == ["ProcessingJob", "actor"]


def test_guard_rejects_a_lock_built_before_it_is_awaited() -> None:
    """Building Document first but awaiting ProcessingJob first must fail."""
    loop = ast.parse(
        "async def h(db):\n"
        "    for j in js:\n"
        "        await lock_live_processing_actor(db)\n"
        "        doc_q = q.with_for_update(of=Document)\n"
        "        await db.execute(q2.with_for_update(of=ProcessingJob))\n"
        "        await db.execute(doc_q)\n"
    ).body[0]
    assert isinstance(loop, ast.AsyncFunctionDef)
    for_loop = loop.body[0]
    assert isinstance(for_loop, ast.For)
    with pytest.raises(AssertionError, match="line 4: Document"):
        _lock_sequence(for_loop)

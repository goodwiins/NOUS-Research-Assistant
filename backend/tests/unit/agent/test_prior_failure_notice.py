"""An identical call that failed in an earlier turn is answered before approval.

The graphs are the real compiled ones, stopped before the compactor and the
tool node so no model and no tool runs. The ledger is an in-memory sqlite table.
"""

from __future__ import annotations

import inspect
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, TypeAlias, cast
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from sqlalchemy import Table, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.models.agent_tool_receipt import AgentToolOperation
from src.models.chat_message import ChatMessage, MessageRole
from src.models.thread import Thread
from src.services.agent import (
    _nodes_tools,
    code_sandbox_access,
    memory,
    prior_failure,
    tools_impl,
)
from src.services.agent._builders import MAX_TOOL_LOOPS, build_agent_graph
from src.services.agent.subgraphs.research_agent import build_research_subgraph
from src.services.agent.subgraphs.writing_agent import (
    MAX_WRITING_TOOL_LOOPS,
    build_writing_subgraph,
)
from src.services.agent.tool_operations import ToolOperationKey, claim_operation
from src.services.agent.tools_impl import (
    INGEST_METADATA_FAILED_REASON,
    INGEST_STATUS_FAILED,
    INGEST_STATUS_PARTIAL,
    _cap_tool_result,
    _draft_status_result,
    _tool_execute_code,
    _tool_forget_memory,
    _tool_revise_draft,
    _validated_tool_arguments,
)
from src.services.arxiv.persistence import STORAGE_FAILED_REASON
from src.services.research import draft_generation_service
from src.services.sandbox import e2b_sandbox_manager
from src.services.sandbox.e2b_sandbox_manager import SandboxManager

pytestmark = [pytest.mark.unit]

USER_ID = str(uuid.uuid4())
ORG_ID = str(uuid.uuid4())
PROJECT_ID = str(uuid.uuid4())
THREAD_ID = str(uuid.uuid4())
OTHER_THREAD_ID = str(uuid.uuid4())
EARLIER_TURN = str(uuid.uuid4())
LATER_TURN = str(uuid.uuid4())
THIS_TURN = str(uuid.uuid4())
LAST_TURN = datetime(2026, 1, 1, tzinfo=timezone.utc)
DRAFT_ARGS = {"project_id": PROJECT_ID, "themes": ["one"]}
FAILURE = {
    "error": "Fixture failure",
    "error_type": "fatal",
    "error_category": "draft_generation_failed",
}
INVALID_ID_REASON = "arXiv returned no metadata (invalid ID or paper not yet indexed)"

Sessions: TypeAlias = async_sessionmaker[AsyncSession]


@pytest.fixture
async def ledger(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Sessions]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        for table in (
            AgentToolOperation.__table__,
            ChatMessage.__table__,
            Thread.__table__,
        ):
            await connection.run_sync(cast(Table, table).create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as db:
        for thread_id in (THREAD_ID, OTHER_THREAD_ID):
            db.add(
                Thread(
                    id=uuid.UUID(thread_id), title="Test", conversation_id=uuid.uuid4()
                )
            )
    monkeypatch.setattr("src.core.database.AsyncSessionLocal", sessions)
    yield sessions
    await engine.dispose()


@pytest.fixture(autouse=True)
def audit(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, AsyncMock]:
    raised, recorded = Mock(), AsyncMock()
    monkeypatch.setattr(_nodes_tools, "hitl_log_raised", raised)
    monkeypatch.setattr(_nodes_tools, "record_hitl_decision", recorded)
    return raised, recorded


async def _add_row(
    sessions: Sessions,
    *,
    tool_name: str = "create_draft",
    args: dict[str, Any] = DRAFT_ARGS,
    result: dict[str, Any] | None = FAILURE,
    state: str = "completed",
    user_id: str = USER_ID,
    organization_id: str | None = None,
    thread_id: str = THREAD_ID,
    turn_id: str = EARLIER_TURN,
    created_at: datetime = LAST_TURN,
    message: dict[str, Any] | None = {},
) -> None:
    """Store one call and, unless ``message`` is None, its turn's user message."""
    key = ToolOperationKey.from_context(
        organization_id=organization_id,
        user_id=user_id,
        thread_id=thread_id,
        turn_id=turn_id,
        tool_call_id=f"old-{uuid.uuid4()}",
        tool_name=tool_name,
        arguments=_validated_tool_arguments(tool_name, args),
    )
    async with sessions() as db:
        db.add(
            AgentToolOperation(
                operation_id=key.operation_id,
                organization_id=key.organization_id,
                user_id=key.user_id,
                thread_id=key.thread_id,
                turn_id=key.turn_id,
                tool_call_id=key.tool_call_id,
                tool_name=key.tool_name,
                args_hash=key.args_hash,
                state=state,
                owner_token=uuid.uuid4(),
                result=result,
                created_at=created_at,
            )
        )
        if message is not None:
            row = {
                "thread_id": uuid.UUID(THREAD_ID),
                "client_message_id": uuid.UUID(turn_id),
                "role": MessageRole.USER,
                "content": "Write it",
            }
            db.add(ChatMessage(**{**row, **message}))
        await db.commit()


def _call(
    call_id: str = "new",
    name: str = "create_draft",
    args: dict[str, Any] = DRAFT_ARGS,
) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


@dataclass
class _Run:
    """One turn on a real graph whose model output is written by the test."""

    prefix: str = "writing_"
    organization_id: str = ""
    page_context: dict[str, Any] = field(
        default_factory=lambda: {"type": "project", "project_id": PROJECT_ID}
    )

    def __post_init__(self) -> None:
        builders: dict[str, Any] = {
            "": build_agent_graph,
            "research_": build_research_subgraph,
            "writing_": build_writing_subgraph,
        }
        self.graph = builders[self.prefix]().compile(
            checkpointer=MemorySaver(),
            interrupt_before=[self.node("compactor_node"), self.node("tool_node")],
        )
        self.config: Any = {
            "configurable": {
                "thread_id": THREAD_ID,
                "user_id": USER_ID,
                "organization_id": self.organization_id,
            }
        }

    def node(self, name: str) -> str:
        return f"{self.prefix}{name}"

    async def start(
        self,
        *calls: dict[str, Any],
        tool_loop_count: int = 0,
        intent: str = "writing",
    ) -> Any:
        return await self.emit(
            *calls,
            question=HumanMessage(content="Write it", id="human"),
            tool_operation_protocol_version=1,
            tool_operation_turn_id=THIS_TURN,
            tool_loop_count=tool_loop_count,
            error_count=0,
            page_context=self.page_context,
            intent=intent,
        )

    async def emit(
        self, *calls: dict[str, Any], question: Any = None, **state: Any
    ) -> Any:
        """Write one model reply and run up to the next stop."""
        reply = AIMessage(content="", tool_calls=cast(Any, list(calls)))
        await self.graph.aupdate_state(
            self.config,
            {"messages": [question, reply] if question else [reply], **state},
            as_node=self.node("llm_node"),
        )
        await self.graph.ainvoke(None, self.config)
        return await self.graph.aget_state(self.config)

    async def approve(self) -> Any:
        await self.graph.ainvoke(Command(resume={"confirmed": True}), self.config)
        return await self.graph.aget_state(self.config)

    def assert_paused(self, snapshot: Any) -> None:
        assert snapshot.next == (self.node("interrupt_node"),)
        assert [bool(task.interrupts) for task in snapshot.tasks] == [True]
        assert _tool_messages(snapshot) == []


def _tool_messages(snapshot: Any) -> list[ToolMessage]:
    return [m for m in snapshot.values["messages"] if isinstance(m, ToolMessage)]


@pytest.mark.parametrize(
    ("prefix", "tool_name", "args"),
    [
        ("", "create_draft", DRAFT_ARGS),
        ("writing_", "create_draft", DRAFT_ARGS),
        ("research_", "ingest_arxiv_papers", {"paper_ids": ["2401.00001"]}),
    ],
)
async def test_earlier_failure_answers_the_call_instead_of_an_approval(
    ledger: Sessions, prefix: str, tool_name: str, args: dict[str, Any]
) -> None:
    run = _Run(prefix)
    effective = _nodes_tools._with_injected_project_id(
        _call(name=tool_name, args=args), run.page_context
    )["args"]
    await _add_row(ledger, tool_name=tool_name, args=effective)

    snapshot = await run.start(_call(name=tool_name, args=args))

    assert snapshot.next == (run.node("compactor_node"),)
    assert not any(task.interrupts for task in snapshot.tasks)
    [message] = _tool_messages(snapshot)
    assert (message.tool_call_id, message.status) == ("new", "error")
    payload = json.loads(cast(str, message.content))
    assert "Fixture failure" in payload["error"]
    assert "earlier turn" in payload["error"]
    assert "was not run" in payload["error"]
    assert payload["error_category"] == "draft_generation_failed"
    assert "make the same call again" in payload["retry_guidance"]


async def test_notice_does_not_count_as_a_running_draft(ledger: Sessions) -> None:
    await _add_row(ledger)

    snapshot = await _Run().start(_call())

    assert len(_tool_messages(snapshot)) == 1
    pending = _nodes_tools.pending_create_draft(snapshot.values["messages"])
    assert pending == (None, "")


async def test_project_filled_from_the_page_matches_the_executed_call(
    ledger: Sessions,
) -> None:
    await _add_row(ledger)
    without_project = {k: v for k, v in DRAFT_ARGS.items() if k != "project_id"}

    snapshot = await _Run().start(_call(args=without_project))

    assert "Fixture failure" in str(_tool_messages(snapshot)[0].content)


@pytest.mark.parametrize("prefix", ["", "writing_"])
async def test_same_call_after_the_notice_is_approved_and_reaches_the_tool(
    ledger: Sessions, prefix: str
) -> None:
    """A repeat after the notice is approved, then claimed instead of replayed.

    Mutation checks (2026-12-29), from backend/; each must fail both cases:
    - src/services/agent/prior_failure.py:138: drop the ``notice_id in`` check
      and its return. The repeat gets a second notice instead of a pause.
    - src/services/agent/tool_operations.py:252: drop the ``turn_id`` filter in
      ``claim_operation``. The claim replays the old failure as ``completed``.
    Run: pytest -q tests/unit/agent/test_prior_failure_notice.py -k same_call_after
    """
    await _add_row(ledger)
    run = _Run(prefix)
    await run.start(_call())

    paused = await run.emit(_call("again"))
    assert paused.next == (run.node("interrupt_node"),)
    assert [bool(task.interrupts) for task in paused.tasks] == [True]

    approved = await run.approve()
    assert approved.next == (run.node("tool_node"),)
    assert [m.tool_call_id for m in _tool_messages(approved)] == ["new"]

    # The ledger lets the approved repeat run instead of replaying the failure.
    key, _ = _nodes_tools._operation_key_for_call(
        next(
            m for m in reversed(approved.values["messages"]) if isinstance(m, AIMessage)
        ).tool_calls[0],
        run.config,
        run.page_context,
        approved.values,
    )
    async with ledger() as db, db.begin():
        claim = await claim_operation(db, key, external=True)
    assert claim.status == "claimed"


@pytest.mark.parametrize(
    "result",
    [
        {"error": "The request timed out"},
        {"error": "Fixture failure", "error_type": "transient"},
        {"error": "Fixture", "error_category": "draft_generation_conflict"},
        {"error": "Fixture", "error_category": "draft_generation_rate_limited"},
    ],
    ids=["transient-text", "transient-type", "conflict", "rate-limited"],
)
async def test_temporary_failure_goes_to_approval(
    ledger: Sessions, result: dict[str, Any]
) -> None:
    await _add_row(ledger, result=result)
    run = _Run()
    run.assert_paused(await run.start(_call()))


VERSION_CONFLICT = (
    "Another draft generation for this project finished first. "
    "Retry to generate a new version."
)


@pytest.mark.parametrize(
    "status",
    [
        {"status": "failed", "current_step": "Error: Request timed out."},
        {"status": "failed", "current_step": "Error: 429 - Too Many Requests"},
        {"status": "failed", "current_step": VERSION_CONFLICT},
        {
            "status": "failed",
            "current_step": "Draft generation failed",
            "error_code": "version_conflict",
        },
        {"status": "failed", "current_step": f"Error: {TimeoutError()}"},
        {"status": "failed", "current_step": "Error: Error code: 500 - {'error': {}}"},
        {"status": "failed", "current_step": "Error: Error code: 503 - {'error': {}}"},
        {"status": "cancelled", "current_step": "Cancelled by user"},
        {"status": "interrupted", "current_step": "Draft generation interrupted"},
    ],
    ids=[
        "timeout",
        "429",
        "conflict-live",
        "conflict-saved",
        "timeout-without-text",
        "model-500",
        "model-503",
        "cancelled",
        "lost",
    ],
)
async def test_temporary_draft_status_goes_to_approval(
    ledger: Sessions, status: dict[str, Any]
) -> None:
    stored = _draft_status_result({"task_id": "t"}, status)
    assert stored["error_type"] == "fatal"
    await _add_row(ledger, result=stored)
    run = _Run()
    run.assert_paused(await run.start(_call()))


@pytest.mark.parametrize("error", ["No usable sources", "Error code: 400 - bad schema"])
async def test_lasting_draft_status_is_shown(ledger: Sessions, error: str) -> None:
    status = {"status": "failed", "current_step": f"Error: {error}"}
    await _add_row(ledger, result=_draft_status_result({"task_id": "t"}, status))
    snapshot = await _Run().start(_call())
    assert error in str(_tool_messages(snapshot)[0].content)


def test_draft_service_still_writes_the_version_conflict_text() -> None:
    source = inspect.getsource(draft_generation_service)
    assert prior_failure._VERSION_CONFLICT_TEXT in source


REVISE_ARGS = {"project_id": PROJECT_ID, "instructions": "Shorten it"}


@pytest.mark.parametrize(
    ("error", "is_temporary"),
    [
        (draft_generation_service.DraftBaseChangedError("changed; retry"), True),
        (ValueError("Base draft source documents are unavailable"), False),
    ],
    ids=["base-changed", "sources-gone"],
)
async def test_only_a_changed_base_draft_sends_a_revision_to_approval(
    ledger: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    is_temporary: bool,
) -> None:
    monkeypatch.setattr(
        tools_impl, "_verify_project_ownership", AsyncMock(return_value=Mock())
    )
    monkeypatch.setattr(
        draft_generation_service.DraftGenerationService,
        "revise_draft",
        AsyncMock(side_effect=error),
    )
    stored = _cap_tool_result(
        await _tool_revise_draft(REVISE_ARGS, AsyncMock(), Mock(id=USER_ID)),
        tool_name="revise_draft",
    )
    assert stored["error_type"] == "fatal"
    await _add_row(ledger, tool_name="revise_draft", args=REVISE_ARGS, result=stored)
    run = _Run()
    snapshot = await run.start(_call(name="revise_draft", args=REVISE_ARGS))
    if is_temporary:
        run.assert_paused(snapshot)
    else:
        assert len(_tool_messages(snapshot)) == 1


CODE_ARGS = {"code": "print(1)", "description": "Print a number"}


async def _stored_code_result(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> dict[str, Any]:
    """Return what the real tool and sandbox manager store for this failure."""
    manager = SandboxManager()
    sandbox = AsyncMock()
    if error == "execution_limit_exceeded":
        monkeypatch.setattr(e2b_sandbox_manager, "MAX_EXECUTIONS_PER_RUN", 0)
    elif error == "execution_error":
        sandbox.run_code.side_effect = RuntimeError("sandbox is gone")
    elif error == "timeout":
        sandbox.run_code.side_effect = TimeoutError()
    else:
        sandbox.run_code.return_value = Mock(error=error, results=[], logs=None)
    monkeypatch.setattr(
        manager, "get_or_create_sandbox", AsyncMock(return_value=sandbox)
    )
    monkeypatch.setattr(SandboxManager, "is_available", True)
    monkeypatch.setattr(e2b_sandbox_manager, "get_sandbox_manager", lambda: manager)

    async def run_operation(_scope: Any, operation: Any, **_: Any) -> Any:
        return await operation()

    monkeypatch.setattr(code_sandbox_access, "run_sandbox_operation", run_operation)
    user = Mock(id=USER_ID, organization_id=ORG_ID)
    result = await _tool_execute_code(CODE_ARGS, THREAD_ID, user)
    if manager._cleanup_task is not None:
        manager._cleanup_task.cancel()
    assert result["error"] == error
    return result


@pytest.mark.parametrize("prefix", ["", "research_"])
@pytest.mark.parametrize(
    "error", ["execution_error", "execution_limit_exceeded", "timeout"]
)
async def test_sandbox_failure_goes_to_approval(
    ledger: Sessions, monkeypatch: pytest.MonkeyPatch, error: str, prefix: str
) -> None:
    result = await _stored_code_result(monkeypatch, error)
    await _add_row(ledger, tool_name="execute_code", args=CODE_ARGS, result=result)
    run = _Run(prefix)
    call = _call(name="execute_code", args=CODE_ARGS)
    run.assert_paused(await run.start(call, intent="general"))


@pytest.mark.parametrize(
    "error", ["sandbox_budget_exhausted", "package_install_timeout"]
)
async def test_code_that_never_started_goes_to_approval(
    ledger: Sessions, error: str
) -> None:
    assert f'"error": "{error}"' in inspect.getsource(_tool_execute_code)
    result = {"status": "error", "error": error}
    await _add_row(ledger, tool_name="execute_code", args=CODE_ARGS, result=result)
    run = _Run("")
    call = _call(name="execute_code", args=CODE_ARGS)
    run.assert_paused(await run.start(call, intent="general"))


@pytest.mark.parametrize("name", ["x", "timeout"])
async def test_error_in_the_users_code_is_shown(
    ledger: Sessions, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    error = f"NameError: name '{name}' is not defined"
    result = await _stored_code_result(monkeypatch, error)
    await _add_row(ledger, tool_name="execute_code", args=CODE_ARGS, result=result)
    call = _call(name="execute_code", args=CODE_ARGS)
    snapshot = await _Run("").start(call, intent="general")
    payload = json.loads(str(_tool_messages(snapshot)[0].content))
    assert error in payload["error"]
    assert payload["error_type"] == "fatal"


async def test_unavailable_memory_store_goes_to_approval(
    ledger: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(memory, "get_memory_store", AsyncMock(return_value=None))
    args = {"query": "my old address"}
    result = await _tool_forget_memory(query=args["query"], user_id=USER_ID)
    assert "error" in result
    await _add_row(ledger, tool_name="forget_memory", args=args, result=result)
    run = _Run("")
    call = _call(name="forget_memory", args=args)
    run.assert_paused(await run.start(call, intent="general"))


async def test_partial_import_goes_to_approval(ledger: Sessions) -> None:
    args = {"paper_ids": ["2401.00001", "2401.00002"], "project_id": PROJECT_ID}
    result = {"status": INGEST_STATUS_PARTIAL, "error": "Ingested 1 of 2"}
    await _add_row(ledger, tool_name="ingest_arxiv_papers", args=args, result=result)
    run = _Run("research_")
    run.assert_paused(await run.start(_call(name="ingest_arxiv_papers", args=args)))


@pytest.mark.parametrize(
    ("reasons", "is_temporary"),
    [
        ([STORAGE_FAILED_REASON], True),
        ([INGEST_METADATA_FAILED_REASON], True),
        ([INVALID_ID_REASON, STORAGE_FAILED_REASON], True),
        ([INVALID_ID_REASON], False),
    ],
    ids=["storage", "metadata", "storage-and-invalid", "invalid"],
)
async def test_only_an_outage_sends_an_empty_import_to_approval(
    ledger: Sessions, reasons: list[str], is_temporary: bool
) -> None:
    papers = {f"2401.0000{n}": reason for n, reason in enumerate(reasons, 1)}
    args = {"paper_ids": list(papers), "project_id": PROJECT_ID}
    result = {
        "status": INGEST_STATUS_FAILED,
        "failed_papers": [{"paper_id": p, "reason": r} for p, r in papers.items()],
        "error": f"Ingested 0 of {len(papers)} paper(s).",
    }
    stored = _cap_tool_result(result, tool_name="ingest_arxiv_papers")
    await _add_row(ledger, tool_name="ingest_arxiv_papers", args=args, result=stored)
    run = _Run("research_")
    snapshot = await run.start(_call(name="ingest_arxiv_papers", args=args))
    if is_temporary:
        run.assert_paused(snapshot)
    else:
        assert "Ingested 0" in str(_tool_messages(snapshot)[0].content)


@pytest.mark.parametrize(
    ("prefix", "ceiling"),
    [("", MAX_TOOL_LOOPS), ("writing_", MAX_WRITING_TOOL_LOOPS)],
)
async def test_notice_never_uses_the_last_tool_loop(
    ledger: Sessions, prefix: str, ceiling: int
) -> None:
    await _add_row(ledger)

    last = _Run(prefix)
    last.assert_paused(await last.start(_call(), tool_loop_count=ceiling - 1))

    earlier = _Run(prefix)
    await earlier.start(_call(), tool_loop_count=ceiling - 2)
    repeated = await earlier.emit(_call("again"))
    assert repeated.next == (earlier.node("interrupt_node"),)


@pytest.mark.parametrize(
    ("state", "result"),
    [
        ("completed", {"status": "queued"}),
        ("unknown", FAILURE),
        ("claimed", None),
        ("dispatched", None),
    ],
)
async def test_only_the_newest_attempt_counts(
    ledger: Sessions, state: str, result: dict[str, Any] | None
) -> None:
    await _add_row(ledger)
    await _add_row(
        ledger,
        turn_id=LATER_TURN,
        state=state,
        result=result,
        created_at=LAST_TURN + timedelta(minutes=5),
    )
    run = _Run()
    run.assert_paused(await run.start(_call()))


async def test_newest_failure_wins_over_an_older_success(ledger: Sessions) -> None:
    await _add_row(ledger, result={"status": "queued"})
    await _add_row(
        ledger, turn_id=LATER_TURN, created_at=LAST_TURN + timedelta(minutes=5)
    )
    snapshot = await _Run().start(_call())
    assert "Fixture failure" in str(_tool_messages(snapshot)[0].content)


async def test_different_arguments_go_to_approval(ledger: Sessions) -> None:
    await _add_row(ledger)
    run = _Run()
    run.assert_paused(await run.start(_call(args={**DRAFT_ARGS, "themes": ["two"]})))


async def test_another_tools_failure_goes_to_approval(ledger: Sessions) -> None:
    await _add_row(ledger)
    async with ledger.begin() as db:
        await db.execute(update(AgentToolOperation).values(tool_name="revise_draft"))
    run = _Run()
    run.assert_paused(await run.start(_call()))


async def test_no_earlier_attempt_goes_to_approval(ledger: Sessions) -> None:
    run = _Run()
    run.assert_paused(await run.start(_call()))


async def test_same_turn_failure_is_left_to_the_execution_guard(
    ledger: Sessions,
) -> None:
    await _add_row(ledger, turn_id=THIS_TURN)
    run = _Run()
    run.assert_paused(await run.start(_call()))


async def test_unusable_key_goes_to_approval(ledger: Sessions) -> None:
    await _add_row(ledger)
    run = _Run()
    run.assert_paused(await run.start(_call(args={"themes": 3})))


async def test_ledger_read_failure_goes_to_approval_without_leaking(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ledger: Sessions
) -> None:
    monkeypatch.setattr(
        prior_failure,
        "find_prior_failure",
        AsyncMock(side_effect=RuntimeError("bound value Fixture")),
    )
    run = _Run()
    run.assert_paused(await run.start(_call()))

    [record] = [r for r in caplog.records if r.name == prior_failure.__name__]
    assert record.levelname == "WARNING"
    assert "RuntimeError" in record.getMessage()
    assert "Fixture" not in record.getMessage()
    assert record.exc_info is None


@pytest.mark.parametrize(
    ("row", "caller_org"),
    [
        ({"user_id": str(uuid.uuid4())}, ""),
        ({"organization_id": str(uuid.uuid4())}, ORG_ID),
        ({"organization_id": ORG_ID}, ""),
        ({"organization_id": None}, ORG_ID),
        ({"thread_id": OTHER_THREAD_ID}, ""),
    ],
    ids=["user", "org", "org-set-caller-null", "org-null-caller-set", "thread"],
)
async def test_another_owners_failure_is_never_shown(
    ledger: Sessions, row: dict[str, Any], caller_org: str
) -> None:
    await _add_row(ledger, **row)
    run = _Run(organization_id=caller_org)
    snapshot = await run.start(_call())
    run.assert_paused(snapshot)
    assert "Fixture failure" not in str(snapshot.values["messages"])


@pytest.mark.parametrize(
    "message",
    [
        {"superseded_by_message_id": uuid.uuid4()},
        {"is_deleted": True},
        {"thread_id": uuid.UUID(OTHER_THREAD_ID)},
        {"role": MessageRole.ASSISTANT},
        None,
    ],
    ids=["edited", "deleted", "other-thread", "not-a-user-message", "missing"],
)
async def test_failure_from_a_removed_turn_is_never_shown(
    ledger: Sessions, message: dict[str, Any] | None
) -> None:
    await _add_row(ledger, message=message)
    run = _Run()
    snapshot = await run.start(_call())
    run.assert_paused(snapshot)
    assert "Fixture failure" not in str(snapshot.values["messages"])


async def test_removed_turn_does_not_uncover_an_older_failure(
    ledger: Sessions,
) -> None:
    await _add_row(ledger)
    await _add_row(
        ledger,
        turn_id=LATER_TURN,
        created_at=LAST_TURN + timedelta(minutes=5),
        message={"is_deleted": True},
    )
    run = _Run()
    run.assert_paused(await run.start(_call()))


async def test_branched_thread_never_shows_an_earlier_failure(
    ledger: Sessions,
) -> None:
    """An edit there leaves the old message unmarked, so it cannot be told apart."""
    await _add_row(ledger)
    async with ledger.begin() as db:
        await db.execute(update(Thread).values(message_branching=True))
    run = _Run()
    run.assert_paused(await run.start(_call()))


async def test_unnamed_turn_goes_to_approval(ledger: Sessions) -> None:
    await _add_row(ledger, turn_id="not-a-uuid", message=None)
    run = _Run()
    run.assert_paused(await run.start(_call()))


async def test_own_organization_failure_is_shown(ledger: Sessions) -> None:
    await _add_row(ledger, organization_id=ORG_ID)
    snapshot = await _Run(organization_id=ORG_ID).start(_call())
    assert "Fixture failure" in str(_tool_messages(snapshot)[0].content)


async def test_batch_with_one_match_runs_nothing_and_pairs_every_call(
    ledger: Sessions,
) -> None:
    await _add_row(ledger)
    run = _Run()
    other = _call("other", args={**DRAFT_ARGS, "themes": ["two"]})

    snapshot = await run.start(other, _call())

    assert snapshot.next == (run.node("compactor_node"),)
    messages = _tool_messages(snapshot)
    assert [m.tool_call_id for m in messages] == ["other", "new"]
    assert "Fixture failure" not in str(messages[0].content)
    assert "can be called again" in str(messages[0].content)
    assert "Fixture failure" in str(messages[1].content)


@pytest.mark.parametrize("prefix", ["", "writing_"])
async def test_notice_costs_one_loop_and_leaves_no_trace_of_a_run(
    ledger: Sessions, audit: tuple[Mock, AsyncMock], prefix: str
) -> None:
    await _add_row(ledger)
    snapshot = await _Run(prefix).start(_call())

    assert len(_tool_messages(snapshot)) == 1
    assert snapshot.values["tool_loop_count"] == 1
    assert snapshot.values["error_count"] == 0
    async with ledger() as db:
        rows = await db.scalar(select(func.count()).select_from(AgentToolOperation))
    assert rows == 1
    raised, recorded = audit
    raised.assert_not_called()
    recorded.assert_not_called()


@pytest.mark.parametrize("prefix", ["", "writing_"])
async def test_failure_recorded_during_the_pause_keeps_the_approval(
    ledger: Sessions, prefix: str
) -> None:
    """The lookup is not repeated when the pause node restarts on resume.

    The guard is the separate node: src/services/agent/_builders.py:243 (main) and
    src/services/agent/subgraphs/_factory.py:569 (branches).

    Mutation check (2026-12-29), from backend/: also await that node's function
    inside the pause node, before ``interrupt()``, and return its result when it
    is not empty (_nodes_tools.py:316 and _factory.py:396). Both cases must fail
    because the notice replaces the approval.
    Run: pytest -q tests/unit/agent/test_prior_failure_notice.py -k during_the_pause
    """
    run = _Run(prefix)
    run.assert_paused(await run.start(_call()))
    await _add_row(ledger)

    approved = await run.approve()

    assert approved.next == (run.node("tool_node"),)
    assert _tool_messages(approved) == []


async def test_new_turn_clears_shown_notices(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.services.agent import _nodes_classify
    from src.services.agent.runtime_snapshot import turn_reset_fields

    assert turn_reset_fields()["prior_failure_notices"] == []

    for subtask in ("rag_node", "_classify_core", "memory_retrieval_node"):
        monkeypatch.setattr(_nodes_classify, subtask, AsyncMock(return_value={}))
    update = await _nodes_classify.preprocessing_node(
        cast(
            Any,
            {
                "messages": [HumanMessage(content="Next", id="human-2")],
                "prior_failure_notices": ["create_draft:shown"],
            },
        ),
        {"configurable": {"thread_id": THREAD_ID}},
    )
    assert update["prior_failure_notices"] == []

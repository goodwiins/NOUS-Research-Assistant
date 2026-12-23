from collections.abc import Callable
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.user import User
from src.services.agent.tools_impl import _dispatch_tool, _tool_create_draft
from src.services.research.draft_generation_service import DraftGenerationService

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_native_artifact_context_uses_server_thread_and_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.core.config import settings

    monkeypatch.setattr(settings, "ARTIFACTS_ENABLED", True)
    project = SimpleNamespace(id=uuid4(), name="Review")
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    thread_id = uuid4()
    run_id = uuid4()
    db, _ = _request_session()
    service = MagicMock()
    service.generate_draft = AsyncMock(
        return_value={"task_id": "native", "status": "pending"}
    )
    with (
        patch(
            "src.services.agent.tools_impl._verify_project_ownership",
            new=AsyncMock(return_value=project),
        ),
        patch(
            "src.services.research.draft_generation_service.DraftGenerationService"
        ) as service_cls,
    ):
        service_cls.return_value = service
        service_cls.wait_for_terminal_status = AsyncMock(
            return_value={"status": "completed", "draft_id": "d"}
        )
        await _dispatch_tool(
            "create_draft",
            {
                "project_id": str(project.id),
                "themes": ["review"],
                "thread_id": str(uuid4()),
                "user_id": str(uuid4()),
            },
            db=db,
            current_user=user,
            thread_id=str(thread_id),
            run_id=str(run_id),
        )
    context = service.generate_draft.await_args.kwargs["artifact_context"]
    assert context.user_id == user.id
    assert context.organization_id == user.organization_id
    assert context.project_id == project.id
    assert context.thread_id == thread_id
    assert context.run_id == run_id
    assert context.consent_id is None


async def test_draft_node_forwards_server_run_correlation() -> None:
    from src.services.agent._nodes_tools import _execute_single_tool

    run_id = str(uuid4())
    actor, organization, project, thread = [str(uuid4()) for _ in range(4)]
    executor = AsyncMock(return_value={"status": "completed", "draft_id": "d"})
    with patch("src.services.agent.graph._get_execute_tool", return_value=executor):
        result = await _execute_single_tool(
            {
                "name": "create_draft",
                "args": {"project_id": project, "themes": ["review"]},
                "id": "native-call",
            },
            {
                "configurable": {
                    "user_id": actor,
                    "organization_id": organization,
                    "thread_id": thread,
                },
                "metadata": {"agent_run_id": run_id},
            },
            {},
            {
                "tool_operation_protocol_version": 1,
                "tool_operation_turn_id": str(uuid4()),
            },
        )
    assert result["execution"]["status"] == "completed"
    assert executor.await_args.kwargs["run_id"] == run_id
    assert "run_id" not in executor.await_args.kwargs["args"]


def _request_session() -> tuple[MagicMock, Callable[[], bool]]:
    request_transaction_open = True

    async def commit() -> None:
        nonlocal request_transaction_open
        request_transaction_open = False

    db = MagicMock()
    db.commit = AsyncMock(side_effect=commit)
    return db, lambda: request_transaction_open


async def test_create_draft_tool_returns_completed_terminal_payload() -> None:
    project = SimpleNamespace(id=uuid4(), name="Transformers")
    user = cast(User, SimpleNamespace(id=uuid4()))
    db, request_transaction_open = _request_session()
    service = MagicMock()

    async def generate_draft(**_: object) -> dict[str, str]:
        # Source validation owns the first commit; invalid selections must
        # roll back before the worker can be published.
        assert request_transaction_open()
        await db.commit()
        return {"task_id": "task-1", "status": "pending"}

    service.generate_draft = AsyncMock(side_effect=generate_draft)

    async def wait_for_terminal_status(
        task_id: str, *, timeout_seconds: float
    ) -> dict[str, str | int]:
        assert not request_transaction_open()
        assert task_id == "task-1"
        assert timeout_seconds == 105.0
        return {
            "task_id": "task-1",
            "status": "completed",
            "draft_id": "draft-9",
            "progress": 100,
        }

    with (
        patch(
            "src.services.agent.tools_impl._verify_project_ownership",
            new=AsyncMock(return_value=project),
        ),
        patch(
            "src.services.research.draft_generation_service.DraftGenerationService",
        ) as service_cls,
    ):
        service_cls.return_value = service
        service_cls.wait_for_terminal_status = AsyncMock(
            side_effect=wait_for_terminal_status
        )
        result = await _tool_create_draft(
            {"project_id": str(project.id), "themes": ["attention"]},
            db,
            user,
        )

    db.commit.assert_awaited_once_with()
    assert result["status"] == "completed"
    assert result["draft_id"] == "draft-9"
    assert result["task_id"] == "task-1"


async def test_create_draft_tool_returns_readable_terminal_failure() -> None:
    project = SimpleNamespace(id=uuid4(), name="Transformers")
    user = cast(User, SimpleNamespace(id=uuid4()))
    db, request_transaction_open = _request_session()
    service = MagicMock()

    async def generate_draft(**_: object) -> dict[str, str]:
        assert request_transaction_open()
        await db.commit()
        return {"task_id": "task-2", "status": "pending"}

    service.generate_draft = AsyncMock(side_effect=generate_draft)

    async def wait_for_terminal_status(
        task_id: str, *, timeout_seconds: float
    ) -> dict[str, str]:
        assert not request_transaction_open()
        assert task_id == "task-2"
        assert timeout_seconds == 105.0
        return {
            "task_id": "task-2",
            "status": "failed",
            "current_step": "Error: citation review blocked persistence",
        }

    with (
        patch(
            "src.services.agent.tools_impl._verify_project_ownership",
            new=AsyncMock(return_value=project),
        ),
        patch(
            "src.services.research.draft_generation_service.DraftGenerationService",
        ) as service_cls,
    ):
        service_cls.return_value = service
        service_cls.wait_for_terminal_status = AsyncMock(
            side_effect=wait_for_terminal_status
        )
        result = await _tool_create_draft(
            {"project_id": str(project.id), "themes": ["attention"]},
            db,
            user,
        )

    db.commit.assert_awaited_once_with()
    assert result["status"] == "failed"
    assert result["message"] == "citation review blocked persistence"
    assert result["error"] == "citation review blocked persistence"
    service_cls.wait_for_terminal_status.assert_awaited_once_with(
        "task-2", timeout_seconds=105.0
    )


@pytest.mark.parametrize(
    "error_category", ["draft_generation_conflict", "draft_generation_rate_limited"]
)
async def test_create_draft_tool_preserves_admission_rejection_without_waiting(
    error_category: str,
) -> None:
    project = SimpleNamespace(id=uuid4(), name="Transformers")
    user = cast(User, SimpleNamespace(id=uuid4()))
    db, _request_transaction_open = _request_session()
    service = MagicMock()
    service.generate_draft = AsyncMock(
        return_value={
            "error": "A different draft generation is already in progress for this project.",
            "error_category": error_category,
        }
    )

    with (
        patch(
            "src.services.agent.tools_impl._verify_project_ownership",
            new=AsyncMock(return_value=project),
        ),
        patch(
            "src.services.research.draft_generation_service.DraftGenerationService",
        ) as service_cls,
    ):
        service_cls.return_value = service
        service_cls.wait_for_terminal_status = AsyncMock()
        result = await _tool_create_draft(
            {"project_id": str(project.id), "themes": ["attention"]}, db, user
        )

    assert result["error_category"] == error_category
    assert "task_id" not in result
    assert result["automatic_retry_allowed"] is False
    service_cls.wait_for_terminal_status.assert_not_awaited()


@pytest.mark.parametrize(
    "themes",
    [["topic"] * 11, ["x" * 501], ["topic", 42], "topic"],
    ids=["too-many", "too-long", "non-string-item", "not-a-list"],
)
async def test_create_draft_tool_rejects_invalid_themes_before_paid_work(
    themes: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.core.config import settings

    monkeypatch.setattr(settings, "ARTIFACTS_ENABLED", False)
    project = SimpleNamespace(id=uuid4(), name="Bound project")
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    db, _ = _request_session()
    db.execute = AsyncMock()

    with (
        patch(
            "src.services.agent.tools_impl._verify_project_ownership",
            new=AsyncMock(return_value=project),
        ),
        patch.object(
            DraftGenerationService, "_init_openai_client", return_value=(None, "")
        ),
        patch.object(DraftGenerationService, "_fire_and_forget") as dispatch,
    ):
        result = await _tool_create_draft(
            {"project_id": str(project.id), "themes": themes}, db, user
        )

    assert result["error_type"] == "fatal"
    assert "task_id" not in result
    db.execute.assert_not_awaited()
    db.commit.assert_not_awaited()
    dispatch.assert_not_called()


@pytest.mark.parametrize("writing", [True, False])
@pytest.mark.parametrize("status", ["failed", "reviewing"])
async def test_draft_review_ends_turn_before_synthesis_or_reflection(
    writing: bool,
    status: str,
) -> None:
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from src.services.agent._builders import route_after_tool_node
    from src.services.agent._nodes_tools import make_filtered_tool_node, tool_node
    from src.services.agent.subgraphs.writing_agent import route_after_writing_tool_node
    from src.services.agent.tools_impl import _draft_status_result

    project = str(uuid4())
    result = _draft_status_result(
        {"task_id": "123456abcdef", "project_id": project},
        {
            "status": status,
            "current_step": "Error: Citation review blocked persistence: [Doc 1] major, private detail",
        },
    )
    executor = AsyncMock(return_value=result)
    state = {
        "intent": "writing",
        "messages": [
            HumanMessage(content="Create a new draft"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_draft",
                        "id": "call-1",
                        "args": {"project_id": project, "themes": ["review"]},
                    }
                ],
            ),
        ],
        "tool_operation_protocol_version": 1,
        "tool_operation_turn_id": str(uuid4()),
    }
    config = {
        "configurable": {
            key: str(uuid4()) for key in ("user_id", "organization_id", "thread_id")
        }
    }
    node = make_filtered_tool_node(branch="writing") if writing else tool_node
    with patch("src.services.agent.graph._get_execute_tool", return_value=executor):
        update = await node(state, config)
    executor.assert_awaited_once()
    assert update["tool_executions"][-1]["status"] == (
        "failed" if status == "failed" else "completed"
    )
    observation, reply = update["messages"]
    assert isinstance(observation, ToolMessage)
    assert observation.status == ("error" if status == "failed" else "success")
    assert isinstance(reply, AIMessage) and not reply.tool_calls
    assert reply.response_metadata["deferred_final"]
    assert "citation review" in reply.content.lower()
    assert ("pending" if status == "reviewing" else "failed") in reply.content
    assert "123456abcdef" in reply.content and "private detail" not in reply.content
    if writing:
        assert route_after_writing_tool_node(update) == "draft_terminal"
    else:
        assert route_after_tool_node(update) == "memory_save_node"

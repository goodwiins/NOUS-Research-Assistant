"""GOO-941: paid dataset work is bounded and admitted once across workers."""

# mypy: follow_imports=skip

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError
from redis.exceptions import RedisError

from src.api.arxiv import core
from src.services.arxiv import arxiv_service as arxiv_service_module
from src.services.arxiv import dataset_admission
from src.services.arxiv.arxiv_service import ArXivIngestionService
from src.shared.schemas import UserResponse


def _request(**overrides: Any) -> core.EvaluationDatasetRequest:
    return cast(
        core.EvaluationDatasetRequest,
        core.EvaluationDatasetRequest.model_validate(overrides),
    )


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.lock = asyncio.Lock()

    async def set(self, key: str, value: str, *, ex: int, nx: bool) -> bool:
        assert ex == dataset_admission.DATASET_LEASE_SECONDS
        async with self.lock:
            if nx and key in self.values:
                return False
            self.values[key] = value
            return True

    async def eval(self, _script: str, _keys: int, key: str, token: str) -> int:
        async with self.lock:
            if self.values.get(key) == token:
                del self.values[key]
                return 1
            return 0

    async def aclose(self) -> None:
        return None


def test_dataset_request_caps_papers_and_total_question_work() -> None:
    with pytest.raises(ValidationError):
        _request(num_papers=201)
    with pytest.raises(ValidationError):
        _request(num_papers=10, questions_per_paper=11)
    with pytest.raises(ValidationError):
        _request(num_papers=200, questions_per_paper=5)
    assert _request().num_papers == 50
    assert _request(num_papers=200, questions_per_paper=1).num_papers == 200


@pytest.mark.asyncio
async def test_one_active_dataset_per_org_across_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()
    monkeypatch.setattr(dataset_admission.redis, "from_url", lambda *_a, **_kw: redis)
    shared_budget = AsyncMock(return_value=True)
    monkeypatch.setattr(core, "admit_expensive_work", shared_budget)
    work = AsyncMock()
    monkeypatch.setattr(core, "_create_arxiv_dataset_work", work)
    organization = uuid4()
    first_user = SimpleNamespace(id=uuid4(), organization_id=organization)
    second_user = SimpleNamespace(id=uuid4(), organization_id=organization)
    first_tasks, second_tasks = BackgroundTasks(), BackgroundTasks()

    async def submit(user: SimpleNamespace, tasks: BackgroundTasks) -> int:
        try:
            await core.create_evaluation_dataset(
                _request(), tasks, cast(UserResponse, user)
            )
            return 200
        except HTTPException as exc:
            return int(exc.status_code)

    statuses = await asyncio.gather(
        submit(first_user, first_tasks), submit(second_user, second_tasks)
    )

    assert sorted(statuses) == [200, 429]
    assert sum(map(len, (first_tasks.tasks, second_tasks.tasks))) == 1
    assert shared_budget.await_count == 1
    winning_tasks = first_tasks if first_tasks.tasks else second_tasks
    task = winning_tasks.tasks[0]
    await task.func(**task.kwargs)
    work.assert_awaited_once()
    assert redis.values == {}
    assert await submit(first_user, BackgroundTasks()) == 200


@pytest.mark.asyncio
async def test_expired_worker_cannot_release_replacement_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()
    monkeypatch.setattr(dataset_admission.redis, "from_url", lambda *_a, **_kw: redis)
    organization = uuid4()
    first = await dataset_admission.acquire_dataset_lease(organization, uuid4().hex)
    assert first is not None
    key = dataset_admission._key(organization)
    redis.values[key] = "replacement-token"

    await dataset_admission.release_dataset_lease(organization, first)

    assert redis.values[key] == "replacement-token"


@pytest.mark.asyncio
async def test_shared_budget_denial_releases_dataset_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()
    monkeypatch.setattr(dataset_admission.redis, "from_url", lambda *_a, **_kw: redis)
    monkeypatch.setattr(core, "admit_expensive_work", AsyncMock(return_value=False))
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    tasks = BackgroundTasks()

    with pytest.raises(HTTPException) as exc_info:
        await core.create_evaluation_dataset(
            _request(), tasks, cast(UserResponse, user)
        )

    assert exc_info.value.status_code == 429
    assert tasks.tasks == []
    assert redis.values == {}


@pytest.mark.asyncio
async def test_redis_outage_fails_closed_before_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenRedis(_FakeRedis):
        async def set(self, *_args: object, **_kwargs: object) -> bool:
            raise RedisError("unavailable")

    monkeypatch.setattr(
        dataset_admission.redis, "from_url", lambda *_a, **_kw: _BrokenRedis()
    )
    budget = AsyncMock(return_value=True)
    monkeypatch.setattr(core, "admit_expensive_work", budget)
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    tasks = BackgroundTasks()

    with pytest.raises(HTTPException) as exc_info:
        await core.create_evaluation_dataset(
            _request(), tasks, cast(UserResponse, user)
        )

    assert exc_info.value.status_code == 503
    assert tasks.tasks == []
    budget.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_background_deadline_releases_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()
    monkeypatch.setattr(dataset_admission.redis, "from_url", lambda *_a, **_kw: redis)
    organization = uuid4()
    token = await dataset_admission.acquire_dataset_lease(organization, uuid4().hex)
    assert token is not None

    await core._create_arxiv_dataset(
        task_id="expired",
        query="bounded",
        num_papers=1,
        questions_per_paper=1,
        difficulty_levels=["easy"],
        user_id=str(uuid4()),
        organization_id=organization,
        deadline=0.0,
        lease_token=token,
    )

    assert redis.values == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("paper_count", [20, 50, 200])
async def test_service_preserves_cases_and_caps_paid_model_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, paper_count: int
) -> None:
    service = ArXivIngestionService({"arxiv_download_dir": str(tmp_path)})
    completion = AsyncMock(
        return_value={
            "content": json.dumps(
                {
                    "questions": [
                        {
                            "question": "What is the main contribution?",
                            "difficulty": "easy",
                            "expected_answer_type": "contribution",
                        }
                    ]
                }
            )
        }
    )
    monkeypatch.setattr(
        arxiv_service_module.azure_openai_service,
        "is_chat_available",
        lambda: True,
    )
    monkeypatch.setattr(
        arxiv_service_module.azure_openai_service, "chat_completion", completion
    )
    papers = [
        {
            "id": f"2401.{index:05d}",
            "title": "title",
            "abstract": "abstract",
            "categories": ["cs.AI"],
            "authors": ["author"],
            "primary_category": "cs.AI",
        }
        for index in range(paper_count)
    ]

    result = await service.create_evaluation_dataset(papers, num_questions=1)

    expected_cases = min(paper_count, 50)
    assert result["dataset_info"]["num_papers"] == expected_cases
    assert len(result["test_cases"]) == expected_cases
    assert completion.await_count == 10
    assert all(
        case["questions"][0]["source"] == "llm_generated"
        for case in result["test_cases"][:10]
    )
    assert all(
        case["questions"][0]["source"] == "template_fallback"
        for case in result["test_cases"][10:]
    )


@pytest.mark.asyncio
async def test_committed_then_cancelled_lease_is_compensated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CommitThenCancel(_FakeRedis):
        async def set(self, key: str, value: str, *, ex: int, nx: bool) -> bool:
            await super().set(key, value, ex=ex, nx=nx)
            raise asyncio.CancelledError

    redis = _CommitThenCancel()
    monkeypatch.setattr(dataset_admission.redis, "from_url", lambda *_a, **_kw: redis)
    budget = AsyncMock(return_value=True)
    monkeypatch.setattr(core, "admit_expensive_work", budget)
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    tasks = BackgroundTasks()

    with pytest.raises(asyncio.CancelledError):
        await core.create_evaluation_dataset(
            _request(), tasks, cast(UserResponse, user)
        )

    assert redis.values == {}
    assert tasks.tasks == []
    budget.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_before_set_commits_waits_for_set_before_compensation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _DelayedSet(_FakeRedis):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.allow_commit = asyncio.Event()
            self.set_committed = asyncio.Event()
            self.eval_calls = 0

        async def set(self, key: str, value: str, *, ex: int, nx: bool) -> bool:
            self.entered.set()
            await self.allow_commit.wait()
            reserved = await super().set(key, value, ex=ex, nx=nx)
            self.set_committed.set()
            return reserved

        async def eval(self, script: str, keys: int, key: str, token: str) -> int:
            assert self.set_committed.is_set()
            self.eval_calls += 1
            return await super().eval(script, keys, key, token)

        async def aclose(self) -> None:
            assert self.set_committed.is_set()

    redis = _DelayedSet()
    monkeypatch.setattr(dataset_admission.redis, "from_url", lambda *_a, **_kw: redis)
    budget = AsyncMock(return_value=True)
    monkeypatch.setattr(core, "admit_expensive_work", budget)
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    tasks = BackgroundTasks()
    request = asyncio.create_task(
        core.create_evaluation_dataset(_request(), tasks, cast(UserResponse, user))
    )
    await redis.entered.wait()
    for _ in range(3):
        request.cancel()
        await asyncio.sleep(0)
    assert not request.done()
    assert redis.eval_calls == 0

    redis.allow_commit.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert redis.eval_calls >= 1
    assert redis.values == {}
    assert tasks.tasks == []
    budget.assert_not_awaited()


@pytest.mark.asyncio
async def test_lease_close_failure_after_set_is_compensated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CloseFailsOnce(_FakeRedis):
        failed = False

        async def aclose(self) -> None:
            if not self.failed:
                self.failed = True
                raise RedisError("close failed")

    redis = _CloseFailsOnce()
    monkeypatch.setattr(dataset_admission.redis, "from_url", lambda *_a, **_kw: redis)
    user = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    tasks = BackgroundTasks()

    with pytest.raises(HTTPException) as exc_info:
        await core.create_evaluation_dataset(
            _request(), tasks, cast(UserResponse, user)
        )

    assert exc_info.value.status_code == 503
    assert redis.values == {}
    assert tasks.tasks == []


@pytest.mark.asyncio
async def test_cancelled_release_finishes_compare_and_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _SlowRelease(_FakeRedis):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.proceed = asyncio.Event()

        async def eval(self, script: str, keys: int, key: str, token: str) -> int:
            self.entered.set()
            await self.proceed.wait()
            return await super().eval(script, keys, key, token)

    redis = _SlowRelease()
    monkeypatch.setattr(dataset_admission.redis, "from_url", lambda *_a, **_kw: redis)
    organization = uuid4()
    token = await dataset_admission.acquire_dataset_lease(organization, uuid4().hex)
    assert token is not None

    release = asyncio.create_task(
        dataset_admission.finish_dataset_lease_release(organization, token)
    )
    await redis.entered.wait()
    for _ in range(3):
        release.cancel()
        await asyncio.sleep(0)
    redis.proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await release
    assert redis.values == {}

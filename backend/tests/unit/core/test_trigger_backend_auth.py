"""Trigger credentials stay scoped to the routes that consume them."""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import jwt
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from starlette.requests import Request

from src.core.config import settings
from src.core.dependencies import get_current_user
from src.core.security import TokenData, get_current_user_token
from src.middleware.multi_tenancy import _verified_token_data

if TYPE_CHECKING:
    from src.services.agent.schemas import AgentExecuteRequest

_AGENT_KEY = "agent-task-signing-secret-at-least-32-chars"
_SERVICE_KEY = "trigger-service-signing-secret-32-chars"
_SERVICE_USER = "9f181a6c-dcc0-42d8-b810-b20ad1d42bee"
_RUN_KEY = "22222222-2222-4222-8222-222222222222"


def _request(method: str, path: str) -> Request:
    return Request({"type": "http", "method": method, "path": path, "headers": []})


def _token(token_scope: str, key: str, sub: str, **claims: object) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "iss": "nous-trigger",
        "aud": "nous-backend",
        "sub": sub,
        "scope": token_scope,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=90)).timestamp()),
    }
    if token_scope == "trigger:agent":
        payload["run"] = _RUN_KEY
    payload.update(claims)
    # A claim passed as None is left out of the token.
    payload = {k: v for k, v in payload.items() if v is not None}
    return cast(str, jwt.encode(payload, key, algorithm="HS256"))


def _authenticate(token: str, method: str, path: str) -> TokenData:
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    return get_current_user_token(creds, request=_request(method, path))


@pytest.fixture(autouse=True)
def _trigger_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "TRIGGER_AGENT_SIGNING_KEY", _AGENT_KEY, raising=False
    )
    monkeypatch.setattr(
        settings, "TRIGGER_SERVICE_SIGNING_KEY", _SERVICE_KEY, raising=False
    )
    monkeypatch.setattr(
        settings, "TRIGGER_SERVICE_USER_ID", _SERVICE_USER, raising=False
    )
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "cli-signing-key-" + "x" * 32)
    monkeypatch.setattr(settings, "SUPABASE_JWT_SECRET", "supabase-key-" + "y" * 32)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/agent/execute"),
        ("GET", "/api/v1/agent/jobs/aa768cc4-e32e-43c5-aeb6-7a4a3cee601e"),
        ("POST", "/api/v1/agent/confirm/aa768cc4-e32e-43c5-aeb6-7a4a3cee601e"),
    ],
)
def test_agent_ticket_authenticates_only_agent_job_routes(
    method: str, path: str
) -> None:
    token = _token("trigger:agent", _AGENT_KEY, "user-1")
    actor = _authenticate(token, method, path)
    assert actor.user_id == "user-1"
    assert actor.email is None
    assert actor.is_trigger is True
    assert actor.trigger_run_key == _RUN_KEY


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/threads"),
        ("POST", "/api/v1/agent/trigger-admission"),
        ("POST", "/api/v1/arxiv/ingest"),
        ("POST", "/api/v1/agent/stream"),
        ("POST", "/api/v1/agent/execute/other"),
        ("DELETE", "/api/v1/agent/jobs/aa768cc4-e32e-43c5-aeb6-7a4a3cee601e"),
    ],
)
def test_agent_ticket_cannot_cross_its_boundary(method: str, path: str) -> None:
    token = _token("trigger:agent", _AGENT_KEY, "user-1")
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, method, path)
    assert exc.value.status_code == 401


def test_service_ticket_authenticates_allowed_backend_call() -> None:
    token = _token(
        "trigger:service",
        _SERVICE_KEY,
        _SERVICE_USER,
        method="POST",
        path="/api/v1/arxiv/ingest",
        exp=int((datetime.now(timezone.utc) + timedelta(minutes=2)).timestamp()),
    )
    actor = _authenticate(token, "POST", "/api/v1/arxiv/ingest")
    assert actor.user_id == _SERVICE_USER
    assert actor.is_trigger is True


@pytest.mark.parametrize(
    ("claims", "method", "path"),
    [
        (
            {"method": "POST", "path": "/api/v1/arxiv/ingest"},
            "GET",
            "/api/v1/arxiv/ingest",
        ),
        ({"method": "POST", "path": "/api/v1/arxiv/ingest"}, "POST", "/api/v1/threads"),
        ({"method": "POST", "path": "/api/v1/threads"}, "POST", "/api/v1/threads"),
    ],
)
def test_service_ticket_cannot_change_method_or_path(
    claims: dict[str, object], method: str, path: str
) -> None:
    token = _token(
        "trigger:service",
        _SERVICE_KEY,
        _SERVICE_USER,
        exp=int((datetime.now(timezone.utc) + timedelta(minutes=2)).timestamp()),
        **claims,
    )
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, method, path)
    assert exc.value.status_code == 401


def _claim_from_now(name: str, offset: timedelta) -> dict[str, object]:
    # Built when the test runs, not at collection, so a long lane cannot shrink
    # the offset from the verifier's clock. A partial keeps the claimsN node id.
    return {name: int((datetime.now(timezone.utc) + offset).timestamp())}


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": None},
        {"exp": 1},
        partial(_claim_from_now, "exp", timedelta(hours=3)),
        {"iat": 1},
        partial(_claim_from_now, "iat", timedelta(minutes=5)),
        {"scope": "cli"},
        {"aud": "authenticated"},
        {"iss": "attacker"},
        {"run": None},
        {"run": "not-a-uuid"},
        {"run": 7},
    ],
)
def test_agent_ticket_rejects_invalid_claims(
    claims: dict[str, object] | Callable[[], dict[str, object]],
) -> None:
    if callable(claims):
        claims = claims()
    token = _token("trigger:agent", _AGENT_KEY, "user-1", **claims)
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, "POST", "/api/v1/agent/execute")
    assert exc.value.status_code == 401


def test_service_ticket_requires_configured_actor() -> None:
    token = _token(
        "trigger:service",
        _SERVICE_KEY,
        "other-user",
        method="POST",
        path="/api/v1/arxiv/ingest",
        exp=int((datetime.now(timezone.utc) + timedelta(minutes=2)).timestamp()),
    )
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, "POST", "/api/v1/arxiv/ingest")
    assert exc.value.status_code == 401


def test_agent_ticket_rejects_wrong_signer() -> None:
    token = _token("trigger:agent", _SERVICE_KEY, "user-1")
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, "POST", "/api/v1/agent/execute")
    assert exc.value.status_code == 401


def test_service_key_must_be_distinct_from_agent_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "TRIGGER_SERVICE_SIGNING_KEY", _AGENT_KEY)
    token = _token(
        "trigger:service",
        _AGENT_KEY,
        _SERVICE_USER,
        method="POST",
        path="/api/v1/arxiv/ingest",
        exp=int((datetime.now(timezone.utc) + timedelta(minutes=2)).timestamp()),
    )
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, "POST", "/api/v1/arxiv/ingest")
    assert exc.value.status_code == 401


def test_shared_signing_key_cannot_mint_agent_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "TRIGGER_SERVICE_SIGNING_KEY", _AGENT_KEY)
    token = _token("trigger:agent", _AGENT_KEY, "other-user")
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, "POST", "/api/v1/agent/execute")
    assert exc.value.status_code == 401


def test_agent_ticket_requires_configured_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TRIGGER_AGENT_SIGNING_KEY", "")
    token = _token("trigger:agent", _AGENT_KEY, "user-1")
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, "POST", "/api/v1/agent/execute")
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_tenant_middleware_accepts_only_scoped_trigger_ticket() -> None:
    token = _token("trigger:agent", _AGENT_KEY, "user-1")
    allowed = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/agent/execute",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
    )
    denied = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/agent/stream",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
    )
    allowed_data = await _verified_token_data(allowed)
    assert allowed_data is not None
    assert allowed_data.user_id == "user-1"
    assert await _verified_token_data(denied) is None


def test_fastapi_injects_request_into_auth_dependency() -> None:
    app = FastAPI()

    @app.get("/api/v1/agent/jobs/{job_id}")
    def job(
        actor: TokenData = Depends(get_current_user_token),
    ) -> dict[str, str | None]:
        return {"user_id": actor.user_id}

    token = _token("trigger:agent", _AGENT_KEY, "user-1")
    response = TestClient(app).get(
        "/api/v1/agent/jobs/aa768cc4-e32e-43c5-aeb6-7a4a3cee601e",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    assert response.json() == {"user_id": "user-1"}


def test_service_identity_must_already_exist() -> None:
    token = _token(
        "trigger:service",
        _SERVICE_KEY,
        _SERVICE_USER,
        method="POST",
        path="/api/v1/arxiv/ingest",
        exp=int((datetime.now(timezone.utc) + timedelta(minutes=2)).timestamp()),
    )
    actor = _authenticate(token, "POST", "/api/v1/arxiv/ingest")
    db = AsyncMock()
    db.execute.return_value = MagicMock()
    db.execute.return_value.scalars.return_value.first.return_value = None
    with patch("src.core.user_provisioning.ensure_user_and_org") as provision:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(get_current_user(actor, db))
    assert exc.value.status_code == 401
    provision.assert_not_called()


def _service_token(method: str, path: str) -> str:
    return _token(
        "trigger:service",
        _SERVICE_KEY,
        _SERVICE_USER,
        method=method,
        path=path,
        exp=int((datetime.now(timezone.utc) + timedelta(minutes=2)).timestamp()),
    )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/arxiv/search"),
        ("POST", "/api/v1/arxiv/ingest"),
        ("GET", "/api/v1/workers/status"),
        ("GET", "/api/v1/workers/health"),
    ],
)
def test_service_ticket_covers_the_calls_trigger_tasks_make(
    method: str, path: str
) -> None:
    actor = _authenticate(_service_token(method, path), method, path)
    assert actor.is_trigger_service is True
    assert actor.trigger_run_key is None


@pytest.mark.parametrize(
    ("method", "path"),
    [
        # Routes the Trigger tasks no longer call (GOO-678, GOO-986) or never
        # should: batch processing has its own capability, /agent/* is user work.
        ("GET", "/api/v1/processing/jobs/aa768cc4-e32e-43c5-aeb6-7a4a3cee601e"),
        ("POST", "/api/v1/processing/trigger-batch-admission"),
        ("POST", "/api/v1/documents/search"),
        ("POST", "/api/v1/workers/ping"),
        ("POST", "/api/v1/agent/execute"),
        ("GET", "/api/v1/infrastructure/workers/status"),
    ],
)
def test_service_ticket_rejected_off_its_allowlist(method: str, path: str) -> None:
    with pytest.raises(HTTPException) as exc:
        _authenticate(_service_token(method, path), method, path)
    assert exc.value.status_code == 401


def test_service_ticket_lifetime_is_capped() -> None:
    token = _token(
        "trigger:service",
        _SERVICE_KEY,
        _SERVICE_USER,
        method="POST",
        path="/api/v1/arxiv/ingest",
    )  # 90-minute exp: far past the two-minute service cap
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, "POST", "/api/v1/arxiv/ingest")
    assert exc.value.status_code == 401


@pytest.mark.parametrize("other", ["JWT_SECRET_KEY", "SUPABASE_JWT_SECRET"])
@pytest.mark.parametrize(
    ("setting", "scope", "key", "sub", "method", "path"),
    [
        (
            "TRIGGER_AGENT_SIGNING_KEY",
            "trigger:agent",
            _AGENT_KEY,
            "user-1",
            "POST",
            "/api/v1/agent/execute",
        ),
        (
            "TRIGGER_SERVICE_SIGNING_KEY",
            "trigger:service",
            _SERVICE_KEY,
            _SERVICE_USER,
            "POST",
            "/api/v1/arxiv/ingest",
        ),
    ],
)
def test_trigger_key_shared_with_another_signer_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    other: str,
    setting: str,
    scope: str,
    key: str,
    sub: str,
    method: str,
    path: str,
) -> None:
    monkeypatch.setattr(settings, other, key)
    token = _token(
        scope,
        key,
        sub,
        method=method,
        path=path,
        exp=int((datetime.now(timezone.utc) + timedelta(minutes=2)).timestamp()),
    )
    with pytest.raises(HTTPException) as exc:
        _authenticate(token, method, path)
    assert exc.value.status_code == 401


def _execute_request(cmid: str | None) -> "AgentExecuteRequest":
    from src.api.agent.execute import AgentExecuteRequest, AgentMessage

    return AgentExecuteRequest(
        messages=[
            AgentMessage(
                role="user",
                content="hi",
                client_message_id=UUID(cmid) if cmid else None,
            )
        ]
    )


def _authenticated_execute_request() -> Request:
    token = _token("trigger:agent", _AGENT_KEY, "user-1")
    http_request = _request("POST", "/api/v1/agent/execute")
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    get_current_user_token(creds, request=http_request)
    return http_request


@pytest.mark.asyncio
@pytest.mark.parametrize("cmid", [None, "33333333-3333-4333-8333-333333333333"])
async def test_agent_ticket_starts_only_its_own_run(
    monkeypatch: pytest.MonkeyPatch, cmid: str | None
) -> None:
    from fastapi import BackgroundTasks

    from src.api.agent import execute

    rate_limit = AsyncMock()
    monkeypatch.setattr(execute, "_enforce_rate_limit", rate_limit)
    with pytest.raises(HTTPException) as exc:
        await execute.execute_agent(
            _execute_request(cmid),
            BackgroundTasks(),
            MagicMock(id="user-1"),
            AsyncMock(),
            _authenticated_execute_request(),
        )
    assert exc.value.status_code == 403
    rate_limit.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_ticket_passes_the_run_check_for_its_own_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import BackgroundTasks

    from src.api.agent import execute

    reached = HTTPException(status_code=418)
    monkeypatch.setattr(execute, "_enforce_rate_limit", AsyncMock(side_effect=reached))
    with pytest.raises(HTTPException) as exc:
        await execute.execute_agent(
            _execute_request(_RUN_KEY.upper()),
            BackgroundTasks(),
            MagicMock(id="user-1"),
            AsyncMock(),
            _authenticated_execute_request(),
        )
    assert exc.value.status_code == 418


def test_execute_route_enforces_the_ticket_run_over_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end through FastAPI's dependency wiring, not a direct call."""
    from src.api.agent import execute

    app = FastAPI()
    app.include_router(execute.router)

    # Keep the real token dependency in the chain, as get_current_user does;
    # only the database user lookup is replaced.
    def current_user(
        token_data: TokenData = Depends(get_current_user_token),
    ) -> MagicMock:
        return MagicMock(id=token_data.user_id)

    app.dependency_overrides[get_current_user] = current_user
    monkeypatch.setattr(
        execute,
        "_enforce_rate_limit",
        AsyncMock(side_effect=HTTPException(status_code=418)),
    )
    token = _token("trigger:agent", _AGENT_KEY, "user-1")
    client = TestClient(app)

    def post(cmid: str) -> int:
        response = client.post(
            "/api/v1/agent/execute",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "messages": [
                    {"role": "user", "content": "hi", "client_message_id": cmid}
                ]
            },
        )
        return int(response.status_code)

    assert post("33333333-3333-4333-8333-333333333333") == 403
    assert post(_RUN_KEY) == 418


_JOB_A = "aa768cc4-e32e-43c5-aeb6-7a4a3cee601e"  # dispatched for the ticket's run
_JOB_B = "bb768cc4-e32e-43c5-aeb6-7a4a3cee601e"  # same user, another run
_JOB_LEGACY = "cc768cc4-e32e-43c5-aeb6-7a4a3cee601e"  # same user, no key stored
_OTHER_CMID = "33333333-3333-4333-8333-333333333333"


def _fake_get_run(user_id: str) -> AsyncMock:
    """agent_runs rows of one user, keyed the way /execute stores them."""
    rows = {
        _JOB_A: MagicMock(idempotency_key=f"agent-execute:{user_id}:{_RUN_KEY}"),
        _JOB_B: MagicMock(idempotency_key=f"agent-execute:{user_id}:{_OTHER_CMID}"),
        _JOB_LEGACY: MagicMock(idempotency_key=None),
    }

    async def get_run(db: object, job_id: str, **_: object) -> object:
        return rows.get(job_id)

    return AsyncMock(side_effect=get_run)


def _agent_ticket_request(method: str, path: str) -> Request:
    token = _token("trigger:agent", _AGENT_KEY, "user-1")
    http_request = _request(method, path)
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    get_current_user_token(creds, request=http_request)
    return http_request


async def _poll(job_id: str, http_request: Request) -> int:
    from src.api.agent import execute

    try:
        await execute.get_job_status(
            job_id,
            MagicMock(id="user-1", organization_id=None),
            AsyncMock(),
            http_request,
        )
    except HTTPException as exc:
        return int(exc.status_code)
    raise AssertionError("the poll should stop at the patched job read")


async def _confirm(job_id: str, http_request: Request) -> int:
    from fastapi import BackgroundTasks

    from src.api.agent import execute

    try:
        await execute.confirm_agent_action(
            job_id,
            MagicMock(),
            BackgroundTasks(),
            MagicMock(id="user-1", organization_id=None),
            AsyncMock(),
            http_request,
        )
    except HTTPException as exc:
        return int(exc.status_code)
    raise AssertionError("the confirm should stop at the patched job read")


@pytest.fixture
def _job_routes(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Stop both handlers with 418 at their first job read, past the run check."""
    from src.api.agent import execute
    from src.services.agent import agent_run_service, job_store

    reached = AsyncMock(side_effect=HTTPException(status_code=418))
    monkeypatch.setattr(execute, "_enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(job_store, "get_job_for_poll", reached)
    monkeypatch.setattr(job_store, "get_job_fresh", reached)
    get_run = _fake_get_run("user-1")
    monkeypatch.setattr(agent_run_service, "get_run", get_run)
    return get_run


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "route"), [("GET", "jobs"), ("POST", "confirm")])
async def test_agent_ticket_reaches_only_the_job_of_its_own_run(
    _job_routes: AsyncMock, method: str, route: str
) -> None:
    call = _poll if route == "jobs" else _confirm

    def ticket(job_id: str) -> Request:
        return _agent_ticket_request(method, f"/api/v1/agent/{route}/{job_id}")

    assert await call(_JOB_A, ticket(_JOB_A)) == 418
    # Another run of the same user, a run stored without a key, and a job with
    # no agent_runs row at all are all refused, without confirming existence.
    assert await call(_JOB_B, ticket(_JOB_B)) == 403
    assert await call(_JOB_LEGACY, ticket(_JOB_LEGACY)) == 403
    missing = "dd768cc4-e32e-43c5-aeb6-7a4a3cee601e"
    assert await call(missing, ticket(missing)) == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "route"), [("GET", "jobs"), ("POST", "confirm")])
async def test_agent_ticket_run_check_fails_closed_on_read_error(
    _job_routes: AsyncMock, method: str, route: str
) -> None:
    call = _poll if route == "jobs" else _confirm
    _job_routes.side_effect = RuntimeError("database unavailable")
    path = f"/api/v1/agent/{route}/{_JOB_A}"
    assert await call(_JOB_A, _agent_ticket_request(method, path)) == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "route"), [("GET", "jobs"), ("POST", "confirm")])
async def test_session_caller_is_not_bound_to_a_run(
    _job_routes: AsyncMock, method: str, route: str
) -> None:
    call = _poll if route == "jobs" else _confirm
    for job_id in (_JOB_A, _JOB_B):
        session_request = _request(method, f"/api/v1/agent/{route}/{job_id}")
        assert await call(job_id, session_request) == 418
    _job_routes.assert_not_awaited()


def test_job_poll_route_enforces_the_ticket_run_over_http(
    monkeypatch: pytest.MonkeyPatch, _job_routes: AsyncMock
) -> None:
    """The poll route receives the Request through FastAPI's own wiring."""
    from src.api.agent import execute
    from src.core.database import get_db

    app = FastAPI()
    app.include_router(execute.router)

    def current_user(
        token_data: TokenData = Depends(get_current_user_token),
    ) -> MagicMock:
        return MagicMock(id=token_data.user_id, organization_id=None)

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    token = _token("trigger:agent", _AGENT_KEY, "user-1")
    client = TestClient(app)

    def get(job_id: str) -> int:
        response = client.get(
            f"/api/v1/agent/jobs/{job_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        return int(response.status_code)

    assert get(_JOB_B) == 403
    assert get(_JOB_A) == 418


_AUTH_SECRET = "session-signing-secret-at-least-32-chars"


def _load_settings(**overrides: str) -> object:
    from src.core.config import Settings

    values: dict[str, object] = {
        "_env_file": None,
        "ENVIRONMENT": "testing",
        "DATABASE_URL": "postgresql://u:p@db.example.com:5432/db",
        "SUPABASE_DB_URL": "",
        "JWT_SECRET_KEY": "",
        "SUPABASE_JWT_SECRET": "",
        "TRIGGER_AGENT_SIGNING_KEY": "",
        "TRIGGER_SERVICE_SIGNING_KEY": "",
        **overrides,
    }
    return Settings(**values)


@pytest.mark.parametrize(
    "trigger_setting", ["TRIGGER_AGENT_SIGNING_KEY", "TRIGGER_SERVICE_SIGNING_KEY"]
)
@pytest.mark.parametrize("auth_setting", ["JWT_SECRET_KEY", "SUPABASE_JWT_SECRET"])
def test_settings_refuse_trigger_key_equal_to_auth_secret(
    trigger_setting: str, auth_setting: str
) -> None:
    """A holder of a shared key could sign an ordinary user session."""
    with pytest.raises(ValueError, match=trigger_setting):
        _load_settings(**{trigger_setting: _AUTH_SECRET, auth_setting: _AUTH_SECRET})


def test_settings_accept_unset_and_independent_trigger_keys() -> None:
    _load_settings()
    _load_settings(JWT_SECRET_KEY=_AUTH_SECRET, SUPABASE_JWT_SECRET=_AUTH_SECRET)
    loaded = _load_settings(
        JWT_SECRET_KEY=_AUTH_SECRET,
        TRIGGER_AGENT_SIGNING_KEY=_AGENT_KEY,
        TRIGGER_SERVICE_SIGNING_KEY=_SERVICE_KEY,
    )
    assert getattr(loaded, "TRIGGER_AGENT_SIGNING_KEY") == _AGENT_KEY


def test_settings_refuse_equal_trigger_keys() -> None:
    """Either holder could mint the other's credential with a shared key."""
    with pytest.raises(ValueError, match="must differ from TRIGGER_SERVICE"):
        _load_settings(
            TRIGGER_AGENT_SIGNING_KEY=_AGENT_KEY,
            TRIGGER_SERVICE_SIGNING_KEY=_AGENT_KEY,
        )


@pytest.mark.parametrize(
    "trigger_setting", ["TRIGGER_AGENT_SIGNING_KEY", "TRIGGER_SERVICE_SIGNING_KEY"]
)
# 31 ASCII bytes; then 15 characters that are 30 UTF-8 bytes.
@pytest.mark.parametrize("short_key", ["k" * 31, "é" * 15])
def test_settings_refuse_short_trigger_key(
    trigger_setting: str, short_key: str
) -> None:
    with pytest.raises(ValueError, match=f"{trigger_setting} must be at least 32"):
        _load_settings(**{trigger_setting: short_key})


def test_settings_measure_trigger_key_length_in_utf8_bytes() -> None:
    # 16 characters but 32 UTF-8 bytes: long enough.
    loaded = _load_settings(TRIGGER_AGENT_SIGNING_KEY="é" * 16)
    assert getattr(loaded, "TRIGGER_AGENT_SIGNING_KEY") == "é" * 16


def test_trigger_ticket_expiry_is_timezone_aware() -> None:
    path = f"/api/v1/agent/jobs/{_JOB_A}"
    actor = _authenticate(_token("trigger:agent", _AGENT_KEY, "user-1"), "GET", path)
    assert actor.exp is not None and actor.exp.tzinfo is timezone.utc
    assert actor.exp > datetime.now(timezone.utc)


def test_expired_aware_trigger_expiry_is_refused() -> None:
    """The dependency's own expiry check handles an aware ``exp``."""
    expired = TokenData(
        user_id="user-1",
        exp=datetime.now(timezone.utc) - timedelta(seconds=1),
        is_trigger=True,
    )
    with patch("src.core.security.verify_trigger_token", return_value=expired):
        with pytest.raises(HTTPException) as exc:
            _authenticate("not-a-session-token", "GET", f"/api/v1/agent/jobs/{_JOB_A}")
    assert exc.value.status_code == 401

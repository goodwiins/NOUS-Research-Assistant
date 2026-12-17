"""Trigger credentials stay scoped to the routes that consume them."""

import asyncio
from datetime import datetime, timedelta, timezone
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


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": None},
        {"exp": 1},
        {"exp": int((datetime.now(timezone.utc) + timedelta(hours=3)).timestamp())},
        {"iat": 1},
        {"iat": int((datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp())},
        {"scope": "cli"},
        {"aud": "authenticated"},
        {"iss": "attacker"},
        {"run": None},
        {"run": "not-a-uuid"},
        {"run": 7},
    ],
)
def test_agent_ticket_rejects_invalid_claims(claims: dict[str, object]) -> None:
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

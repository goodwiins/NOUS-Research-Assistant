"""CLI lifetime and revocation apply to context-only audit/RBAC routes."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from starlette.testclient import TestClient

from src.core.config import settings
from src.core.database import get_db_sync
from src.core.security import (
    _CLI_TOKEN_ISSUER,
    _CLI_TOKEN_SCOPE,
    get_current_user_token,
    verify_token,
)
from src.middleware.multi_tenancy import MultiTenancyMiddleware
from src.middleware.rbac import require_permission_dep

CONTEXT_ROUTES = [
    ("/api/v1/security/compliance/audit/events", "audit_read"),
    ("/api/v1/rbac/rbac/roles", "role_read"),
]


def _cli_token(*, age_days: int) -> str:
    now = datetime.now(timezone.utc)
    return str(
        jwt.encode(
            {
                "sub": "privileged-user",
                "email": "admin@example.com",
                "app_metadata": {"organization_id": "org-1", "role": "ADMIN"},
                "scope": _CLI_TOKEN_SCOPE,
                "iss": _CLI_TOKEN_ISSUER,
                "iat": int((now - timedelta(days=age_days)).timestamp()),
                "exp": int((now + timedelta(days=20)).timestamp()),
            },
            settings.JWT_SECRET_KEY,
            algorithm=settings.JWT_ALGORITHM,
        )
    )


def _context_route_response(
    token: str, path: str, permission: str, *, revoked: bool
) -> tuple[int, AsyncMock, MagicMock]:
    app = FastAPI()
    app.add_middleware(MultiTenancyMiddleware)
    app.dependency_overrides[get_db_sync] = lambda: MagicMock()

    @app.get(path)
    async def privileged_route(
        _: None = Depends(require_permission_dep(permission)),
    ) -> dict[str, bool]:
        return {"allowed": True}

    tenant = {
        "organization_id": "org-1",
        "user_id": "privileged-user",
        "role": "admin",
    }
    with (
        patch("src.middleware.multi_tenancy.AsyncSessionLocal") as session_factory,
        patch.object(
            MultiTenancyMiddleware,
            "_extract_tenant_info",
            new=AsyncMock(return_value=tenant),
        ),
        patch.object(
            MultiTenancyMiddleware,
            "_validate_tenant_access",
            new=AsyncMock(return_value=True),
        ),
        patch("src.middleware.rbac.RBACService") as rbac,
        patch(
            "src.core.cli_token_revocation.is_cli_token_revoked",
            new=AsyncMock(return_value=revoked),
        ) as revocation,
    ):
        session_factory.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
        session_factory.return_value.__aexit__ = AsyncMock(return_value=False)
        rbac.return_value.user_has_permission.return_value = True
        response = TestClient(app).get(
            path, headers={"Authorization": f"Bearer {token}"}
        )
    return response.status_code, revocation, rbac


@pytest.mark.parametrize("path,permission", CONTEXT_ROUTES)
def test_over_age_privileged_cli_token_cannot_reach_context_only_route(
    monkeypatch: pytest.MonkeyPatch, path: str, permission: str
) -> None:
    monkeypatch.setattr(settings, "CLI_TOKEN_EXPIRE_DAYS", 5)
    token = _cli_token(age_days=10)
    assert verify_token(token) is not None  # signed JWT exp remains in the future

    # The canonical route dependency already rejects this token.
    with pytest.raises(HTTPException) as exc:
        get_current_user_token(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        )
    assert exc.value.status_code == 401

    status_code, revocation, rbac = _context_route_response(
        token, path, permission, revoked=False
    )
    assert status_code == 401
    revocation.assert_not_awaited()
    rbac.assert_not_called()


@pytest.mark.parametrize("path,permission", CONTEXT_ROUTES)
def test_in_window_privileged_cli_token_keeps_context_only_access(
    monkeypatch: pytest.MonkeyPatch, path: str, permission: str
) -> None:
    monkeypatch.setattr(settings, "CLI_TOKEN_EXPIRE_DAYS", 5)
    status_code, revocation, rbac = _context_route_response(
        _cli_token(age_days=1), path, permission, revoked=False
    )
    assert status_code == 200
    revocation.assert_awaited_once()
    rbac.return_value.user_has_permission.assert_called_once_with(
        "privileged-user", permission, "org-1"
    )


@pytest.mark.parametrize("path,permission", CONTEXT_ROUTES)
def test_revoked_privileged_cli_token_cannot_reach_context_only_route(
    monkeypatch: pytest.MonkeyPatch, path: str, permission: str
) -> None:
    monkeypatch.setattr(settings, "CLI_TOKEN_EXPIRE_DAYS", 5)
    status_code, revocation, rbac = _context_route_response(
        _cli_token(age_days=1), path, permission, revoked=True
    )
    assert status_code == 401
    revocation.assert_awaited_once()
    rbac.assert_not_called()

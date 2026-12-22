"""
Per-request tenant context for RAG Analytics.

What this module actually does:
- ``MultiTenancyMiddleware`` resolves the authenticated user + organization from
  the Bearer JWT (DB is the source of truth), validates the organization is
  active, and enters ``tenant_context_manager`` so the org/user/role are
  available for the duration of the request via ContextVars.
- The ``get_current_*`` accessors + ``check_tenant_permission`` /
  ``validate_tenant_access`` read that per-request context (used by the RBAC,
  audit, compliance and tenant-management layers).

Tenant isolation is first a *per-query convention*: every tenant-scoped
query explicitly filters ``organization_id`` (~1,600+ sites across the
codebase). There is no automatic query rewriting. GOO-455 adds an opt-in
database backstop: ``tenant_context_manager`` also enters
``src.core.tenant_rls.db_tenant_scope``, and with the tenant DB context and a
table's enforcement switched on, PostgreSQL row-level security hides other
organizations' rows of that table from the application role (today only
``documents``; see ``docs/runbooks/tenant-row-level-security.md``).
Earlier revisions carried an RLS/query-helper toolkit
(``add_row_level_security_filters``, ``setup_row_level_security``,
``TenantAwareQuery``, a no-op ``before_cursor_execute`` listener, …) that had
zero callers and falsely implied centralized enforcement; it was removed so the
module honestly reflects the real mechanism.
"""

import logging
import re
from contextvars import ContextVar
from typing import Any, Callable, Optional

import sentry_sdk
from fastapi import HTTPException, Request, Response, status
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware

from src.core.database import AsyncSessionLocal
from src.core.probes import PROBE_EXEMPT_PATHS
from src.core.security import (
    TokenData,
    cli_token_exceeds_max_age,
    verify_token,
    verify_token_async,
    verify_trigger_token,
)
from src.core.tenant_rls import db_tenant_scope, org_id_or_none
from src.core.user_provisioning import SupabaseEmailLookupError, ensure_user_and_org
from src.exceptions.analytics_exceptions import PermissionDeniedException
from src.middleware.responses import error_response
from src.models.organization import Organization
from src.models.user import User

logger = logging.getLogger(__name__)

# Audit I7: the skip list used bare ``startswith``, so look-alike paths such as
# ``/docs<anything>`` or ``/api/v1/auth/refreshXYZ`` bypassed tenant validation.
# All patterns below are anchored. Two separate lists, two separate policies:
#
# ``_SKIP_PATH_REGEXES`` — auth-establishment routes. These run BEFORE a tenant
# context can exist (login/register/refresh, CLI device flow). Skipping tenant
# resolution for them is required for auth to work at all.
# Trailing-slash variants (e.g. ``/api/v1/auth/login/``) match none of these
# exact entries and fail closed with a 401 — the app sets
# ``redirect_slashes=False``, so no slash-normalizing 307 happens first.
#
# ``_MIDDLEWARE_EXEMPT_PATH_REGEXES`` — routes exempt from middleware tenant
# resolution because they perform their own authentication (public metadata OR
# endpoint-level API-key auth). Everything NOT listed here is fail-closed: no
# Authorization header => 401, unresolvable token => 401. Do not add entries
# without verifying the route authenticates itself (endpoint-level auth
# dependency) or exposes only public, tenant-free metadata.
_SKIP_PATH_REGEXES = (
    # POST /api/v1/auth/login — establishes identity; no tenant context yet.
    re.compile(r"^/api/v1/auth/login$"),
    # POST /api/v1/auth/register — same as login.
    re.compile(r"^/api/v1/auth/register$"),
    # POST /api/v1/auth/refresh — exchanges a refresh token for a new JWT.
    re.compile(r"^/api/v1/auth/refresh$"),
    # /api/v1/cli-auth/* — CLI device-flow router (api/auth/cli_auth.py) is
    # pre-auth by design; every route under it starts an unauthenticated flow.
    re.compile(r"^/api/v1/cli-auth/"),
)

_UUID_CANONICAL_PATH = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"
# Match exactly the UUID spellings accepted by the worker routes' parser.
_UUID_PATH = (
    rf"(?:{_UUID_CANONICAL_PATH}|[0-9a-fA-F]{{32}}|"
    rf"[{{]{_UUID_CANONICAL_PATH}[}}]|urn:uuid:{_UUID_CANONICAL_PATH})"
)

# Routes exempt from middleware tenant resolution because they perform their
# own authentication: either deliberately anonymous public metadata, or
# endpoint-level auth that is not the middleware's Bearer JWT (e.g. API keys).
# Each entry: one route, one reason it is exempt. Anchored on purpose — a
# prefix match here would re-open the I7 look-alike bypass for every sibling
# route.
_MIDDLEWARE_EXEMPT_PATH_REGEXES = (
    # GET /api/v1/backend-capabilities — two static, tenant-free feature flags.
    re.compile(r"^/api/v1/backend-capabilities$"),
    # GET / — static welcome/version metadata served by main.py (no tenant data).
    re.compile(r"^/$"),
    # GET /docs — Swagger UI page served by FastAPI (static HTML).
    re.compile(r"^/docs$"),
    # GET /docs/oauth2-redirect — Swagger UI OAuth2 helper page (static HTML).
    re.compile(r"^/docs/oauth2-redirect$"),
    # GET /redoc — ReDoc page served by FastAPI (static HTML).
    re.compile(r"^/redoc$"),
    # GET /openapi.json — generated API schema (service metadata).
    re.compile(r"^/openapi\.json$"),
    # GET /api/v1/arxiv/tracking/stats — aggregate change-tracking counts;
    # docstring declares it public and deliberately omits per-tenant detail.
    re.compile(r"^/api/v1/arxiv/tracking/stats$"),
    # GET /api/v1/agent/health — agent service health (static ok payload).
    re.compile(r"^/api/v1/agent/health$"),
    # GET /api/v1/evaluation/health — evaluation service health (static).
    re.compile(r"^/api/v1/evaluation/health$"),
    # GET /api/v1/search-quality/health — search-quality service health.
    re.compile(r"^/api/v1/search-quality/health$"),
    # GET /api/v1/search-quality/metrics/types — static catalog of metric
    # enum types/descriptions (no user or tenant data).
    re.compile(r"^/api/v1/search-quality/metrics/types$"),
    # GET /api/v1/analytics/quality/health — quality-metrics service health.
    re.compile(r"^/api/v1/analytics/quality/health$"),
    # GET /api/v1/analytics/behavior/health — behavior-analytics service health.
    re.compile(r"^/api/v1/analytics/behavior/health$"),
    # GET /api/v1/analytics/performance/health — performance dashboard health.
    re.compile(r"^/api/v1/analytics/performance/health$"),
    # GET /api/v1/analytics/recommendations/health — recommendations health.
    re.compile(r"^/api/v1/analytics/recommendations/health$"),
    # POST /api/v1/search/authenticated/hybrid — endpoint-level API-key auth
    # (Depends(get_api_key_data), src/core/api_key_auth.py), not a JWT Bearer
    # token; the middleware's JWT verification would 401 every valid API-key
    # request. The dependency fully authenticates (prefix + hash + active +
    # expiry + rate limit) and the endpoint enforces org scoping itself.
    re.compile(r"^/api/v1/search/authenticated/hybrid$"),
    # GET /api/v1/search/authenticated/health — same endpoint-level API-key
    # auth contract as /authenticated/hybrid.
    re.compile(r"^/api/v1/search/authenticated/health$"),
    # GET /metrics — Prometheus scrape (GOO-451). The handler authenticates
    # its own METRICS_BEARER_TOKEN in constant time and answers 404 when that
    # token is unset (src/observability/metrics_endpoint.py). The scrape token
    # is not a user JWT, so the middleware's JWT check would 401 every scrape.
    re.compile(r"^/metrics$"),
    # Trigger batch workers authenticate with an opaque, Redis-backed header
    # capability scoped to the admitted user, org, and document IDs. The
    # process route claims each document once; poll requires its bound job.
    # They cannot carry the user's JWT in a persisted Trigger payload.
    re.compile(rf"^/api/v1/processing/trigger-batch/documents/{_UUID_PATH}/process$"),
    re.compile(rf"^/api/v1/processing/trigger-batch/jobs/{_UUID_PATH}$"),
)


def _bearer_token(request: Request) -> Optional[str]:
    """Return the Bearer credential, or None. The scheme is matched
    case-insensitively (RFC 7235), exactly as FastAPI's ``HTTPBearer`` parses
    it downstream, so the gate and the route dependencies agree."""
    scheme, token = get_authorization_scheme_param(
        request.headers.get("Authorization", "")
    )
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def _is_cors_preflight(request: Request) -> bool:
    """A CORS preflight exactly as Starlette's ``CORSMiddleware`` defines it
    (OPTIONS + Origin + Access-Control-Request-Method). Browsers never attach
    credentials to a preflight, and ``CORSMiddleware`` answers it itself
    without dispatching to a route — so letting it through exposes no tenant
    data. (In main.py CORS runs outside this middleware and answers preflights
    first; this exemption keeps the gate correct under any ordering.) Any other OPTIONS request is
    still gated."""
    return (
        request.method == "OPTIONS"
        and "origin" in request.headers
        and "access-control-request-method" in request.headers
    )


async def _verified_token_data(request: Request) -> Optional[TokenData]:
    """Reject invalid credentials before opening a tenant-validation session.

    Goes through ``verify_token_async`` so a cold Supabase JWKS fetch runs in
    a worker thread instead of blocking the event loop (GOO-641).
    """
    token = _bearer_token(request)
    if token is None:
        return None
    try:
        token_data = await verify_token_async(
            token, verify=verify_token
        ) or verify_trigger_token(token, request.method, request.scope["path"])
    except Exception:
        return None
    if not token_data or not token_data.user_id:
        return None
    if cli_token_exceeds_max_age(token_data):
        return None
    if getattr(token_data, "is_cli", False) is True:
        from src.core.cli_token_revocation import is_cli_token_revoked

        if await is_cli_token_revoked(token_data.user_id, token_data.issued_at):
            return None
    return token_data


def _role_to_str(role: Any) -> str:
    """Normalize a DB User.role (UserRole enum) to the string the tenancy
    permission checks compare against; default to 'user'."""
    if role is None:
        return "user"
    return getattr(role, "value", None) or str(role) or "user"


# Context variables for tenant information
tenant_context: ContextVar[Optional[str]] = ContextVar("tenant_id", default=None)
user_context: ContextVar[Optional[str]] = ContextVar("user_id", default=None)
role_context: ContextVar[Optional[str]] = ContextVar("user_role", default=None)


class MultiTenancyMiddleware(BaseHTTPMiddleware):
    """Middleware to extract and validate tenant information from requests"""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Process request and set tenant context"""

        if self._should_skip_tenant_validation(request) or _is_cors_preflight(request):
            return await call_next(request)

        # Audit I7 (fail-closed): a request with no Authorization header can
        # never carry tenant context. The old code fell through to
        # ``call_next`` here, so tenant isolation depended on every endpoint
        # separately raising 401. Return 401 immediately — BEFORE the
        # per-request DB session below is opened. Only the Bearer scheme can
        # proceed (JWT routes and the exempt-listed API-key routes both carry
        # Bearer credentials); any other scheme (``Basic``, a bare ``Bearer``
        # with no token, ...) could never resolve a tenant anyway, so it is
        # rejected here rather than after opening the session.
        if _bearer_token(request) is None:
            return error_response(
                401,
                "Not authenticated",
                "authentication_error",
                headers={"WWW-Authenticate": "Bearer"},
            )

        token_data = await _verified_token_data(request)
        if token_data is None:
            return error_response(
                401,
                "Could not validate credentials",
                "authentication_error",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Resolve and validate the tenant in a session that is closed BEFORE the
        # route runs. The route gets its own session from ``get_db``, whose
        # lifetime FastAPI ties to the full response. Handing this session to
        # the route (it used to be stashed on request state) let ``async with`` close it
        # the moment ``call_next`` returned response headers, while a
        # StreamingResponse body was still querying it: the close raised, the
        # except below turned it into a 500, and a research run that the
        # route had already claimed stayed RUNNING (dev D-01).
        try:
            async with AsyncSessionLocal() as db:
                tenant_info = await self._extract_tenant_info(
                    request, db, token_data=token_data
                )
                if tenant_info:
                    await self._validate_tenant_access(
                        tenant_info["organization_id"], db
                    )
        except PermissionDeniedException as e:
            return error_response(403, str(e))
        except SupabaseEmailLookupError:
            logger.warning("Identity provider unavailable during tenant resolution")
            return error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Identity provider temporarily unavailable",
                "service_unavailable",
                headers={"Retry-After": "5"},
            )
        except Exception as e:
            logger.error(f"Multi-tenancy middleware error: {e}")
            return error_response(
                500, "Internal server error during tenant validation", "internal_error"
            )

        if not tenant_info:
            # Valid JWTs still require a live user and organization. Routes
            # must never run with an unresolved tenant ContextVar.
            return error_response(
                401,
                "Could not validate credentials",
                "authentication_error",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Route exceptions are outside the try above: they reach the app's
        # exception handlers instead of being mislabelled as tenant failures.
        with tenant_context_manager(
            organization_id=tenant_info["organization_id"],
            user_id=tenant_info["user_id"],
            user_role=tenant_info["role"],
        ):
            request.state.tenant_id = tenant_info["organization_id"]
            request.state.user_id = tenant_info["user_id"]
            request.state.user_role = tenant_info["role"]
            sentry_sdk.set_user({"id": str(tenant_info["user_id"])})
            sentry_sdk.set_tag("tenant_id", str(tenant_info["organization_id"]))
            return await call_next(request)

    def _should_skip_tenant_validation(self, request: Request) -> bool:
        """Check if tenant validation should be skipped for this endpoint.

        Paths must match the *mounted* route, not the bare router prefix.
        The auth router is ``APIRouter(prefix="/auth")`` (api/auth/auth.py)
        included with ``prefix="/api/v1"`` (main.py), so its real path is
        ``/api/v1/auth/...``. Matching ``/auth/login`` here never fired and
        forced every login/register/refresh request through tenant
        resolution (issue #1003).

        Audit I7: matching is done with anchored regexes (see
        ``_SKIP_PATH_REGEXES`` and ``_MIDDLEWARE_EXEMPT_PATH_REGEXES``) instead
        of ``startswith`` so look-alike paths (``/docsX``,
        ``/api/v1/auth/refreshXYZ``, ...) can never bypass tenant validation.
        Probe paths stay an exact-match set lookup.
        """
        # Match the raw ``scope["path"]`` Starlette routes on, NOT
        # ``request.url.path``: URL parsing drops tab/CR/LF, so a look-alike
        # such as "/heal\tth" would otherwise match an exempt path.
        path = request.scope["path"]
        if path in PROBE_EXEMPT_PATHS:
            return True

        if any(pattern.match(path) for pattern in _SKIP_PATH_REGEXES):
            return True
        return any(pattern.match(path) for pattern in _MIDDLEWARE_EXEMPT_PATH_REGEXES)

    async def _extract_tenant_info(
        self,
        request: Request,
        db: Optional[AsyncSession] = None,
        *,
        token_data: Optional[TokenData] = None,
    ) -> Optional[dict]:
        """Extract tenant information by verifying the Bearer JWT and resolving org via DB."""
        if token_data is None:
            token_data = await _verified_token_data(request)
        if token_data is None:
            return None

        # The authenticated DB user record is the single source of truth for
        # role and account status — NOT the JWT claim. A long-lived CLI token
        # (up to 30 days) must not let a since-deactivated or since-demoted user
        # keep tenant access / an elevated role. Both paths below resolve and
        # validate the live User row.
        active_user = (
            User.id == token_data.user_id,
            User.is_active == True,  # noqa: E712 - SQLAlchemy needs == True
            User.is_deleted == False,  # noqa: E712
        )

        # Fast path: org_id already embedded in JWT (CLI tokens). JIT-provision,
        # then validate against the DB in the same session.
        # Infrastructure failures (the user lookup raising) propagate to
        # dispatch() and become a 500, NOT None/401: clients treat 401 as
        # "token rejected" and log the user out, so a DB outage must not look
        # like a credential failure. Still fail-closed — the route never runs.
        # A JIT failure is recoverable only if the subsequent DB lookup finds
        # a live assigned user; otherwise preserve it as an operational failure.
        provisioning_error: Optional[Exception] = None
        if token_data.organization_id:
            async with AsyncSessionLocal() as prov_db:
                try:
                    provisioned = await ensure_user_and_org(prov_db, token_data)
                    if provisioned:
                        await prov_db.commit()
                except Exception as e:
                    provisioning_error = e
                    logger.debug("Fast-path JIT-provision failed: %s", e)
                    await prov_db.rollback()
                user = (
                    (await prov_db.execute(select(User).where(*active_user)))
                    .scalars()
                    .first()
                )
            if not user or not user.organization_id:
                if provisioning_error is not None:
                    raise provisioning_error
                return None  # inactive / deleted / unassigned -> no tenant context
            return {
                "organization_id": str(user.organization_id),
                "user_id": str(token_data.user_id),
                "role": _role_to_str(user.role),
            }

        # Fallback: resolve org from DB (current Supabase JWTs don't embed org_id).
        # Reuses the caller's session — no extra connection needed. As above,
        # lookup failures propagate (-> 500), never collapse into None (-> 401).
        result = await db.execute(select(User).where(*active_user))
        user = result.scalars().first()
        if not user and not token_data.is_trigger_service:
            # User doesn't exist yet — JIT-provision, then re-query.
            try:
                async with AsyncSessionLocal() as prov_db:
                    await ensure_user_and_org(prov_db, token_data)
                    await prov_db.commit()
            except Exception as e:
                provisioning_error = e
                logger.debug("JIT-provision failed: %s", e)
            result = await db.execute(select(User).where(*active_user))
            user = result.scalars().first()
        if not user or not user.organization_id:
            if provisioning_error is not None:
                raise provisioning_error
            return None
        return {
            "organization_id": str(user.organization_id),
            "user_id": str(token_data.user_id),
            "role": _role_to_str(user.role),
        }

    async def _validate_tenant_access(
        self,
        organization_id: str,
        db: Optional[AsyncSession] = None,
    ) -> bool:
        """Validate that the organization exists and is active"""
        try:
            if db is not None:
                result = await db.execute(
                    select(Organization).where(
                        Organization.id == organization_id,
                        Organization.is_active == True,
                    )
                )
                organization = result.scalars().first()
            else:
                async with AsyncSessionLocal() as session:
                    result = await session.execute(
                        select(Organization).where(
                            Organization.id == organization_id,
                            Organization.is_active == True,
                        )
                    )
                    organization = result.scalars().first()

            if not organization:
                raise PermissionDeniedException(
                    required_permission="organization_access",
                    user_role="unknown",
                    details={"organization_id": organization_id},
                )

            return True

        except PermissionDeniedException:
            raise
        except Exception as e:
            # Lookup outages are operational failures, not access denials.
            # dispatch maps them to a stable 500 without internal details.
            logger.error(
                "Error validating tenant access for org %s: %s",
                organization_id,
                e,
                exc_info=True,
            )
            raise


# Per-request tenant context accessors


def get_current_tenant_id() -> Optional[str]:
    """Get current tenant ID from context"""
    return tenant_context.get()


def get_current_user_id() -> Optional[str]:
    """Get current user ID from context"""
    return user_context.get()


def get_current_user_role() -> Optional[str]:
    """Get current user role from context"""
    return role_context.get()


# Context manager for setting organization context

from contextlib import contextmanager


@contextmanager
def tenant_context_manager(organization_id: str, user_id: str, user_role: str = "user"):
    """Context manager for setting tenant information.

    Also enters the database tenant scope (GOO-455), so every transaction the
    request begins tells PostgreSQL its organization (``app.org_id``). That is
    inert until the tenant DB context and a table's enforcement are on.
    """
    try:
        # Set context
        token_tenant = tenant_context.set(organization_id)
        token_user = user_context.set(user_id)
        token_role = role_context.set(user_role)

        # A value that is not a UUID gives the database no organization
        # (fail closed) instead of failing the request here.
        with db_tenant_scope(org_id_or_none(organization_id)):
            yield

    finally:
        # Reset context
        tenant_context.reset(token_tenant)
        user_context.reset(token_user)
        role_context.reset(token_role)


# Utility functions for tenant validation

# Role-based permissions mapping
ROLE_PERMISSIONS = {
    "super_admin": [
        "organization_create",
        "organization_read",
        "organization_update",
        "organization_delete",
        "organization_users_read",
        "organization_users_manage",
        "organization_analytics",
        "tenant_access",
        "cross_tenant_access",
        "update_access",
        "delete_access",
        "system_admin",
        "audit_logs",
        "security_management",
    ],
    "admin": [
        "organization_read",
        "organization_update",
        "organization_users_read",
        "organization_users_manage",
        "organization_analytics",
        "tenant_access",
        "update_access",
        "delete_access",
    ],
    "content_manager": [
        "organization_read",
        "organization_users_read",
        "tenant_access",
        "update_access",
    ],
    "analyst": ["organization_read", "organization_analytics", "tenant_access"],
    "user": ["organization_read", "tenant_access"],
}


def check_tenant_permission(required_permission: str) -> bool:
    """Check if the current user has the required permission based on their role"""
    current_role = get_current_user_role()

    if not current_role:
        return False

    user_permissions = ROLE_PERMISSIONS.get(current_role, [])
    return required_permission in user_permissions


def validate_tenant_access(organization_id: str) -> bool:
    """Validate that current user has access to the specified organization"""
    current_tenant = get_current_tenant_id()

    if not current_tenant:
        return False

    return current_tenant == organization_id


# Export main components
__all__ = [
    "MultiTenancyMiddleware",
    "get_current_tenant_id",
    "get_current_user_id",
    "get_current_user_role",
    "tenant_context_manager",
    "check_tenant_permission",
    "validate_tenant_access",
    "ROLE_PERMISSIONS",
]

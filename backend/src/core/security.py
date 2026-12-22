"""
Security utilities for authentication and authorization.

The backend accepts two JWT shapes:

1. Supabase-issued JWTs (HS256 via shared secret or ES256 via JWKS) — used
   by the frontend via Supabase SSR with cookie-based sessions.
2. Long-lived CLI tokens (HS256 signed with ``JWT_SECRET_KEY``) — issued at
   ``/cli-auth/approve`` time so the device-flow CLI doesn't have to
   re-authenticate every Supabase access-token refresh (~1h). CLI tokens
   carry ``scope=cli`` so they can be revoked / rate-limited separately.
3. Trigger.dev task tickets and service credentials, accepted only by the HTTP
   auth boundary on the task's allowlisted method and path.
"""

import logging
import re
import secrets
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

import anyio
import anyio.to_thread
import bcrypt  # Changed from passlib
import httpx
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from starlette.datastructures import Address
from starlette.requests import HTTPConnection

from src.core.config import settings

logger = logging.getLogger(__name__)

# Cache for Supabase JWKS keys
_supabase_jwks_cache: Optional[Dict] = None
_supabase_jwks_cache_fetched_at: Optional[float] = None
_SUPABASE_JWKS_TTL_SECONDS = 3600
_SUPABASE_JWKS_FETCH_TIMEOUT_SECONDS = 5.0
# httpx timeouts are per phase and do not cover DNS resolution, so the whole
# fetch also has a hard deadline; the lock holder never stays longer.
_SUPABASE_JWKS_FETCH_DEADLINE_SECONDS = 8.0
# Waiting for another thread's fetch is bounded by that deadline, so a hung
# fetch cannot pin every threadpool worker queued on the lock.
_SUPABASE_JWKS_LOCK_WAIT_SECONDS = _SUPABASE_JWKS_FETCH_DEADLINE_SECONDS + 1.0
# Keys older than this are not served even when every refresh fails, so a
# rotated-out key stops verifying within a day of a long Supabase outage.
_SUPABASE_JWKS_MAX_STALE_SECONDS = 24 * 3600
# After a failed fetch, wait this long before trying Supabase again, so an
# outage costs one timeout per window instead of one per request.
_SUPABASE_JWKS_FAILURE_BACKOFF_SECONDS = 30.0
_supabase_jwks_retry_not_before: Optional[float] = None
# Serialises network fetches (cold fetch and background refresh).
_supabase_jwks_lock = threading.Lock()
# Guards the "is a background refresh already running" check.
_supabase_jwks_refresh_guard = threading.Lock()
_supabase_jwks_refresh_thread: Optional[threading.Thread] = None
# Set by ``verify_token_async`` around an inline (event-loop) verification.
# A lookup that would have to fetch records that here and returns ``None``
# instead of blocking, and the caller re-runs the check in a worker thread.
_jwks_inline_probe: ContextVar[Optional[List[bool]]] = ContextVar(
    "_jwks_inline_probe", default=None
)

# JWT Bearer scheme
security = HTTPBearer()


class TokenData(BaseModel):
    """Token data model"""

    user_id: Optional[str] = None
    email: Optional[str] = None
    organization_id: Optional[str] = None
    role: Optional[str] = None
    exp: Optional[datetime] = None
    # CLI-token revocation support: issued-at + a marker so the auth chokepoint
    # can reject CLI tokens minted before a per-user "revoked before" cutoff.
    issued_at: Optional[datetime] = None
    is_cli: bool = False
    is_trigger: bool = False
    is_trigger_service: bool = False
    # Trigger agent tickets only: the one run (newest user turn's
    # client_message_id) the ticket may start. ``/agent/execute`` enforces it.
    trigger_run_key: Optional[str] = None
    # Sign-up profile from Supabase ``user_metadata`` (see
    # ``_extract_signup_metadata``). DISPLAY TEXT ONLY — client-controlled, so
    # it must never influence role, permissions, org membership or tenant scope.
    signup_first_name: Optional[str] = None
    signup_last_name: Optional[str] = None
    signup_organization_name: Optional[str] = None


def _extract_forwarded_ip(headers: Any) -> Optional[str]:
    """Return the trusted client IP from X-Forwarded-For when present."""
    if headers is None:
        return None

    forwarded_for = headers.get("X-Forwarded-For")
    if not forwarded_for:
        return None

    ips = [ip.strip() for ip in forwarded_for.split(",") if ip.strip()]
    return ips[-1] if ips else None


def _install_proxy_aware_client_patch() -> None:
    """Make request.client.host reflect trusted X-Forwarded-For values."""
    if getattr(HTTPConnection, "_proxy_aware_client_installed", False):
        return

    original_client = HTTPConnection.client
    if not isinstance(original_client, property) or original_client.fget is None:
        return

    def _proxy_aware_client(self):
        forwarded_ip = _extract_forwarded_ip(getattr(self, "headers", None))
        if forwarded_ip:
            base_client = original_client.fget(self)
            port = getattr(base_client, "port", 0) if base_client else 0
            return Address(forwarded_ip, port)
        return original_client.fget(self)

    HTTPConnection.client = property(_proxy_aware_client)
    HTTPConnection._proxy_aware_client_installed = True


# R4-M13: this patch makes request.client.host (and get_client_ip below)
# trust X-Forwarded-For process-wide, which is only safe behind a proxy that
# itself sets/overwrites that header (our ingress does). Gate it behind
# TRUSTED_PROXY_ENABLED (default True — deployed dev sits behind ingress)
# so a deployment not behind a trusted proxy doesn't let a client spoof its
# own IP for rate-limiting / audit-log / abuse-detection purposes.
if settings.TRUSTED_PROXY_ENABLED:
    _install_proxy_aware_client_patch()


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its hash"""
    try:
        # Truncate to 72 chars to avoid bcrypt limit and ensure compatibility
        plain_bytes = plain_password[:72].encode("utf-8")
        hash_bytes = hashed_password.encode("utf-8")
        return bcrypt.checkpw(plain_bytes, hash_bytes)
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    """Generate password hash"""
    # Truncate to 72 chars to avoid bcrypt limit
    pwd_bytes = password[:72].encode("utf-8")
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(pwd_bytes, salt).decode("utf-8")


def generate_password_reset_token() -> str:
    """Generate a secure password reset token"""
    return secrets.token_urlsafe(32)


def generate_api_key() -> str:
    """Generate a secure API key"""
    return secrets.token_urlsafe(32)


def get_client_ip(request: Request) -> str:
    """
    Get client IP address, handling proxies.

    Checks X-Forwarded-For header first. If present, takes the last IP
    in the list (assuming trusted proxy appends client IP).
    Falls back to request.client.host if not behind a proxy.
    """
    forwarded_ip = _extract_forwarded_ip(request.headers)
    if forwarded_ip:
        return forwarded_ip

    return request.client.host if request.client else "unknown"


def _fetch_supabase_jwks_now() -> None:
    """Fetch the JWKS over the network and update the cache (blocking).

    Callers must hold ``_supabase_jwks_lock``. A failure leaves any existing
    cache untouched and arms the negative cache so the next attempt waits
    ``_SUPABASE_JWKS_FAILURE_BACKOFF_SECONDS``; during a Supabase outage
    requests are not each paying a 5 s timeout.
    """
    global _supabase_jwks_cache, _supabase_jwks_cache_fetched_at
    global _supabase_jwks_retry_not_before
    try:
        url = f"{settings.SUPABASE_URL}/auth/v1/.well-known/jwks.json"
        resp = _http_get_with_deadline(url)
        resp.raise_for_status()
        payload = resp.json()
        keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(keys, list) or not keys:
            # A 200 with no usable keys must not replace keys that work.
            raise ValueError("JWKS response has no keys")
        _supabase_jwks_cache = payload
        _supabase_jwks_cache_fetched_at = time.time()
        _supabase_jwks_retry_not_before = None
        logger.info("Fetched Supabase JWKS successfully")
    except Exception as e:
        _supabase_jwks_retry_not_before = (
            time.time() + _SUPABASE_JWKS_FAILURE_BACKOFF_SECONDS
        )
        logger.warning(f"Failed to fetch Supabase JWKS: {e}")
        if _supabase_jwks_cache is not None:
            logger.warning("Using stale cached Supabase JWKS after refetch failure")


def _http_get_with_deadline(url: str) -> httpx.Response:
    """``httpx.get`` with an overall deadline, not just per-phase timeouts.

    The request runs in a helper thread. Past the deadline the caller gives
    up (and releases the fetch lock); the abandoned request finishes on its
    own and its result is discarded.
    """
    outcome: Dict[str, Any] = {}

    def _run() -> None:
        try:
            outcome["response"] = httpx.get(
                url, timeout=_SUPABASE_JWKS_FETCH_TIMEOUT_SECONDS
            )
        except BaseException as exc:  # re-raised in the caller's thread
            outcome["error"] = exc

    worker = threading.Thread(target=_run, name="supabase-jwks-fetch", daemon=True)
    worker.start()
    worker.join(_SUPABASE_JWKS_FETCH_DEADLINE_SECONDS)
    if worker.is_alive():
        raise TimeoutError(
            f"JWKS fetch exceeded {_SUPABASE_JWKS_FETCH_DEADLINE_SECONDS}s deadline"
        )
    if "error" in outcome:
        raise outcome["error"]
    return outcome["response"]


def _in_jwks_failure_backoff(now: float) -> bool:
    return (
        _supabase_jwks_retry_not_before is not None
        and now < _supabase_jwks_retry_not_before
    )


def _background_jwks_refresh() -> None:
    global _supabase_jwks_refresh_thread
    try:
        if not _supabase_jwks_lock.acquire(timeout=_SUPABASE_JWKS_LOCK_WAIT_SECONDS):
            return
        try:
            _fetch_supabase_jwks_now()
        finally:
            _supabase_jwks_lock.release()
    finally:
        _supabase_jwks_refresh_thread = None


def _schedule_jwks_refresh() -> None:
    """Start at most one background refresh of an expired JWKS cache."""
    global _supabase_jwks_refresh_thread
    with _supabase_jwks_refresh_guard:
        if _supabase_jwks_refresh_thread is not None:
            return
        thread = threading.Thread(
            target=_background_jwks_refresh,
            name="supabase-jwks-refresh",
            daemon=True,
        )
        _supabase_jwks_refresh_thread = thread
        try:
            thread.start()
        except Exception:
            # Otherwise the marker stays set and no refresh ever runs again.
            _supabase_jwks_refresh_thread = None
            logger.warning("Could not start Supabase JWKS refresh", exc_info=True)


def _servable_jwks(now: float) -> Optional[Dict]:
    """The cached key set, unless it is missing or past the maximum age."""
    cache = _supabase_jwks_cache
    fetched_at = _supabase_jwks_cache_fetched_at
    if cache is None or fetched_at is None:
        return None
    if now - fetched_at >= _SUPABASE_JWKS_MAX_STALE_SECONDS:
        return None
    return cache


def _supabase_jwks_needs_blocking_fetch() -> bool:
    """True when ``_get_supabase_jwks`` would block on the network.

    That is only the cold path: no servable key set (none cached, or past
    the maximum age) and not inside the failure backoff. Otherwise expiry is
    handled by a background refresh and lookups never wait on Supabase.
    ``verify_token_async`` uses this as a fast path only; the inline probe
    covers the window where the answer changes before the lookup.
    """
    now = time.time()
    return _servable_jwks(now) is None and not _in_jwks_failure_backoff(now)


def _get_supabase_jwks() -> Optional[Dict]:
    """Return the cached Supabase JWKS for ES256 verification.

    Cached for _SUPABASE_JWKS_TTL_SECONDS so a Supabase key rotation is
    picked up without a restart. After expiry the stale key set is served
    immediately while a single background thread refetches (stale-while-
    revalidate): working keys are never dropped because a refresh failed,
    and no request waits on Supabase once a key set has been fetched.

    The cold fetch (nothing cached yet) is the only blocking path. It is
    single-flight under ``_supabase_jwks_lock`` and, after a failure, skipped
    for _SUPABASE_JWKS_FAILURE_BACKOFF_SECONDS. Async callers must reach it
    through ``verify_token_async`` so it runs off the event loop.
    """
    now = time.time()
    cache = _servable_jwks(now)
    if cache is not None:
        fetched_at = _supabase_jwks_cache_fetched_at or 0.0
        expired = now - fetched_at >= _SUPABASE_JWKS_TTL_SECONDS
        if expired and not _in_jwks_failure_backoff(now):
            _schedule_jwks_refresh()
        return cache

    if _in_jwks_failure_backoff(now):
        return None
    probe = _jwks_inline_probe.get()
    if probe is not None:
        # Called inline on the event loop: never block here. The caller
        # re-runs the verification in a worker thread.
        probe.append(True)
        return None
    if not _supabase_jwks_lock.acquire(timeout=_SUPABASE_JWKS_LOCK_WAIT_SECONDS):
        logger.warning("Timed out waiting for the Supabase JWKS fetch lock")
        return None
    try:
        # Another thread may have filled the cache (or failed and armed the
        # backoff) while this one waited for the lock.
        if _servable_jwks(time.time()) is None and not _in_jwks_failure_backoff(
            time.time()
        ):
            _fetch_supabase_jwks_now()
        return _servable_jwks(time.time())
    finally:
        _supabase_jwks_lock.release()


# Column limits the sign-up metadata has to fit (see src/models/user.py and
# src/models/organization.py): users.first_name / last_name are String(100),
# organizations.name is String(255).
_SIGNUP_NAME_MAX_LENGTH = 100
_SIGNUP_ORG_NAME_MAX_LENGTH = 255


def _clean_metadata_string(value: Any, max_length: int) -> Optional[str]:
    """Coerce one attacker-controlled metadata value into safe display text.

    Anything that isn't a non-blank string (``None``, numbers, dicts, lists)
    becomes ``None`` so the caller falls back to a derived value. A pydantic
    ``TokenData`` field is ``Optional[str]`` and pydantic v2 does NOT coerce,
    so letting a non-string through here would raise during token extraction
    and 401 the user.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned[:max_length] or None


def _extract_signup_metadata(payload: dict) -> Dict[str, Optional[str]]:
    """Whitelist the sign-up fields the frontend writes to ``user_metadata``.

    Supabase copies the client-supplied ``options.data`` of ``auth.signUp()``
    verbatim into the ``user_metadata`` JWT claim, so ANY key in there is
    attacker-controlled — a user can set ``role``/``organization_id`` at will.
    We therefore take only the three display fields, truncated to their column
    limits, and drop the rest at the boundary: nothing else can ride in.
    Authorization keeps coming exclusively from ``app_metadata``.
    """
    user_metadata = payload.get("user_metadata")
    if not isinstance(user_metadata, dict):
        return {}
    return {
        "signup_first_name": _clean_metadata_string(
            user_metadata.get("first_name"), _SIGNUP_NAME_MAX_LENGTH
        ),
        "signup_last_name": _clean_metadata_string(
            user_metadata.get("last_name"), _SIGNUP_NAME_MAX_LENGTH
        ),
        "signup_organization_name": _clean_metadata_string(
            user_metadata.get("organization_name"), _SIGNUP_ORG_NAME_MAX_LENGTH
        ),
    }


def _extract_supabase_token_data(payload: dict) -> Optional[TokenData]:
    """Extract TokenData from a decoded Supabase JWT payload."""
    user_id = payload.get("sub")
    email = payload.get("email")
    app_metadata = payload.get("app_metadata", {})
    role = app_metadata.get("role", "USER")
    exp = payload.get("exp")
    if user_id:
        return TokenData(
            user_id=user_id,
            email=email,
            # Honor an org claim if Supabase set one; otherwise JIT
            # provisioning (ensure_user_and_org) resolves/creates one.
            organization_id=app_metadata.get("organization_id"),
            role=role,
            exp=datetime.utcfromtimestamp(exp) if exp else None,
            **_extract_signup_metadata(payload),
        )
    return None


_CLI_TOKEN_SCOPE = "cli"
_CLI_TOKEN_ISSUER = "nous-backend"

# JWT libraries only check `exp` when the claim is present; without this a
# validly signed token that omits `exp` never expires (audit I21). Every live
# bearer path (HTTP deps, WebSocketAuthenticator, multi-tenancy middleware)
# decodes via verify_token, so requiring it here covers them all.
#
# `verify_iat: False` keeps the python-jose behaviour this code was written
# against (GOO-474): jose never rejected an `iat` in the future, while PyJWT
# does with zero leeway, so a Supabase clock a fraction of a second ahead of
# ours would 401 a fresh login. `check_iat_is_numeric` restores the type
# check jose did make. `exp`, `nbf`, `aud` and `iss` stay fully verified.
_DECODE_OPTIONS: Dict[str, Any] = {"require": ["exp"], "verify_iat": False}

_TRIGGER_ISSUER = "nous-trigger"
_TRIGGER_AUDIENCE = "nous-backend"
_TRIGGER_AGENT_ROUTES = (
    ("POST", re.compile(r"^/api/v1/agent/execute$")),
    ("GET", re.compile(r"^/api/v1/agent/jobs/[0-9a-fA-F-]{36}$")),
    ("POST", re.compile(r"^/api/v1/agent/confirm/[0-9a-fA-F-]{36}$")),
)
# Exactly the backend calls the Trigger tasks under ``src/trigger`` make with
# the service identity. Batch document processing uses its own capability
# header, and ``/health`` is public, so neither is listed here.
_TRIGGER_SERVICE_ROUTES = (
    ("POST", re.compile(r"^/api/v1/arxiv/search$")),
    ("POST", re.compile(r"^/api/v1/arxiv/ingest$")),
    ("GET", re.compile(r"^/api/v1/workers/status$")),
    ("GET", re.compile(r"^/api/v1/workers/health$")),
)
_TRIGGER_AGENT_MAX_AGE_SECONDS = 90 * 60
_TRIGGER_SERVICE_MAX_AGE_SECONDS = 120
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _trigger_keys_distinct() -> bool:
    """Fail closed when a Trigger key is shared with any other signing key.

    The frontend holds the agent key and Trigger.dev holds the service key. If
    either equals another key, that holder could mint the other credential
    (an agent ticket for any user, a CLI token, or a Supabase session).
    """
    agent = settings.TRIGGER_AGENT_SIGNING_KEY
    service = settings.TRIGGER_SERVICE_SIGNING_KEY
    others = {settings.JWT_SECRET_KEY, settings.SUPABASE_JWT_SECRET} - {""}
    return agent != service and agent not in others and service not in others


def verify_trigger_token(token: str, method: str, path: str) -> Optional[TokenData]:
    """Accept only a bounded Trigger credential on its intended HTTP route."""
    for scope, key, routes, max_age in (
        (
            "trigger:agent",
            settings.TRIGGER_AGENT_SIGNING_KEY,
            _TRIGGER_AGENT_ROUTES,
            _TRIGGER_AGENT_MAX_AGE_SECONDS,
        ),
        (
            "trigger:service",
            settings.TRIGGER_SERVICE_SIGNING_KEY,
            _TRIGGER_SERVICE_ROUTES,
            _TRIGGER_SERVICE_MAX_AGE_SECONDS,
        ),
    ):
        if len(key.encode("utf-8")) < 32 or not _trigger_keys_distinct():
            continue
        if not any(
            allowed_method == method and pattern.fullmatch(path)
            for allowed_method, pattern in routes
        ):
            continue
        try:
            payload = jwt.decode(
                token,
                key,
                algorithms=["HS256"],
                issuer=_TRIGGER_ISSUER,
                audience=_TRIGGER_AUDIENCE,
                options={"require": ["sub", "scope", "iss", "aud", "iat", "exp"]},
                leeway=30,
            )
            now = int(time.time())
            issued_at, expires_at = payload["iat"], payload["exp"]
            if (
                payload["scope"] != scope
                or type(issued_at) is not int
                or type(expires_at) is not int
                or issued_at > now + 30
                or expires_at <= now
                or expires_at <= issued_at
                or expires_at - issued_at > max_age
                or not isinstance(payload["sub"], str)
                or not payload["sub"]
            ):
                continue
            if scope == "trigger:service" and (
                not settings.TRIGGER_SERVICE_USER_ID
                or payload["sub"] != settings.TRIGGER_SERVICE_USER_ID
                or payload.get("method") != method
                or payload.get("path") != path
            ):
                continue
            run_key = payload.get("run")
            if scope == "trigger:agent" and (
                not isinstance(run_key, str) or not _UUID_RE.fullmatch(run_key)
            ):
                continue
            return TokenData(
                user_id=payload["sub"],
                exp=datetime.fromtimestamp(expires_at, tz=timezone.utc),
                is_trigger=True,
                is_trigger_service=scope == "trigger:service",
                trigger_run_key=run_key.lower() if scope == "trigger:agent" else None,
            )
        except (jwt.PyJWTError, ValueError, TypeError):
            continue
    return None


def check_iat_is_numeric(payload: Dict[str, Any]) -> None:
    """Reject a non-numeric ``iat`` the way python-jose did.

    ``_extract_cli_token_data`` feeds ``iat`` to ``utcfromtimestamp``; a
    non-numeric value must fail as an invalid token, not as a ``TypeError``.
    """
    if "iat" not in payload:
        return
    try:
        int(payload["iat"])
    except (TypeError, ValueError):
        raise jwt.InvalidIssuedAtError(
            "Issued At claim (iat) must be an integer."
        ) from None


def peek_unverified_claims(token: str) -> Dict[str, Any]:
    """Return a token's claims WITHOUT verifying its signature.

    Never use the result for authentication or authorization. It exists only
    so the WebSocket handshake can tell an expired token (close 4002) from an
    invalid one (4003) after ``verify_token`` has already refused it.
    Raises ``jwt.PyJWTError`` for a malformed token.
    """
    return jwt.decode(token, options={"verify_signature": False})


def create_cli_token(
    user_id: str,
    email: str,
    organization_id: str,
    role: str = "USER",
) -> tuple[str, datetime]:
    """Mint a long-lived CLI access token.

    Returns ``(token, expires_at)`` where ``expires_at`` is the absolute UTC
    expiry. ``CLI_TOKEN_EXPIRE_DAYS`` (default 30) governs the lifetime —
    long enough that the CLI feels permanent without being non-expiring.

    Payload mirrors the Supabase JWT shape so ``_extract_supabase_token_data``
    can decode it unchanged. The ``scope=cli`` claim is the only marker
    distinguishing CLI tokens from a (real) Supabase token; combined with the
    HS256 signature using ``JWT_SECRET_KEY`` (not ``SUPABASE_JWT_SECRET``)
    this prevents cross-confusion.

    Raises ``RuntimeError`` if ``JWT_SECRET_KEY`` is unset — refusing to mint
    rather than silently issuing tokens with a default-empty signing key.
    """
    if not settings.JWT_SECRET_KEY:
        raise RuntimeError("JWT_SECRET_KEY must be configured to mint CLI tokens")

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=settings.CLI_TOKEN_EXPIRE_DAYS)

    payload = {
        "sub": user_id,
        "email": email,
        "app_metadata": {
            "organization_id": organization_id,
            "role": role,
        },
        "scope": _CLI_TOKEN_SCOPE,
        "iss": _CLI_TOKEN_ISSUER,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(
        payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM
    )
    return token, expires_at


def _extract_cli_token_data(payload: dict) -> Optional[TokenData]:
    """Extract TokenData from a decoded CLI JWT payload."""
    user_id = payload.get("sub")
    if not user_id:
        return None
    app_metadata = payload.get("app_metadata", {}) or {}
    exp = payload.get("exp")
    iat = payload.get("iat")
    return TokenData(
        user_id=user_id,
        email=payload.get("email"),
        organization_id=app_metadata.get("organization_id"),
        role=app_metadata.get("role", "USER"),
        exp=datetime.utcfromtimestamp(exp) if exp else None,
        issued_at=datetime.utcfromtimestamp(iat) if iat else None,
        is_cli=True,
    )


def verify_token(token: str) -> Optional[TokenData]:
    """Verify a Supabase JWT (HS256 / ES256) or a long-lived CLI token (HS256).

    Tries each path in turn; the first match wins. Returns ``None`` when no
    path validates (caller should map to 401).
    """
    # Try CLI token first — cheap (no JWKS fetch) and lets us short-circuit
    # before falling through to the more expensive Supabase paths.
    if settings.JWT_SECRET_KEY:
        try:
            payload = jwt.decode(
                token,
                settings.JWT_SECRET_KEY,
                algorithms=[settings.JWT_ALGORITHM],
                issuer=_CLI_TOKEN_ISSUER,
                options={**_DECODE_OPTIONS, "verify_aud": False},
            )
            check_iat_is_numeric(payload)
            if payload.get("scope") == _CLI_TOKEN_SCOPE:
                result = _extract_cli_token_data(payload)
                if result:
                    return result
        except jwt.PyJWTError:
            pass  # Fall through to Supabase paths

    # Defense-in-depth (audit AU6): optionally pin the expected Supabase issuer.
    # The signature already binds the token to this project's secret/JWKS, so
    # this can't reject a *forged* token — it only guards against a same-secret
    # token minted for a different Supabase project being replayed here.
    # Opt-in via an EXACT SUPABASE_JWT_ISSUER (empty = skip). It is deliberately
    # NOT derived from SUPABASE_URL: the hosted stack issues `<url>/auth/v1`
    # while a bare GoTrue (CI/local) issues a different value, so a derived
    # guess would reject every login in those environments.
    supabase_issuer = settings.SUPABASE_JWT_ISSUER or None

    # Try Supabase JWT — HS256 with shared secret
    if settings.SUPABASE_JWT_SECRET:
        try:
            decode_kwargs: Dict[str, Any] = {
                "algorithms": ["HS256"],
                "audience": "authenticated",
                "options": _DECODE_OPTIONS,
            }
            if supabase_issuer:
                decode_kwargs["issuer"] = supabase_issuer
            payload = jwt.decode(token, settings.SUPABASE_JWT_SECRET, **decode_kwargs)
            check_iat_is_numeric(payload)
            result = _extract_supabase_token_data(payload)
            if result:
                return result
        except jwt.PyJWTError:
            pass  # Fall through to JWKS/ES256

    # Try Supabase JWT — ES256 via JWKS
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") == "ES256":
            jwks_data = _get_supabase_jwks()
            if jwks_data and "keys" in jwks_data:
                kid = header.get("kid")
                for key_data in jwks_data["keys"]:
                    if key_data.get("kid") == kid or kid is None:
                        # Pin ES256: the key's algorithm never comes from the
                        # JWK's own `alg` or from the token header. A non-EC
                        # P-256 key raises InvalidKeyError.
                        public_key = jwt.PyJWK(key_data, algorithm="ES256").key
                        decode_kwargs = {
                            "algorithms": ["ES256"],
                            "audience": "authenticated",
                            "options": _DECODE_OPTIONS,
                        }
                        if supabase_issuer:
                            decode_kwargs["issuer"] = supabase_issuer
                        payload = jwt.decode(token, public_key, **decode_kwargs)
                        check_iat_is_numeric(payload)
                        result = _extract_supabase_token_data(payload)
                        if result:
                            return result
    except (jwt.PyJWKError, jwt.InvalidKeyError) as e:
        # An unusable JWKS entry is an operational problem, not a bad token;
        # keep it at ERROR as it was under python-jose (JWKError).
        logger.error(f"ES256 verification failed: {type(e).__name__}: {e}")
    except jwt.PyJWTError as e:
        logger.debug(f"JWT validation failed (expected for expired tokens): {e}")
    except Exception as e:
        logger.error(f"ES256 verification failed: {type(e).__name__}: {e}")

    return None


async def verify_token_async(
    token: str,
    verify: Optional[Callable[[str], Optional[TokenData]]] = None,
) -> Optional[TokenData]:
    """``verify_token`` for async callers (middleware, WebSocket handshake).

    Verification is CPU-only except for the cold JWKS fetch. When an ES256
    token would trigger that fetch, run the whole check in a worker thread
    so a slow or down Supabase never blocks the event loop; otherwise run
    inline and skip the thread hop.

    ``verify`` defaults to ``verify_token``; callers pass their own imported
    reference so a test patching ``<module>.verify_token`` still applies.
    """
    verifier = verify or verify_token
    if not _is_es256_token(token):
        return verifier(token)
    if _supabase_jwks_needs_blocking_fetch():
        return await anyio.to_thread.run_sync(verifier, token)
    # Inline, but a lookup that would fetch (the backoff or the key set's
    # age can change after the check above) bails out instead of blocking.
    probe: List[bool] = []
    reset_token = _jwks_inline_probe.set(probe)
    try:
        result = verifier(token)
    finally:
        _jwks_inline_probe.reset(reset_token)
    if probe:
        return await anyio.to_thread.run_sync(verifier, token)
    return result


def _is_es256_token(token: str) -> bool:
    try:
        return jwt.get_unverified_header(token).get("alg") == "ES256"
    except jwt.PyJWTError:
        return False


def cli_token_exceeds_max_age(token_data: TokenData) -> bool:
    """Apply the current CLI lifetime to both route and middleware auth."""
    if getattr(token_data, "is_cli", False) is not True:
        return False
    if token_data.issued_at is None:
        return True
    issued_at = token_data.issued_at
    if issued_at.tzinfo is not None:
        issued_at = issued_at.astimezone(timezone.utc).replace(tzinfo=None)
    return datetime.utcnow() - issued_at > timedelta(
        days=settings.CLI_TOKEN_EXPIRE_DAYS
    )


def get_current_user_token(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    request: Request = None,
) -> TokenData:
    """Get current user from JWT token"""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        token = credentials.credentials
        token_data = verify_token(token)
        if token_data is None and request is not None:
            token_data = verify_trigger_token(
                token, request.method, request.scope["path"]
            )
            if token_data is not None and token_data.trigger_run_key:
                # Routes that start work (``/agent/execute``) enforce the run
                # an agent ticket was minted for; the body is not read here.
                request.state.trigger_run_key = token_data.trigger_run_key

        if token_data is None:
            raise credentials_exception

        # Check if token is expired. A Trigger ticket carries an aware UTC
        # ``exp``; the other paths still carry a naive UTC one.
        exp = token_data.exp
        if exp and exp < (
            datetime.now(timezone.utc) if exp.tzinfo else datetime.utcnow()
        ):
            raise credentials_exception

        # Hard max-age cap on CLI tokens, independent of the token's own `exp`
        # claim. A CLI token minted under a previously larger
        # CLI_TOKEN_EXPIRE_DAYS is still clamped to the *current* configured
        # lifetime. This bounds exposure if the Redis revocation store loses a
        # revoked-before cutoff (e.g. a flush, which reads as a miss and so
        # allows): the token ages out within the cap instead of staying valid
        # to its original exp. (audit D7)
        if cli_token_exceeds_max_age(token_data):
            raise credentials_exception

        return token_data

    except Exception:
        raise credentials_exception


def check_password_strength(password: str) -> Dict[str, Any]:
    """Check password strength and return recommendations"""
    issues = []
    score = 0

    # Length check
    if len(password) < 8:
        issues.append("Password should be at least 8 characters long")
    else:
        score += 1

    # Uppercase check
    if not any(c.isupper() for c in password):
        issues.append("Password should contain at least one uppercase letter")
    else:
        score += 1

    # Lowercase check
    if not any(c.islower() for c in password):
        issues.append("Password should contain at least one lowercase letter")
    else:
        score += 1

    # Number check
    if not any(c.isdigit() for c in password):
        issues.append("Password should contain at least one number")
    else:
        score += 1

    # Special character check
    special_chars = "!@#$%^&*()_+-=[]{}|;:,.<>?"
    if not any(c in special_chars for c in password):
        issues.append("Password should contain at least one special character")
    else:
        score += 1

    # Common patterns check
    common_patterns = ["password", "123456", "qwerty", "admin"]
    password_lower = password.lower()
    if any(pattern in password_lower for pattern in common_patterns):
        issues.append("Password should not contain common patterns")
        score = max(0, score - 2)

    # Determine strength
    if score >= 5:
        strength = "strong"
    elif score >= 3:
        strength = "medium"
    else:
        strength = "weak"

    return {
        "strength": strength,
        "score": score,
        "issues": issues,
        "is_valid": len(issues) == 0,
    }


def generate_secure_random_string(length: int = 32) -> str:
    """Generate a cryptographically secure random string"""
    return secrets.token_urlsafe(length)


def hash_sensitive_data(data: str) -> str:
    """Hash sensitive data for storage"""
    import hashlib

    return hashlib.sha256(data.encode()).hexdigest()


def verify_sensitive_data_hash(data: str, hashed: str) -> bool:
    """Verify sensitive data against its hash"""
    import hashlib
    import secrets

    return secrets.compare_digest(hashlib.sha256(data.encode()).hexdigest(), hashed)


# Import RateLimiter implementations
from src.core.rate_limit import InMemoryRateLimiter as RateLimiter
from src.core.rate_limit import create_rate_limiter

# Global rate limiter instance (will be initialized after settings import)
# Use higher limits for development to avoid blocking during testing
auth_rate_limiter = create_rate_limiter(
    max_attempts=settings.AUTH_RATE_LIMIT_ATTEMPTS,
    window_minutes=settings.AUTH_RATE_LIMIT_WINDOW_MINUTES,
)

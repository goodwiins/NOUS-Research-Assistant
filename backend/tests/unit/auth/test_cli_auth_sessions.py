from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest


def test_inmemory_store_round_trips_pending_and_approved_sessions() -> None:
    from src.services.auth.cli_auth_sessions import InMemoryCLIAuthSessionStore

    store = InMemoryCLIAuthSessionStore()
    session = store.create_session()

    fetched = store.get_session(session.session_id, session.poll_token)
    assert fetched is not None
    assert fetched.status == "pending"
    assert fetched.session_id == session.session_id
    assert fetched.poll_token == session.poll_token
    assert fetched.verification_code == session.verification_code

    store.approve_session(
        session.session_id,
        verification_code=session.verification_code,
        user_id="user-1",
        credential_payload={"token": "tok", "organization_id": "org-1"},
    )

    approved = store.get_session(session.session_id, session.poll_token)
    assert approved is not None
    assert approved.status == "approved"
    assert approved.user_id == "user-1"
    assert approved.credential_payload["token"] == "tok"
    assert approved.credential_payload["organization_id"] == "org-1"


def test_inmemory_store_rejects_invalid_verification_code() -> None:
    from src.services.auth.cli_auth_sessions import InMemoryCLIAuthSessionStore

    store = InMemoryCLIAuthSessionStore()
    session = store.create_session()

    result = store.approve_session(
        session.session_id,
        verification_code="bad-code",
        user_id="user-1",
        credential_payload={"token": "tok", "organization_id": "org-1"},
    )

    assert result is None

    fetched = store.get_session(session.session_id, session.poll_token)
    assert fetched is not None
    assert fetched.status == "pending"
    assert fetched.user_id is None


def test_inmemory_store_enforces_one_way_lifecycle() -> None:
    from src.services.auth.cli_auth_sessions import InMemoryCLIAuthSessionStore

    store = InMemoryCLIAuthSessionStore()

    approved_session = store.create_session()
    approved = store.approve_session(
        approved_session.session_id,
        verification_code=approved_session.verification_code,
        user_id="user-1",
        credential_payload={"token": "tok", "organization_id": "org-1"},
    )
    assert approved is not None
    assert approved.status == "approved"

    assert store.deny_session(approved_session.session_id) is None
    assert store.expire_session(approved_session.session_id) is None

    denied_session = store.create_session()
    denied = store.deny_session(denied_session.session_id)
    assert denied is not None
    assert denied.status == "denied"

    assert (
        store.approve_session(
            denied_session.session_id,
            verification_code=denied_session.verification_code,
            user_id="user-2",
            credential_payload={"token": "tok-2", "organization_id": "org-2"},
        )
        is None
    )
    assert store.expire_session(denied_session.session_id) is None


def test_inmemory_store_rejects_invalid_poll_token() -> None:
    from src.services.auth.cli_auth_sessions import InMemoryCLIAuthSessionStore

    store = InMemoryCLIAuthSessionStore()
    session = store.create_session()

    assert store.get_session(session.session_id, "wrong-token") is None


def test_inmemory_store_can_deny_and_expire_sessions() -> None:
    from src.services.auth.cli_auth_sessions import InMemoryCLIAuthSessionStore

    store = InMemoryCLIAuthSessionStore()
    session = store.create_session()

    denied = store.deny_session(session.session_id)
    assert denied is not None
    assert denied.status == "denied"

    assert store.expire_session(session.session_id) is None


class _FakeRedis:
    """Just enough of redis.Redis for RedisCLIAuthSessionStore."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def setex(self, key: str, _ttl: int, value: str) -> None:
        self.data[key] = value

    def incr(self, key: str) -> int:
        value = int(self.data.get(key, "0")) + 1
        self.data[key] = str(value)
        return value

    def expire(self, _key: str, _ttl: int) -> bool:
        return True

    def delete(self, key: str) -> None:
        self.data.pop(key, None)

    def eval(self, script: str, numkeys: int, key: str, poll_token: str) -> str | None:
        # Model Redis's atomic script boundary in the unit fixture. The real
        # Lua script is also exercised against local redis-server in validation.
        assert numkeys == 1 and "PSETEX" in script and "PTTL" in script
        with self._lock:
            raw = self.data.get(key)
            if raw is None:
                return None
            session = json.loads(raw)
            if session["poll_token"] != poll_token:
                return None
            if session["status"] == "approved" and session["credential_payload"]:
                session["credential_payload"] = {}
                self.data[key] = json.dumps(session)
            return raw


@pytest.mark.parametrize("store_kind", ["memory", "redis"])
def test_approved_credential_is_consumed_once_under_concurrent_polls(
    store_kind: str,
) -> None:
    from src.services.auth.cli_auth_sessions import (
        InMemoryCLIAuthSessionStore,
        RedisCLIAuthSessionStore,
    )

    store = (
        InMemoryCLIAuthSessionStore()
        if store_kind == "memory"
        else RedisCLIAuthSessionStore(_FakeRedis())  # type: ignore[arg-type]
    )
    session = store.create_session()
    pending = store.consume_session(session.session_id, session.poll_token)
    assert pending is not None and pending.status == "pending"
    assert store.consume_session(session.session_id, "wrong") is None
    store.approve_session(
        session.session_id,
        verification_code=session.verification_code,
        user_id="user-1",
        credential_payload={"token": "one-time-secret"},
    )

    def poll(_: int) -> str | None:
        result = store.consume_session(session.session_id, session.poll_token)
        assert result is not None
        return result.credential_payload.get("token")

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(poll, range(32)))

    assert results.count("one-time-secret") == 1
    assert results.count(None) == 31
    assert (
        store.get_session(session.session_id, session.poll_token).credential_payload
        == {}
    )
    assert store.consume_session(session.session_id, "wrong") is None


@pytest.mark.parametrize("store_kind", ["memory", "redis"])
def test_expired_approved_credential_cannot_be_consumed(
    store_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.services.auth import cli_auth_sessions

    store = (
        cli_auth_sessions.InMemoryCLIAuthSessionStore()
        if store_kind == "memory"
        else cli_auth_sessions.RedisCLIAuthSessionStore(_FakeRedis())  # type: ignore[arg-type]
    )
    session = store.create_session()
    store.approve_session(
        session.session_id,
        verification_code=session.verification_code,
        user_id="user-1",
        credential_payload={"token": "one-time-secret"},
    )
    monkeypatch.setattr(
        cli_auth_sessions, "_utc_now", lambda: session.expires_at + timedelta(seconds=1)
    )
    expired = store.consume_session(session.session_id, session.poll_token)
    assert expired is not None
    assert expired.status == "expired"
    assert expired.credential_payload == {}


@pytest.mark.parametrize("store_kind", ["memory", "redis"])
def test_approved_session_credential_expires_at_session_deadline(
    store_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.services.auth import cli_auth_sessions

    store = (
        cli_auth_sessions.InMemoryCLIAuthSessionStore()
        if store_kind == "memory"
        else cli_auth_sessions.RedisCLIAuthSessionStore(_FakeRedis())  # type: ignore[arg-type]
    )
    session = store.create_session()
    approved = store.approve_session(
        session.session_id,
        verification_code=session.verification_code,
        user_id="user-1",
        credential_payload={"token": "sensitive-token"},
    )
    assert approved is not None
    assert store.get_session(
        session.session_id, session.poll_token
    ).credential_payload == {"token": "sensitive-token"}

    monkeypatch.setattr(
        cli_auth_sessions, "_utc_now", lambda: session.expires_at + timedelta(seconds=1)
    )
    expired = store.get_session(session.session_id, session.poll_token)
    assert expired is not None
    assert expired.status == "expired"
    assert expired.credential_payload == {}
    assert (
        store.get_session(session.session_id, session.poll_token).credential_payload
        == {}
    )
    assert store.get_session_for_approver(session.session_id).credential_payload == {}
    if store_kind == "redis":
        assert (
            store._r.get(store._key(session.session_id)).find("sensitive-token") == -1
        )


def test_verification_code_normalization_ignores_case_and_separators() -> None:
    from src.services.auth.cli_auth_sessions import normalize_verification_code

    assert normalize_verification_code(" abcd-1234 ") == "ABCD1234"
    assert normalize_verification_code("ABCD 1234") == "ABCD1234"
    assert normalize_verification_code("ab-cd") == "ABCD"


def test_inmemory_store_records_requester_metadata_and_clips_user_agent() -> None:
    from src.services.auth.cli_auth_sessions import InMemoryCLIAuthSessionStore

    store = InMemoryCLIAuthSessionStore()
    session = store.create_session(
        requester_ip="203.0.113.7", requester_user_agent="x" * 1000
    )

    fetched = store.get_session_for_approver(session.session_id)
    assert fetched is not None
    assert fetched.requester_ip == "203.0.113.7"
    assert fetched.requester_user_agent == "x" * 256


def test_inmemory_store_approves_code_typed_without_separator() -> None:
    from src.services.auth.cli_auth_sessions import InMemoryCLIAuthSessionStore

    store = InMemoryCLIAuthSessionStore()
    session = store.create_session()

    approved = store.approve_session(
        session.session_id,
        verification_code=session.verification_code.replace("-", "").lower(),
        user_id="user-1",
        credential_payload={"token": "tok"},
    )

    assert approved is not None
    assert approved.status == "approved"


def test_inmemory_get_session_for_approver_marks_expired_sessions() -> None:
    from dataclasses import replace
    from datetime import timedelta

    from src.services.auth.cli_auth_sessions import InMemoryCLIAuthSessionStore

    store = InMemoryCLIAuthSessionStore()
    session = store.create_session()
    store._sessions[session.session_id] = replace(
        session, expires_at=session.created_at - timedelta(seconds=1)
    )

    fetched = store.get_session_for_approver(session.session_id)
    assert fetched is not None
    assert fetched.status == "expired"
    assert store.get_session_for_approver("missing") is None


def test_redis_store_round_trips_requester_metadata() -> None:
    from src.services.auth.cli_auth_sessions import RedisCLIAuthSessionStore

    store = RedisCLIAuthSessionStore(_FakeRedis())  # type: ignore[arg-type]
    session = store.create_session(
        requester_ip="203.0.113.7", requester_user_agent="nous-cli/1.4.0"
    )

    fetched = store.get_session_for_approver(session.session_id)
    assert fetched is not None
    assert fetched.requester_ip == "203.0.113.7"
    assert fetched.requester_user_agent == "nous-cli/1.4.0"
    assert fetched.verification_code == session.verification_code


def test_redis_store_loads_sessions_written_before_requester_fields() -> None:
    # Rolling deploy: a pod on the old image wrote JSON without the new keys.
    import json

    from src.services.auth.cli_auth_sessions import RedisCLIAuthSessionStore

    fake = _FakeRedis()
    store = RedisCLIAuthSessionStore(fake)  # type: ignore[arg-type]
    session = store.create_session(requester_ip="203.0.113.7")
    key = f"cli_auth:session:{session.session_id}"
    legacy = json.loads(fake.data[key])
    legacy.pop("requester_ip")
    legacy.pop("requester_user_agent")
    fake.data[key] = json.dumps(legacy)

    fetched = store.get_session_for_approver(session.session_id)
    assert fetched is not None
    assert fetched.requester_ip is None
    assert fetched.requester_user_agent is None

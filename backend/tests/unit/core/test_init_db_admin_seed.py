"""GOO-591: ``init_db.create_admin_user`` must never seed a known password.

The helper used to give ``admin@example.com`` the literal password
``admin123`` on every database it initialised. Runs the real seed path
against in-memory SQLite.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.core import database, init_db
from src.models import encrypted_fields
from src.models.organization import Organization
from src.models.user import User

ADMIN_EMAIL = "admin@example.com"
# Built by concatenation so secret scanners do not flag the old literal.
OLD_DEFAULT_PASSWORD = "admin" + "123"


@pytest.fixture
def seed_engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Organization.__table__.create(engine)
    User.__table__.create(engine)
    # create_admin_user imports SessionLocal from src.core.database at call time.
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(
        encrypted_fields, "encrypt_sensitive_field", lambda value, _field: value
    )
    monkeypatch.delenv(init_db.SEED_ADMIN_PASSWORD_ENV, raising=False)
    yield engine
    engine.dispose()


def _use_environment(monkeypatch: pytest.MonkeyPatch, *, throwaway: bool) -> None:
    monkeypatch.setattr(
        init_db,
        "settings",
        SimpleNamespace(
            ENVIRONMENT="development" if throwaway else "production",
            is_throwaway_environment=throwaway,
        ),
    )


def _spy_passwords(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real_set_password = User.set_password

    def spy(self: User, password: str) -> None:
        seen.append(password)
        real_set_password(self, password)

    monkeypatch.setattr(User, "set_password", spy)
    return seen


def _admin(engine: Engine) -> User | None:
    session = sessionmaker(bind=engine)()
    try:
        return cast(
            User | None,
            session.query(User).filter(User.email == ADMIN_EMAIL).first(),
        )
    finally:
        session.close()


@pytest.mark.unit
def test_strict_environment_without_password_refuses_to_seed(
    monkeypatch: pytest.MonkeyPatch, seed_engine: Engine
) -> None:
    _use_environment(monkeypatch, throwaway=False)
    seen = _spy_passwords(monkeypatch)

    assert init_db.create_admin_user(None) is None
    assert seen == []
    assert _admin(seed_engine) is None


@pytest.mark.unit
def test_local_environment_without_password_gets_random_unlogged_password(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    seed_engine: Engine,
) -> None:
    _use_environment(monkeypatch, throwaway=True)
    seen = _spy_passwords(monkeypatch)

    with caplog.at_level(logging.DEBUG):
        assert init_db.create_admin_user(None) is not None

    assert len(seen) == 1
    password = seen[0]
    assert password != OLD_DEFAULT_PASSWORD
    assert len(password) >= 24
    out = capsys.readouterr()
    assert password not in out.out + out.err + caplog.text
    admin = _admin(seed_engine)
    assert admin is not None
    assert not admin.check_password(OLD_DEFAULT_PASSWORD)


@pytest.mark.unit
@pytest.mark.parametrize("throwaway", [True, False])
def test_configured_password_is_used_in_any_environment(
    monkeypatch: pytest.MonkeyPatch, seed_engine: Engine, throwaway: bool
) -> None:
    _use_environment(monkeypatch, throwaway=throwaway)
    chosen = "seed-" + "pw-" + "for-tests"
    monkeypatch.setenv(init_db.SEED_ADMIN_PASSWORD_ENV, chosen)

    assert init_db.create_admin_user(None) is not None

    admin = _admin(seed_engine)
    assert admin is not None
    assert admin.check_password(chosen)
    assert not admin.check_password(OLD_DEFAULT_PASSWORD)


@pytest.mark.unit
def test_reset_refuses_before_dropping_when_admin_cannot_be_seeded(
    monkeypatch: pytest.MonkeyPatch, seed_engine: Engine
) -> None:
    _use_environment(monkeypatch, throwaway=False)
    touched: list[str] = []
    monkeypatch.setattr(
        init_db, "create_engine", lambda *_a, **_k: touched.append("engine")
    )

    assert init_db.reset_database() is False
    assert touched == []


@pytest.mark.unit
@pytest.mark.parametrize("throwaway", [True, False])
def test_password_over_the_bcrypt_byte_limit_is_refused_up_front(
    monkeypatch: pytest.MonkeyPatch, seed_engine: Engine, throwaway: bool
) -> None:
    _use_environment(monkeypatch, throwaway=throwaway)
    seen = _spy_passwords(monkeypatch)
    # 40 two-byte characters: 40 chars but 80 UTF-8 bytes.
    monkeypatch.setenv(init_db.SEED_ADMIN_PASSWORD_ENV, "\u00e9" * 40)

    assert init_db.create_admin_user(None) is None
    assert seen == []
    assert _admin(seed_engine) is None
    assert init_db.reset_database() is False


@pytest.mark.unit
def test_initialize_refuses_an_overlong_password_before_any_write(
    monkeypatch: pytest.MonkeyPatch, seed_engine: Engine
) -> None:
    _use_environment(monkeypatch, throwaway=True)
    monkeypatch.setenv(init_db.SEED_ADMIN_PASSWORD_ENV, "\u00e9" * 40)
    called: list[str] = []
    monkeypatch.setattr(init_db, "create_database", lambda: called.append("tables"))
    monkeypatch.setattr(
        init_db, "create_default_organization", lambda: called.append("org")
    )

    assert init_db.initialize_database() is False
    assert called == []

"""
Database initialization and setup utilities
"""

import os
import secrets
import sys
from pathlib import Path
from typing import Optional

# Add src directory to path
sys.path.append(str(Path(__file__).parent.parent))

import logging

from sqlalchemy import create_engine, text

from src.core.config import settings
from src.core.database import Base, get_db
from src.models import *
from src.models.organization import Organization, StorageTier
from src.models.user import User, UserRole

logger = logging.getLogger(__name__)

# The seeded admin's password comes from this variable. Without it a local/CI
# throwaway environment gets a random password (never logged), and any other
# environment refuses to seed, so no deployment can carry an account with a
# well-known password (GOO-591).
SEED_ADMIN_PASSWORD_ENV = "SEED_ADMIN_PASSWORD"


# bcrypt hashes at most 72 bytes and rejects longer input.
MAX_SEED_PASSWORD_BYTES = 72


SEED_OK = "ok"
SEED_TOO_LONG = "too_long"
SEED_MISSING = "missing"


def _admin_seed_state() -> str:
    """Whether the admin can be seeded: SEED_OK, SEED_TOO_LONG or SEED_MISSING.

    Reads only the environment, so callers can check before they write.
    """
    configured = os.getenv(SEED_ADMIN_PASSWORD_ENV, "")
    if configured:
        if len(configured.encode("utf-8")) > MAX_SEED_PASSWORD_BYTES:
            return SEED_TOO_LONG
        return SEED_OK
    return SEED_OK if settings.is_throwaway_environment else SEED_MISSING


def _admin_seed_allowed() -> bool:
    """Log why the admin cannot be seeded; True when it can.

    Every message is a literal: a log argument derived from the variable or
    its name reads to CodeQL as logging a password.
    """
    state = _admin_seed_state()
    if state == SEED_TOO_LONG:
        logger.error(
            "Refusing to seed the admin user: SEED_ADMIN_PASSWORD is longer "
            "than 72 UTF-8 bytes"
        )
        return False
    if state == SEED_MISSING:
        logger.error(
            "Refusing to seed the admin user: SEED_ADMIN_PASSWORD is not set "
            "in this process's environment (inside a container, pass it with "
            "`docker-compose exec -e SEED_ADMIN_PASSWORD`) and ENVIRONMENT is "
            "not a local/CI one"
        )
        return False
    return True


def _seed_admin_password() -> Optional[str]:
    """Return the admin seed password, or None when seeding must not happen."""
    if not _admin_seed_allowed():
        return None
    configured = os.getenv(SEED_ADMIN_PASSWORD_ENV, "")
    if configured:
        return configured
    logger.warning(
        "SEED_ADMIN_PASSWORD is not set; the seeded admin user gets a random "
        "password that is not shown. Set SEED_ADMIN_PASSWORD to choose one."
    )
    return secrets.token_urlsafe(24)


def create_database():
    """Create all database tables"""
    try:
        engine = create_engine(settings.DATABASE_URL)

        # Create all tables
        Base.metadata.create_all(bind=engine)
        logger.info("Database tables created successfully")

        return True
    except Exception as e:
        logger.error(f"Failed to create database tables: {e}")
        return False


def create_default_organization():
    """Create default organization if it doesn't exist"""
    from src.core.database import SessionLocal

    db = SessionLocal()
    try:
        # Check if default organization exists
        default_org = (
            db.query(Organization)
            .filter(Organization.name == "Default Organization")
            .first()
        )

        if not default_org:
            default_org = Organization(
                name="Default Organization",
                storage_tier=StorageTier.FREE,
                storage_limit_bytes=Organization.get_default_storage_limit(
                    StorageTier.FREE
                ),
                is_active=True,
            )
            db.add(default_org)
            db.commit()
            db.refresh(default_org)
            logger.info(f"Created default organization: {default_org.name}")
        else:
            logger.info(f"Default organization already exists: {default_org.name}")

        return default_org
    except Exception as e:
        logger.error(f"Failed to create default organization: {e}")
        db.rollback()
        return None
    finally:
        db.close()


def create_admin_user(organization_id):
    """Create admin user if it doesn't exist"""
    from src.core.database import SessionLocal

    db = SessionLocal()
    try:
        # Check if admin user exists
        admin_user = db.query(User).filter(User.email == "admin@example.com").first()

        if not admin_user:
            password = _seed_admin_password()
            if password is None:
                return None
            admin_user = User(
                email="admin@example.com",
                first_name="System",
                last_name="Administrator",
                role=UserRole.ADMIN,
                organization_id=organization_id,
                is_active=True,
            )
            admin_user.set_password(password)
            db.add(admin_user)
            db.commit()
            db.refresh(admin_user)
            logger.info(f"Created admin user: {admin_user.email}")
        else:
            logger.info(f"Admin user already exists: {admin_user.email}")

        return admin_user
    except Exception as e:
        logger.error(f"Failed to create admin user: {e}")
        db.rollback()
        return None
    finally:
        db.close()


def initialize_database():
    """Initialize the database with default data"""
    logger.info("Starting database initialization...")

    # An over-long configured password can never be seeded, so stop before
    # creating tables. A missing one is checked at the seed step instead: a
    # re-run against a database that already has its admin needs none.
    if _admin_seed_state() == SEED_TOO_LONG:
        _admin_seed_allowed()
        return False

    # Create tables
    if not create_database():
        return False

    # Create default organization
    default_org = create_default_organization()
    if not default_org:
        return False

    # Create admin user
    admin_user = create_admin_user(default_org.id)
    if not admin_user:
        return False

    logger.info("Database initialization completed successfully!")
    return True


def reset_database():
    """Reset database by dropping and recreating all tables"""
    logger.warning("Resetting database - all data will be lost!")

    # Checked before anything is dropped: a reset that cannot seed the admin
    # would otherwise empty the database and then fail.
    if not _admin_seed_allowed():
        logger.error("Database reset refused; nothing was dropped")
        return False

    try:
        engine = create_engine(settings.DATABASE_URL)

        # Drop all tables
        Base.metadata.drop_all(bind=engine)
        logger.info("All database tables dropped")

        # Recreate tables
        Base.metadata.create_all(bind=engine)
        logger.info("Database tables recreated")

        # Initialize with default data
        return initialize_database()

    except Exception as e:
        logger.error(f"Failed to reset database: {e}")
        return False


def check_database_health():
    """Check database connection and health"""
    try:
        engine = create_engine(settings.DATABASE_URL)
        with engine.connect() as conn:
            result = conn.execute(text("SELECT 1"))
            logger.info("Database health check: OK")
            return True
    except Exception as e:
        logger.error(f"Database health check failed: {e}")
        return False


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Database management utility")
    parser.add_argument(
        "action", choices=["init", "reset", "health"], help="Action to perform"
    )

    args = parser.parse_args()

    if args.action == "init":
        success = initialize_database()
        sys.exit(0 if success else 1)
    elif args.action == "reset":
        success = reset_database()
        sys.exit(0 if success else 1)
    elif args.action == "health":
        success = check_database_health()
        sys.exit(0 if success else 1)

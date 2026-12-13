"""PostgreSQL row-lock timeout for bounded evidence source loading."""

import os
import time
from threading import BoundedSemaphore
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from src.api.evidence import router as evidence

pytestmark = [pytest.mark.integration, pytest.mark.requires_postgres]


def _dsn() -> str:
    dsn = os.getenv("ORCHESTRATION_TEST_DATABASE_URL") or ""
    if not dsn:
        pytest.skip("ORCHESTRATION_TEST_DATABASE_URL is not configured")
    for prefix in ("postgresql+asyncpg://", "postgresql+psycopg://", "postgresql://"):
        if dsn.startswith(prefix):
            return "postgresql+psycopg2://" + dsn[len(prefix) :]
    raise ValueError("ORCHESTRATION_TEST_DATABASE_URL must be a PostgreSQL URL")


def test_locked_source_times_out_and_releases_load_permit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = "goo951_load_" + uuid4().hex
    admin = create_engine(_dsn())
    with admin.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = create_engine(_dsn(), connect_args={"options": f"-csearch_path={schema}"})
    source_id, organization_id = uuid4(), uuid4()
    slots = BoundedSemaphore(1)
    monkeypatch.setattr(evidence, "_source_load_slots", slots)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE documents ("
                "id uuid PRIMARY KEY, organization_id uuid NOT NULL, "
                "is_deleted boolean NOT NULL, processing_status text NOT NULL, "
                "title text NOT NULL, content_text text)"
            )
            connection.execute(
                text(
                    "INSERT INTO documents "
                    "(id, organization_id, is_deleted, processing_status, title, content_text) "
                    "VALUES (:id, :org, false, 'COMPLETED', 'source', 'claim evidence')"
                ),
                {"id": source_id, "org": organization_id},
            )

        holder = engine.connect()
        transaction = holder.begin()
        try:
            holder.execute(
                text("UPDATE documents SET title = 'held' WHERE id = :id"),
                {"id": source_id},
            )
            SessionLocal = sessionmaker(engine)
            with SessionLocal() as db:
                permit = evidence._reserve_source_load_slot()
                start = time.monotonic()
                with pytest.raises(HTTPException) as denied:
                    evidence._load_sources_and_release(
                        db,
                        load_permit=permit,
                        organization_id=organization_id,
                        source_ids=[source_id],
                        claim="A grounded classification claim",
                    )
                elapsed = time.monotonic() - start
                assert denied.value.status_code == 503
                assert denied.value.headers == {"Retry-After": "2"}
                assert 1.5 <= elapsed < 5.0
                assert slots.acquire(blocking=False)
                slots.release()
        finally:
            transaction.rollback()
            holder.close()

        # This minimal table intentionally omits every unrelated Document
        # column. A full ORM-row fetch would fail here on PostgreSQL.
        with SessionLocal() as db:
            permit = evidence._reserve_source_load_slot()
            loaded, classifier_sources = evidence._load_sources_and_release(
                db,
                load_permit=permit,
                organization_id=organization_id,
                source_ids=[source_id],
                claim="A grounded classification claim",
            )
            assert len(loaded.sources) == len(classifier_sources) == 1
            assert not db.in_transaction()
            assert slots.acquire(blocking=False)
            slots.release()
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()

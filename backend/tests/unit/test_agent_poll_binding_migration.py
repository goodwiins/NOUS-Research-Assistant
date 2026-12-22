"""Exercise the poll binding migration across a thread hard purge."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.unit

BACKEND_ROOT = Path(__file__).resolve().parents[2]


def test_migration_preserves_bound_identity_and_leaves_legacy_null_unknown(
    tmp_path: Path,
) -> None:
    database = tmp_path / "poll-binding.db"
    thread_id = str(uuid4())
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE agent_runs (job_id TEXT PRIMARY KEY, "
            "thread_id TEXT REFERENCES threads(id) ON DELETE SET NULL)"
        )
        connection.execute("INSERT INTO threads (id) VALUES (?)", (thread_id,))
        connection.execute(
            "INSERT INTO agent_runs (job_id, thread_id) VALUES (?, ?)",
            ("bound", thread_id),
        )
        connection.execute(
            "INSERT INTO agent_runs (job_id, thread_id) VALUES (?, NULL)",
            ("legacy-null",),
        )

    env = os.environ.copy()
    env.pop("SUPABASE_DB_URL", None)
    env["DATABASE_URL"] = f"sqlite:///{database}"
    for command in (
        ("stamp", "fk01_purge_path_fk_indexes"),
        ("upgrade", "jp01_agent_poll_thread_binding"),
    ):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", *command],
            cwd=BACKEND_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("DELETE FROM threads WHERE id = ?", (thread_id,))
        rows = connection.execute(
            "SELECT job_id, thread_id, poll_thread_id, poll_binding_known "
            "FROM agent_runs ORDER BY job_id"
        ).fetchall()
    assert rows == [
        ("bound", None, thread_id, 1),
        ("legacy-null", None, None, 0),
    ]

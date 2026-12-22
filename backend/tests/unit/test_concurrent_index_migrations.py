"""Check the SQL Alembic would ship, including loops and shared build helpers."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_BACKEND = Path(__file__).resolve().parents[2]
_BUILD = re.compile(r"CREATE (?:UNIQUE )?INDEX CONCURRENTLY IF NOT EXISTS ", re.I)


def _unguarded(sql: str) -> list[str]:
    """Require the next statement to check this exact table and index.

    An autocommit block can end between the build and the check. A later
    check (especially one after the version stamp) cannot cover this build.
    """
    sql = " ".join(sql.split())
    missing = []
    for build in _BUILD.finditer(sql):
        statement, _, rest = sql[build.end() :].partition(";")
        names = re.match(r"(\w+) ON (\w+)\b", statement, re.I)
        if not names:
            missing.append(statement)
            continue
        index, table = names.groups()
        guard = rest.strip().removeprefix("BEGIN;").strip().partition(";")[0]
        if not (
            guard.startswith("DO $$ BEGIN IF NOT EXISTS (")
            and "FROM pg_catalog.pg_index" in guard
            and f"i.indrelid = pg_catalog.to_regclass('{table}')" in guard
            and f"c.relname = '{index}' AND i.indisvalid" in guard
            and "THEN RAISE EXCEPTION" in guard
        ):
            missing.append(f"{index} on {table}")
    return missing


@pytest.mark.parametrize(
    ("command", "target"),
    [
        ("upgrade", "head"),
        # The handoff downgrade also builds indexes before replacing old ones.
        ("downgrade", "mh01_machine_handoff:pb01_pdf_message_branches"),
    ],
)
def test_concurrent_indexes_are_validated_before_stamping(
    command: str, target: str
) -> None:
    env = {k: v for k, v in os.environ.items() if k != "SUPABASE_DB_URL"}
    env["DATABASE_URL"] = "postgresql://offline.invalid/nous"
    done = subprocess.run(
        [sys.executable, "-m", "alembic", command, target, "--sql"],
        cwd=_BACKEND,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    assert _BUILD.search(" ".join(done.stdout.split()))
    assert _unguarded(done.stdout) == []

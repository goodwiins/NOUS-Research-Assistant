"""Every ORM table under ``src/models`` must reach Alembic (GOO-686, GOO-690, GOO-697).

Alembic sees exactly what ``import src.models`` puts on ``Base.metadata``.
``r6h3_model_baseline`` creates those tables with ``create_all`` and the
blocking ``alembic check`` drift gate compares them. A model module that
``src.models`` never imports is invisible to both. Its table is never created
on an alembic-built (managed) database, and CI stays green. That's how the
realtime status tables (GOO-686) and the analytics dashboard tables (GOO-690)
went missing.

The ratchet below imports every module under ``src/models`` in a child
process (a broken module must not poison this process's mapper registry). It
then requires every table they map to be one of:

* registered by ``import src.models``,
* migration-owned (``MIGRATION_OWNED_TABLE_REVISIONS`` in ``alembic/env.py``), or
* listed in ``KNOWN_UNREGISTERED``: known debt. The list may only shrink.
  An entry that becomes registered (or is deleted) must be removed here, so
  the list never lies. It is empty: GOO-697 cleared the GOO-690 debt by
  deleting the dead model modules that mapped those tables.

Every module under ``src/models`` must import, except the ones in
``KNOWN_IMPORT_FAILURES`` (shrink-only, matched exactly). A module that raises
at import would otherwise drop its tables from the inventory unnoticed. It is
empty too: the modules that failed at import were dead and GOO-697 deleted
them.

The retired analytics dashboard family must stay gone.

Scope: this enforces *registration* on ``Base.metadata``. It does not prove a
create migration exists for a registered table: ``r6h3_model_baseline``
creates what is registered on fresh databases, and an already-migrated
database needs its own create-if-missing revision (see
``ws01_websocket_status_tables``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

BACKEND_ROOT = Path(__file__).resolve().parents[3]

# ORM-only tables whose module src.models never imports and that no migration
# creates. Shrink-only, and empty since GOO-697 deleted the dead modules that
# held the GOO-690 inventory (2026-11-22). Register a new table plus add a
# create-if-missing revision instead of listing it here.
KNOWN_UNREGISTERED: frozenset[str] = frozenset()

# Model modules that raise at import. Shrink-only, and empty since GOO-697
# deleted the six dead modules in the GOO-690 inventory. Fix a new failure
# instead of listing it here.
KNOWN_IMPORT_FAILURES: frozenset[str] = frozenset()

RETIRED_ANALYTICS_TABLES = frozenset(
    {
        "analytics_metrics",
        "analytics_kpis",
        "analytics_metric_aggregations",
        "analytics_reports",
        "analytics_dashboards",
        "analytics_dashboard_widgets",
        "analytics_dashboard_layouts",
        "analytics_dashboard_permissions",
    }
)

_INVENTORY = r"""
import importlib, json, pkgutil, sys
sys.path.insert(0, "alembic")
import src.models
from src.models.base import Base
registered = set(Base.metadata.tables)
failed = []
for info in pkgutil.walk_packages(src.models.__path__, "src.models."):
    try:
        importlib.import_module(info.name)
    except Exception as exc:
        failed.append(f"{info.name}: {type(exc).__name__}: {exc}"[:300])
mapped = {}
for mapper in Base.registry.mappers:
    table = getattr(mapper, "local_table", None)
    if table is not None and getattr(table, "name", None):
        mapped.setdefault(table.name, mapper.class_.__module__)
for name in set(Base.metadata.tables) - set(mapped):
    mapped[name] = "<core Table>"
print(json.dumps({"registered": sorted(registered), "mapped": mapped, "failed": failed}))
"""


def _inventory() -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", _INVENTORY],
        cwd=BACKEND_ROOT,
        env={**os.environ, "PYTHONPATH": str(BACKEND_ROOT)},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    data: dict = json.loads(proc.stdout.strip().splitlines()[-1])
    return data


def _migration_owned() -> set:
    env_py = (BACKEND_ROOT / "alembic" / "env.py").read_text()
    start = env_py.index("MIGRATION_OWNED_TABLE_REVISIONS = {")
    block = env_py[start : env_py.index("\n}\n", start)]
    owned = {
        line.split('"')[1]
        for line in block.splitlines()
        if line.strip().startswith('"')
    }
    from src.models.document_embedding import MIGRATION_OWNED_TABLES

    return owned | set(MIGRATION_OWNED_TABLES)


@pytest.fixture(scope="module")
def inventory() -> dict:
    return _inventory()


def test_every_model_table_reaches_alembic_or_is_known_debt(inventory: dict) -> None:
    registered = set(inventory["registered"])
    unregistered = set(inventory["mapped"]) - registered - _migration_owned()
    new = sorted(unregistered - KNOWN_UNREGISTERED)
    assert not new, (
        "ORM tables that `import src.models` does not register, so alembic "
        "never creates them on a managed database. Import the module in "
        "src/models/__init__.py and add a create-if-missing revision (see "
        f"ws01_websocket_status_tables): "
        + ", ".join(f"{t} ({inventory['mapped'][t]})" for t in new)
    )


def test_known_unregistered_list_only_shrinks(inventory: dict) -> None:
    still_unregistered = set(inventory["mapped"]) - set(inventory["registered"])
    stale = sorted(KNOWN_UNREGISTERED - still_unregistered)
    assert (
        not stale
    ), f"now registered or deleted; remove from KNOWN_UNREGISTERED: {stale}"


def test_model_modules_import_or_are_known_failures(inventory: dict) -> None:
    failures = {entry.split(":", 1)[0]: entry for entry in inventory["failed"]}
    new = sorted(set(failures) - KNOWN_IMPORT_FAILURES)
    assert not new, (
        "src/models modules that raise at import, so their tables silently "
        "drop out of this ratchet: " + "; ".join(failures[m] for m in new)
    )
    fixed = sorted(KNOWN_IMPORT_FAILURES - set(failures))
    assert not fixed, f"now import cleanly; remove from KNOWN_IMPORT_FAILURES: {fixed}"


def test_retired_analytics_dashboard_family_stays_gone(inventory: dict) -> None:
    assert not RETIRED_ANALYTICS_TABLES & set(inventory["mapped"])
    for path in (
        "src/models/analytics/analytics_models.py",
        "src/models/analytics/dashboard_models.py",
        "src/api/analytics/metrics.py",
        "src/api/analytics/dashboards.py",
        "src/api/analytics/reports.py",
        "src/services/analytics/metrics_service.py",
        "src/services/analytics/dashboard_service.py",
        "src/services/analytics/report_service.py",
    ):
        assert not (BACKEND_ROOT / path).exists(), path

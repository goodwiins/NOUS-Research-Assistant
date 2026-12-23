"""Workflow contract for ``redis-server`` in the unit-tests job.

The ``redis_url`` tests in ``test_batch_trigger_admission.py`` start a private
``redis-server`` and skip when the binary is missing, so without the install
step a broken Redis admission path merges with green CI. The packaged service
must stay off: it would open port 6379, the default ``REDIS_URL``, to every
other unit test.
"""

from pathlib import Path
from typing import cast

import pytest
import yaml  # type: ignore[import-untyped]  # CI lint gate installs no types-PyYAML

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "test-pipeline.yml"


def _load_job() -> dict:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    return cast(dict, workflow["jobs"]["unit-tests"])


def _run_lines(step: dict) -> list[str]:
    return [line.strip() for line in (step.get("run") or "").splitlines()]


def _installs_redis_server(step: dict) -> bool:
    return any(
        line.startswith("sudo apt-get install ") and "redis-server" in line.split()
        for line in _run_lines(step)
    )


def _redis_install_step() -> dict:
    """Return the step that installs redis-server ahead of the pytest step."""
    steps = cast("list[dict]", _load_job()["steps"])
    pytest_indexes = [
        index
        for index, step in enumerate(steps)
        if "pytest backend/tests/" in (step.get("run") or "")
    ]
    assert len(pytest_indexes) == 1, "expected one unit-tests pytest step"
    matches = [
        step for step in steps[: pytest_indexes[0]] if _installs_redis_server(step)
    ]
    assert (
        len(matches) == 1
    ), "expected one step before the pytest step to apt-get install redis-server"
    return matches[0]


def test_job_runs_on_ubuntu_24_04() -> None:
    """apt needs the pinned runner: the rolling image lost its sources (GOO-1032)."""
    assert _load_job()["runs-on"] == "ubuntu-24.04"


def test_redis_server_is_installed_before_the_unit_tests() -> None:
    """Without the binary, the isolated-Redis admission tests skip."""
    _redis_install_step()


def test_packaged_redis_service_is_disabled() -> None:
    """Port 6379 stays closed, so no unit test reaches a Redis by default."""
    assert "sudo systemctl disable --now redis-server" in _run_lines(
        _redis_install_step()
    )

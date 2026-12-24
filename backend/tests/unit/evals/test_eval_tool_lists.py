"""The evaluator sandbox cannot import the tool registry, so pin its copies here."""

import inspect
import sys
from pathlib import Path

import pytest

from src.services.agent.tool_registry import ToolPolicyTag
from src.services.agent.tools import TOOL_REGISTRY

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "eval" / "nous_dev"))
import checks  # noqa: E402

pytestmark = pytest.mark.unit


def test_known_tools_match_the_registry() -> None:
    assert checks._known_tools() == {d.name for d in TOOL_REGISTRY.descriptors}


def test_gated_tools_match_the_registry() -> None:
    source = inspect.getsource(checks.confirmed_writes)
    for descriptor in TOOL_REGISTRY.descriptors:
        gated = ToolPolicyTag.DESTRUCTIVE in descriptor.policy_tags
        assert (descriptor.name in source) == gated, descriptor.name

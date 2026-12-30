"""The evaluator sandbox cannot import the tool registry, so pin its copies here."""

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
    assert checks._gated_tools() == {
        d.name
        for d in TOOL_REGISTRY.descriptors
        if ToolPolicyTag.DESTRUCTIVE in d.policy_tags
    }

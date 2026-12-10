"""Pin the tool-family split out of ``tools_impl.py`` (GOO-502, slice 1).

The knowledge-graph and external-database tools moved into ``_tools_kg.py``
and ``_tools_external_db.py``. ``tools_impl`` (and ``src.api.agent.execute``)
re-export them, so the dispatcher, monkeypatches of ``tools_impl.<name>`` and
old import paths keep reaching the same objects.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.api.agent import execute
from src.services.agent import _tools_external_db, _tools_kg, tools_impl

pytestmark = pytest.mark.unit

_AGENT = Path(tools_impl.__file__).parent

MOVED = [
    (_tools_kg, "_tool_search_knowledge_graph"),
    (_tools_kg, "_tool_explore_entity_neighborhood"),
    (_tools_kg, "_tool_find_entity_paths"),
    (_tools_kg, "_tool_get_graph_stats"),
    (_tools_external_db, "_tool_search_external_database"),
    (_tools_external_db, "_tool_list_external_databases"),
]


@pytest.mark.parametrize(("module", "name"), MOVED)
def test_tools_impl_reexports_moved_tool(module: object, name: str) -> None:
    assert getattr(tools_impl, name) is getattr(module, name)


@pytest.mark.parametrize(("module", "name"), MOVED)
def test_execute_reexports_moved_tool(module: object, name: str) -> None:
    assert getattr(execute, name) is getattr(module, name)


@pytest.mark.parametrize(("module", "name"), MOVED)
def test_tools_impl_source_no_longer_defines_moved_tool(
    module: object, name: str
) -> None:
    source = (_AGENT / "tools_impl.py").read_text()
    assert not re.search(rf"^async def {name}\(", source, re.MULTILINE)

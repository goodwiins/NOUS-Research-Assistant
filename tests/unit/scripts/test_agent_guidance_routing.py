"""Keep the guidance that routes Claude Code and Codex from breaking silently."""

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def _directory_contracts() -> list[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "*/AGENTS.md"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return [REPO_ROOT / name for name in listed]


def test_every_directory_contract_is_imported_for_claude_code() -> None:
    contracts = _directory_contracts()
    assert contracts
    missing = [
        str(path.relative_to(REPO_ROOT))
        for path in contracts
        if not (pointer := path.with_name("CLAUDE.md")).is_file()
        or pointer.read_text(encoding="utf-8").strip() != "@AGENTS.md"
    ]
    assert not missing, f"add a CLAUDE.md containing only '@AGENTS.md' beside {missing}"


def test_guidance_links_resolve() -> None:
    broken = [
        f"{path.relative_to(REPO_ROOT)} -> {target}"
        for path in [
            REPO_ROOT / "AGENTS.md",
            REPO_ROOT / "CONTEXT.md",
            *_directory_contracts(),
        ]
        for target in re.findall(
            r"\]\((?!https?:|#)([^)#\s]+)", path.read_text(encoding="utf-8")
        )
        if not (path.parent / target).exists()
    ]
    assert not broken, broken

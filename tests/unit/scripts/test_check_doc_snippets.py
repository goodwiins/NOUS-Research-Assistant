"""Tests for the doc-snippet syntax check (scripts/docs/check_doc_snippets.py).

Pure stdlib, driven through the module's `main()` against fixture Markdown in
`tmp_path`, so the scope rules, output and exit codes are exercised as `make`
runs them.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[3]
_MODULE_PATH = _REPO / "scripts" / "docs" / "check_doc_snippets.py"

CLEAN = "# Clean\n\n```python\nprint('ok')\n```\n\n```bash\necho ok\n```\n"
BAD_PY = "# Bad\n\n```python\ndef f(:\n    pass\n```\n"
BAD_BASH = "# Bad\n\n```bash\necho start\nif true; then\n```\n"


def _load():
    spec = importlib.util.spec_from_file_location("check_doc_snippets", _MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def docs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return _load()


def _write(rel: str, text: str) -> None:
    path = Path(rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run(mod, capsys, *argv):
    code = mod.main(list(argv))
    return code, capsys.readouterr().out


def _total(out: str) -> str:
    return out.strip().splitlines()[-1]


def test_clean_python_and_bash_pass(docs, capsys):
    _write("docs/guides/clean.md", CLEAN)
    code, out = _run(docs, capsys, "--strict")
    assert code == 0
    assert "doc-snippets: docs/guides/clean.md: 2 checked, 0 skipped, 0 failed" in out
    assert _total(out) == "doc-snippets: 1 file(s), 2 checked, 0 skipped, 0 failed"


def test_python_syntax_error_reports_markdown_line(docs, capsys):
    _write("docs/guides/bad.md", BAD_PY)
    code, out = _run(docs, capsys)
    assert code == 0
    lines = [ln for ln in out.splitlines() if ln.startswith("docs/guides/bad.md:")]
    assert len(lines) == 1
    assert lines[0].startswith("docs/guides/bad.md:4: python: ")
    assert _total(out).endswith("1 checked, 0 skipped, 1 failed")


def test_bash_syntax_error_reports_markdown_line_and_bash_text(docs, capsys):
    _write("docs/api/bad.md", BAD_BASH)
    _, out = _run(docs, capsys)
    lines = [ln for ln in out.splitlines() if ln.startswith("docs/api/bad.md:")]
    assert len(lines) == 1
    # bash reports the unexpected end of file on the line after the block body.
    assert lines[0].startswith("docs/api/bad.md:6: bash: ")
    assert "syntax error" in lines[0]


def test_sh_and_shell_tags_are_checked(docs, capsys):
    text = "```sh\nif true; then\n```\n\n```shell\necho )\n```\n"
    _write("docs/engineering/shells.md", text)
    _, out = _run(docs, capsys)
    assert "docs/engineering/shells.md:3: sh: " in out
    assert "docs/engineering/shells.md:6: shell: " in out


def test_other_languages_and_bare_fences_are_ignored(docs, capsys):
    text = "```\ndef f(:\n```\n\n```ts\nconst = ;\n```\n\n```py\ndef f(:\n```\n"
    _write("docs/guides/other.md", text)
    _, out = _run(docs, capsys)
    assert "docs/guides/other.md" not in out
    assert _total(out) == "doc-snippets: 1 file(s), 0 checked, 0 skipped, 0 failed"


def test_notest_block_is_skipped_and_not_reported(docs, capsys):
    _write("docs/guides/skip.md", BAD_BASH.replace("```bash", "```bash notest"))
    code, out = _run(docs, capsys, "--strict")
    assert code == 0
    assert "doc-snippets: docs/guides/skip.md: 0 checked, 1 skipped, 0 failed" in out
    assert not [ln for ln in out.splitlines() if ln.startswith("docs/guides/skip.md:")]


def test_archive_is_never_checked_on_full_run(docs, capsys):
    _write("docs/archive/old.md", BAD_PY)
    _write("docs/reports/old.md", BAD_PY)
    _write("README.md", CLEAN)
    code, out = _run(docs, capsys, "--strict")
    assert code == 0
    assert "docs/archive" not in out
    assert "docs/reports" not in out
    assert _total(out) == "doc-snippets: 1 file(s), 2 checked, 0 skipped, 0 failed"


def test_archive_named_on_command_line_is_ignored(docs, capsys):
    _write("docs/archive/old.md", BAD_PY)
    code, out = _run(docs, capsys, "--strict", "docs/archive/old.md")
    assert code == 0
    assert "docs/archive" not in out
    assert _total(out) == "doc-snippets: 0 file(s), 0 checked, 0 skipped, 0 failed"


def test_default_run_exits_zero_with_failures(docs, capsys):
    _write("docs/guides/bad.md", BAD_PY)
    code, out = _run(docs, capsys)
    assert code == 0
    assert _total(out).endswith("1 failed")


def test_strict_exits_one_with_failures(docs, capsys):
    _write("docs/guides/bad.md", BAD_PY)
    code, _ = _run(docs, capsys, "--strict")
    assert code == 1


def test_path_narrowing_checks_only_named_file(docs, capsys):
    _write("docs/guides/bad.md", BAD_PY)
    _write("docs/guides/clean.md", CLEAN)
    code, out = _run(
        docs, capsys, "--strict", "docs/guides/clean.md", "missing.md", "x.txt"
    )
    assert code == 0
    assert "docs/guides/bad.md" not in out
    assert "docs/guides/clean.md: 2 checked" in out
    assert _total(out) == "doc-snippets: 1 file(s), 2 checked, 0 skipped, 0 failed"


def test_indented_fence_in_list_is_dedented(docs, capsys):
    text = "1. Step\n\n   ```python\n   x = 1\n   if x:\n       print(x)\n   ```\n"
    _write("docs/guides/list.md", text)
    code, out = _run(docs, capsys, "--strict")
    assert code == 0
    assert "docs/guides/list.md: 1 checked, 0 skipped, 0 failed" in out


def test_unclosed_fence_runs_to_end_of_file(docs, capsys):
    _write("docs/guides/open.md", "```python\nx = 1\n\ndef f(:\n")
    _, out = _run(docs, capsys)
    assert "docs/guides/open.md:4: python: " in out


def test_script_runs_as_subprocess(tmp_path):
    (tmp_path / "docs" / "guides").mkdir(parents=True)
    (tmp_path / "docs" / "guides" / "bad.md").write_text(BAD_PY, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(_MODULE_PATH), "--strict"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "docs/guides/bad.md:4: python: " in result.stdout

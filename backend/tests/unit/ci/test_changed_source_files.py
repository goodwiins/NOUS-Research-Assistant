"""Contract tests for scripts/ci/changed_source_files.py.

The helper classifies files changed since a base ref into Python and
frontend TypeScript/JavaScript groups so CI ratchets can block new debt
on touched files only. Base selection must be explicit and trustworthy:
``--base`` wins, then ``PR_BASE_SHA``, then ``GITHUB_EVENT_BEFORE`` —
and an absent or all-zero base fails loudly instead of silently
diffing against the wrong thing.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "changed_source_files.py"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "HOME": "/nonexistent-home",  # never read the user's gitconfig
    "PATH": "/usr/bin:/bin:/usr/local/bin",
}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _write(repo: Path, relative: str, content: str = "x\n") -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write(repo, "backend/src/existing.py")
    _write(repo, "frontend/src/existing.ts")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _run(
    repo: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(GIT_ENV)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


def _base_sha(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _commit_all(repo: Path, message: str = "change") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


class TestBaseSelection:
    def test_fails_clearly_without_any_base(self, repo: Path) -> None:
        result = _run(repo)
        assert result.returncode == 2
        assert "base" in result.stderr.lower()

    def test_rejects_all_zero_event_before(self, repo: Path) -> None:
        zeros = "0" * 40
        result = _run(repo, env_extra={"GITHUB_EVENT_BEFORE": zeros})
        assert result.returncode == 2
        assert "base" in result.stderr.lower()

    def test_rejects_unresolvable_base(self, repo: Path) -> None:
        result = _run(repo, "--base", "no-such-ref")
        assert result.returncode == 2

    def test_falls_back_to_pr_base_sha(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "backend/src/new.py")
        _commit_all(repo)
        result = _run(repo, "--kind", "python", env_extra={"PR_BASE_SHA": base})
        assert result.returncode == 0
        assert result.stdout.splitlines() == ["backend/src/new.py"]

    def test_falls_back_to_event_before(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "backend/src/new.py")
        _commit_all(repo)
        result = _run(repo, "--kind", "python", env_extra={"GITHUB_EVENT_BEFORE": base})
        assert result.returncode == 0
        assert result.stdout.splitlines() == ["backend/src/new.py"]

    def test_explicit_base_wins_over_env(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "backend/src/new.py")
        _commit_all(repo)
        # Bogus env values must be ignored when --base is given.
        result = _run(
            repo,
            "--base",
            base,
            "--kind",
            "python",
            env_extra={"PR_BASE_SHA": "not-a-ref", "GITHUB_EVENT_BEFORE": "0" * 40},
        )
        assert result.returncode == 0
        assert result.stdout.splitlines() == ["backend/src/new.py"]


class TestClassification:
    def test_separates_python_and_frontend(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "backend/src/service.py")
        _write(repo, "frontend/src/widget.tsx")
        _write(repo, "frontend/app/page.ts")
        _write(repo, "frontend/next.config.mjs")
        _write(repo, "docs/readme.md")
        _commit_all(repo)
        result = _run(repo, "--base", base)
        assert result.returncode == 0
        payload = json.loads(result.stdout)
        assert payload["python"] == ["backend/src/service.py"]
        assert sorted(payload["frontend"]) == [
            "frontend/app/page.ts",
            "frontend/next.config.mjs",
            "frontend/src/widget.tsx",
        ]

    def test_ignores_generated_frontend_types(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "frontend/src/types/generated/api.d.ts")
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "frontend")
        assert result.returncode == 0
        assert result.stdout.strip() == ""

    def test_non_frontend_ts_is_not_frontend(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "tests/e2e/spec.ts")
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "frontend")
        assert result.returncode == 0
        assert result.stdout.strip() == ""


class TestAddedDetection:
    def test_added_python_files_are_distinguished(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "backend/src/brand_new.py")
        (repo / "backend/src/existing.py").write_text("changed\n", encoding="utf-8")
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "python-added")
        assert result.returncode == 0
        assert result.stdout.splitlines() == ["backend/src/brand_new.py"]

    def test_json_output_includes_added_subset(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "backend/src/brand_new.py")
        (repo / "backend/src/existing.py").write_text("changed\n", encoding="utf-8")
        _commit_all(repo)
        result = _run(repo, "--base", base)
        payload = json.loads(result.stdout)
        assert payload["python_added"] == ["backend/src/brand_new.py"]
        assert sorted(payload["python"]) == [
            "backend/src/brand_new.py",
            "backend/src/existing.py",
        ]


class TestGitEdgeCases:
    def test_rename_reports_new_path_only(self, repo: Path) -> None:
        base = _base_sha(repo)
        _git(repo, "mv", "backend/src/existing.py", "backend/src/renamed.py")
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "python")
        assert result.returncode == 0
        assert result.stdout.splitlines() == ["backend/src/renamed.py"]

    def test_deleted_files_are_excluded(self, repo: Path) -> None:
        base = _base_sha(repo)
        (repo / "backend/src/existing.py").unlink()
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "python")
        assert result.returncode == 0
        assert result.stdout.strip() == ""

    def test_handles_spaces_in_paths(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "frontend/src/with space.ts")
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "frontend")
        assert result.returncode == 0
        assert result.stdout.splitlines() == ["frontend/src/with space.ts"]

    def test_uncommitted_changes_are_included(self, repo: Path) -> None:
        # CI diffs base...HEAD, but local pre-commit use must also see
        # staged-but-uncommitted work; the contract is: committed + working tree.
        base = _base_sha(repo)
        _write(repo, "backend/src/wip.py")
        _git(repo, "add", "-A")
        result = _run(repo, "--base", base, "--kind", "python")
        assert result.returncode == 0
        assert "backend/src/wip.py" in result.stdout.splitlines()


class TestUntrackedFiles:
    """A file that was never ``git add``-ed is still a change (GOO-738).

    ``git diff <merge-base>`` skips untracked files, so a brand-new test file
    escaped the local ratchet and only failed in CI once it was committed.
    """

    def test_untracked_python_file_is_changed_and_added(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "backend/tests/test_new.py")
        changed = _run(repo, "--base", base, "--kind", "python")
        added = _run(repo, "--base", base, "--kind", "python-added")
        assert changed.returncode == 0, changed.stderr
        assert changed.stdout.splitlines() == ["backend/tests/test_new.py"]
        assert added.stdout.splitlines() == ["backend/tests/test_new.py"]

    def test_untracked_frontend_file_with_space_is_changed(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "frontend/src/with space.tsx")
        result = _run(repo, "--base", base, "--kind", "frontend")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["frontend/src/with space.tsx"]

    def test_gitignored_files_are_not_changed(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, ".gitignore", "ignored/\nfrontend/coverage/\n")
        _write(repo, "ignored/scratch.py")
        _write(repo, "frontend/coverage/prettify.js")
        result = _run(repo, "--base", base)
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload == {
            "python": [],
            "python_added": [],
            "frontend": [],
            "markdown": [],
        }

    def test_untracked_and_tracked_changes_are_merged(self, repo: Path) -> None:
        base = _base_sha(repo)
        (repo / "backend/src/existing.py").write_text("changed\n", encoding="utf-8")
        _write(repo, "backend/src/untracked.py")
        result = _run(repo, "--base", base)
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["python"] == [
            "backend/src/existing.py",
            "backend/src/untracked.py",
        ]
        assert payload["python_added"] == ["backend/src/untracked.py"]

    def test_untracked_paths_are_repo_relative_from_a_subdirectory(
        self, repo: Path
    ) -> None:
        # `git diff` prints repo-root paths from any cwd; ls-files would print
        # cwd-relative ones (and only under cwd) unless run at the top level.
        base = _base_sha(repo)
        _write(repo, "backend/src/untracked.py")
        _write(repo, "frontend/src/untracked.ts")
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--base", base],
            cwd=repo / "backend",
            env=dict(GIT_ENV),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["python"] == ["backend/src/untracked.py"]
        assert payload["frontend"] == ["frontend/src/untracked.ts"]


class TestMarkdownKind:
    """``--kind markdown`` lists changed ``.md`` files for the doc-snippet check.

    Scope filtering (which docs are checked) stays in check_doc_snippets.py,
    so every changed Markdown path is listed, wherever it lives.
    """

    def test_changed_markdown_is_listed_sorted(self, repo: Path) -> None:
        _write(repo, "docs/guides/existing.md")
        _commit_all(repo, "add doc")
        base = _base_sha(repo)
        (repo / "docs/guides/existing.md").write_text("changed\n", encoding="utf-8")
        _write(repo, "README.md")
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "markdown")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["README.md", "docs/guides/existing.md"]

    def test_rename_reports_new_markdown_path(self, repo: Path) -> None:
        _write(repo, "docs/guides/old.md", "# Title\n\nSome stable body text.\n")
        _commit_all(repo, "add doc")
        base = _base_sha(repo)
        _git(repo, "mv", "docs/guides/old.md", "docs/guides/new.md")
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "markdown")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["docs/guides/new.md"]

    def test_deleted_markdown_is_excluded(self, repo: Path) -> None:
        _write(repo, "docs/guides/gone.md")
        _commit_all(repo, "add doc")
        base = _base_sha(repo)
        (repo / "docs/guides/gone.md").unlink()
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "markdown")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == ""

    def test_python_is_not_markdown(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "backend/src/service.py")
        _write(repo, "docs/notes.md")
        _commit_all(repo)
        result = _run(repo, "--base", base, "--kind", "markdown")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["docs/notes.md"]

    def test_json_output_includes_markdown(self, repo: Path) -> None:
        base = _base_sha(repo)
        _write(repo, "backend/src/service.py")
        _write(repo, "docs/notes.md")
        result = _run(repo, "--base", base)
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["markdown"] == ["docs/notes.md"]
        assert payload["python"] == ["backend/src/service.py"]

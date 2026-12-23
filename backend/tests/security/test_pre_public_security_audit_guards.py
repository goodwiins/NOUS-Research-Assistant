import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]

# A macOS home-directory path such as /Users/<name>/. The name must start with
# a letter, digit or underscore, so a <name> placeholder or a "..." ellipsis
# in place of the name does not match. Valid as both a Python and a git grep -E
# regex.
HOME_PATH_PATTERN = r"/Users/[A-Za-z0-9_][A-Za-z0-9._-]*/"


# Reviewed project files only. Each entry must have its own .gitignore
# exception. Never allow an entire directory or user-specific settings.
SHARED_CLAUDE_FILES = {
    ".claude/commands/nous-loop.md",
    ".claude/commands/nous-verify.md",
    ".claude/settings.json",
    ".claude/agents/tenant-scope-reviewer.md",
    ".claude/agents/langgraph-invariant-reviewer.md",
    ".claude/agents/frontend-state-reviewer.md",
    ".claude/agents/mutation-verifier.md",
    ".claude/skills/api-contract-sync/SKILL.md",
    ".claude/skills/create-migration/SKILL.md",
    ".claude/skills/pre-push-gates/SKILL.md",
    ".claude/skills/agent-eval-run/SKILL.md",
}


def _read(path: str) -> str:
    return (REPO_ROOT / path).read_text(encoding="utf-8")


def test_sensitive_terraform_and_local_secret_artifacts_are_ignored() -> None:
    gitignore = _read(".gitignore")

    required_patterns = [
        "*.tfstate",
        "*.tfstate.*",
        "*.tfvars",
        "!*.tfvars.example",
        ".terraform/",
        "**/.terraform/",
        ".claude/",
        "**/.claude/",
        ".mcp.json",
        ".opencode/",
        ".serena/",
        ".goodflows/",
        ".brv/",
    ]

    missing = [pattern for pattern in required_patterns if pattern not in gitignore]
    assert missing == []


def test_sensitive_terraform_and_local_secret_artifacts_are_not_tracked() -> None:
    tracked_files = subprocess.check_output(
        ["git", "ls-files"], cwd=REPO_ROOT, text=True
    ).splitlines()

    forbidden_patterns = [
        re.compile(r"(^|/)terraform\.tfstate(\.|$)"),
        re.compile(r"(^|/)terraform\.tfvars$"),
        re.compile(r"(^|/)\.terraform/"),
        re.compile(r"(^|/)\.claude/"),
        re.compile(r"(^|/)\.mcp\.json$"),
        re.compile(r"(^|/)\.opencode/"),
        re.compile(r"(^|/)\.serena/"),
        re.compile(r"(^|/)\.goodflows/"),
        re.compile(r"(^|/)\.brv/"),
    ]

    forbidden_tracked = [
        path
        for path in tracked_files
        if path not in SHARED_CLAUDE_FILES
        and any(pattern.search(path) for pattern in forbidden_patterns)
    ]
    assert forbidden_tracked == []


def test_shared_claude_files_have_narrow_exceptions() -> None:
    rules = _read(".gitignore").splitlines()
    for path in SHARED_CLAUDE_FILES:
        assert f"!{path}" in rules

    settings = json.loads(_read(".claude/settings.json"))
    assert set(settings) == {"hooks"}
    private = {
        ".claude/settings.local.json",
        ".claude/skills/local/SKILL.md",
        "backend/.claude/settings.json",
        "backend/.claude/agents/local.md",
        *(str(Path(path).with_name("private.json")) for path in SHARED_CLAUDE_FILES),
    }
    ignored = subprocess.check_output(
        ["git", "check-ignore", "--no-index", "--stdin"],
        input="\n".join(sorted(private | SHARED_CLAUDE_FILES)) + "\n",
        cwd=REPO_ROOT,
        text=True,
    ).splitlines()
    assert set(ignored) == private


def test_static_kubernetes_secret_manifests_are_not_tracked() -> None:
    tracked_files = subprocess.check_output(
        ["git", "ls-files", "infrastructure/kubernetes"], cwd=REPO_ROOT, text=True
    ).splitlines()

    static_secret_manifests = []
    for path in tracked_files:
        candidate = REPO_ROOT / path
        if candidate.suffix not in {".yaml", ".yml"}:
            continue
        content = candidate.read_text(encoding="utf-8")
        if re.search(r"(?m)^kind:\s*Secret\s*$", content) and re.search(
            r"(?m)^data:\s*$", content
        ):
            static_secret_manifests.append(path)

    assert static_secret_manifests == []


def test_gitleaks_config_covers_pre_public_critical_secret_classes() -> None:
    config_path = REPO_ROOT / ".gitleaks.toml"
    assert config_path.exists()

    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    rule_ids = {rule["id"] for rule in config["rules"]}

    assert {
        "digitalocean-api-token",
        "digitalocean-spaces-credential",
        "avns-database-password",
        "kubernetes-admin-credential",
    }.issubset(rule_ids)


def test_pre_commit_runs_gitleaks_against_staged_changes() -> None:
    pre_commit_config = _read(".pre-commit-config.yaml")

    assert "gitleaks" in pre_commit_config
    assert "git" in pre_commit_config
    assert "--staged" in pre_commit_config
    assert ".gitleaks.toml" in pre_commit_config


def test_ci_runs_secret_scan() -> None:
    workflow_path = REPO_ROOT / ".github/workflows/secret-scan.yml"
    assert workflow_path.exists()

    workflow = workflow_path.read_text(encoding="utf-8")
    assert "gitleaks" in workflow
    assert "pull_request" in workflow
    assert ".gitleaks.toml" in workflow


def test_home_path_pattern_matches_only_real_home_paths() -> None:
    pattern = re.compile(HOME_PATH_PATTERN)

    # Built from parts so this file does not itself contain a home path.
    assert pattern.search("/Users/" + "jdoe/x")
    assert not pattern.search("/Users/<name>/x")
    assert not pattern.search("/Users/" + ".../x")


def test_tracked_files_do_not_contain_home_directory_paths() -> None:
    result = subprocess.run(
        ["git", "grep", "--no-color", "-nI", "-E", HOME_PATH_PATTERN, "--"],
        # A caller such as a Git hook can point at a different checkout or index.
        # Skip the system config: a sandbox can deny reading it, and Git then fails
        # before it searches.
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    # git grep exits 1 when nothing matches; any other code is an error.
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr)

    # Report path:line only, never the matched text: it would print the name.
    hits = [":".join(line.split(":", 2)[:2]) for line in result.stdout.splitlines()]
    if result.returncode == 0:
        raise AssertionError(f"Tracked home paths at {hits}")


if __name__ == "__main__":
    # CI Plan runs for every profile, before pytest dependencies are installed.
    test_tracked_files_do_not_contain_home_directory_paths()

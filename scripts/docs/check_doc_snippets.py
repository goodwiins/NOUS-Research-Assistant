#!/usr/bin/env python3
"""Report syntax errors in fenced code blocks of the living Markdown docs.

Most snippets in the guides and API docs call a running server, so they cannot
be executed in a check; parsing them is the one check that needs no services.
Fenced ``python`` blocks are parsed with ``ast.parse``; ``bash``/``sh``/``shell``
blocks are checked with ``bash -n``. Other languages are ignored. A block whose
info string carries the word ``notest`` (```` ```python notest ````) is skipped,
the same marker ``pytest-markdown-docs`` uses.

Report-only by default: it prints a per-file summary and the failures
(``<path>:<line>: <language>: <error>``) and exits 0. ``--strict`` exits 1 when
any block failed.

Usage::

    python3 scripts/docs/check_doc_snippets.py                 # every in-scope doc
    python3 scripts/docs/check_doc_snippets.py --strict        # exit 1 on failures
    python3 scripts/docs/check_doc_snippets.py PATH ...        # only these files

Paths are relative to the current directory (the repo root under ``make``).
Named paths outside the scope, non-``.md`` files and missing files are ignored,
so a changed-file list can be passed as is.

Stdlib only; runs anywhere Python 3.8+ does.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import warnings
from pathlib import Path

# --- Configuration ----------------------------------------------------------

# Living docs checked: single files and directories scanned recursively for
# ``*.md``. Historical records (docs/archive/, audits, fix reports) stay out.
INCLUDE_FILES = ("README.md",)
INCLUDE_DIRS = ("docs/guides", "docs/api", "docs/engineering")

PYTHON_LANGS = ("python",)
SHELL_LANGS = ("bash", "sh", "shell")

# Info-string word that skips a block (pytest-markdown-docs convention).
SKIP_MARKER = "notest"

_FENCE_OPEN_RE = re.compile(r"^(?P<indent>\s*)(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_BASH_LINE_RE = re.compile(r"\bline (\d+): ")


# --- Discovery --------------------------------------------------------------


def _in_scope(posix: str) -> bool:
    if not posix.endswith(".md"):
        return False
    if posix in INCLUDE_FILES:
        return True
    return any(posix.startswith(d.rstrip("/") + "/") for d in INCLUDE_DIRS)


def _normalise(arg: str) -> str | None:
    """Return ``arg`` as a cwd-relative POSIX path, or None when outside cwd."""
    path = Path(os.path.normpath(arg))
    if path.is_absolute():
        try:
            path = path.resolve().relative_to(Path.cwd().resolve())
        except ValueError:
            return None
    posix = path.as_posix()
    if posix.startswith("../"):
        return None
    return posix


def _all_targets() -> list[str]:
    targets = [f for f in INCLUDE_FILES if Path(f).is_file()]
    for root in INCLUDE_DIRS:
        if Path(root).is_dir():
            targets += [p.as_posix() for p in Path(root).rglob("*.md") if p.is_file()]
    return sorted(set(targets))


def _named_targets(argv: list[str]) -> list[str]:
    targets = []
    for arg in argv:
        posix = _normalise(arg)
        if posix and _in_scope(posix) and Path(posix).is_file():
            targets.append(posix)
    return sorted(set(targets))


# --- Fence parsing ----------------------------------------------------------


def iter_blocks(text: str) -> list[tuple[int, str, str]]:
    """Return ``(opener line, info string, dedented body)`` for each fenced block."""
    # Split on newlines only, so the reported line numbers match the file's.
    lines = [line.rstrip("\r") for line in text.split("\n")]
    blocks = []
    i = 0
    while i < len(lines):
        match = _FENCE_OPEN_RE.match(lines[i])
        if not match or (match["fence"][0] == "`" and "`" in match["info"]):
            i += 1
            continue
        indent = len(match["indent"])
        fence = match["fence"]
        opener = i + 1
        body = []
        i += 1
        while i < len(lines):
            stripped = lines[i].strip()
            if (
                stripped.startswith(fence)
                and set(stripped) == {fence[0]}
                and len(stripped) >= len(fence)
            ):
                break
            line = lines[i]
            lead = len(line) - len(line.lstrip())
            body.append(line[min(lead, indent) :])
            i += 1
        i += 1  # past the closing fence (or the end of the file)
        blocks.append((opener, match["info"].strip(), "\n".join(body) + "\n"))
    return blocks


# --- Checks -----------------------------------------------------------------


def _check_python(body: str) -> tuple[int, str] | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ast.parse(body)
    except SyntaxError as exc:
        return exc.lineno or 0, exc.msg
    except ValueError as exc:  # e.g. source with null bytes
        return 0, str(exc)
    return None


def _check_shell(body: str) -> tuple[int, str] | None:
    result = subprocess.run(
        ["bash", "-n"], input=body, capture_output=True, text=True, check=False
    )
    if result.returncode == 0:
        return None
    lineno = 0
    messages = []
    for raw in result.stderr.splitlines():
        line = raw.strip()
        if not line:
            continue
        found = _BASH_LINE_RE.search(line)
        if found:
            if not lineno:
                lineno = int(found.group(1))
            line = line[found.end() :]
        elif line.startswith("bash: "):
            line = line[len("bash: ") :]
        messages.append(line)
    return lineno, "; ".join(messages) or f"bash -n exited {result.returncode}"


def check_file(path: str) -> tuple[int, int, list[str]]:
    """Return ``(checked, skipped, failure lines)`` for one Markdown file."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    checked = skipped = 0
    failures = []
    for opener, info, body in iter_blocks(text):
        words = info.split()
        lang = words[0].lower() if words else ""
        if lang not in PYTHON_LANGS + SHELL_LANGS:
            continue
        if SKIP_MARKER in words:
            skipped += 1
            continue
        checked += 1
        if lang in PYTHON_LANGS:
            error = _check_python(body)
        else:
            error = _check_shell(body)
        if error:
            offset, message = error
            failures.append(f"{path}:{opener + offset}: {lang}: {message}")
    return checked, skipped, failures


# --- Entry point ------------------------------------------------------------


def main(argv: list[str]) -> int:
    strict = "--strict" in argv
    paths = [a for a in argv if a != "--strict"]
    targets = _named_targets(paths) if paths else _all_targets()

    total_checked = total_skipped = total_failed = 0
    for path in targets:
        checked, skipped, failures = check_file(path)
        total_checked += checked
        total_skipped += skipped
        total_failed += len(failures)
        if not checked and not skipped:
            continue
        print(
            f"doc-snippets: {path}: {checked} checked, {skipped} skipped, "
            f"{len(failures)} failed"
        )
        for line in failures:
            print(line)

    print(
        f"doc-snippets: {len(targets)} file(s), {total_checked} checked, "
        f"{total_skipped} skipped, {total_failed} failed"
    )
    return 1 if strict and total_failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

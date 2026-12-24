"""BC-156 — Claude context diet: memory files on demand, none lost.

Encodes the story's Gherkin against the live repo; the synthetic failure
cases live in `poc/tests/unit/test_verify_claude_context.py`.

Covers:
    - CAP-D002: CLAUDE.md loads only core memory; every other memory file
      stays reachable through the on-demand table and a path-scoped rule.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from poc.scripts import verify_claude_context as guard

REPO = Path(__file__).resolve().parents[3]
CLAUDE_MD = REPO / "CLAUDE.md"


def _tracked() -> list[str]:
    return guard.tracked_files(REPO)


def _memory_for(path: str) -> set[str]:
    """Memory files that Claude is pointed at when it opens `path`."""
    out: set[str] = set()
    for rule in guard.load_rules(REPO):
        if any(guard.glob_to_regex(g).fullmatch(path) for g in rule.paths):
            out |= rule.memory_refs
    return out


# ── Gherkin: A session starts with core context only ─────────────────────────


def test_only_core_memory_is_imported_at_launch() -> None:
    assert guard.imported_memory(CLAUDE_MD.read_text(encoding="utf-8")) == {
        "memory/code-quality.md",
        "memory/workflow.md",
    }


def test_launch_context_is_within_budget() -> None:
    assert guard.launch_bytes(REPO) <= guard.LAUNCH_BUDGET_BYTES


# ── Gherkin: Safety invariants are present without opening a file ────────────


@pytest.mark.parametrize(
    "phrase",
    ["read-only forever", "in parallel", "rollback point", "`/livez`", "`/readyz`"],
)
def test_safety_invariants_stay_in_launch_context(phrase: str) -> None:
    text = CLAUDE_MD.read_text(encoding="utf-8")
    match = re.search(r"^## Safety invariants.*?(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, "CLAUDE.md must have a `## Safety invariants` section"
    assert phrase in match.group(0)


# ── Gherkin: Opening a file points at the matching memory ────────────────────


def test_every_container_file_points_at_container_memory() -> None:
    """Derived from the tracked tree, so a new compose file or Dockerfile in an
    unexpected place fails here instead of silently missing its rule."""
    container_files = [
        f
        for f in _tracked()
        if f.startswith("poc/")
        and (
            Path(f).name.startswith("Dockerfile")
            or re.fullmatch(r".*compose.*\.ya?ml", Path(f).name)
        )
    ]
    assert "poc/scenarios/compose.yml" in container_files
    for f in container_files:
        assert {"memory/docker-standard.md", "memory/health-checks.md"} <= _memory_for(f), f


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (
            "poc/hub/hub.py",
            {
                "memory/design-decisions.md",
                "memory/health-checks.md",
                "memory/telegram-patterns.md",
            },
        ),
        ("poc/scout/scout.py", {"memory/design-decisions.md", "memory/health-checks.md"}),
        ("poc/beaconry_health/endpoints.py", {"memory/health-checks.md"}),
        ("poc/hub/urgency.py", {"memory/design-decisions.md"}),
        ("poc/hub/executor/docker_adapter.py", {"memory/design-decisions.md"}),
        (
            "poc/hub/notifiers/telegram.py",
            {"memory/design-decisions.md", "memory/telegram-patterns.md"},
        ),
    ],
)
def test_source_file_points_at_its_memory(path: str, expected: set[str]) -> None:
    assert path in _tracked(), f"{path} moved; update the rule globs and this test"
    assert _memory_for(path) == expected


# ── Gherkin: Drift is blocked ────────────────────────────────────────────────


def test_live_repo_is_clean() -> None:
    assert guard.check(REPO, _tracked()) == []


@pytest.mark.parametrize("target", ["check", "check-docs"])
def test_guard_is_wired_into_gate(target: str) -> None:
    out = subprocess.run(
        ["make", "-n", target], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout
    assert "verify_claude_context" in out

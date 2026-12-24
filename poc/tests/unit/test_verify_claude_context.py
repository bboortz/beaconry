"""BC-156 — unit tests for the Claude context guard, on synthetic repos.

Covers:
    - CAP-D002: verify-claude-context rejects orphaned memory, dead globs,
      dangling references, unscoped rules, and an oversized launch context.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from poc.scripts import verify_claude_context as guard

FILES = ["poc/hub/hub.py", "poc/hub/executor/base.py", "poc/Dockerfile"]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Minimal clean repo: one imported memory file, one on demand."""
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "MEMORY.md").write_text("index\n")
    (tmp_path / "memory" / "core.md").write_text("core\n")
    (tmp_path / "memory" / "docker.md").write_text("docker\n")
    (tmp_path / "CLAUDE.md").write_text(
        "# X\n\n@memory/core.md\n\n| Read | Before |\n|---|---|\n"
        "| `memory/docker.md` | edit a Dockerfile |\n"
    )
    _rule(tmp_path, "docker", ["poc/**/Dockerfile"], "Read `memory/docker.md`.")
    return tmp_path


def _rule(repo: Path, name: str, paths: list[str], body: str) -> None:
    rules = repo / ".claude" / "rules"
    rules.mkdir(parents=True, exist_ok=True)
    globs = "".join(f'  - "{p}"\n' for p in paths)
    (rules / f"{name}.md").write_text(f"---\npaths:\n{globs}---\n\n{body}\n")


def _only(violations: list[str], fragment: str) -> None:
    assert len(violations) == 1, violations
    assert fragment in violations[0]


def test_clean_repo_passes(repo: Path) -> None:
    assert guard.check(repo, FILES) == []


def test_orphaned_memory_file_is_flagged(repo: Path) -> None:
    (repo / "memory" / "new.md").write_text("new\n")
    violations = guard.check(repo, FILES)
    assert len(violations) == 2, violations  # neither listed nor pointed at
    assert all("memory/new.md" in v for v in violations)


def test_on_demand_file_without_rule_is_flagged(repo: Path) -> None:
    (repo / ".claude" / "rules" / "docker.md").unlink()
    _only(guard.check(repo, FILES), "no .claude/rules/")


def test_file_both_imported_and_on_demand_is_flagged(repo: Path) -> None:
    claude = repo / "CLAUDE.md"
    claude.write_text(claude.read_text() + "\n@memory/docker.md\n")
    _only(guard.check(repo, FILES), "imported and listed")


def test_dead_glob_is_flagged(repo: Path) -> None:
    _rule(repo, "docker", ["poc/**/Dockerfile", "poc/gone/**"], "Read `memory/docker.md`.")
    _only(guard.check(repo, FILES), "poc/gone/**")


def test_rule_without_paths_is_flagged(repo: Path) -> None:
    (repo / ".claude" / "rules" / "always.md").write_text("Read `memory/docker.md`.\n")
    _only(guard.check(repo, FILES), "no `paths:`")


@pytest.mark.parametrize("where", ["claude", "rule"])
def test_dangling_memory_reference_is_flagged(repo: Path, where: str) -> None:
    if where == "claude":
        claude = repo / "CLAUDE.md"
        claude.write_text(claude.read_text() + "\n@memory/typo.md\n")
    else:
        _rule(repo, "typo", ["poc/hub/**"], "Read `memory/typo.md`.")
    _only(guard.check(repo, FILES), "memory/typo.md")


def test_launch_budget_counts_imports(repo: Path) -> None:
    (repo / "memory" / "core.md").write_text("x" * (guard.LAUNCH_BUDGET_BYTES + 1))
    _only(guard.check(repo, FILES), "budget")


def test_imports_in_code_are_ignored() -> None:
    text = "Use `@memory/a.md`.\n```\n@memory/b.md\n```\n@memory/c.md\n"
    assert guard.imported_memory(text) == {"memory/c.md"}


@pytest.mark.parametrize(
    ("glob", "path", "matches"),
    [
        ("poc/**/Dockerfile", "poc/Dockerfile", True),
        ("poc/**/Dockerfile", "poc/a/b/Dockerfile", True),
        ("poc/**/Dockerfile", "poc/a/Dockerfile.old", False),
        ("poc/hub/**", "poc/hub/executor/base.py", True),
        ("poc/hub/**", "poc/hubble/x.py", False),
        ("poc/*.yml", "poc/a.yml", True),
        ("poc/*.yml", "poc/a/b.yml", False),
        ("*.md", "docs/a/b.md", True),
        ("/*.md", "docs/a.md", False),
        ("/*.md", "README.md", True),
    ],
)
def test_glob_semantics(glob: str, path: str, matches: bool) -> None:
    assert bool(guard.glob_to_regex(glob).fullmatch(path)) is matches


def test_unsupported_glob_syntax_is_flagged(repo: Path) -> None:
    _rule(repo, "docker", ["poc/**/Dockerfile", "poc/*.{yml,yaml}"], "Read `memory/docker.md`.")
    _only(guard.check(repo, FILES), "one plain glob per line")

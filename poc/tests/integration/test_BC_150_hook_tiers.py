"""BC-150 hook-commit + hook-push fleet tiers (SH-042).

Asserts beaconry's Makefile exposes the two canonical fleet-tier wrappers
introduced by shepherd SH-042:
    - `hook-commit` — commit-stage gate (~15 s budget)
    - `hook-push`   — push-stage gate (<=20 s budget)

Covers:
    - CAP-S008: Fleet-tier hook-commit + hook-push wrappers (shepherd SH-042)
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
MAKEFILE = REPO_ROOT / "Makefile"


def _phony_targets() -> set[str]:
    """Return every .PHONY target declared anywhere in the Makefile."""
    text = MAKEFILE.read_text()
    targets: set[str] = set()
    for line in text.splitlines():
        # Fold logical continuation into one line.
        if line.startswith(".PHONY:"):
            targets.update(line[len(".PHONY:") :].split())
    return targets


def _dry_run(target: str) -> str:
    result = subprocess.run(
        ["make", "-n", target],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"`make -n {target}` exited {result.returncode}:\n{result.stderr}"
    )
    return result.stdout


def test_hook_commit_declared_phony() -> None:
    assert "hook-commit" in _phony_targets(), ".PHONY: hook-commit missing from Makefile"


def test_hook_push_declared_phony() -> None:
    assert "hook-push" in _phony_targets(), ".PHONY: hook-push missing from Makefile"


def test_hook_commit_dry_run_resolves() -> None:
    out = _dry_run("hook-commit")
    # SH-065: COMMIT_STEPS = lint secret-scan-staged. `lint` runs ruff +
    # ruff format; `secret-scan-staged` runs gitleaks over the staged diff.
    assert re.search(r"ruff|black", out), f"hook-commit dry-run missing lint marker:\n{out}"
    assert "secret-scan.sh staged" in out, (
        f"hook-commit dry-run missing secret-scan-staged marker:\n{out}"
    )
    # SH-065: typecheck/tests/whole-repo verify chains are forbidden at
    # commit tier — they run at push (via check-docs) or in ci-branch.
    assert "pyright" not in out, f"hook-commit dry-run must not run pyright/type:\n{out}"


def test_hook_push_dry_run_resolves() -> None:
    out = _dry_run("hook-push")
    # SH-064/SH-065/SH-066: PUSH_STEPS = lint check-docs. The standalone
    # verify-version-bumped/verify-changelog/verify-feature-complete tokens
    # were stripped from PUSH_STEPS; verify-changelog and
    # verify-feature-complete now reach push only via the check-docs
    # wrapper (SH-066 §7 resolution — beaconry pins verify-feature-complete
    # into check-docs). verify-version-bumped stays a standalone pre-push
    # framework hook (beaconry's release gate), so it does NOT appear here.
    for marker in ("verify-changelog.sh", "verify_feature_complete"):
        assert marker in out, f"hook-push dry-run missing step marker '{marker}':\n{out}"
    assert "verify_version_bumped" not in out, (
        f"hook-push dry-run must not run verify_version_bumped (SH-064 — stripped from "
        f"PUSH_STEPS, kept only as a standalone pre-push framework hook):\n{out}"
    )


def test_check_fast_alias_target_exists() -> None:
    """check-fast is a forward-compat alias; SH-023 will later override."""
    assert "check-fast" in _phony_targets(), (
        ".PHONY: check-fast missing — required as a SH-042 alias"
    )
    text = MAKEFILE.read_text()
    assert re.search(r"^check-fast:\s", text, re.MULTILINE), (
        "check-fast: target body missing from Makefile"
    )

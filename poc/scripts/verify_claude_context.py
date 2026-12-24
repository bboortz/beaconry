"""BC-156 — Claude context guard.

`CLAUDE.md` imports only the core `memory/` files, because `@imports` load in
full at the start of every session. The rest are read on demand, via the table
in `CLAUDE.md` and the path-scoped pointers in `.claude/rules/`. Each way that
arrangement can rot is silent, so this lint makes it loud:

  1. a memory file that is neither imported nor on demand (table + rule)
  2. a memory file that is both imported and listed as on demand
  3. a `memory/*.md` reference that points at no file
  4. a rule without `paths:` (it would load at launch)
  5. a `paths:` glob that matches no tracked file
  6. CLAUDE.md + imports growing past LAUNCH_BUDGET_BYTES

Hooked into `make check` and `make check-docs`. Exits 0 clean, 1 on violations.
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# About 20 KB at BC-156, down from about 40 KB. Prefer moving content to an
# on-demand file over raising this.
LAUNCH_BUDGET_BYTES = 24_000

# The human-facing index of memory/; not itself context to load.
_INDEX = "memory/MEMORY.md"

_FENCE_RE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
_CODE_SPAN_RE = re.compile(r"`[^`\n]*`")
_IMPORT_RE = re.compile(r"(?<!\S)@(memory/[\w-]+\.md)")
_TABLE_ROW_RE = re.compile(r"^\|\s*`(memory/[\w-]+\.md)`\s*\|", re.MULTILINE)
_MEMORY_REF_RE = re.compile(r"memory/[\w-]+\.md")
_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)^---\n", re.MULTILINE | re.DOTALL)
_PATH_ITEM_RE = re.compile(r"""^\s*-\s*["']?(.+?)["']?\s*$""", re.MULTILINE)


@dataclass(frozen=True)
class Rule:
    name: str
    paths: list[str]
    memory_refs: set[str]


def tracked_files(repo: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=repo, capture_output=True, text=True, check=True
    )
    return [f for f in result.stdout.split("\0") if f]


def imported_memory(claude_md: str) -> set[str]:
    """Memory files loaded at launch. Claude Code ignores imports inside code."""
    return set(_IMPORT_RE.findall(_CODE_SPAN_RE.sub("", _FENCE_RE.sub("", claude_md))))


def launch_bytes(repo: Path) -> int:
    claude = repo / "CLAUDE.md"
    imports = (repo / ref for ref in imported_memory(claude.read_text(encoding="utf-8")))
    return sum(p.stat().st_size for p in (claude, *imports) if p.is_file())


def load_rules(repo: Path) -> list[Rule]:
    rules: list[Rule] = []
    for path in sorted((repo / ".claude" / "rules").rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        front = _FRONTMATTER_RE.match(text)
        _, has_paths, items = (front.group(1) if front else "").partition("paths:\n")
        rules.append(
            Rule(
                name=path.relative_to(repo).as_posix(),
                paths=_PATH_ITEM_RE.findall(items) if has_paths else [],
                memory_refs=set(_MEMORY_REF_RE.findall(text)),
            )
        )
    return rules


def glob_to_regex(glob: str) -> re.Pattern[str]:
    """Translate the plain-glob subset of Claude Code's `paths:` syntax.

    A glob without `/` matches at any depth; a leading `/` anchors it.
    Hand-rolled because `glob.translate` needs Python 3.13 and CI runs 3.12.
    """
    if "/" not in glob:
        glob = f"**/{glob}"
    tokens = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    parts = re.split(r"(\*\*/|\*\*|\*|\?)", glob.removeprefix("/"))
    return re.compile("".join(tokens.get(p, re.escape(p)) for p in parts))


def _check_rule(rule: Rule, files: list[str]) -> list[str]:
    if not rule.paths:
        return [f"{rule.name}: no `paths:` list, so it would load at launch. Add one."]
    out: list[str] = []
    for glob in rule.paths:
        if re.search(r"[{}\[\]]", glob):
            out.append(f"{rule.name}: `{glob}` uses braces/brackets; write one plain glob per line")
        elif not any(glob_to_regex(glob).fullmatch(f) for f in files):
            out.append(f"{rule.name}: `{glob}` matches no tracked file; fix or remove it")
    return out


def check(repo: Path, files: list[str]) -> list[str]:
    """Return violation strings. Empty list = clean."""
    claude_md = (repo / "CLAUDE.md").read_text(encoding="utf-8")
    imported = imported_memory(claude_md)
    listed = set(_TABLE_ROW_RE.findall(claude_md))
    rules = load_rules(repo)
    pointed = {ref for rule in rules for ref in rule.memory_refs}
    existing = {f"memory/{p.name}" for p in (repo / "memory").glob("*.md")}

    violations: list[str] = []
    for rule in rules:
        violations += _check_rule(rule, files)
        violations += [
            f"{rule.name}: {ref} does not exist" for ref in sorted(rule.memory_refs - existing)
        ]
    violations += [
        f"CLAUDE.md: {ref} does not exist" for ref in sorted((imported | listed) - existing)
    ]
    violations += [
        f"CLAUDE.md: {ref} is both imported and listed as on demand; keep one"
        for ref in sorted(imported & listed)
    ]
    for ref in sorted(existing - imported - {_INDEX}):
        if ref not in listed:
            violations.append(f"{ref}: not imported and not in CLAUDE.md's `Read on demand` table")
        if ref not in pointed:
            violations.append(f"{ref}: on demand, but no .claude/rules/ file points to it")

    size = launch_bytes(repo)
    if size > LAUNCH_BUDGET_BYTES:
        violations.append(
            f"CLAUDE.md + imports: {size} bytes exceeds the {LAUNCH_BUDGET_BYTES}-byte launch "
            "budget; move content to an on-demand memory file"
        )
    return violations


def main() -> int:  # pragma: no cover - entry-point wrapper exercised via make check, not pytest
    violations = check(REPO_ROOT, tracked_files(REPO_ROOT))
    if violations:
        print("verify-claude-context: found violations:", file=sys.stderr)
        for v in violations:
            print(f"  {v}", file=sys.stderr)
        return 1
    print(
        f"✓ verify-claude-context: {launch_bytes(REPO_ROOT)} of {LAUNCH_BUDGET_BYTES} bytes "
        "at launch; every other memory file is reachable"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

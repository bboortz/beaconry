# BC-156 — Claude context diet

*Branch: `docs/claude-context-diet`*
*Start date: 2026-12-24*
*Story: `docs/stories/BC-156-claude-context-diet.md`*

---

## Situation

`CLAUDE.md` imported six `memory/` files with `@`. Imports load in full at
launch, so every session started with about 40 KB of project context. The first
version of PR #139 moved four of them behind a table and three path-scoped
rules. Review of that version found the gaps below.

---

## Problems to solve

- `poc/scenarios/compose.yml` matched no rule, although it is a compose file.
- Opening `hub.py` always demanded the Telegram patterns, and never mentioned
  tiers or health endpoints, which also live there.
- `scout.py` had no rule, although "read-only forever" is a locked decision.
- Safety invariants (canary ring, rollback point, scout read-only, `/livez`)
  had left launch context, so a planning session would not see them.
- Nothing detected a dead glob, an unreachable memory file, or a new import
  that undoes the saving. All three fail silently.

---

## Goals

1. Only core memory loads at launch, within a fixed budget.
2. Safety invariants are stated in `CLAUDE.md` itself.
3. Every governed file points at its memory, and only at what is relevant.
4. Drift fails `make check` and `make check-docs`.

---

## Scope

- `CLAUDE.md`
- `.claude/rules/{containers,design,health,hub,scout,telegram}.md`
- `poc/scripts/verify_claude_context.py` (new)
- `poc/tests/integration/test_BC_156_claude_context_diet.py` (new)
- `poc/tests/unit/test_verify_claude_context.py` (new)
- `Makefile` (target, help line, `check`, `check-docs`)
- `memory/workflow.md` (gate table row), `memory/MEMORY.md` (missing health-checks entry)
- `docs/specs/CAPABILITIES.md` (CAP-D002), `docs/stories/INDEX.md`, story and plan
- `CHANGELOG.md`, `VERSION`, `poc/VERSION`

---

## Non-goals

- Trimming the memory files. `workflow.md` is the next candidate, at about 11 KB.
- Untracking `.claude/scheduled_tasks.lock`. It is unrelated to this change.

---

## Design decisions

- **Pointers, not copies.** Rules name the memory file instead of holding its
  content, so there is one source and `verify-memory-drift` still covers it.
  Rejected: moving the memory content into `.claude/rules/`.
- **Four invariants are repeated in `CLAUDE.md`.** This duplicates a few lines
  on purpose: breaking one of them costs more than the bytes.
- **`hub.py` and `scout.py` get a menu.** Loading three files for every `hub.py`
  edit would cancel most of the saving in the most edited file.
- **A verifier, not only a test.** `check-docs` runs on every push, while pytest
  does not run in the push hook.
- **Budget of 24,000 bytes.** Current size is 19,720 bytes, which leaves room for
  small edits but not for re-importing the largest on-demand file.
- **Plain globs only.** Claude Code also accepts braces and brackets. The lint
  rejects them so that its own matcher stays small.

---

## Breaking changes

### 1. API / return shape

None. No runtime code changes; `make check` and `make check-docs` gain a step.

### 2. Data model (schema + legacy rows)

None. No persisted data is touched.

### 3. Behavioral semantics

Claude sessions no longer hold the four on-demand files from the start. A
session that edits through shell commands such as `sed -i` does not trigger
path-scoped rules, so the table and the inline invariants are the fallback.
Opt-out: restore the `@memory/…` lines, remove the table rows and raise the budget.

---

## Merge plan

1. All work on `docs/claude-context-diet`
2. `make check` must pass on branch tip
3. PR #139 to `dev`; user runs `/ultrareview`, Claude runs `/code-review`
4. Merge strategy: repo default
5. After the live check below: story status → `shipped`, update `docs/stories/INDEX.md`

---

## Rollout plan

None for operators. Sessions that are already running keep their old context
until they are restarted.

---

## Shipping evidence

| Scenario / goal | Evidence type | Pointer | Status |
|---|---|---|---|
| A session starts with core context only | integration | `test_BC_156_claude_context_diet.py::test_only_core_memory_is_imported_at_launch`, `test_BC_156_claude_context_diet.py::test_launch_context_is_within_budget` | ✓ |
| Safety invariants are present without opening a file | integration | `test_BC_156_claude_context_diet.py::test_safety_invariants_stay_in_launch_context[read-only forever]` | ✓ |
| Opening a file points at the matching memory (globs) | integration | `test_BC_156_claude_context_diet.py::test_every_container_file_points_at_container_memory`, `test_BC_156_claude_context_diet.py::test_source_file_points_at_its_memory[poc/hub/hub.py-expected0]` | ✓ |
| Opening a file points at the matching memory (live session) | live | Verified 2026-12-24 on `dev` at `45b4a1c` with an `InstructionsLoaded` hook: only `CLAUDE.md`, `workflow.md` and `code-quality.md` loaded from the repo at launch, and all six rules loaded on `path_glob_match` | ✓ |
| Drift is blocked | unit + integration | `test_verify_claude_context.py::test_orphaned_memory_file_is_flagged`, `test_verify_claude_context.py::test_dead_glob_is_flagged`, `test_BC_156_claude_context_diet.py::test_guard_is_wired_into_gate[check-docs]` | ✓ |
| Self-consistency: the repo passes its own new gate | integration | `test_BC_156_claude_context_diet.py::test_live_repo_is_clean` | ✓ |
| Memory drift pattern added if this story deprecates documented behavior | N/A | N/A — no documented behavior deprecated | ✓ |

Legend: ✓ covered · ⚠️ partial (notes required) · ❌ open (blocks shipping).

---

## Testing strategy

The integration test encodes the Gherkin against the live repo. Container files
are derived from the tracked tree, so a new compose file without a rule fails.
The unit tests run the guard on synthetic repos, one violation each.

---

## Testing commands

```bash
make verify-claude-context
.venv/bin/pytest poc/tests/unit/test_verify_claude_context.py \
  poc/tests/integration/test_BC_156_claude_context_diet.py -n0 --no-cov
make check
```

Expected output:

```
✓ verify-claude-context: 19720 of 24000 bytes at launch; every other memory file is reachable
38 passed
✓ Fast tier (make check) passed
```

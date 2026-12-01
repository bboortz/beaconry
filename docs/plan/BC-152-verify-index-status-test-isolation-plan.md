# BC-152 — Isolate verify-index-status drift test from the live INDEX.md

*Branch: `fix/BC-152-verify-index-status-test-isolation`*
*Start date: 2026-12-01*
*Story: `docs/stories/BC-152-verify-index-status.md`*

---

## Situation

`test_BC_152_verify_index_status.py::test_live_drift_detection` patched the
live, git-tracked `docs/stories/INDEX.md` in place (flipping BC-000's status
column to `draft`), ran the script, then restored the file in a `finally`.
The module relied on `pytest.mark.xdist_group` to pin it to the same worker as
the clean-tree reader. But the mutation is a global file change visible to
every concurrent process: another pytest-xdist worker, or the nightly's
parallel `make check-docs` live-script step, can read `INDEX.md` inside the
patch window and see BC-000 as `draft`. That produced a spurious `ci-nightly`
failure in `test_live_pass_on_clean_tree`
(run 46563293211, dev @ 98a995b).

---

## Problems to solve

- A test mutates shared, tracked, global state and depends on timing/grouping
  for correctness — a latent flake for any concurrent reader.
- `ci-nightly` fails intermittently with
  `BC-000: INDEX row status='draft' but frontmatter says 'shipped'` while the
  same SHA passes the script locally.

## Goals

1. The drift test verifies drift detection without ever touching the live tree.
2. `ci-nightly` no longer flakes on this class; the live file stays clean under
   parallel execution.

## Scope

- `poc/tests/integration/test_BC_152_verify_index_status.py` — drift test runs
  against an isolated tmp-dir copy; module comment updated.
- `CHANGELOG.md`, `VERSION`, `poc/VERSION` — patch bump 0.22.38 → 0.22.39.

## Non-goals

- No change to `scripts/verify-index-status.sh` (fleet invariant: byte-identical
  to shepherd's reference). This is a test-only fix.
- No change to the xdist/dist configuration.

## Design decisions

- Build a faithful sandbox under pytest's `tmp_path`: copy the script into
  `tmp/scripts/` and the whole `docs/stories` tree into `tmp/docs/stories/`,
  then run the sandbox script with `cwd=tmp`. The script resolves its root as
  `<dir>/..` and reads only `<root>/docs/stories`, so the copy fully reproduces
  a real run with zero shared state.
- Rejected: keeping the live mutation but forcing `--dist loadgroup` ordering —
  grouping makes correctness depend on scheduler behavior and still leaves the
  global mutation visible to other concurrent readers (e.g. a parallel
  `make check-docs`). Isolation removes the hazard entirely.

## Breaking changes

### 1. API / return shape
None — test-only change; no runtime/app interface touched.

### 2. Data model (schema + legacy rows)
None — no schema, no columns, no data. The test no longer writes to any tracked
file.

### 3. Behavioral semantics
None for operators. The script's behavior is unchanged; only the test harness's
isolation changed. The clean-tree reader test is unchanged (still read-only).

## Merge plan

1. All work on `fix/BC-152-verify-index-status-test-isolation`.
2. `make check` passes on branch tip.
3. PR to `dev`; merge after `ci-branch` green (operator STOP gate).
4. Merge strategy: merge-commit (repo default via PR).
5. Post-merge: promote dev→main via `ci-release` (operator STOP gate).

## Rollout plan

None — change is test-only and additive to test isolation.

## Shipping evidence

| Scenario / goal | Evidence type | Pointer | Status |
|---|---|---|---|
| Drift is detected without mutating the live tree | integration | `test_BC_152_verify_index_status.py::test_live_drift_detection` (sandbox copy; asserts rc=1 + BC-000 mismatch message) | ✓ |
| Live file never mutated under parallel runs | manual | `-n4 --dist load` ×10 green + `git status` clean after; concurrent-reader harness saw drift pre-fix, none post-fix | ✓ verified 2026-12-01 |
| Memory drift pattern added if this story deprecates documented behavior | N/A | N/A — no documented behavior deprecated | ✓ |

Legend: ✓ covered · ⚠️ partial (notes required) · ❌ open (blocks shipping).

## Testing strategy

The integration test `test_live_drift_detection` encodes the drift Gherkin
against an isolated sandbox. `test_live_pass_on_clean_tree` covers the clean
case against the real tree (read-only).

## Testing commands

```bash
make check
pytest poc/tests/integration/test_BC_152_verify_index_status.py -v
# race-mode regression check (grouping disabled):
for i in $(seq 1 10); do pytest poc/tests/integration/test_BC_152_verify_index_status.py \
  -n 4 --dist load -o addopts="" -q || break; done
git status --porcelain docs/stories/   # must be empty
```

Expected output:

```
8 passed
(clean working tree — docs/stories/INDEX.md untouched)
```

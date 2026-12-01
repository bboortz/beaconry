# BC-155 — Standardize verify-changelog onto the fleet canonical script

*Branch: `feat/BC-155-verify-changelog`*
*Start date: 2026-12-01*
*Story: `docs/stories/BC-155-verify-changelog-standardize.md`*

---

## Situation

beaconry implements `verify-changelog` as a bespoke python module
(`poc/scripts/verify_changelog.py`, BC-069), invoked via `make
verify-changelog` → `python -m poc.scripts.verify_changelog`, wired into
`check` and `check-docs`/`PUSH_STEPS`. It only accepts a stamped `##
[v<VERSION>]` CHANGELOG heading. Shepherd's fleet SH-063 story landed a
canonical `scripts/verify-changelog.sh` (semantics A: stamped heading OR
non-empty `## [Unreleased]` section; bypass `SKIP_CHANGELOG=1`) meant to
replace every repo's bespoke implementation with one shared script.

---

## Problems to solve

- Two divergent implementations of the same gate (python module vs shell
  script) with different acceptance semantics (strict stamped-only vs the
  fleet superset).
- BC-069's acceptance test imports the python module directly, so it can't
  be deleted without breaking `verify-traceability`'s file-exists check.

---

## Goals

1. `scripts/verify-changelog.sh` is a verbatim copy of shepherd's canonical
   script and is what `make verify-changelog` runs.
2. The old python module is fully retired (file removed, zero remaining
   references other than this story/CHANGELOG/test naming).
3. BC-069's acceptance test is rewritten to exercise the shell script via
   subprocess, covering: stamped heading pass, non-empty `[Unreleased]`
   pass (NEW), empty/absent entry fail, missing CHANGELOG fail,
   `SKIP_CHANGELOG=1` bypass pass.
4. `make check` is green with VERSION/poc/VERSION bumped and a stamped
   CHANGELOG entry for the new version.

---

## Scope

- `scripts/verify-changelog.sh` (new, copied verbatim from
  `~/git/shepherd/scripts/verify-changelog.sh`)
- `Makefile` (`verify-changelog` target recipe + help text)
- `poc/scripts/verify_changelog.py` (deleted)
- `poc/tests/integration/test_BC_069_release_toolchain.py` (CAP-T149 block
  rewritten to subprocess the shell script)
- `docs/specs/CAPABILITIES.md` (CAP-T149 description pointer updated)
- `VERSION`, `poc/VERSION` (0.22.39 → 0.22.40)
- `CHANGELOG.md` (new `## [v0.22.40]` entry)
- `docs/stories/BC-155-verify-changelog-standardize.md`,
  `docs/plan/BC-155-verify-changelog-plan.md`, `docs/stories/INDEX.md` (new)

---

## Non-goals

- No change to `verify-version-bumped` / `verify-version-sync` gate logic
  themselves — only the VERSION values they check move.
- No change to any other `verify-*` gate.
- No merge to `dev`, no promotion to `main` — PR only.

---

## Design decisions

- Copy the shepherd script byte-for-byte rather than re-implementing it, so
  beaconry runs the exact same fleet implementation (single source of
  truth, per the shepherd-fleet rollout convention).
- Keep the existing test file path and its `Covers: CAP-T149` block intact
  (only the gate-specific test bodies change) so
  `verify-traceability`'s bidirectional CAP↔test mapping needs no edits.

---

## Breaking changes

### 1. API / return shape

None — `make verify-changelog` keeps the same target name/exit-code
contract (0 pass / 1 fail); only the implementation underneath changes.

### 2. Data model (schema + legacy rows)

N/A — no persisted data model touched.

### 3. Behavioral semantics

Yes, one behavioral widening: the canonical script additionally accepts a
non-empty `## [Unreleased]` section as satisfying the gate (semantics A),
where the old module required a stamped `## [v<VERSION>]` heading only.
beaconry itself stamps per-version (camp: stamp-per-version), so in
practice every release still carries a stamped heading and this widening is
inert for beaconry's own CHANGELOG discipline — it only matters for anyone
relying on the module's stricter rejection, which no current gate/test did
outside the rewritten acceptance test itself. No config knob added; bypass
remains `SKIP_CHANGELOG=1` (renamed from `BEACONRY_SKIP_CHANGELOG=1`, the
fleet-canonical env name).

---

## Merge plan

1. All work on `feat/BC-155-verify-changelog`
2. `make check` must pass on branch tip
3. PR to `dev`; no merge performed by this task
4. Merge strategy: squash (operator decision at review time)
5. Post-merge: story status already `shipped`; INDEX.md already updated

---

## Rollout plan

None — change is additive/internal tooling only; no operator migration.

---

## Shipping evidence

| Scenario / goal | Evidence type | Pointer | Status |
|---|---|---|---|
| `scripts/verify-changelog.sh` is the canonical SH-063 script and backs `make verify-changelog` | manual | `make verify-changelog` runs `sh scripts/verify-changelog.sh`; `diff scripts/verify-changelog.sh ~/git/shepherd/scripts/verify-changelog.sh` empty | ✓ |
| python module fully retired | manual | `poc/scripts/verify_changelog.py` deleted; `grep -rn verify_changelog .` has no remaining `import`/invocation references | ✓ |
| Stamped heading passes | unit | `test_verify_changelog_passes_on_stamped_heading` | ✓ |
| Non-empty `[Unreleased]` passes (new) | unit | `test_verify_changelog_passes_on_nonempty_unreleased` | ✓ |
| Empty/absent entry fails | unit | `test_verify_changelog_fails_on_missing_entry`, `test_verify_changelog_fails_on_empty_unreleased` | ✓ |
| Missing CHANGELOG fails | unit | `test_verify_changelog_fails_on_missing_file` | ✓ |
| `SKIP_CHANGELOG=1` bypass | unit | `test_verify_changelog_bypass_env` | ✓ |
| Memory drift pattern added if this story deprecates documented behavior | N/A | N/A — no documented behavior deprecated, only its implementation | ✓ |

---

## Testing strategy

`poc/tests/integration/test_BC_069_release_toolchain.py`'s CAP-T149 block
runs `scripts/verify-changelog.sh` as a subprocess against tmp-dir
fixtures, asserting exit code + stderr/stdout content for each scenario.

---

## Testing commands

```bash
make check
sh scripts/verify-changelog.sh   # exercised directly against the repo root
pytest poc/tests/integration/test_BC_069_release_toolchain.py -v
```

Expected output:

```
verify-changelog: ok (stamped heading for 0.22.40)
...
7 passed (verify-changelog gate tests)
```

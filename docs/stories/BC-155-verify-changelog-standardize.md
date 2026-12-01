---
id: BC-155
title: Standardize verify-changelog onto the fleet-canonical shell script
status: shipped
created: 2026-12-01
branch: feat/BC-155-verify-changelog
plan: docs/plan/BC-155-verify-changelog-plan.md
---

# BC-155: Standardize verify-changelog onto the fleet canonical script

Shepherd fleet story SH-063 landed a canonical `verify-changelog` contract
(`~/git/shepherd/scripts/verify-changelog.sh`, semantics A: PASS when the
current VERSION is documented via a stamped `## [v<VERSION>]` heading OR a
non-empty `## [Unreleased]` section; bypass `SKIP_CHANGELOG=1`). beaconry was
the pilot for BC-069's bespoke `poc/scripts/verify_changelog.py` module,
predating the fleet standard and only accepting the stamped-heading form.

## Shipped

- Copied the canonical script verbatim to `scripts/verify-changelog.sh`.
- Repointed the `make verify-changelog` target to run it (`@sh
  scripts/verify-changelog.sh`), still wired into `check` and
  `PUSH_STEPS`/`hook-push` exactly as before.
- Retired `poc/scripts/verify_changelog.py`; no remaining references outside
  this story/CHANGELOG/test naming.
- Rewrote the BC-069 acceptance coverage (`test_BC_069_release_toolchain.py`,
  CAP-T149 block) to exercise the shell script as a subprocess: stamped
  heading passes, non-empty `## [Unreleased]` now ALSO passes (new behaviour
  vs the old module, which only accepted a stamped heading), empty/absent
  entry fails, missing CHANGELOG fails, `SKIP_CHANGELOG=1` bypass passes.
  `Covers:`/`CAP-T149` header preserved so traceability still resolves to the
  same file/CAP pair.
- Bumped `VERSION` + `poc/VERSION` 0.22.39 → 0.22.40 (`verify-version-bumped`
  forces a bump on every push) and added the stamped `## [v0.22.40]`
  CHANGELOG entry documenting the standardization.

## Version

0.22.39 → 0.22.40 (patch — tooling only, no runtime behaviour change).

# Beaconry — Claude Instructions

Beaconry is a CVE scanning + auto-remediation tool for self-hosted operators.
Goal: compress "CVE published → infrastructure patched and verified" from days to minutes.

Full design: `docs/specs/DESIGN.md`

@memory/code-quality.md
@memory/workflow.md

## Read on demand

The files below are **not** loaded at launch (`@imports` are, and cost context in every
session). Read the matching one first; `.claude/rules/` repeats the pointer when you open
a matching path. A new `memory/` file needs a row here and a rule (`make verify-claude-context`).

| Read | Before you |
|---|---|
| `memory/design-decisions.md` | change urgency tiers, auto-fix trust, canary ring or product scope |
| `memory/docker-standard.md` | edit a Dockerfile or compose file |
| `memory/health-checks.md` | add a container or touch a health endpoint |
| `memory/telegram-patterns.md` | edit the bot, its notifications or callbacks |

## Safety invariants

These hold for every plan and edit, whether or not you have read the file behind them.

- Scout is read-only forever. Only the hub's executor adapters run fixes.
- Never fix hosts in parallel. Canary ring: workstation → staging → production.
- No auto-fix without a rollback point taken first and a passing health check after.
- `/livez` checks no dependencies (restart loops). Compose healthchecks probe `/readyz`.

---

## Repository layout

```
Makefile           — local gates: make lint / test / type / check / smoke
pyproject.toml     — ruff + pyright + pytest config
.pre-commit-config.yaml — ruff + pyright on commit, pytest on push
poc/               — Docker Compose POC: hub + scout containers
  scout/           — inventory collector (syft, read-only, no execution)
  hub/             — CVE matcher (grype) + Telegram bot + executor plugins
  hub/executor/    — pluggable remediation adapters (docker, manual, ...)
  tests/           — pytest pyramid (unit, integration, e2e, fixtures)
docs/              — three-folder layout (BC-147): one class per subdirectory
  specs/           — specifications (DESIGN, CAPABILITIES, LIFECYCLE, METRICS, VARIABLES, INSTALL) + _template + INDEX
  stories/         — operator-scenario stories (BC-NNN-<slug>.md) + INDEX + _template + _8-questions
  plan/            — per-feature plan docs (BC-NNN-<slug>-plan.md) + _template
  operations/      — runbooks (step-by-step playbooks, distinct from specs)
memory/            — persistent context for Claude sessions
.claude/rules/     — path-scoped pointers into memory/ (BC-156)
```

---

## Core pipeline

```
scout  →  syft SBOM  →  hub  →  grype match  →  exposure score
                                     ↓
                             Telegram notify (CVE ID + severity + host + fix cmd + exploit context)
                                     ↓
                         [Fix now] callback  →  executor adapter  →  verify (re-scan)
```

---

## Key tools

| Tool | Role |
|------|------|
| syft | SBOM generation — container images, pacman DB, pip packages |
| grype | CVE matching — consumes syft SBOM, outputs structured findings |
| python-telegram-bot ≥ 20 | Async Telegram bot + inline keyboard callbacks |
| FastAPI + uvicorn | Hub HTTP server (receives SBOMs from scout) |

---

## Urgency tiers (always apply when scoring findings)

```
Tier 0 — CISA KEV: 15-min target, auto-fix if safe class
Tier 1 — CVSS ≥ 9.0 + internet-facing: 15-min target
Tier 2 — CVSS 7–8 or LAN-only: 1h target
Tier 3 — CVSS < 7: 24h batch
```

---

## Development process (DD-TGD)

Design-Driven, Test-Guarded Development. Per feature:

0. **Consult `docs/plan/IDEAS.md`** — backlog of ideas we've already discussed. New ideas go in there immediately so threads don't get lost.
1. Operator scenario → `docs/stories/BC-NNN-<slug>.md` (9 canonical clarification questions, Gherkin acceptance). Question 9 names the capabilities the story delivers.
2. Branch `feat/BC-NNN-<slug>` + plan doc `docs/plan/BC-NNN-<slug>-plan.md`
3. Red integration test under `poc/tests/integration/` encoding the Gherkin (top docstring includes a `Covers:` block)
4. Implementation to turn test green
5. Refactor + unit tests for non-trivial helpers (every test file needs a `Covers:` block)
5a. **Register capabilities** — add or extend entries in `docs/specs/CAPABILITIES.md`; ensure bidirectional links. `make verify-traceability` must pass.
6. **Fast tier** `make check` passes (lint, type, test, coverage ≥ 60%, verify-traceability, smoke). Before pushing or opening a PR, run **full tier** `make check-full` (adds opt-in `compose` + `real_tools` markers).
6a. **Pre-ship audit** — fill the "Shipping evidence" table in the plan doc with a pointer for every Gherkin scenario + plan goal. Three lenses: **Gherkin coverage** (every Scenario has a pointer), **data-model symmetry** (every write has a mirror read, and vice versa), **self-consistency** (if the story introduces a convention — new template field, new CAP, new rule — the story's own artifacts apply it). Any row left at ⚠️ or ❌ blocks shipping; cycle back to step 5.
7. `docs/specs/DESIGN.md` updated only if architecture changed
8. PR to `dev` → user runs `/ultrareview` → Claude runs `/code-review` → user merges

Exceptions (no story required): `fix/*` (with repro), `refactor/*` (no behavior change), `chore/*` (tooling/deps).

## Container cleanup after testing

BC-080: `make test-e2e`, `make test-scenarios`, and `make check-full` auto-invoke `make cleanup` on exit. After any ad-hoc `docker compose up` run manually, finish with `make cleanup` to remove leaked test images (otherwise scout rescans them → false-positive Telegram alerts for `redis:6.2.0`, `nginx:1.24`, `beaconry-hub:ci-test`, etc.). Allowlist of removable vs. preserved images lives in `poc/scripts/cleanup.py`.

Never run `docker image prune -a` — it also removes images from stopped operator containers (ham-remote, trading-bot, …) that are not supposed to be running.

## Git workflow

- All work branches off `dev`. Branches: `feat/BC-NNN-<slug>`, `fix/<slug>`, `docs/<slug>`, `refactor/<slug>`, `chore/<slug>`
- `main` is CI-promoted only — never pushed to directly; on green `dev` merge CI fast-forwards `main`
- Every `feat/*` and `fix/*` needs `docs/plan/<slug>-plan.md` (template: `docs/plan/_template.md`)
- Commit format: `<type>(<scope>): <description>` — see `memory/code-quality.md`

See `memory/workflow.md` for full gate matrix, testing strategy, and tooling details.

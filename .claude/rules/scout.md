---
paths:
  - "poc/scout/*.py"
---

Scout is read-only forever: it collects and posts SBOMs, and never executes fixes. Before editing, read only what your change touches:

- scope, inventory cadence, coverage: `memory/design-decisions.md`
- health endpoints: `memory/health-checks.md`

---
paths:
  - "poc/hub/hub.py"
---

`hub.py` spans several areas. Before editing, read only what your change touches:

- urgency tiers, auto-fix, rollback, finding lifecycle: `memory/design-decisions.md`
- bot, notifications, callbacks: `memory/telegram-patterns.md`
- `/livez`, `/readyz`, `/startupz`, `/healthz`: `memory/health-checks.md`

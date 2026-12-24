---
id: BC-156
title: Claude context diet — core memory at launch, the rest on demand
status: in-progress
created: 2026-12-24
branch: docs/claude-context-diet
plan: docs/plan/BC-156-claude-context-diet-plan.md
---

# BC-156: Claude context diet — core memory at launch, the rest on demand

## Narrative

The maintainer opens a Claude Code session to fix a typo in a story. Before the
first prompt, the session has already loaded Dockerfile templates, Telegram
snippets and the health-check convention: about 40 KB of project context, none
of it relevant. With this story the session starts with about 20 KB. When the
maintainer later asks for a compose change, Claude opens the file and is
pointed at the container standard at that moment. Urgency: N/A (tooling).

## Trigger

- A Claude Code session starts in this repo.
- Claude opens a file that one of the on-demand memory files governs.
- Someone adds a memory file, moves source files, or adds an import.

## Expected outcome

- Launch context holds `CLAUDE.md`, `code-quality.md` and `workflow.md` only.
- The safety invariants are visible in every session, including planning
  sessions that open no source file.
- Opening a governed file names the memory file to read. For files that span
  several areas (`hub.py`, `scout.py`), Claude reads only the relevant one.
- An unreachable memory file or a dead rule fails the push, not a later session.

## Out of scope

- Rewriting or trimming the content of the memory files.
- Splitting `memory/workflow.md`, now the largest file loaded at launch.
- User-level configuration (`~/.claude/`).
- Forcing Claude to follow a pointer. Rules are guidance, not enforcement.

## Acceptance criteria (Gherkin)

```gherkin
Feature: Claude context diet

  Scenario: A session starts with core context only
    Given the repo at HEAD
    When a Claude Code session starts
    Then only code-quality.md and workflow.md are imported from memory/
    And the launch context is within the 24,000-byte budget

  Scenario: Safety invariants are present without opening a file
    Given a session that has opened no source file
    When Claude plans a change
    Then CLAUDE.md itself states the scout, canary, rollback and health-probe invariants

  Scenario: Opening a file points at the matching memory
    Given a tracked Dockerfile, compose file, hub, scout, notifier or health module
    When Claude opens it
    Then a path-scoped rule names every memory file that governs it

  Scenario: Drift is blocked
    Given a memory file with no table row or rule, or a rule glob that matches nothing
    When make check-docs runs
    Then it fails and names the file or glob
```

## Capabilities delivered

- **CAP-D002: Claude context — core memory at launch, the rest on demand** (type: technical, status: active)

## Open questions

None. The nine clarification answers were derived from PR #139 rather than an
interview; the maintainer confirms them by reviewing this story.

## Links

- Related stories: BC-015 (memory drift guard), BC-147 (docs layout), BC-151 (check-docs)
- PR: #139
- How Claude Code loads memory: https://code.claude.com/docs/en/memory

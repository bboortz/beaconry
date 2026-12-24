# fix/init-db-concurrent-migration — make the schema migration atomic

*Branch: `fix/init-db-concurrent-migration`*
*Start date: 2026-12-24*

---

## Situation

Three BC-001 tests failed in one local `make check` run while preparing PR #139:

```
sqlite3.OperationalError: duplicate column name: last_offline_alert_ts
```

Repro on `dev`: four processes calling `hub.init_db()` on one fresh database hit
the error in 5 of 8 rounds.

## Problems to solve

- `init_db()` reads the column list, then adds missing columns, without a lock.
  Two starters can both see a column missing and both add it.
- DDL statements committed one by one, so an interrupted upgrade left a partial schema.
- `conftest.py` set `DATA_DIR` in the pytest controller. All xdist workers
  inherited it and shared one database, which exposed the race.
- The BC-001 tests used whatever database `hub` last pointed at. After the
  BC-062 tests in the same worker, that was a version-99 one: `SchemaTooNew`.

## Goals

1. Concurrent `init_db()` calls all succeed.
2. An interrupted migration leaves the database as it was.
3. Each xdist worker has its own data directory, and BC-001 tests their own database.

## Scope

- `poc/hub/hub.py`: `init_db()` owns the transaction; the unchanged statements move to `_migrate_schema()`
- `poc/tests/conftest.py`
- `poc/tests/integration/test_BC_001_mocked_e2e.py` (own database per test)
- `poc/tests/unit/test_init_db_concurrency.py` (new)
- `docs/specs/CAPABILITIES.md` (CAP-T126), `CHANGELOG.md`, `VERSION`, `poc/VERSION`

## Non-goals

- Changing the schema or its version.
- Replacing the `suppress(OperationalError)` migrations of the `findings` table.

## Design decisions

- **`BEGIN IMMEDIATE`, as BC-114 already does.** Rejected: ignoring the duplicate
  column error, which hides the race and keeps partial upgrades possible.
- **Fix both layers.** Isolating the tests alone would only hide the hub bug.

## Breaking changes

### 1. API / return shape

None. `init_db()` keeps its signature and still raises `SchemaTooNew`.

### 2. Data model (schema + legacy rows)

None. The same statements run in the same order; `EXPECTED_SCHEMA_VERSION` stays 13.

### 3. Behavioral semantics

A second starter now waits for the first, up to SQLite's default 5 seconds, and
then fails with `database is locked`. A failed upgrade rolls back instead of
stopping halfway. No operator action or config knob is needed.

## Merge plan

1. `make check` passes on branch tip
2. PR to `dev`; user runs `/ultrareview`, Claude runs `/code-review`; user merges

## Rollout plan

None. The next hub start uses the new code path.

## Shipping evidence

| Scenario / goal | Evidence type | Pointer | Status |
|---|---|---|---|
| Concurrent starts succeed | unit | `test_init_db_concurrency.py::test_concurrent_init_db_does_not_race` | ✓ |
| Interrupted migration rolls back | unit | `test_init_db_concurrency.py::test_interrupted_migration_leaves_database_untouched` | ✓ |
| BC-001 passes after the BC-062 tests in one worker | integration | `test_BC_001_mocked_e2e.py::test_demo_runs_full_pipeline_mocked`, run as in Testing commands | ✓ |
| Workers are isolated | unit | `test_init_db_concurrency.py::test_each_xdist_worker_has_its_own_data_dir` | ✓ |
| Legacy and too-new databases behave as before | integration | `test_BC_062_versioning.py::test_legacy_db_migrates_to_expected`, `test_BC_062_versioning.py::test_newer_db_raises_schema_too_new` | ✓ |

## Testing commands

```bash
.venv/bin/pytest poc/tests/unit/test_init_db_concurrency.py -n2 --no-cov
# Order-dependent failure: 2 failed on dev, 0 here
.venv/bin/pytest -n2 --no-cov poc/tests/integration/test_BC_062_versioning.py \
  poc/tests/integration/test_BC_001_mocked_e2e.py
make check
```

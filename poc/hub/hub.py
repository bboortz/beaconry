"""
Beaconry Hub 0.1.0

Receives SBOMs from scouts, matches against CVE feeds via grype,
sends Telegram notifications with inline approve/snooze/ack buttons,
dispatches to executor adapters on approval, verifies fix via re-scan.
"""

import asyncio
import collections
import contextlib
import fnmatch
import gzip
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from executor.base import ExecutorPlugin, Finding
from executor.docker_adapter import DockerAdapter
from executor.manual_adapter import ManualAdapter
from fastapi import Depends, FastAPI, HTTPException
from fastapi import Request as _FastAPIRequest
from fastapi import Response as _FastAPIResponse
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, ContextTypes

try:
    # Container path: beaconry_health COPY'd next to hub.py on /app
    import audit as _audit
    import kev as _kev
    import notifiers as _notifiers_pkg
    import urgency as _urgency
    import waterfall as _waterfall
    from beaconry_health import build_router, check_binary, check_db, check_dir_populated
    from notifiers import TelegramAdapter, notify_scout_offline, notify_scout_online
    from notifiers import notify_auto_fix_regression as _dispatch_auto_fix_regression
    from notifiers import notify_awaiting_upstream as _dispatch_awaiting_upstream
    from notifiers import notify_digest as _dispatch_digest
    from notifiers import notify_finding as _dispatch_finding
    from notifiers import notify_heartbeat as _dispatch_heartbeat
    from notifiers import notify_regression as _dispatch_regression
    from notifiers import notify_snooze_expired as _dispatch_snooze_expired
    from notifiers import register as _register_adapter
except ImportError:
    # Host test path: imported as poc.hub.hub, package at poc.beaconry_health
    from poc.beaconry_health import build_router, check_binary, check_db, check_dir_populated
    from poc.hub import audit as _audit
    from poc.hub import kev as _kev
    from poc.hub import notifiers as _notifiers_pkg
    from poc.hub import urgency as _urgency
    from poc.hub import waterfall as _waterfall
    from poc.hub.notifiers import TelegramAdapter, notify_scout_offline, notify_scout_online
    from poc.hub.notifiers import (
        notify_auto_fix_regression as _dispatch_auto_fix_regression,
    )
    from poc.hub.notifiers import (
        notify_awaiting_upstream as _dispatch_awaiting_upstream,
    )
    from poc.hub.notifiers import notify_digest as _dispatch_digest
    from poc.hub.notifiers import notify_finding as _dispatch_finding
    from poc.hub.notifiers import notify_heartbeat as _dispatch_heartbeat
    from poc.hub.notifiers import notify_regression as _dispatch_regression
    from poc.hub.notifiers import notify_snooze_expired as _dispatch_snooze_expired
    from poc.hub.notifiers import register as _register_adapter

# BC-087: operator-controlled root log level. DEBUG re-enables BC-086's
# per-finding reconcile trace. Unknown values silently fall back to INFO
# (warning emitted below once the logger exists).
_LOG_LEVEL_RAW = os.environ.get("BEACONRY_LOG_LEVEL", "INFO").upper()
_LOG_LEVEL = getattr(logging, _LOG_LEVEL_RAW, None)
if not isinstance(_LOG_LEVEL, int):
    _LOG_LEVEL = logging.INFO
logging.basicConfig(
    level=_LOG_LEVEL,
    format="%(asctime)s [hub] %(levelname)s %(message)s",
)
log = logging.getLogger("hub")
if os.environ.get("BEACONRY_LOG_LEVEL") and _LOG_LEVEL_RAW not in {
    "DEBUG",
    "INFO",
    "WARNING",
    "ERROR",
    "CRITICAL",
}:
    log.warning("BEACONRY_LOG_LEVEL=%r invalid; falling back to INFO", _LOG_LEVEL_RAW)

# Suppress HTTP client logs — python-telegram-bot's httpx logs include the
# bot token in request URLs, which would leak secrets to stdout / docker logs.
# This mirrors poc/demo.py's suppression so the container runtime is covered too.
for _noisy in ("httpx", "httpcore", "telegram", "telegram.ext"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

MOCK = os.environ.get("BEACONRY_MOCK") == "1"
# BC-018: split MOCK into two independent dials so e2e stacks can run REAL
# python-telegram-bot against telegram-mock while still skipping the heavy
# grype DB download. MOCK=1 remains a back-compat alias (sets both).
SKIP_GRYPE_DB = os.environ.get("BEACONRY_SKIP_GRYPE_DB") == "1" or MOCK


def _parse_positive_int_hub(raw: str | None, default: int, name: str) -> int:
    """BC-109: lenient env parse — invalid / non-positive → default + warn.
    Lives here (vs `os.environ.get(...)` + `int(...)`) so a typo in
    BEACONRY_GRYPE_DB_* doesn't crash hub startup."""
    try:
        v = int(raw) if raw is not None else default
    except ValueError:
        log.warning("%s=%r invalid; using %d", name, raw, default)
        return default
    if v < 1:
        log.warning("%s=%d must be >= 1; using %d", name, v, default)
        return default
    return v


# BC-117: cross-repo CVE fix policy. Maps `source_ref` glob patterns to
# upstream repo + issue URL templates. When a finding's source_ref matches,
# hub ingests it at status='awaiting_upstream' and the Telegram body
# reflects "fix lives in another repo" instead of offering [Fix now].
# Format (semicolon-separated entries):
#   <glob>=<repo>|<issue_url_template>;<glob>=<repo>|<issue_url_template>
# Example:
#   BEACONRY_CROSSREPO_SOURCES="nginx:*=docker-library/official-images|\
#     https://github.com/docker-library/official-images/issues/new?\
#     template=cve.md&title=CVE+in+nginx+%7B%7Bcve_id%7D%7D;\
#     postgres:*=docker-library/postgres|\
#     https://github.com/docker-library/postgres/issues/new"
# Placeholders in the issue_url_template:
#   {{cve_id}}  — URL-encoded CVE id
#   {{package}} — URL-encoded package name
#   {{source_ref}} — URL-encoded image/source reference
# Empty / unset = feature off (every finding follows the pre-BC-117 path).
CROSSREPO_SOURCES_RAW = os.environ.get("BEACONRY_CROSSREPO_SOURCES", "")


def _parse_crossrepo_policy(raw: str) -> list[dict]:
    """BC-117: parse BEACONRY_CROSSREPO_SOURCES into a list of policy entries.

    Returns `[{glob, repo, issue_template}, ...]`. Malformed entries are
    logged + skipped — we don't fail hub startup on a typo. Empty raw
    returns an empty list (feature off)."""
    if not raw:
        return []
    out: list[dict] = []
    for raw_entry in raw.split(";"):
        entry = raw_entry.strip()
        if not entry:
            continue
        if "=" not in entry:
            log.warning("BC-117: crossrepo entry missing '=': %r — skipping", entry)
            continue
        glob, rhs = entry.split("=", 1)
        glob = glob.strip()
        rhs = rhs.strip()
        if "|" in rhs:
            repo, issue_template = rhs.split("|", 1)
        else:
            repo, issue_template = rhs, ""
        repo = repo.strip()
        issue_template = issue_template.strip()
        if not glob or not repo:
            log.warning("BC-117: crossrepo entry has empty glob or repo: %r — skipping", entry)
            continue
        out.append({"glob": glob, "repo": repo, "issue_template": issue_template})
    return out


CROSSREPO_POLICY: list[dict] = _parse_crossrepo_policy(CROSSREPO_SOURCES_RAW)


def _match_crossrepo_policy(source_ref: str) -> dict | None:
    """BC-117: return the FIRST matching policy entry for `source_ref`, or None.

    Matching uses fnmatch. First-match-wins so operators can order
    specific-before-general in the env var (e.g. `nginx:1.24*` before `nginx:*`).
    """
    if not CROSSREPO_POLICY or not source_ref:
        return None
    for entry in CROSSREPO_POLICY:
        if fnmatch.fnmatch(source_ref, entry["glob"]):
            return entry
    return None


def _build_issue_url(template: str, *, cve_id: str, package: str, source_ref: str) -> str:
    """BC-117: substitute placeholders in the issue URL template. Empty
    template → empty URL (operator still sees the repo name in the alert)."""
    if not template:
        return ""
    import urllib.parse as _up

    return (
        template.replace("{{cve_id}}", _up.quote(cve_id, safe=""))
        .replace("{{package}}", _up.quote(package, safe=""))
        .replace("{{source_ref}}", _up.quote(source_ref, safe=""))
    )


# BC-116: stale-fixing sweep. A finding briefly transitions through
# `fixing` during `_handle_fix`; if hub crashes mid-execution the status
# can stick. This sweep moves `fixing` rows whose last_status_change_ts
# exceeds BEACONRY_FIXING_TIMEOUT_S back to `open` + audit `fix_timeout`.
# Default 10 min — longer than any legitimate docker-pull-retry window.
FIXING_TIMEOUT_S = _parse_positive_int_hub(
    os.environ.get("BEACONRY_FIXING_TIMEOUT_S"),
    600,
    "BEACONRY_FIXING_TIMEOUT_S",
)
FIXING_SWEEP_INTERVAL_S = _parse_positive_int_hub(
    os.environ.get("BEACONRY_FIXING_SWEEP_INTERVAL_S"),
    60,
    "BEACONRY_FIXING_SWEEP_INTERVAL_S",
)

# BC-113: /scan payload size limit. Prevents a compromised scout (or a
# /test/scan attacker) from DoS'ing the hub with a multi-GB SBOM. Default
# 50MB is a comfortable floor for real SBOMs (typical scout post ~1-5MB
# per container, 10-50 containers per host). Operators running huge
# multi-host scouts bump this. 0 disables the check (not recommended in
# prod). Only `/scan` is gated — other endpoints (heartbeat, trigger,
# findings) carry tiny payloads.
SCAN_MAX_PAYLOAD_BYTES = _parse_positive_int_hub(
    os.environ.get("BEACONRY_SCAN_MAX_PAYLOAD_BYTES"),
    50 * 1024 * 1024,
    "BEACONRY_SCAN_MAX_PAYLOAD_BYTES",
)

# BC-119: decompressed-size cap for gzipped /scan bodies. Wire cap above
# prevents a classic flood; this prevents zip-bomb amplification (small
# wire body → multi-GB RAM). Default is 10× wire cap — SBOM JSON
# compresses ~7× in practice, so the ceiling sits above legitimate use
# while rejecting the >1000× ratios typical of zip-bombs.
SCAN_MAX_DECOMPRESSED_BYTES = _parse_positive_int_hub(
    os.environ.get("BEACONRY_SCAN_MAX_DECOMPRESSED_BYTES"),
    10 * SCAN_MAX_PAYLOAD_BYTES,
    "BEACONRY_SCAN_MAX_DECOMPRESSED_BYTES",
)

# BC-112: scan-trigger proxy retry. `/scan/trigger` hub→scout POST
# occasionally fails with a transient compose-DNS blip or scout-busy
# momentary refusal. Pre-BC-112 operator saw 503 on first failure.
# BC-112 retries up to N times with short backoff (short because the
# operator's HTTP request is blocked while we retry — total wait
# bounded). Defaults: 3 attempts × ~1s/2s backoff → ~15s worst case
# (plus the 5s timeout per attempt = ~18s absolute cap).
SCAN_TRIGGER_MAX_ATTEMPTS = _parse_positive_int_hub(
    os.environ.get("BEACONRY_SCAN_TRIGGER_MAX_ATTEMPTS"),
    3,
    "BEACONRY_SCAN_TRIGGER_MAX_ATTEMPTS",
)
SCAN_TRIGGER_BASE_S = _parse_positive_int_hub(
    os.environ.get("BEACONRY_SCAN_TRIGGER_BASE_S"),
    1,
    "BEACONRY_SCAN_TRIGGER_BASE_S",
)

# BC-110: verify-probe retry. Probes that fire immediately after
# `docker restart` can miss the service during its port-bind / healthcheck
# `starting → healthy` transition. Pre-BC-110 a single-ms miss flagged
# `verification_failed`. Now the hub retries the probe N times with
# exponential backoff before giving up. BASE_S=2 → 2s/4s/8s between
# attempts (first attempt is immediate).
VERIFY_PROBE_MAX_ATTEMPTS = _parse_positive_int_hub(
    os.environ.get("BEACONRY_VERIFY_PROBE_MAX_ATTEMPTS"),
    3,
    "BEACONRY_VERIFY_PROBE_MAX_ATTEMPTS",
)
VERIFY_PROBE_BASE_S = _parse_positive_int_hub(
    os.environ.get("BEACONRY_VERIFY_PROBE_BASE_S"),
    2,
    "BEACONRY_VERIFY_PROBE_BASE_S",
)

# BC-109: grype DB update retry — wrap the startup `grype db update` in
# a retry loop with capped exponential backoff. Pre-BC-109 a transient
# network failure (timeout, 5xx, incomplete download) logged a warning
# and left the hub serving broken CVE matching until manual restart.
# /readyz already gates on `check_dir_populated(_grype_db_dir())` so
# compose keeps the hub unhealthy until this task succeeds — operators
# downstream (scout via depends_on: service_healthy) block correctly.
GRYPE_DB_RETRY_BASE_S = _parse_positive_int_hub(
    os.environ.get("BEACONRY_GRYPE_DB_RETRY_BASE_S"),
    10,
    "BEACONRY_GRYPE_DB_RETRY_BASE_S",
)
GRYPE_DB_BACKOFF_MAX_S = max(
    GRYPE_DB_RETRY_BASE_S,
    _parse_positive_int_hub(
        os.environ.get("BEACONRY_GRYPE_DB_BACKOFF_MAX_S"),
        600,
        "BEACONRY_GRYPE_DB_BACKOFF_MAX_S",
    ),
)
# When set, hub's python-telegram-bot client talks here instead of
# api.telegram.org. Enables e2e via `telegram-mock` service + dev-without-
# real-bot workflows. Empty = default Telegram API.
TELEGRAM_BASE_URL = os.environ.get("BEACONRY_TELEGRAM_BASE_URL", "")
# Env is read with defaults so importing hub never crashes; functions that
# need real values (notify, lifespan) raise with a named error when invoked.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
MIN_CVSS = float(os.environ.get("MIN_CVSS", "7.0"))
# BC-009: real fix execution is on by default; operator can opt out with
# BEACONRY_FIX_ENABLED=0 (e.g. for demos or safety-conscious exploration).
FIX_ENABLED = os.environ.get("BEACONRY_FIX_ENABLED", "1") != "0"
# BC-031: scan reconciliation. Default ON because the whole point is that
# "fix is not forget". Operator can opt out with BEACONRY_RECONCILE_ENABLED=0
# for self-hosted scenarios where the long-term diff feels like surveillance,
# or when the DB holds historical state the operator doesn't want touched.
RECONCILE_ENABLED = os.environ.get("BEACONRY_RECONCILE_ENABLED", "1") != "0"
# BC-086: number of consecutive absent-from-scan cycles before a finding
# flips to the `auto_fixed` status. 3 is conservative — one glitchy scan
# won't trigger auto-close. Set to 1 to reproduce pre-BC-086 behaviour
# (immediate close on first absence).
AUTO_FIX_THRESHOLD = max(1, int(os.environ.get("BEACONRY_AUTO_FIX_THRESHOLD", "3")))

# BC-102: time-based detection of scout outages.
# `SCOUT_OFFLINE_ALERT_THRESHOLD_S` names the "truly offline" bar. Higher
# than FLEET's `heartbeat_stale` cutoff (300s floor) so a short network
# glitch doesn't page. Lower than daily reconcile windows.
# `SCOUT_OFFLINE_SWEEP_INTERVAL_S` controls the background-task cadence —
# fast enough that transitions are picked up quickly, slow enough that
# hub load stays negligible. Default matches SCOUT_HEARTBEAT_INTERVAL_S.
# `AUTO_CLOSE_STALE_SCOUT` gates the stale-scout reconcile path. Default
# on (1); operators who prefer "unknown" over "auto_fixed" set to 0 —
# in that case the Telegram alert + audit events still fire, only the
# auto-close is suppressed.
SCOUT_OFFLINE_ALERT_THRESHOLD_S = max(
    60, int(os.environ.get("BEACONRY_SCOUT_OFFLINE_ALERT_THRESHOLD_S", "600"))
)
SCOUT_OFFLINE_SWEEP_INTERVAL_S = max(
    5, int(os.environ.get("BEACONRY_SCOUT_OFFLINE_SWEEP_INTERVAL_S", "60"))
)
AUTO_CLOSE_STALE_SCOUT = os.environ.get("BEACONRY_AUTO_CLOSE_STALE_SCOUT", "1") != "0"

# BC-104: persistent retry queue for failed Telegram deliveries.
# `MAX_ATTEMPTS` — how many times total we try before giving up (1st try +
# N-1 retries). 5 is conservative; Telegram outages > 30 min with the
# default BASE_S become increasingly unlikely signal-to-noise.
# `BASE_S` — initial back-off in seconds; retries use base × 2^attempt so
# 30 → 60 → 120 → 240 → 480 (~15 min covered by 5 attempts).
# `SWEEP_INTERVAL_S` — how often the retry loop wakes to check for due
# pending rows. 60 s matches the other BC-102 / BC-089 loops; smaller
# values don't help because the first attempt uses `now + base_s`.
NOTIFY_RETRY_MAX_ATTEMPTS = max(1, int(os.environ.get("BEACONRY_NOTIFY_RETRY_MAX_ATTEMPTS", "5")))
NOTIFY_RETRY_BASE_S = max(5, int(os.environ.get("BEACONRY_NOTIFY_RETRY_BASE_S", "30")))
NOTIFY_RETRY_SWEEP_INTERVAL_S = max(
    5, int(os.environ.get("BEACONRY_NOTIFY_RETRY_SWEEP_INTERVAL_S", "60"))
)


# BC-106: scout-reported completeness floor. When a scout's POST carries
# `images_collected / images_expected < PARTIAL_SCAN_MIN_RATIO`, reconcile
# is skipped (findings still ingested). Default 0.95 — one failed image
# in a 20-image inventory is tolerated; losing 2+ triggers the skip.
# `0.0` disables the explicit check; BC-067 baseline heuristic still applies.
# `1.0` demands a fully-successful scan to reconcile.
def _parse_ratio(raw: str, default: float) -> float:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, v))


PARTIAL_SCAN_MIN_RATIO = _parse_ratio(
    os.environ.get("BEACONRY_PARTIAL_SCAN_MIN_RATIO", "0.95"), 0.95
)


def _parse_snooze_hours(raw: str) -> list[int]:
    """BC-089: parse `BEACONRY_SNOOZE_DEFAULT_HOURS=1,4,24,168` → [1, 4, 24, 168].
    Drops non-integer tokens silently; result clamped to ≥1 and deduped
    while preserving operator-chosen order. Empty → [1, 4, 24, 168] default."""
    if not raw.strip():
        return [1, 4, 24, 168]
    out: list[int] = []
    seen: set[int] = set()
    for tok in raw.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            n = max(1, int(tok))
        except ValueError:
            continue
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out or [1, 4, 24, 168]


# BC-089: snooze button no longer lies. Three knobs:
#   - SNOOZE_DEFAULT_HOURS — comma-separated hours rendered as [⏰ Nh]
#     buttons on every snooze-eligible notification keyboard.
#   - SNOOZE_SWEEP_INTERVAL_S — cadence of the auto-expiry task.
#     Precision-vs-load tradeoff; worst-case drift is this value.
#   - SNOOZE_NOTIFY_ON_EXPIRE — whether to Telegram-ping on expiry.
#     Set to 0 for silent re-open (audit still fires).
SNOOZE_DEFAULT_HOURS = _parse_snooze_hours(os.environ.get("BEACONRY_SNOOZE_DEFAULT_HOURS", ""))
SNOOZE_SWEEP_INTERVAL_S = max(5, int(os.environ.get("BEACONRY_SNOOZE_SWEEP_INTERVAL_S") or "60"))
SNOOZE_NOTIFY_ON_EXPIRE = os.environ.get("BEACONRY_SNOOZE_NOTIFY_ON_EXPIRE", "1") != "0"
# BC-090: operator can opt out of the distinct auto-fix regression Telegram
# ping while keeping the audit trail. Rare escape hatch for operators who
# accept the BC-086 silent-close policy and don't want a loud alert on the
# bounce-back. Default on (loud). Separate from per-adapter
# BEACONRY_NOTIFIER_<NAME>_ENABLED and the per-snooze-kind BC-089 toggle.
AUTO_FIX_REGRESSION_NOTIFY_ENABLED = (
    os.environ.get("BEACONRY_AUTO_FIX_REGRESSION_NOTIFY_ENABLED", "1") != "0"
)
# BC-092: canary ring gate. Default ON (gate enforced) — production fixes
# require a staging-verified precedent for the same CVE. Operator opt-out:
# BEACONRY_CANARY_RING_ENABLED=0 disables the gate globally; operators with
# no staging host must either opt out or explicitly flag at least one host
# as staging.
CANARY_RING_ENABLED = os.environ.get("BEACONRY_CANARY_RING_ENABLED", "1") != "0"
# Emergency escape: force-allow a single production fix (audited distinctly).
# Operator sets to 1 before tapping, resets to 0 after. Not a long-standing
# posture — audit log records every force-allowed fix with its CVE + host.
CANARY_PRODUCTION_FORCE_ALLOW = os.environ.get("BEACONRY_CANARY_PRODUCTION_FORCE_ALLOW", "0") == "1"
# BC-092: valid host roles for canary ordering.
VALID_HOST_ROLES = frozenset({"workstation", "staging", "production"})


def _normalize_role(raw: str | None) -> str:
    """BC-092: clamp a scout-provided role to the valid set. Invalid /
    missing → 'workstation'. Keeps production-level gating conservative —
    a misconfigured scout defaults to the least-privileged ring."""
    if not raw:
        return "workstation"
    cleaned = raw.strip().lower()
    if cleaned not in VALID_HOST_ROLES:
        return "workstation"
    return cleaned


# BC-030: internet_facing detection. Default ON because the whole point of
# BC-030 is making Tier 1 reachable. Set to 0 to force the pre-BC-030 behavior
# of treating every finding as not internet-facing (Tier 1 unreachable).
INTERNET_FACING_DETECTION_ENABLED = (
    os.environ.get("BEACONRY_INTERNET_FACING_DETECTION_ENABLED", "1") != "0"
)
# BC-036: digest cadence throttle. Default 24h — digests are summarisations
# of state that doesn't change scan-to-scan, so repeating the same body every
# SCAN_INTERVAL (default 5min = 288/day) is noise. Content hash fallback
# bypasses the window if the suppressed set actually changes. 0 = disable
# the throttle entirely (pre-BC-036 behavior: fire every scan with suppressed).


def _int_env(key: str, default: int) -> int:
    """Read `key` as int; treat unset AND empty-string as default.

    Compose's `${VAR:-}` fallback resolves to "" (not unset) when the operator
    hasn't exported the var, which breaks a bare `int(os.environ.get(key, "N"))`.
    This helper swallows that gap.
    """
    raw = os.environ.get(key, "").strip()
    return int(raw) if raw else default


# BC-035: periodic reminder for findings sitting at status=open for too long.
# Default ON — the whole point is that silent-forever findings are a bug.
HEARTBEAT_ENABLED = os.environ.get("BEACONRY_HEARTBEAT_ENABLED", "1") != "0"
# How long a finding sits before heartbeat re-pokes. Default 7 days.
HEARTBEAT_INTERVAL_S = _int_env("BEACONRY_HEARTBEAT_INTERVAL_S", 7 * 86400)
# How often the sweep runs internally. Default 1h — cheap, catches new-stale.
HEARTBEAT_SWEEP_INTERVAL_S = _int_env("BEACONRY_HEARTBEAT_SWEEP_INTERVAL_S", 3600)
# BC-035: a finding whose last_seen_ts is older than this window is considered
# gone from inventory — no heartbeat (BC-031 reconcile will auto-close it).
HEARTBEAT_LIVENESS_WINDOW_S = _int_env("BEACONRY_HEARTBEAT_LIVENESS_WINDOW_S", 7 * 86400)
DIGEST_INTERVAL_S = _int_env("BEACONRY_DIGEST_INTERVAL_S", 86400)
# BC-065: operator opt-out for the content-change bypass. BC-036 fires the
# digest whenever the suppressed-set hash changes, which short-circuits the
# interval throttle in noisy homelabs (new CVE rotates the capped tail →
# digest every scan). Set to 0 to require the interval to actually elapse.
# Default 1 preserves pre-BC-065 behaviour for existing deployments.
DIGEST_ON_CONTENT_CHANGE = os.environ.get("BEACONRY_DIGEST_ON_CONTENT_CHANGE", "1") != "0"
# BC-038: scenario harness toggle. When set, `/test/*` endpoints are registered
# on the FastAPI app. These endpoints accept pre-matched candidates + an
# injected `now` timestamp so scenarios can exercise the full ingest flow
# without real grype, real scout, or real clock drift. When OFF, the routes
# are not registered at all — requests to them return 404. Must remain OFF
# in production operator stacks; env-gate only (hub does not police misuse).
TEST_MODE = os.environ.get("BEACONRY_TEST_MODE") == "1"

DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "beaconry.db"

# BC-066: executor is a single policy choice, not per-finding dispatch.
# Default `manual` keeps the POC safe on arbitrary infrastructure — operator
# does the work, hub logs intent and re-reminds. Opt in to `docker` for
# auto-pull on homogeneous stacks.
# BC-125: `.get(..., default)` only falls back when the key is ABSENT —
# an empty-string value (what compose's `${VAR:-}` fallback emits) is
# treated as a real value. Pre-BC-125 the hub stored `EXECUTOR_NAME=""`,
# which rendered as a blank `EXECUTOR=` in the BC-123 POLICIES line
# even though ManualAdapter was running. `or "manual"` normalizes
# empty strings + whitespace-only inputs.
EXECUTOR_NAME = (os.environ.get("BEACONRY_EXECUTOR") or "").strip().lower() or "manual"
_executor_registry: dict[str, ExecutorPlugin] = {
    "manual": ManualAdapter(),
    "docker": DockerAdapter(),
}
EXECUTOR: ExecutorPlugin = _executor_registry.get(EXECUTOR_NAME, ManualAdapter())
# BC-066: reminder cadence when operator claimed manual-fix. 0 disables.
MANUAL_REMINDER_INTERVAL_S = _int_env("BEACONRY_MANUAL_REMINDER_INTERVAL_S", 3600)

# Legacy export — any external callers still iterating EXECUTORS get the
# single active instance. New code should read EXECUTOR directly.
EXECUTORS: list[ExecutorPlugin] = [EXECUTOR]

tg_app: Application | None = None

# BC-010: health-check state. `_startup_complete` flips True once lifespan has
# finished grype DB update (even if update warned). `_last_scan_ts` is updated
# by receive_scan so /healthz can report liveness-in-practice.
_startup_complete: bool = False
_last_scan_ts: int = 0
# BC-109: counters for the grype-db retry loop. Operators see these via
# /healthz so a flaky grype DB download isn't silent. `_last_update_ts`
# bumps on every successful `grype db update`; `_last_error` carries the
# most recent failure (first 400 chars, truncated).
_grype_db_update_attempts: int = 0
_grype_db_last_update_ts: int = 0
_grype_db_last_error: str = ""
# BC-067: per-host rolling SBOM-count baseline. In-memory only (resets on
# hub restart; good enough — a partial scan right after restart is
# survivable, the harmful case is "hub up for days, scout glitches
# briefly"). Max-of-seen so a one-off big scan doesn't permanently
# raise the threshold.
_scout_sbom_baseline: dict[str, int] = {}
# A scan whose sbom_count is < this fraction of the baseline is treated
# as a partial inventory and skipped for reconcile. 0.5 = tolerate up to
# half the normal count missing before suspecting a scout glitch.
_PARTIAL_INVENTORY_THRESHOLD: float = 0.5

# BC-122: monotonic counter — how many /scan POSTs since process start
# claimed a transfer_hash that didn't match hub's recompute. Surfaced via
# /healthz and `beaconry status` DETAILS so operators see the fault the
# first time they run status. Not persisted (audit.log is the durable
# record); counts since this hub process booted.
_pipeline_integrity_mismatches: int = 0

# BC-122: per-host cache of the most recent scan_integrity (iteration +
# transfer hashes) hub saw. Populated at the end of _ingest_candidates
# right before emitting the audit event. Heartbeats carry the scout's
# belief of "last delivered" hashes; hub compares and increments the
# counter on mismatch — catches silent transport loss where /scan POST
# never reached the hub (scout thinks it delivered X, hub never saw X).
# BC-123: hydrated from `integrity_state` table on boot (see
# load_integrity_persistence) so a hub restart doesn't lose the cache.
_last_scan_integrity_per_host: dict[str, dict[str, str | None]] = {}

# BC-130: provenance of each `_last_scan_integrity_per_host` entry so
# heartbeat-mismatch audit events can distinguish "cached value came
# from boot-time SQLite reload" (deploy-race signature) from "cached
# value came from a /scan the live process handled" (actionable
# transport-loss signature). Keyed by host. Values: "sqlite_reload" |
# "live_scan". Hosts not present in the cache map to "no_record" at
# audit time (see _record_heartbeat_mismatch).
_cache_source_per_host: dict[str, str] = {}

# BC-130: unix ts of the current hub process's boot. Set in
# load_integrity_persistence (lifespan hook). Used to compute
# `hub_uptime_s` for mismatch audit events + emit the
# `hub_startup` audit event.
_hub_boot_ts: int = 0


def load_integrity_persistence() -> tuple[bool, int]:
    """BC-123: hydrate BC-122's in-memory integrity state from SQLite on
    hub boot. No-op if the tables are absent (pre-migration) or empty.

    BC-130: also stamps `_hub_boot_ts`, flags every hydrated host in
    `_cache_source_per_host` as `"sqlite_reload"` so a heartbeat
    mismatch immediately after boot is identifiable as a deploy-race
    event, and returns `(reload_ok, hosts_in_cache)` for the
    `hub_startup` audit event the lifespan emits."""
    global _pipeline_integrity_mismatches, _hub_boot_ts
    _hub_boot_ts = int(time.time())
    reload_ok = False
    try:
        con = sqlite3.connect(DB_PATH)
    except sqlite3.OperationalError:
        return False, 0
    try:
        row = con.execute(
            "SELECT value FROM integrity_counters WHERE key = 'pipeline_integrity_mismatches'"
        ).fetchone()
        if row and isinstance(row[0], int):
            _pipeline_integrity_mismatches = int(row[0])
        for host, iteration_hash, transfer_hash, _ in con.execute(
            "SELECT host, iteration_hash, transfer_hash, last_updated_ts FROM integrity_state"
        ):
            _last_scan_integrity_per_host[host] = {
                "iteration_hash": iteration_hash,
                "transfer_hash": transfer_hash,
            }
            _cache_source_per_host[host] = "sqlite_reload"
        reload_ok = True
    except sqlite3.OperationalError:
        # Tables don't exist yet (first boot before init_db ran, or an
        # old DB file that hasn't been migrated). Degrade silently; the
        # next scan_integrity write populates the state.
        pass
    finally:
        con.close()
    return reload_ok, len(_last_scan_integrity_per_host)


def _get_cache_last_updated_ts(host: str) -> int | None:
    """BC-130: read the last-updated timestamp hub wrote to
    integrity_state for this host. Used to enrich heartbeat_integrity_
    mismatch events so the operator can see how stale the cached value
    was at mismatch time. Returns None if the row doesn't exist or the
    query fails."""
    if not host:
        return None
    try:
        con = sqlite3.connect(DB_PATH)
    except sqlite3.OperationalError:
        return None
    try:
        row = con.execute(
            "SELECT last_updated_ts FROM integrity_state WHERE host = ?",
            (host,),
        ).fetchone()
        if row and isinstance(row[0], int):
            return int(row[0])
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()
    return None


def _persist_integrity_counter() -> None:
    """BC-123: flush `_pipeline_integrity_mismatches` to SQLite. Called
    from every spot that mutates the counter so restart doesn't lose
    the signal. Fail-open — a DB write failure logs + continues; the
    in-memory counter is still correct for the live process."""
    try:
        con = sqlite3.connect(DB_PATH)
    except sqlite3.OperationalError:
        return
    try:
        con.execute(
            "INSERT INTO integrity_counters (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("pipeline_integrity_mismatches", _pipeline_integrity_mismatches),
        )
        con.commit()
    except sqlite3.OperationalError as e:
        log.warning("BC-123: couldn't persist integrity counter: %s", e)
    finally:
        con.close()


def _persist_integrity_state(
    host: str, iteration_hash: str | None, transfer_hash: str | None
) -> bool:
    """BC-123: flush per-host `_last_scan_integrity_per_host[host]` to
    SQLite. Called at the end of `_ingest_candidates` in lockstep with
    the audit-event emit so the on-disk copy and the audit stream stay
    in sync.

    BC-130: returns True on successful commit, False otherwise. Callers
    fold the bool into `scan_integrity.cache_persisted_ok` so a failed
    SQLite write (disk full, locked file, schema drift) is visible in
    the audit stream rather than silently absorbed."""
    if not host:
        return False
    try:
        con = sqlite3.connect(DB_PATH)
    except sqlite3.OperationalError:
        return False
    try:
        con.execute(
            "INSERT INTO integrity_state "
            "(host, iteration_hash, transfer_hash, last_updated_ts) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(host) DO UPDATE SET "
            "iteration_hash = excluded.iteration_hash, "
            "transfer_hash = excluded.transfer_hash, "
            "last_updated_ts = excluded.last_updated_ts",
            (host, iteration_hash, transfer_hash, int(time.time())),
        )
        con.commit()
        return True
    except sqlite3.OperationalError as e:
        log.warning("BC-123: couldn't persist integrity state for %s: %s", host, e)
        return False
    finally:
        con.close()


async def _dispatch_integrity_alert(
    *,
    host: str,
    iteration_hash: str | None,
    claimed: str | None,
    computed: str | None,
) -> None:
    """BC-122: fire a Telegram alert on transfer-hash mismatch when
    BEACONRY_PIPELINE_INTEGRITY_ALERT=1. Opt-in because the first-week
    baseline false-positive rate is unknown. Fire-and-forget: a failed
    Telegram send must not block the scan response."""
    if tg_app is None or tg_app.bot is None:
        return
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not chat_id:
        return
    text = (
        "⚠️ *BC-122: pipeline integrity mismatch*\n"
        f"Host: `{host}`\n"
        f"Iteration: `{iteration_hash}`\n"
        f"Claimed: `{claimed}`\n"
        f"Computed: `{computed}`\n"
        "Transfer hash didn't verify — scan was processed fail-open."
    )
    await tg_app.bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown")


def _verify_transfer_hash(canonical_body: str, claimed: str | None) -> bool | None:
    """BC-122: returns True on match, False on mismatch, None when
    claimed is absent (legacy pre-BC-122 scout — transferred without the
    hash). `canonical_body` must be the canonicalized JSON scout hashed."""
    if not claimed:
        return None
    return _compute_transfer_hash_hub(canonical_body) == claimed


def _compute_transfer_hash_hub(canonical_body: str) -> str:
    """BC-122: hub-side mirror of scout's _compute_transfer_hash. Kept as
    a separate symbol so test injection / future format tweaks are local."""
    return hashlib.sha256(canonical_body.encode("utf-8")).hexdigest()[:16]


def _compute_processing_hash(finding_ids: list[str]) -> str:
    """BC-122: deterministic order-independent hash over the set of
    finding IDs this scan iteration persisted. A verifier can replay
    this hash offline against the DB to confirm no drift between the
    audit log and persisted state."""
    joined = "\n".join(sorted(finding_ids))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


class _ScanIntegrityCtx:
    """BC-122: context object threading pipeline-integrity data from
    receive_scan → _ingest_candidates. Keeps _ingest_candidates's
    signature under the 7-arg lint ceiling (PLR0913)."""

    __slots__ = (
        "iteration_hash",
        "transfer_hash_claimed",
        "transfer_hash_computed",
        "transfer_match",
        "n_sboms_claimed",
    )

    def __init__(
        self,
        *,
        iteration_hash: str | None,
        transfer_hash_claimed: str | None,
        transfer_hash_computed: str | None,
        transfer_match: bool | None,
        n_sboms_claimed: int | None,
    ) -> None:
        self.iteration_hash = iteration_hash
        self.transfer_hash_claimed = transfer_hash_claimed
        self.transfer_hash_computed = transfer_hash_computed
        self.transfer_match = transfer_match
        self.n_sboms_claimed = n_sboms_claimed


def _is_partial_inventory(host: str, sbom_count: int | None) -> bool:
    """BC-067: True iff the scan looks like a partial inventory and
    reconcile should be skipped. Returns False when:
      - caller didn't pass a count (scenario/test path — treat as full)
      - no baseline yet for this host (first scan — treat as full)
      - count is at least PARTIAL_INVENTORY_THRESHOLD × baseline
    """
    if sbom_count is None:
        return False
    baseline = _scout_sbom_baseline.get(host)
    if baseline is None or baseline <= 0:
        return False
    return sbom_count < baseline * _PARTIAL_INVENTORY_THRESHOLD


def _update_scout_sbom_baseline(host: str, sbom_count: int | None) -> None:
    """BC-067: bump the rolling max for this host. Only moves up — a scout
    that temporarily shrinks (one container removed) doesn't lower the
    partial-inventory threshold for the next scan."""
    if sbom_count is None or sbom_count <= 0:
        return
    current = _scout_sbom_baseline.get(host, 0)
    if sbom_count > current:
        _scout_sbom_baseline[host] = sbom_count


# BC-062: software/API/schema versions. Software is read from the single
# `VERSION` file at repo root (or /app/VERSION in the container). API +
# schema are integers bumped on breaking changes.
try:
    from beaconry_health import SOFTWARE_VERSION
except ImportError:
    from poc.beaconry_health import SOFTWARE_VERSION

HUB_VERSION = SOFTWARE_VERSION  # back-compat alias
API_VERSION = 1
EXPECTED_SCHEMA_VERSION = 13  # BC-132: audit_index sidecar table + indexes
STRICT_API = os.environ.get("BEACONRY_STRICT_API") == "1"


class SchemaTooNew(RuntimeError):
    """BC-062: raised by init_db when PRAGMA user_version exceeds
    EXPECTED_SCHEMA_VERSION. The hub refuses to boot — running old code
    against newer data is a silent-corruption hazard.
    """


# BC-011: policy-driven probe resolver. Parsed once at startup (fail-fast on
# malformed input) and read by on_button_click's `verify` action.
HEALTH_POLICIES: dict[str, "_waterfall.Probe"] = {}


def _resolve_probe_for(image_ref: str) -> "_waterfall.Probe | None":
    """Thin wrapper so tests can monkeypatch at the hub level."""
    return _waterfall.resolve_probe(image_ref, HEALTH_POLICIES)


# ── Database ──────────────────────────────────────────────────────────────────


FLEET_ACTIVE_WINDOW_S = int(os.environ.get("BEACONRY_FLEET_ACTIVE_WINDOW_S", "600"))
FLEET_DEAD_AFTER_S = int(os.environ.get("BEACONRY_FLEET_DEAD_AFTER_S", "86400"))


def _fleet_status(last_posted_ts: int, now: int) -> str:
    """BC-061: liveness state from the time since the scout's last POST."""
    age = now - last_posted_ts
    if age <= FLEET_ACTIVE_WINDOW_S:
        return "active"
    if age <= FLEET_DEAD_AFTER_S:
        return "stale"
    return "dead"


def record_scout_post(  # noqa: PLR0913 — BC-092 added role; grew over time with lifecycle
    host: str,
    *,
    now: int,
    sbom_count: int,
    software_version: str | None = None,
    api_version: int | None = None,
    health: str | None = None,
    bump_scan_ts: bool = True,
    role: str | None = None,
) -> None:
    """BC-061/BC-063: upsert a scouts-registry row on every scout POST.

    First-time POST registers the scout. Repeat POSTs bump
    `last_posted_ts` + `last_sbom_count`. `first_seen_ts` is only set
    on INSERT, never updated. BC-063: `software_version` /
    `api_version` / `last_health` are updated on every POST so the
    FLEET view reflects the current scout, not whatever it was when
    it first registered. `bump_scan_ts=False` (heartbeat POSTs) keeps
    `last_scan_ts` untouched so FLEET's LAST SCAN column reflects
    actual scan activity — not the last keepalive.

    BC-092: `role` (workstation|staging|production) is read from the
    scout's heartbeat / scan payload. Missing / invalid values clamp
    to `workstation`. The INSERT path writes the role explicitly;
    the ON CONFLICT UPDATE path writes it too so a scout that changes
    its role via env + restart propagates on the next POST.

    Tolerant of pre-BC-061 DBs (no scouts table yet) so test fixtures
    that skip init_db don't break.
    """
    scan_ts = now if bump_scan_ts else None
    effective_role = _normalize_role(role)
    con = sqlite3.connect(DB_PATH)
    try:
        with contextlib.suppress(sqlite3.OperationalError):
            if bump_scan_ts:
                con.execute(
                    "INSERT INTO scouts (host, first_seen_ts, last_posted_ts, "
                    "  last_sbom_count, software_version, api_version, last_health, "
                    "  last_scan_ts, role) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(host) DO UPDATE SET "
                    "  last_posted_ts = excluded.last_posted_ts, "
                    "  last_sbom_count = excluded.last_sbom_count, "
                    "  software_version = excluded.software_version, "
                    "  api_version = excluded.api_version, "
                    "  last_health = excluded.last_health, "
                    "  last_scan_ts = excluded.last_scan_ts, "
                    "  role = excluded.role",
                    (
                        host,
                        now,
                        now,
                        sbom_count,
                        software_version,
                        api_version,
                        health,
                        scan_ts,
                        effective_role,
                    ),
                )
            else:
                # Heartbeat path: leave last_scan_ts + last_sbom_count untouched.
                con.execute(
                    "INSERT INTO scouts (host, first_seen_ts, last_posted_ts, "
                    "  last_sbom_count, software_version, api_version, last_health, role) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(host) DO UPDATE SET "
                    "  last_posted_ts = excluded.last_posted_ts, "
                    "  software_version = excluded.software_version, "
                    "  api_version = excluded.api_version, "
                    "  last_health = excluded.last_health, "
                    "  role = excluded.role",
                    (host, now, now, 0, software_version, api_version, health, effective_role),
                )
            con.commit()
    finally:
        con.close()


def init_db() -> None:
    """Create or migrate the schema as one locked transaction.

    BEGIN IMMEDIATE takes the write lock before anything is read, so two
    processes starting on the same DB migrate one after the other, and an
    interrupted migration rolls back instead of leaving a partial schema.
    """
    with contextlib.closing(sqlite3.connect(DB_PATH)) as con:
        # No implicit transactions: only our BEGIN / COMMIT count (as in BC-114).
        con.isolation_level = None
        con.execute("BEGIN IMMEDIATE")
        _migrate_schema(con)
        con.execute("COMMIT")


def _migrate_schema(con: sqlite3.Connection) -> None:
    """Bring the schema up to date. The caller owns the transaction."""
    # BC-062: schema-version bookkeeping. SQLite's built-in PRAGMA
    # user_version is zero for fresh DBs and pre-BC-062 DBs; we migrate
    # both forward. Refuse to boot if the DB is at a higher version
    # than this code supports — running old code against newer data is
    # a silent-corruption hazard.
    current_schema = con.execute("PRAGMA user_version").fetchone()[0]
    if current_schema > EXPECTED_SCHEMA_VERSION:
        raise SchemaTooNew(
            f"beaconry DB is at schema version {current_schema} but this hub "
            f"supports up to {EXPECTED_SCHEMA_VERSION}. Upgrade the hub binary "
            f"or restore an older DB."
        )
    # BC-061: scouts registry — one row per host that has ever POSTed to
    # /scan. Enables /fleet to show zero-finding scouts and apply
    # liveness status (active / stale / dead).
    # BC-063: three nullable columns for per-scout metadata — scout
    # version, API contract version, and last-reported health. Fresh
    # DBs create them inline; v2 DBs get them via ALTER TABLE below.
    con.execute("""
        CREATE TABLE IF NOT EXISTS scouts (
            host             TEXT PRIMARY KEY,
            first_seen_ts    INTEGER NOT NULL,
            last_posted_ts   INTEGER NOT NULL,
            last_sbom_count  INTEGER NOT NULL DEFAULT 0,
            software_version TEXT,
            api_version      INTEGER,
            last_health      TEXT,
            last_scan_ts     INTEGER,
            role             TEXT NOT NULL DEFAULT 'workstation'
        )
    """)
    # BC-063 migration v2 → v3: PRAGMA table_info drives idempotency so a
    # fresh DB (columns already present via CREATE TABLE above) and a
    # repeat migration are both no-ops. `last_scan_ts` is distinct from
    # `last_posted_ts`: heartbeat POSTs bump only the latter.
    # BC-092 v6 → v7: `role` column for canary-ring gate; legacy rows get
    # `workstation` default so pre-BC-092 scouts stay unaffected.
    existing_cols = {row[1] for row in con.execute("PRAGMA table_info(scouts)").fetchall()}
    for col, decl in (
        ("software_version", "TEXT"),
        ("api_version", "INTEGER"),
        ("last_health", "TEXT"),
        ("last_scan_ts", "INTEGER"),
        ("role", "TEXT NOT NULL DEFAULT 'workstation'"),
        # BC-102 (v7 → v8): edge-trigger state for `scout_offline` Telegram.
        # Non-zero = "we're in an alerted-offline state"; 0 = either online
        # or never-alerted. Survives hub restarts so we don't re-alert on
        # reboot while a scout is still dark.
        ("last_offline_alert_ts", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in existing_cols:
            con.execute(f"ALTER TABLE scouts ADD COLUMN {col} {decl}")
    con.execute("""
        CREATE TABLE IF NOT EXISTS findings (
            id           TEXT PRIMARY KEY,
            host         TEXT,
            cve_id       TEXT,
            package      TEXT,
            version      TEXT,
            fixed_version TEXT,
            severity     TEXT,
            cvss         REAL,
            source_type  TEXT,
            source_ref   TEXT,
            description  TEXT,
            found_at     INTEGER,
            status       TEXT DEFAULT 'open',
            tier         INTEGER DEFAULT 3,
            kev          INTEGER DEFAULT 0,
            last_fixed_ts INTEGER DEFAULT 0,
            last_seen_ts INTEGER DEFAULT 0,
            last_notified_ts INTEGER DEFAULT 0,
            internet_facing INTEGER DEFAULT 0,
            cve_alias TEXT,
            last_claim_ts INTEGER DEFAULT 0,
            absent_count INTEGER DEFAULT 0,
            auto_fixed_ts INTEGER DEFAULT 0,
            snooze_until_ts INTEGER DEFAULT 0
        )
    """)
    # Idempotent migrations for DBs created before each column existed.
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN tier INTEGER DEFAULT 3")
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN kev INTEGER DEFAULT 0")
    # BC-031: last_fixed_ts tracks when a finding first transitioned to fixed/
    # fixed_verified, so reconcile_scan can show "regressed since <date>" context
    # in the loud alarm. 0 = never fixed yet.
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN last_fixed_ts INTEGER DEFAULT 0")
    # BC-031 close-gap (breaking-change-in-planning discipline): legacy
    # `fixed`/`fixed_verified` rows written pre-BC-031 default last_fixed_ts=0,
    # which would render as "regressed since unknown" in the 🔥 notification
    # body if those CVEs ever reappear. Backfill from `found_at` — approximation
    # (the fix landed at or after the finding was found), but strictly better
    # than "unknown" for operator diffing against change logs.
    con.execute(
        "UPDATE findings SET last_fixed_ts = found_at "
        "WHERE status IN ('fixed','fixed_verified') AND last_fixed_ts = 0 AND found_at > 0"
    )
    # BC-034: last_seen_ts tracks the most recent scout cycle that still
    # reported this (host, cve, source_ref, package) tuple. Pre-BC-034 we
    # only persisted first-sighting via `found_at`. Legacy rows: backfill
    # from found_at (approximation — at least that scan definitely saw it).
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN last_seen_ts INTEGER DEFAULT 0")
    con.execute(
        "UPDATE findings SET last_seen_ts = found_at WHERE last_seen_ts = 0 AND found_at > 0"
    )
    # BC-035: last_notified_ts tracks the most recent reminder sent for this
    # finding (first-fire OR heartbeat). The heartbeat sweep uses it to avoid
    # re-poking too often. Legacy rows backfill from `found_at` (approximation —
    # the first notification happened near first-sighting).
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN last_notified_ts INTEGER DEFAULT 0")
    con.execute(
        "UPDATE findings SET last_notified_ts = found_at WHERE last_notified_ts = 0 AND found_at > 0"
    )
    # BC-030: internet_facing is 0 (False) for legacy rows — the pre-BC-030
    # hard-coded value. No backfill: the honest semantic is "unknown exposure,
    # defaulted conservatively to not-internet-facing", which is what the
    # legacy classifier assumed anyway.
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN internet_facing INTEGER DEFAULT 0")
    # BC-043: CVE alias for non-CVE primary ids (NULL by default; no backfill
    # because the related-id data isn't preserved in-schema for legacy rows).
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN cve_alias TEXT")
    # BC-066: last_claim_ts set when the operator taps [Fix now] under the
    # manual executor — records the intent, drives the 1h reminder sweep.
    # NULL / 0 = no outstanding claim; manual_claim_sweep ignores the row.
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN last_claim_ts INTEGER DEFAULT 0")
    # BC-086: counter + timestamp for the new `auto_fixed` status. absent_count
    # increments on each scan where this finding is absent; when it reaches
    # BEACONRY_AUTO_FIX_THRESHOLD the status flips to `auto_fixed` with
    # auto_fixed_ts recording when. BC-031 previously closed `open|regressed`
    # on first absence; BC-086 extends that to `snoozed|accepted` AND adds
    # the counter-based delay so transient scan glitches don't silently
    # resolve long-lived findings.
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN absent_count INTEGER DEFAULT 0")
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN auto_fixed_ts INTEGER DEFAULT 0")
    # BC-089: unix ts when snoozed finding should auto-re-open. 0 = no expiry
    # (either not snoozed, or pre-BC-089 legacy snooze). sweep SQL filters
    # `WHERE snooze_until_ts > 0 AND snooze_until_ts <= now` so legacy rows
    # stay snoozed indefinitely (preserves pre-BC-089 operator expectation).
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN snooze_until_ts INTEGER DEFAULT 0")
    # BC-105: lifecycle visibility.
    #   close_reason — populated when an auto-close path transitions the
    #     finding into a terminal status. Values: `post_absent` (BC-086
    #     POST-driven reconcile), `stale_scout` (BC-102 time-based
    #     reconcile), `operator` (manual `make set-status`). NULL for
    #     open / regressed / snoozed / accepted / first-fire findings.
    #   last_status_change_ts — unix ts of the most recent status write.
    #     Zero for pre-BC-105 rows (CLI renders as `—`).
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN close_reason TEXT")
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute(
            "ALTER TABLE findings ADD COLUMN last_status_change_ts INTEGER NOT NULL DEFAULT 0"
        )
    # BC-117: cross_repo_hint carries the awaiting_upstream metadata when a
    # finding's source_ref matches BEACONRY_CROSSREPO_SOURCES. JSON blob
    # stored as TEXT: {"repo": "...", "issue_url": "...", "policy_key": "..."}.
    # NULL for findings that aren't awaiting_upstream — including legacy rows
    # from pre-BC-117 hubs.
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("ALTER TABLE findings ADD COLUMN cross_repo_hint TEXT")
    # BC-036: digest cadence state — per-host last-sent + content hash. Separate
    # table (not a column on `findings`) because the state is per-host, not
    # per-finding.
    con.execute("""
        CREATE TABLE IF NOT EXISTS digest_state (
            host         TEXT PRIMARY KEY,
            last_sent_ts INTEGER NOT NULL,
            last_hash    TEXT NOT NULL
        )
    """)
    # BC-104: persistent retry queue for failed Telegram deliveries. Keyed by
    # (finding_id, kind) so repeat failures on the same alert coalesce
    # (operator doesn't get N stacked copies of the same message when
    # Telegram recovers). `payload` holds the JSON-serialised arguments to
    # the adapter call so retry replays the same body.
    con.execute("""
        CREATE TABLE IF NOT EXISTS pending_notifications (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            finding_id      TEXT,
            kind            TEXT NOT NULL,
            payload         TEXT NOT NULL,
            attempts        INTEGER NOT NULL DEFAULT 0,
            next_retry_ts   INTEGER NOT NULL,
            last_error      TEXT,
            created_at      INTEGER NOT NULL,
            UNIQUE(finding_id, kind)
        )
    """)
    # BC-061: backfill scouts from findings so pre-BC-061 operators don't
    # start with an empty registry. Idempotent — ON CONFLICT skips rows
    # that already exist (e.g. a scout that posted after init_db ran).
    with contextlib.suppress(sqlite3.OperationalError):
        con.execute("""
            INSERT INTO scouts (host, first_seen_ts, last_posted_ts, last_sbom_count)
            SELECT host, COALESCE(MIN(found_at), 0), COALESCE(MAX(last_seen_ts), 0), 0
            FROM findings
            WHERE host IS NOT NULL AND host != ''
            GROUP BY host
            ON CONFLICT(host) DO NOTHING
        """)
    # BC-123: durable pipeline-integrity state. Two tables: per-host cache
    # of the most recent scan_integrity's claimed hashes (survives restart
    # so the next heartbeat still cross-checks), and a key-value counter
    # store for `pipeline_integrity_mismatches`. Pure additive; no backfill
    # needed (counter starts at 0, cache starts empty).
    con.execute("""
        CREATE TABLE IF NOT EXISTS integrity_state (
            host             TEXT PRIMARY KEY,
            iteration_hash   TEXT,
            transfer_hash    TEXT,
            last_updated_ts  INTEGER NOT NULL
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS integrity_counters (
            key   TEXT PRIMARY KEY,
            value INTEGER NOT NULL
        )
    """)
    # BC-132: sidecar audit index for indexed-fast /audit* queries.
    # audit.log stays the durable append-only JSONL truth; this table
    # mirrors every event with query-indexable columns so even rare-
    # event queries at high scale resolve in <100ms. Rebuildable from
    # audit.log if lost.
    con.execute("""
        CREATE TABLE IF NOT EXISTS audit_index (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          INTEGER NOT NULL,
            event       TEXT NOT NULL,
            host        TEXT,
            finding_id  TEXT,
            cve_id      TEXT,
            body        TEXT NOT NULL
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_audit_event_ts ON audit_index(event, ts DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_index(ts DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_audit_host_ts ON audit_index(host, ts DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_audit_finding ON audit_index(finding_id)")
    # BC-062: stamp the DB with the schema version we just migrated to.
    con.execute(f"PRAGMA user_version = {EXPECTED_SCHEMA_VERSION}")


def save_finding(f: Finding, *, now_ts: int | None = None) -> bool:
    """Insert finding. Returns True if new (not a duplicate).

    `now_ts` injected for BC-038 scenarios; defaults to real clock.

    BC-117: if `f.source_ref` matches a `BEACONRY_CROSSREPO_SOURCES`
    policy entry, the insert lands with `status='awaiting_upstream'` +
    `cross_repo_hint` JSON instead of the default `open`. Caller can
    check the hint via `load_cross_repo_hint(f.id)` to route the
    Telegram body. No policy match → pre-BC-117 path, unchanged.
    """
    ts = now_ts if now_ts is not None else int(time.time())
    # BC-117: check cross-repo policy. First-match-wins (operator orders
    # specific-before-general in the env var).
    policy = _match_crossrepo_policy(f.source_ref)
    if policy is not None:
        status = "awaiting_upstream"
        issue_url = _build_issue_url(
            policy["issue_template"],
            cve_id=f.cve_id,
            package=f.package,
            source_ref=f.source_ref,
        )
        hint = {
            "repo": policy["repo"],
            "issue_url": issue_url,
            "policy_key": policy["glob"],
        }
        hint_json: str | None = json.dumps(hint, sort_keys=True)
    else:
        status = "open"
        hint_json = None
    con = sqlite3.connect(DB_PATH)
    try:
        con.execute(
            """INSERT OR IGNORE INTO findings
               (id, host, cve_id, package, version, fixed_version, severity,
                cvss, source_type, source_ref, description, found_at, tier, kev,
                internet_facing, last_seen_ts, last_notified_ts, cve_alias,
                status, cross_repo_hint, last_status_change_ts)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f.id,
                f.host,
                f.cve_id,
                f.package,
                f.version,
                f.fixed_version,
                f.severity,
                f.cvss,
                f.source_type,
                f.source_ref,
                f.description,
                ts,
                f.tier,
                1 if f.kev else 0,
                1 if f.internet_facing else 0,
                # BC-035 close-gap (surfaced by BC-038 s08): seed last_seen_ts
                # and last_notified_ts to `now` on first write. Pre-BC-038 the
                # defaults were 0, which worked IFF init_db's backfill ran
                # between save_finding and the first heartbeat sweep — true in
                # prod (hub restart → migration) but false in scenarios + any
                # scan on a long-running hub. Seeding here makes the semantic
                # robust across both.
                ts,
                ts,
                f.cve_alias,  # BC-043
                status,  # BC-117
                hint_json,  # BC-117
                ts,  # BC-105 last_status_change_ts seeded on insert
            ),
        )
        new_row = con.execute("SELECT changes()").fetchone()[0] > 0
        con.commit()
    finally:
        con.close()
    # BC-029: new finding → audit entry. Idempotent inserts don't double-log.
    if new_row:
        audit_details = {
            "finding_id": f.id,
            "cve_id": f.cve_id,
            "host": f.host,
            "source_ref": f.source_ref,
            "tier": f.tier,
            "kev": f.kev,
            "cvss": f.cvss,
            "internet_facing": f.internet_facing,  # BC-030
            "cve_alias": f.cve_alias,  # BC-043
        }
        # BC-117: enrich audit with policy_key on cross-repo matches.
        if policy is not None:
            audit_details["cross_repo_policy_key"] = policy["glob"]
            audit_details["cross_repo_repo"] = policy["repo"]
        _audit.append("finding_ingested", **audit_details)
    return new_row


def load_cross_repo_hint(finding_id: str) -> dict | None:
    """BC-117: return the `cross_repo_hint` JSON payload for a finding,
    or None if the finding has no hint (default path) / doesn't exist."""
    con = sqlite3.connect(DB_PATH)
    try:
        try:
            row = con.execute(
                "SELECT cross_repo_hint FROM findings WHERE id=?",
                (finding_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    finally:
        con.close()
    if row is None or row[0] is None:
        return None
    try:
        parsed = json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def load_finding(finding_id: str) -> Finding | None:
    con = sqlite3.connect(DB_PATH)
    row = con.execute(
        "SELECT id,host,cve_id,package,version,fixed_version,severity,"
        "cvss,source_type,source_ref,description,tier,kev,internet_facing,"
        "cve_alias "
        "FROM findings WHERE id=?",
        (finding_id,),
    ).fetchone()
    con.close()
    if row is None:
        return None
    # Trailing INTEGER columns coerce to bool; cve_alias passes through (may be None).
    *head, kev_int, if_int, cve_alias = row
    return Finding(
        *head,
        kev=bool(kev_int),
        internet_facing=bool(if_int),
        cve_alias=cve_alias,
    )


class FindingNotFound(Exception):
    """BC-058: raised by set_status when finding_id has no row in the DB.

    Pre-BC-058 the UPDATE was a silent no-op and set_status still wrote
    a status_change audit event — a correctness landmine for every
    caller that didn't pre-check with load_finding. Raising surfaces
    the drift immediately.
    """


# BC-116: canonical status set — gated by `set_status` and documented
# here so new values arrive via a story, not a drive-by string literal.
# - open / snoozed / accepted: operator-visible, awaiting action.
# - fixing: transient — set before EXECUTOR.execute, cleared after.
# - fixed / fixed_verified: terminal, operator-driven.
# - verification_failed: post-fix probe failed; operator action needed.
# - auto_fixed: terminal, reconcile-driven (BC-086).
# - regressed: non-terminal, was fixed/auto_fixed + reappeared.
# - rolled_back: terminal, post-rollback (ExecutorPlugin.undo path —
#   future BC adds the transition; status is reserved now).
# - awaiting_upstream: non-terminal (BC-117), source_ref matched a
#   BEACONRY_CROSSREPO_SOURCES policy entry. Fix lives in another
#   repo; BC-086 absent-reconcile closes when operator re-pulls.
_VALID_STATUSES: frozenset[str] = frozenset(
    {
        "open",
        "fixing",
        "fixed",
        "fixed_verified",
        "verification_failed",
        "regressed",
        "snoozed",
        "accepted",
        "auto_fixed",
        "rolled_back",
        "awaiting_upstream",
    }
)


def set_status(finding_id: str, status: str, *, source: str = "telegram") -> None:
    """BC-058: mutate a finding's status, emit a rich audit event.

    Payload shape matches the BC-055 PATCH /findings/{id} handler so
    `make audit` enrichment is uniform regardless of mutation path:
    `{finding_id, host, cve_id, old_status, new_status, source}`.

    BC-116: validate `status` against `_VALID_STATUSES` — raise ValueError
    on an unknown value so a typo in a caller doesn't silently land a
    nonsense string in the DB.

    Raises `FindingNotFound` when the id has no row.
    Raises `ValueError` when `status` is not in `_VALID_STATUSES`.
    """
    if status not in _VALID_STATUSES:
        raise ValueError(f"BC-116: unknown status {status!r}; valid: {sorted(_VALID_STATUSES)}")
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute(
            "SELECT host, cve_id, status FROM findings WHERE id = ?",
            (finding_id,),
        ).fetchone()
        if row is None:
            raise FindingNotFound(finding_id)
        host, cve_id, old_status = row
        now = int(time.time())
        # BC-031: record when the fix landed so reconcile_scan can display
        # "regressed since <date>" if the finding ever reappears.
        # BC-105: stamp last_status_change_ts + close_reason='operator' when
        # transitioning to a terminal state (fixed / fixed_verified / accepted).
        close_reason = "operator" if status in ("fixed", "fixed_verified", "accepted") else None
        if status in ("fixed", "fixed_verified"):
            con.execute(
                "UPDATE findings SET status=?, last_fixed_ts=?, "
                "close_reason=?, last_status_change_ts=? WHERE id=?",
                (status, now, close_reason, now, finding_id),
            )
        else:
            con.execute(
                "UPDATE findings SET status=?, close_reason=?, last_status_change_ts=? WHERE id=?",
                (status, close_reason, now, finding_id),
            )
        con.commit()
    finally:
        con.close()
    # BC-029/BC-058: operator-visible state transition. Shape mirrors BC-055 PATCH.
    _audit.append(
        "status_change",
        finding_id=finding_id,
        host=host,
        cve_id=cve_id,
        old_status=old_status,
        new_status=status,
        source=source,
    )


def _load_last_seen(finding_id: str) -> int | None:
    """BC-087: pull `last_seen_ts` for one finding so notify*() can pass it
    through to format_*. Returns None when the row is missing OR the column
    is 0 (unseen since BC-034) — `format_last_seen` treats both as
    'no info, skip the Last-seen line'."""
    try:
        con = sqlite3.connect(DB_PATH)
    except sqlite3.OperationalError:
        return None
    try:
        row = con.execute("SELECT last_seen_ts FROM findings WHERE id=?", (finding_id,)).fetchone()
    except sqlite3.OperationalError:
        # init_db hasn't run yet — nothing to read.
        return None
    finally:
        con.close()
    if row is None or not row[0]:
        return None
    return int(row[0])


def bump_last_seen(host: str, scanned_ids: set[str], *, now_ts: int | None = None) -> None:
    """BC-034: update `last_seen_ts` for every DB finding whose id scout
    still reported in the current scan.

    Independent of RECONCILE_ENABLED — this is pure inventory bookkeeping,
    not an operator-visible state change. The reminder/heartbeat features
    that will consume this data (future BCs) each have their own opt-out.

    No-op for empty scanned_ids. Scoped to host so a scan from host-a
    cannot touch host-b bookkeeping (parity with reconcile_scan).
    `now_ts` injected for BC-038 scenarios; defaults to real clock."""
    if not scanned_ids:
        return
    ts = now_ts if now_ts is not None else int(time.time())
    con = sqlite3.connect(DB_PATH)
    try:
        placeholders = ",".join("?" * len(scanned_ids))
        # BC-086: also reset absent_count so a finding that reappears in a
        # single scan clears its auto-fix progress; the counter only ever
        # grows across uninterrupted absences.
        con.execute(
            f"UPDATE findings SET last_seen_ts = ?, absent_count = 0 "
            f"WHERE host = ? AND id IN ({placeholders})",
            (ts, host, *scanned_ids),
        )
        affected = con.total_changes
        con.commit()
        # BC-086 diagnostic (BC-087: DEBUG, opt-in via BEACONRY_LOG_LEVEL=DEBUG).
        # Helps correlate with reconcile's absent list when debugging the counter.
        log.debug(
            "BC-086 bump_last_seen host=%s scanned_ids=%d rows_updated=%d",
            host,
            len(scanned_ids),
            affected,
        )
    except sqlite3.OperationalError:
        # Cold boot / init_db hasn't run — nothing to update.
        pass
    finally:
        con.close()


def reconcile_scan(
    host: str, scanned_ids: set[str]
) -> tuple[list[Finding], list[Finding], list[Finding]]:
    """BC-031 + BC-086: diff current scan against DB.

    Returns (regressed_from_fix, auto_fixed, regressed_from_auto_fix).

    State transitions (BC-086 extends BC-031's scope + adds counter):

      - open | regressed | snoozed | accepted  + absent:
          bump absent_count. If absent_count ≥ AUTO_FIX_THRESHOLD →
          flip status='auto_fixed', record auto_fixed_ts, emit
          `finding_auto_fixed` audit event. Silent (no Telegram).
      - fixed | fixed_verified              + present:
          flip status='regressed', loud "🔥 FIX REGRESSED" alert,
          emit `regressed` audit event (BC-031 original behaviour).
      - auto_fixed                          + present:
          flip status='regressed', **distinct** "🔥 AUTO-FIX REGRESSED"
          alert, emit `regressed_from_auto_fix` audit event.
      - fixed | regressed                   + absent:
          unchanged (operator decisions stay operator-owned).

    The three return lists route to distinct notifier paths:
        regressed_from_fix        → existing BC-031 FIX REGRESSED message
        auto_fixed                → no notification (silent close)
        regressed_from_auto_fix   → new BC-086 AUTO-FIX REGRESSED message

    If RECONCILE_ENABLED is False, returns three empty lists.
    """
    if not RECONCILE_ENABLED:
        return [], [], []
    # BC-086 diagnostic (BC-087: DEBUG, opt-in via BEACONRY_LOG_LEVEL=DEBUG).
    # Entry line so the per-finding lines below have context.
    log.debug(
        "BC-086 reconcile ENTER host=%s scanned_ids_count=%d threshold=%d",
        host,
        len(scanned_ids),
        AUTO_FIX_THRESHOLD,
    )
    con = sqlite3.connect(DB_PATH)
    # BC-114: wrap the SELECT + per-row UPDATEs in a BEGIN IMMEDIATE so a
    # concurrent save_finding / bump_last_seen can't interleave between the
    # read and the write. Pre-BC-114 a race could silently auto-close a
    # finding that another scan had just re-observed (TOCTOU). Setting
    # `isolation_level=None` disables Python's implicit transaction so our
    # explicit BEGIN IMMEDIATE / COMMIT is authoritative. BEGIN IMMEDIATE
    # grabs a reserved (write) lock immediately — other readers still see
    # the pre-transaction snapshot; other writers block until we COMMIT.
    con.isolation_level = None
    try:
        try:
            con.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            # Another writer holds the lock past the default 5s timeout.
            # Skip this reconcile cycle — the next one will retry; no
            # auto-close misfires in the interim.
            log.warning(
                "BC-114: reconcile_scan could not acquire write lock (%s); skipping cycle",
                e,
            )
            return [], [], []
        try:
            # BC-086: widen scope to snoozed + accepted; add
            # absent_count + auto_fixed_ts columns to the row payload.
            # BC-117: awaiting_upstream findings also participate — when
            # the operator re-pulls the fixed upstream image, absent
            # reconcile closes them via the same post_absent path.
            rows = con.execute(
                "SELECT id, host, cve_id, package, version, fixed_version, severity, cvss, "
                "source_type, source_ref, description, tier, kev, status, last_fixed_ts, "
                "absent_count, auto_fixed_ts "
                "FROM findings WHERE host=? AND status IN "
                "('open', 'fixed', 'fixed_verified', 'regressed', 'snoozed', "
                "'accepted', 'auto_fixed', 'awaiting_upstream')",
                (host,),
            ).fetchall()
        except sqlite3.OperationalError:
            # Cold boot / init_db hasn't run yet — nothing to reconcile.
            with contextlib.suppress(sqlite3.OperationalError):
                con.execute("ROLLBACK")
            return [], [], []

        regressed_from_fix: list[Finding] = []
        auto_fixed_closes: list[Finding] = []
        regressed_from_auto_fix: list[Finding] = []
        now = int(time.time())

        for row in rows:
            fid = row[0]
            status = row[13]
            last_fixed_ts = row[14] or 0
            absent_count = row[15] or 0
            auto_fixed_ts = row[16] or 0
            in_scan = fid in scanned_ids
            finding = Finding(
                id=row[0],
                host=row[1],
                cve_id=row[2],
                package=row[3],
                version=row[4],
                fixed_version=row[5],
                severity=row[6],
                cvss=row[7],
                source_type=row[8],
                source_ref=row[9],
                description=row[10] or "",
                tier=row[11],
                kev=bool(row[12]),
            )

            # BC-086 diagnostic (BC-087: DEBUG, opt-in via BEACONRY_LOG_LEVEL=DEBUG).
            # Per-finding decision log — essential for debugging but too noisy
            # at INFO (one line per finding per scan per host).
            log.debug(
                "BC-086 reconcile fid=%s status=%s absent_count=%d in_scan=%s",
                fid,
                status,
                absent_count,
                in_scan,
            )

            # BC-086: counter-based auto-fix for open/regressed/snoozed/accepted.
            # BC-117: awaiting_upstream also auto-closes on absence — when the
            # operator re-pulls the fixed upstream image, next scan drops the
            # CVE and absent_count climbs toward THRESHOLD.
            if (
                status in ("open", "regressed", "snoozed", "accepted", "awaiting_upstream")
                and not in_scan
            ):
                new_count = absent_count + 1
                if new_count >= AUTO_FIX_THRESHOLD:
                    # BC-105: stamp close_reason + last_status_change_ts.
                    con.execute(
                        "UPDATE findings SET status='auto_fixed', "
                        "auto_fixed_ts=?, absent_count=?, "
                        "close_reason='post_absent', last_status_change_ts=? "
                        "WHERE id=?",
                        (now, new_count, now, fid),
                    )
                    auto_fixed_closes.append(finding)
                    _audit.append(
                        "finding_auto_fixed",
                        finding_id=fid,
                        prev_status=status,
                        cve_id=finding.cve_id,
                        absent_scans=new_count,
                        threshold=AUTO_FIX_THRESHOLD,
                    )
                else:
                    con.execute(
                        "UPDATE findings SET absent_count=? WHERE id=?",
                        (new_count, fid),
                    )
            # BC-031 regression (operator-initiated fix): distinct message.
            elif status in ("fixed", "fixed_verified") and in_scan:
                con.execute(
                    "UPDATE findings SET status='regressed', absent_count=0 WHERE id=?",
                    (fid,),
                )
                regressed_from_fix.append(finding)
                _audit.append(
                    "regressed",
                    finding_id=fid,
                    prev_status=status,
                    cve_id=finding.cve_id,
                    last_fixed_ts=last_fixed_ts,
                    regressed_ts=now,
                )
            # BC-086: auto-fix regression → distinct audit event + loud alert.
            elif status == "auto_fixed" and in_scan:
                con.execute(
                    "UPDATE findings SET status='regressed', absent_count=0 WHERE id=?",
                    (fid,),
                )
                regressed_from_auto_fix.append(finding)
                _audit.append(
                    "regressed_from_auto_fix",
                    finding_id=fid,
                    prev_status="auto_fixed",
                    cve_id=finding.cve_id,
                    auto_fixed_ts=auto_fixed_ts,
                    regressed_ts=now,
                )

        # BC-114: explicit COMMIT (isolation_level=None disables auto-commit).
        # Any uncaught exception in the iteration above falls through to the
        # `finally` → ROLLBACK, leaving the DB consistent with the pre-reconcile
        # snapshot.
        con.execute("COMMIT")
        return regressed_from_fix, auto_fixed_closes, regressed_from_auto_fix
    except Exception:
        with contextlib.suppress(sqlite3.OperationalError):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def get_status(finding_id: str) -> str | None:
    """Return the current status for a finding id, or None if the row is missing."""
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT status FROM findings WHERE id=?", (finding_id,)).fetchone()
    con.close()
    return row[0] if row else None


# ── CVE matching ──────────────────────────────────────────────────────────────


async def run_grype(sbom: dict) -> list[dict]:
    if MOCK:
        from poc.mock_data import fixture_grype_matches

        return fixture_grype_matches()

    with tempfile.NamedTemporaryFile(suffix=".json", mode="w", delete=False) as f:
        json.dump(sbom, f)
        path = f.name
    try:
        proc = await asyncio.create_subprocess_exec(
            "grype",
            f"sbom:{path}",
            "-o",
            "json",
            "--quiet",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            log.warning("grype error: %s", stderr.decode()[:200])
            return []
        return json.loads(stdout).get("matches", [])
    except Exception as e:
        log.error("grype failed: %s", e)
        return []
    finally:
        os.unlink(path)


def extract_cvss(vuln: dict) -> float:
    best = 0.0
    for entry in vuln.get("cvss", []):
        score = entry.get("metrics", {}).get("baseScore", 0)
        best = max(best, float(score))
    return best


def make_id(host: str, cve_id: str, source_ref: str, package: str) -> str:
    key = f"{host}:{cve_id}:{source_ref}:{package}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _pick_cve_alias(primary_id: str, related_ids: list[str]) -> str | None:
    """BC-043: pick the first CVE-shaped id from `related_ids`.

    Returns None if primary IS a CVE (no alias needed) OR if no related id
    is CVE-shaped. First-match wins — grype's related order is stable.
    """
    if primary_id.upper().startswith("CVE-"):
        return None
    for rid in related_ids:
        if rid and rid.upper().startswith("CVE-"):
            return rid
    return None


async def process_sbom_entry(
    entry: dict,
    host: str,
    port_exposure: dict[str, bool] | None = None,
) -> list[Finding]:
    source_meta = entry.get("source_meta", {})
    sbom = entry.get("sbom", {})
    port_exposure = port_exposure or {}

    matches = await run_grype(sbom)
    findings = []

    for match in matches:
        vuln = match.get("vulnerability", {})
        artifact = match.get("artifact", {})
        cvss = extract_cvss(vuln)
        # BC-067: `vuln["id"]` previously raised KeyError on malformed grype
        # output (DB corruption, legacy advisory shape). The broad except at
        # `_ingest_candidates` swallowed it and the entire scan lost that
        # finding silently — the POC's one job (surface CVEs) was broken by
        # a single bad row. Skip the match with an audit event + log so the
        # drop is observable instead of invisible.
        cve_id = vuln.get("id")
        if not cve_id:
            log.warning(
                "BC-067: grype match missing vulnerability.id — skipping (artifact=%r)",
                artifact.get("name"),
            )
            _audit.append(
                "invalid_grype_match",
                host=host,
                artifact=artifact.get("name", ""),
                reason="missing vulnerability.id",
            )
            continue
        # BC-028: check KEV against primary id + grype's `relatedVulnerabilities`
        # aliases. Non-CVE primary ids (GO-*, GHSA-*) often have a CVE alias
        # that is in the KEV catalog; checking only the primary misses them.
        related_ids = [r.get("id", "") for r in match.get("relatedVulnerabilities", [])]
        is_kev = _kev.is_known_exploited_any([cve_id, *related_ids])

        # BC-023: KEV bypasses MIN_CVSS. The product thesis is "KEV is
        # empirical exploitation signal; CVSS is theoretical severity." A
        # CVSS-7.5 KEV CVE is more urgent than a CVSS-9.8 theoretical one.
        # Filtering by CVSS first would make Tier 0 unreachable below
        # MIN_CVSS, which is the exact bug BC-020 was supposed to prevent.
        if not is_kev and cvss < MIN_CVSS:
            # BC-123: per-CVE audit event so "where did my CVE go?" is a
            # grep away. Pre-BC-123 this was `continue` + no artifact.
            _audit.append(
                "finding_filtered",
                host=host,
                cve_id=cve_id,
                reason="min_cvss",
                cvss=cvss,
                min_cvss=MIN_CVSS,
            )
            continue
        if is_kev and cvss < MIN_CVSS:
            log.info(
                "BC-023: KEV %s bypassed MIN_CVSS filter (cvss=%.1f < %.1f)",
                cve_id,
                cvss,
                MIN_CVSS,
            )

        source_type = source_meta.get("type", "unknown")
        source_ref = source_meta.get("image") or artifact.get("name", "")
        # BC-068: grype occasionally returns `fix.versions: [""]` or
        # `[None]` (data artifact from legacy advisories). Filter blanks
        # so the renderer doesn't surface "Fixed version: (blank)" and
        # confuse operators ("is there a fix or not?").
        fix_versions = [
            v.strip() for v in (vuln.get("fix", {}).get("versions") or []) if v and v.strip()
        ]
        # BC-030: honour the operator toggle. When disabled, we throw away scout's
        # exposure data and classify as pre-BC-030 — Tier 1 unreachable, all findings
        # fall through to the CVSS tier below.
        is_internet_facing = INTERNET_FACING_DETECTION_ENABLED and bool(
            port_exposure.get(source_ref, False)
        )
        # BC-043: resolve the CVE alias from `relatedVulnerabilities` for
        # non-CVE primary ids (`GO-*`, `GHSA-*`, …). Lets operators cross-
        # reference NVD / GitHub advisories AND makes the KEV paper trail
        # visible when primary is non-CVE.
        cve_alias = _pick_cve_alias(cve_id, related_ids)
        # Build a provisional finding so classify_tier gets the real CVSS/severity.
        f = Finding(
            id=make_id(host, cve_id, source_ref, artifact.get("name", "")),
            host=host,
            cve_id=cve_id,
            package=artifact.get("name", ""),
            version=artifact.get("version", ""),
            fixed_version=fix_versions[0] if fix_versions else "not available",
            severity=vuln.get("severity", "Unknown"),
            cvss=cvss,
            source_type=source_type,
            source_ref=source_ref,
            description=(vuln.get("description") or "")[:200],
            kev=is_kev,
            internet_facing=is_internet_facing,
            cve_alias=cve_alias,
        )
        # BC-020 + BC-030: wire the urgency ladder with real internet_facing.
        # KEV presence trumps everything per the Tier 0 rule.
        f.tier = _urgency.classify_tier(f, kev=is_kev, internet_facing=is_internet_facing)
        findings.append(f)

    return findings


# ── Verification ──────────────────────────────────────────────────────────────


async def verify_fix(finding: Finding) -> bool:
    """Re-scan after fix. Returns True if the CVE is no longer present.

    BC-033: scans the SAME source_ref the operator ran — not a hardcoded
    `:latest`. Pre-BC-033 this hardcoded `:latest` was correct because the
    pre-BC-014 fix flow pulled `:latest` as "the fix". BC-014 switched to
    same-track pull (`nginx:1.24` stays `nginx:1.24`), but verify_fix wasn't
    updated. Result: operator who tapped Fix on `nginx:1.24` got verification
    against `nginx:latest` — misleading signal, often outright wrong.

    Post-BC-033: `syft <source_ref>` + grype match the actual tag the operator
    is running. For frozen tags where upstream has no fix, this will reliably
    return False (CVE still present) — honest signal that pairs with BC-032's
    `❌ unlikely` viability indicator.
    """
    if MOCK:
        return True

    if finding.source_type != "docker":
        return True  # can't auto-verify non-docker in POC

    proc = await asyncio.create_subprocess_exec(
        "syft",
        finding.source_ref,
        "-o",
        "syft-json",
        "--quiet",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        log.warning("syft re-scan failed: %s", stderr.decode()[:200])
        return False

    try:
        sbom = json.loads(stdout)
    except json.JSONDecodeError:
        return False

    matches = await run_grype(sbom)
    for match in matches:
        if (
            match.get("vulnerability", {}).get("id") == finding.cve_id
            and match.get("artifact", {}).get("name") == finding.package
        ):
            return False  # still present

    return True


# ── Telegram ──────────────────────────────────────────────────────────────────


def _severity_line(finding: Finding, emoji: str, esc) -> str:
    """BC-043: single-source severity line used by all three format functions.

    Shape:
        CVE primary                → `🔴 Critical — CVE-2026-X`
        Non-CVE primary + alias    → `🔴 Critical — GO-2026-X · CVE-2024-Y`
        Non-CVE primary + no alias → `🔴 Critical — GO-2026-X · no CVE alias`

    Keeps the pre-BC-043 `<b>Critical — <id></b>` bolding for the primary
    so existing tests that assert on the bold run keep passing; the alias
    suffix lives outside the bold.
    """
    base = f"{emoji} <b>{esc(finding.severity)} — {esc(finding.cve_id)}</b>"
    if finding.cve_id.upper().startswith("CVE-"):
        return base
    if finding.cve_alias:
        return f"{base} · <code>{esc(finding.cve_alias)}</code>"
    return f"{base} · <i>no CVE alias</i>"


def is_multi_host_inventory() -> bool:
    """BC-057: True when the findings table has ≥2 distinct host values.

    Flips the notification lead from the severity line to a dedicated
    host prefix so operators running multi-host scouts see "where is
    this?" immediately. Zero visual regression for single-host operators.
    """
    if not DB_PATH.exists():
        return False
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT COUNT(DISTINCT host) FROM findings").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return bool(row and row[0] and row[0] > 1)


def format_notification(
    finding: Finding,
    *,
    multi_host: bool | None = None,
    last_seen_ts: int | None = None,
) -> str:
    """Build the message body in Telegram HTML (parse_mode='HTML').

    HTML is used instead of legacy Markdown because Markdown v1 has no escape
    syntax — any raw `*`, `_`, backtick, or `[` in a CVE description would
    break parsing. HTML needs only `<`, `>`, `&` escaped via html.escape.
    """
    import html

    emoji = {"Critical": "🔴", "High": "🟠", "Medium": "🟡"}.get(finding.severity, "⚪")
    # BC-066: single-executor policy (BEACONRY_EXECUTOR). ManualAdapter is
    # the default; docker is opt-in.
    fix_cmd = EXECUTOR.describe(finding)

    def esc(s: str) -> str:
        return html.escape(s, quote=False)

    lines: list[str] = []
    # BC-057: lead with host when the hub has findings from ≥2 distinct
    # hosts. Single-host inventories keep today's format unchanged.
    # BC-058: caller may pass `multi_host` as a hint to skip the DB
    # lookup when rendering a batch (digest, sweep). None → DB lookup.
    is_multi = multi_host if multi_host is not None else is_multi_host_inventory()
    if is_multi:
        lines.append(f"🖥️ <code>{esc(finding.host)}</code>")
    # BC-020: Tier 0 (KEV) gets a visually distinct header above the severity row.
    if finding.tier == 0:
        lines.append("🚨 <b>KEV — EXPLOITED IN THE WILD</b>")
        # BC-043: when the primary is non-CVE, surface the alias prominently
        # under the KEV header so the CISA paper trail is unmissable.
        if finding.cve_alias and not finding.cve_id.upper().startswith("CVE-"):
            lines.append(f"<i>via {esc(finding.cve_alias)}</i>")
    # BC-030: Tier 1 (CVSS≥9 + internet-facing) gets its own header. Falls
    # below KEV so operator still sees the strongest signal first on Tier 0 rows.
    if finding.tier == 1:
        lines.append("🌐 <b>INTERNET-FACING — Tier 1</b>")
    lines.extend(
        [
            _severity_line(finding, emoji, esc),
            f"CVSS: <code>{finding.cvss:.1f}</code> · Host: <code>{esc(finding.host)}</code>",
            f"Target: <code>{esc(finding.source_ref)}</code> ({esc(finding.source_type)})",
            _package_fix_line(finding, esc),
            # BC-032: tell the operator whether tapping Fix will likely help.
            _viability_line(finding),
        ]
    )
    # BC-086: Last-seen line injected between header block and description
    # so the operator can tell if the alert is live-right-now (first-fire)
    # or long-standing (heartbeat / reminder / regression context).
    if last_seen_ts is not None:
        last_seen_line = format_last_seen(last_seen_ts)
        if last_seen_line:
            lines.append(last_seen_line)
    if finding.description:
        desc = esc(finding.description[:160])
        lines.append(f"\n<i>{desc}</i>")
    lines.append(f"\n<code>{esc(fix_cmd)}</code>")
    return "\n".join(lines)


def format_awaiting_upstream(finding: Finding, hint: dict) -> str:
    """BC-117: Telegram body for findings whose fix lives in another repo.

    Uses parse_mode='HTML'. Distinct lead emoji (🤝) + repo reference so
    operators distinguish this at a glance from the normal fix path.
    `hint` is the dict returned by `load_cross_repo_hint` — carries
    `{repo, issue_url, policy_key}`.
    """
    import html

    emoji = {"Critical": "🔴", "High": "🟠", "Medium": "🟡"}.get(finding.severity, "⚪")

    def esc(s: str) -> str:
        return html.escape(s, quote=False)

    lines: list[str] = ["🤝 <b>Awaiting upstream</b>"]
    # KEV / Tier 1 headers still apply even when awaiting upstream — the
    # severity signal matters regardless of who owns the fix.
    if finding.tier == 0:
        lines.append("🚨 <b>KEV — EXPLOITED IN THE WILD</b>")
        if finding.cve_alias and not finding.cve_id.upper().startswith("CVE-"):
            lines.append(f"<i>via {esc(finding.cve_alias)}</i>")
    if finding.tier == 1:
        lines.append("🌐 <b>INTERNET-FACING — Tier 1</b>")
    lines.extend(
        [
            _severity_line(finding, emoji, esc),
            f"CVSS: <code>{finding.cvss:.1f}</code> · Host: <code>{esc(finding.host)}</code>",
            f"Target: <code>{esc(finding.source_ref)}</code> ({esc(finding.source_type)})",
            _package_fix_line(finding, esc),
        ]
    )
    if finding.description:
        desc = esc(finding.description[:160])
        lines.append(f"\n<i>{desc}</i>")
    lines.append(f"\n<i>Fix lives in upstream repo</i> <code>{esc(hint.get('repo') or '?')}</code>")
    policy_key = hint.get("policy_key") or ""
    if policy_key:
        lines.append(f"<i>Policy:</i> <code>{esc(policy_key)}</code>")
    return "\n".join(lines)


def _has_upstream_fix(finding: Finding) -> bool:
    """BC-032 close-gap: 'not available' is the sentinel process_sbom_entry
    writes when grype's `fix.versions` is empty. Any heuristic that reasons
    about 'the fix version' must guard this case first — otherwise the
    reason text inlines 'not available' as if it were a real version."""
    return bool(finding.fixed_version) and finding.fixed_version != "not available"


def assess_fix_viability(finding: Finding) -> tuple[str, str]:
    """BC-032: give the operator a quick signal whether `🔧 Fix` is likely to work.

    Returns (label, reason) where label is one of 'likely', 'unlikely', 'unknown'.

    Heuristic (not a guarantee — grype's `fix.versions` isn't always accurate):

      - No upstream fix available (grype returns `not available`) → **unlikely**:
        regardless of tag mutability, Fix can't pull a patch that doesn't exist.
      - docker + `:latest|main|stable|edge|nightly` → **likely**: mutable tag,
        pulling fetches the current upstream which should include the fix.
      - docker + frozen semver tag (`:1.24`, `:16-alpine`, `:1.24.0`) → **unlikely**:
        BC-014 same-track pull returns the same bits; a frozen tag won't drift
        to a fixed version. Operator needs to edit the compose to a newer tag.
      - alpm + fixed_version != current version → **likely**: `sudo pacman -Syu`
        will pull the fixed version from the Arch repos.
      - alpm + no fixed_version info → **unlikely** (vendor hasn't patched).
      - Anything else (python, etc.) → **unknown**.
    """
    # Guard first: no upstream fix exists → Fix cannot help regardless of tag.
    if not _has_upstream_fix(finding):
        return (
            "unlikely",
            "no upstream fix available yet — the vendor hasn't released a patched version",
        )
    if finding.source_type == "docker":
        tag = finding.source_ref.rsplit(":", 1)[-1] if ":" in finding.source_ref else "latest"
        mutable_tags = {"latest", "main", "stable", "edge", "nightly"}
        if tag.lower() in mutable_tags:
            return (
                "likely",
                f"mutable tag '{tag}' — next pull fetches current upstream",
            )
        if re.match(r"^\d+(\.\d+)*(-[\w.]+)?$", tag):
            return (
                "unlikely",
                f"frozen tag '{tag}' — pulling returns the same bits; "
                f"edit compose to use a newer tag that ships {finding.fixed_version}",
            )
        return (
            "unknown",
            f"tag '{tag}' — mutability can't be inferred automatically",
        )
    if finding.source_type == "alpm":
        return (
            "likely",
            f"upstream repo has {finding.fixed_version}; `sudo pacman -Syu` pulls it",
        )
    return "unknown", f"viability heuristic doesn't cover source_type '{finding.source_type}'"


def _package_fix_line(finding: Finding, esc) -> str:
    """BC-032 close-gap: render the Package line, replacing grype's
    `not available` sentinel with human-readable phrasing so the body
    doesn't say 'fixed in not available'."""
    pkg_version = f"{esc(finding.package)} {esc(finding.version)}"
    if _has_upstream_fix(finding):
        return (
            f"Package: <code>{pkg_version}</code> → fixed in "
            f"<code>{esc(finding.fixed_version)}</code>"
        )
    return f"Package: <code>{pkg_version}</code> — <i>no upstream fix available yet</i>"


def _viability_line(finding: Finding) -> str:
    """Render the viability assessment as one HTML line for the notification body."""
    import html

    label, reason = assess_fix_viability(finding)
    marker = {"likely": "✅", "unlikely": "❌", "unknown": "❓"}[label]
    return f"Fix viability: {marker} <b>{label}</b> — <i>{html.escape(reason, quote=False)}</i>"


def _render_mock_telegram(text: str) -> str:
    """Render a Telegram message as a boxed stdout notification."""
    width = max((len(line) for line in text.splitlines()), default=0) + 2
    width = max(width, 60)
    top = "    ╭" + "─" * width + "╮"
    bot = "    ╰" + "─" * width + "╯"
    body = "\n".join(f"    │ {line.ljust(width - 1)}│" for line in text.splitlines())
    # BC-089: mock-renderer reflects the configurable snooze keyboard so the
    # printed demo + tests stay in sync with what Telegram actually shows.
    snooze_labels = " ".join(f"[⏰ {_snooze_button_label(h)}]" for h in SNOOZE_DEFAULT_HOURS)
    buttons = f"      Inline keyboard: [🔧 Fix now] {snooze_labels} [✅ Accept risk]"
    return "\n".join([top, body, bot, buttons])


def format_last_seen(last_seen_ts: int, *, now_ts: int | None = None) -> str:
    """BC-086: human-readable "Last seen: Xh ago" line injected into every
    finding notification. Returns the empty string if last_seen_ts is 0 or
    very recent (<30 s); that indicates the finding is live right now
    and the line would add noise."""
    if not last_seen_ts:
        return ""
    now = now_ts if now_ts is not None else int(time.time())
    delta = max(0, now - last_seen_ts)
    if delta < 30:
        return "Last seen: just now"
    if delta < 3600:
        return f"Last seen: {delta // 60}m ago"
    if delta < 86400:
        return f"Last seen: {delta // 3600}h ago"
    days = delta // 86400
    return f"Last seen: {days}d ago"


def format_auto_fix_regression(
    finding: Finding, auto_fixed_ts: int, *, last_seen_ts: int | None = None
) -> str:
    """BC-086: distinct 🔥 message for a CVE that was closed by the
    counter-based auto-fix (BC-086) and then came back in a later scan.

    Critically distinct from `format_regression` (operator-initiated fix
    regression) so the operator can tell which process reclosed the
    finding: a human tap + verified scan, or the system inferring
    mitigation from scan absence. Different root-cause investigation
    paths — don't collapse the message."""
    import datetime
    import html

    def esc(s: str) -> str:
        return html.escape(s, quote=False)

    auto_date = (
        datetime.datetime.fromtimestamp(auto_fixed_ts).strftime("%Y-%m-%d")
        if auto_fixed_ts
        else "unknown"
    )
    primary_display = f"<b>{esc(finding.cve_id)}</b>"
    if not finding.cve_id.upper().startswith("CVE-"):
        if finding.cve_alias:
            primary_display += f" · <code>{esc(finding.cve_alias)}</code>"
        else:
            primary_display += " · <i>no CVE alias</i>"
    lines = [
        "🔥 <b>AUTO-FIX REGRESSED</b>",
        f"{primary_display} auto-closed on <code>{auto_date}</code> is back on "
        f"<code>{esc(finding.host)}</code>.",
        f"Target: <code>{esc(finding.source_ref)}</code> ({esc(finding.source_type)})",
        _package_fix_line(finding, esc),
        _viability_line(finding),
        "",
        "<i>The counter-based auto-fix (BC-086) inferred mitigation from "
        "scan absence; now the image is back with the same CVE. The "
        "mitigation was either incomplete or something restored the "
        "vulnerable image. Investigate before treating this as a routine "
        "reappearance — auto-fix is less authoritative than an operator fix.</i>",
    ]
    if last_seen_ts is not None:
        last_seen_line = format_last_seen(last_seen_ts)
        if last_seen_line:
            lines.append(last_seen_line)
    return "\n".join(lines)


def format_regression(
    finding: Finding, last_fixed_ts: int, *, last_seen_ts: int | None = None
) -> str:
    """BC-031: distinct 🔥 message for a previously-fixed CVE that returned.

    Loud by design — operator thought this was handled months ago; now it's
    back. Shows the prior-fix timestamp so operator can diff against their
    change log."""
    import datetime
    import html

    def esc(s: str) -> str:
        return html.escape(s, quote=False)

    fixed_date = (
        datetime.datetime.fromtimestamp(last_fixed_ts).strftime("%Y-%m-%d")
        if last_fixed_ts
        else "unknown"
    )
    # BC-043: for non-CVE primaries, include the alias (or "no CVE alias")
    # in the loud regression header so the paper trail is visible on reappear.
    primary_display = f"<b>{esc(finding.cve_id)}</b>"
    if not finding.cve_id.upper().startswith("CVE-"):
        if finding.cve_alias:
            primary_display += f" · <code>{esc(finding.cve_alias)}</code>"
        else:
            primary_display += " · <i>no CVE alias</i>"
    lines = [
        "🔥 <b>FIX REGRESSED</b>",
        f"{primary_display} is back after being fixed on <code>{fixed_date}</code>.",
        f"Target: <code>{esc(finding.source_ref)}</code> ({esc(finding.source_type)})",
        # BC-032: show the fixed version AND the viability assessment so the
        # operator can tell whether 🔧 Re-fix will actually help or will loop.
        _package_fix_line(finding, esc),
        _viability_line(finding),
        "",
        "<i>Something reinstalled or rolled back the vulnerable version. "
        "Investigate before re-fixing — the root cause will come back again otherwise.</i>",
    ]
    if last_seen_ts is not None:
        last_seen_line = format_last_seen(last_seen_ts)
        if last_seen_line:
            lines.append(last_seen_line)
    return "\n".join(lines)


def format_heartbeat(
    finding: Finding, open_since_ts: int, *, last_seen_ts: int | None = None
) -> str:
    """BC-035: periodic reminder for an open finding operator never actioned.

    Body shape mirrors format_notification but leads with a ⏰ header giving
    the time-open context so operator understands this is a nudge, not a
    first-fire."""
    import datetime
    import html

    def esc(s: str) -> str:
        return html.escape(s, quote=False)

    days_open = max(1, (int(time.time()) - open_since_ts) // 86400)
    since = (
        datetime.datetime.fromtimestamp(open_since_ts).strftime("%Y-%m-%d")
        if open_since_ts
        else "unknown"
    )
    emoji = {"Critical": "🔴", "High": "🟠", "Medium": "🟡"}.get(finding.severity, "⚪")

    lines = [
        f"⏰ <b>OPEN SINCE {esc(since)} ({days_open} day{'s' if days_open != 1 else ''})</b>",
    ]
    if finding.tier == 0:
        lines.append("🚨 <b>KEV — EXPLOITED IN THE WILD</b>")
        if finding.cve_alias and not finding.cve_id.upper().startswith("CVE-"):
            lines.append(f"<i>via {esc(finding.cve_alias)}</i>")
    lines.extend(
        [
            _severity_line(finding, emoji, esc),  # BC-043
            f"CVSS: <code>{finding.cvss:.1f}</code> · Host: <code>{esc(finding.host)}</code>",
            f"Target: <code>{esc(finding.source_ref)}</code> ({esc(finding.source_type)})",
            _package_fix_line(finding, esc),
            _viability_line(finding),
            "",
            "<i>You haven't actioned this finding yet. Snooze to defer or "
            "accept the risk if you've decided to live with it.</i>",
        ]
    )
    # BC-086: show last-seen context so operator can tell if scout is still
    # actively tracking this or if the image has gone stale.
    if last_seen_ts is not None:
        last_seen_line = format_last_seen(last_seen_ts)
        if last_seen_line:
            lines.append(last_seen_line)
    return "\n".join(lines)


def format_snooze_expired(finding: Finding) -> str:
    """BC-089: distinct body for a finding whose snooze just expired.
    Semantics differ from regression (= 'thought fixed, isn't') — this
    says 'you deferred, timer rang, here it is again'."""
    import html

    def esc(s: str) -> str:
        return html.escape(s, quote=False)

    emoji = {"Critical": "🔴", "High": "🟠", "Medium": "🟡"}.get(finding.severity, "⚪")
    lines = [
        "⏰ <b>SNOOZE EXPIRED — back on your radar</b>",
        _severity_line(finding, emoji, esc),
        f"CVSS: <code>{finding.cvss:.1f}</code> · Host: <code>{esc(finding.host)}</code>",
        f"Target: <code>{esc(finding.source_ref)}</code> ({esc(finding.source_type)})",
        _package_fix_line(finding, esc),
        _viability_line(finding),
        "",
        f"<i>{esc(finding.description[:160])}</i>",
    ]
    return "\n".join(line for line in lines if line is not None)


# ── BC-035: keyboard builders exposed to the TelegramAdapter ─────────────────


_CB_MAX_BYTES = 64  # Telegram limits callback_data to 64 bytes.


def _cb_data(action: str, finding: Finding, *extra: str) -> str:
    """BC-059: build callback_data under Telegram's 64-byte cap.

    Shape: ``{action}:{finding.id}[:{extra}]*[:{cve_id}]``. The CVE id
    goes LAST so an on-the-wire splitter can `parts[-1]` it; existing
    positional parsers (hours at index 2 for snooze) still work.

    If appending the CVE would blow the cap, drop it defensively — the
    BC-058 error can still fall back to the 8-char id prefix.
    """
    base = ":".join([action, finding.id, *extra])
    cve = finding.cve_id or ""
    if not cve:
        return base
    with_cve = base + ":" + cve
    return with_cve if len(with_cve.encode()) <= _CB_MAX_BYTES else base


def _snooze_button_label(hours: int) -> str:
    """BC-089: '1h', '4h', '1d', '1w' — human-friendly duration suffix for
    the inline keyboard."""
    if hours >= 168 and hours % 168 == 0:
        return f"{hours // 168}w"
    if hours >= 24 and hours % 24 == 0:
        return f"{hours // 24}d"
    return f"{hours}h"


def _snooze_button_label_with_expiry(hours: int, now: int | None = None) -> str:
    """BC-123: `_snooze_button_label` + ` (→ HH:MM)` suffix so the operator
    sees when the snooze actually expires in UTC. Prevents the "did that
    tap work?" anxiety after the message's inline keyboard disappears.

    `now` is injected for deterministic tests. Format is HH:MM UTC —
    matches the audit-log timezone (no cross-TZ math for the operator)."""
    import datetime as _dt

    now_ts = now if now is not None else int(time.time())
    expiry_ts = now_ts + hours * 3600
    expiry = _dt.datetime.fromtimestamp(expiry_ts, tz=_dt.UTC)
    return f"{_snooze_button_label(hours)} (→ {expiry.strftime('%H:%M')})"


def _kb_finding(finding: Finding) -> "InlineKeyboardMarkup":
    """First-fire + heartbeat buttons — Fix / Snooze(s) / Accept risk.

    BC-089: snooze buttons are now plural, driven by
    `BEACONRY_SNOOZE_DEFAULT_HOURS` (default `1,4,24,168` = 1h/4h/1d/1w).
    Operator can set the env to a single value (e.g. `4`) to keep the
    original one-button layout.
    """
    # BC-123: label carries absolute expiry time so operator sees
    # "⏰ 1h (→ 00:47)" and knows exactly when the snooze lifts.
    snooze_buttons = [
        InlineKeyboardButton(
            f"⏰ {_snooze_button_label_with_expiry(h)}",
            callback_data=_cb_data("snooze", finding, str(h)),
        )
        for h in SNOOZE_DEFAULT_HOURS
    ]
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("🔧 Fix now", callback_data=_cb_data("fix", finding))],
        snooze_buttons,
        [InlineKeyboardButton("✅ Accept risk", callback_data=_cb_data("ack", finding))],
    ]
    return InlineKeyboardMarkup(rows)


def _kb_regression(finding: Finding) -> "InlineKeyboardMarkup":
    """BC-031 regression — no Snooze (regression deserves attention, not deferral)."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔧 Re-fix", callback_data=_cb_data("fix", finding)),
                InlineKeyboardButton("✅ Accept risk", callback_data=_cb_data("ack", finding)),
            ]
        ]
    )


def _kb_awaiting_upstream(finding: Finding, hint: dict) -> "InlineKeyboardMarkup":
    """BC-117: [📝 Open issue] (URL button → operator's browser) +
    [✅ Accept risk] (standard ack callback).

    No [🔧 Fix now] — the fix lives in another repo, so a hub-side
    `docker pull` wouldn't help. `[📝 Open issue]` is a URL button
    (not a callback) so taps open GitHub directly without a round
    trip to hub. If the policy didn't carry an `issue_url`, fall
    back to a callback that fires `open_issue` + displays the repo
    name (operator still gets something actionable)."""
    issue_url = (hint.get("issue_url") or "").strip()
    rows: list[list[InlineKeyboardButton]] = []
    if issue_url:
        rows.append(
            [InlineKeyboardButton("📝 Open issue", url=issue_url)],
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    "📝 Open issue",
                    callback_data=_cb_data("open_issue", finding),
                )
            ],
        )
    rows.append(
        [InlineKeyboardButton("✅ Accept risk", callback_data=_cb_data("ack", finding))],
    )
    return InlineKeyboardMarkup(rows)


# BC-035 thin wrappers — hub call sites keep their original names but now
# dispatch through the notifier registry. One adapter failing (e.g. Telegram
# offline) must not stop others; the registry handles isolation.


def _mock_print(label: str, text: str) -> None:
    """BC-035 fallback: in MOCK mode with no adapter registered (demo path),
    preserve the pre-BC-035 '[mock] telegram send' output so BC-001 e2e tests
    still see the labelled stub."""
    print(f"    [mock] telegram send: {label} dispatched")
    print(f"    ==> {label.title()}")
    print(_render_mock_telegram(text))


def _emit_notify_sent(finding: Finding, kind: str) -> None:
    """BC-058: durable audit record of every notification send so stale-
    tap debugging is possible later. One event per finding-channel send."""
    _audit.append(
        "notify_sent",
        finding_id=finding.id,
        cve_id=finding.cve_id,
        host=finding.host,
        kind=kind,
    )


_NOTIFY_REASON_MAX = 200


def _format_fail_reason(exc: Exception) -> str:
    """BC-060: compact exception summary for audit — class name + short msg.

    Truncated to {_NOTIFY_REASON_MAX} chars. python-telegram-bot errors
    sometimes include the API URL with the bot token in it; prefer the
    class name as the primary signal and treat the audit log itself as
    sensitive. A dedicated token-redaction regex is a follow-up BC.
    """
    msg = str(exc)[:_NOTIFY_REASON_MAX]
    return f"{exc.__class__.__name__}: {msg}"


def _emit_notify_sent_failed(finding: Finding, kind: str, exc: Exception) -> None:
    """BC-060: symmetric audit event for failed dispatches."""
    _audit.append(
        "notify_sent_failed",
        finding_id=finding.id,
        cve_id=finding.cve_id,
        host=finding.host,
        kind=kind,
        reason=_format_fail_reason(exc),
    )


async def notify_regression(finding: Finding, last_fixed_ts: int) -> None:
    """BC-031: 🔥 FIX REGRESSED. Dispatched to all enabled notification adapters."""
    last_seen_ts = _load_last_seen(finding.id)
    if MOCK and not _notifiers_pkg.enabled_adapters():
        _mock_print(
            "Regression",
            format_regression(finding, last_fixed_ts, last_seen_ts=last_seen_ts),
        )
        _emit_notify_sent(finding, "regression")
        return
    try:
        await _dispatch_regression(finding, last_fixed_ts, last_seen_ts)
    except Exception as exc:
        _emit_notify_sent_failed(finding, "regression", exc)
        raise
    _emit_notify_sent(finding, "regression")


async def notify_auto_fix_regression(finding: Finding, auto_fixed_ts: int) -> None:
    """BC-086 (CAP-T178): 🔥 AUTO-FIX REGRESSED — distinct notifier for
    findings closed by the counter-based auto-fix that have now reappeared.

    BC-090: now dispatches through `send_auto_fix_regression` (not
    `send_regression`) so the real Telegram body renders
    `format_auto_fix_regression`. Pre-BC-090 the MOCK path showed the
    distinct body but the live Telegram path fell through to
    `format_regression` — dead code on the hot path.

    Opt-out: `BEACONRY_AUTO_FIX_REGRESSION_NOTIFY_ENABLED=0` suppresses
    the Telegram ping (status flip + `regressed_from_auto_fix` audit
    still fire). Separate from per-adapter and per-snooze-kind toggles.
    """
    last_seen_ts = _load_last_seen(finding.id)
    if not AUTO_FIX_REGRESSION_NOTIFY_ENABLED:
        # Operator opted out; audit still records the suppression so
        # the regression isn't silently dropped from the record.
        _audit.append(
            "notify_suppressed",
            finding_id=finding.id,
            cve_id=finding.cve_id,
            host=finding.host,
            kind="auto_fix_regression",
            reason="BEACONRY_AUTO_FIX_REGRESSION_NOTIFY_ENABLED=0",
        )
        return
    if MOCK and not _notifiers_pkg.enabled_adapters():
        _mock_print(
            "AutoFixRegression",
            format_auto_fix_regression(finding, auto_fixed_ts, last_seen_ts=last_seen_ts),
        )
        _emit_notify_sent(finding, "auto_fix_regression")
        return
    try:
        await _dispatch_auto_fix_regression(finding, auto_fixed_ts, last_seen_ts)
    except Exception as exc:
        _emit_notify_sent_failed(finding, "auto_fix_regression", exc)
        raise
    _emit_notify_sent(finding, "auto_fix_regression")


async def notify(finding: Finding) -> None:
    """BC-003: first-fire notification. Dispatched to all enabled adapters.

    BC-117: if the finding has a `cross_repo_hint` (ingested at
    `awaiting_upstream`), route to the `notify_awaiting_upstream` path
    instead. Pre-BC-117 findings (no hint) take the existing path.
    """
    # BC-117: branch on cross-repo hint before falling through to the
    # default finding dispatch.
    hint = load_cross_repo_hint(finding.id)
    if hint is not None:
        await notify_awaiting_upstream(finding, hint)
        return

    last_seen_ts = _load_last_seen(finding.id)
    if MOCK and not _notifiers_pkg.enabled_adapters():
        _mock_print(
            "Notification",
            format_notification(finding, last_seen_ts=last_seen_ts),
        )
        _emit_notify_sent(finding, "finding")
        return
    try:
        await _dispatch_finding(finding, last_seen_ts)
    except Exception as exc:
        _emit_notify_sent_failed(finding, "finding", exc)
        raise
    _emit_notify_sent(finding, "finding")


async def notify_awaiting_upstream(finding: Finding, hint: dict) -> None:
    """BC-117: distinct notification for findings whose fix lives in another repo.

    Body replaces `[🔧 Fix now]` with `[📝 Open issue]` + `[✅ Accept risk]`.
    MOCK path renders to stdout; real path dispatches via the adapter layer.
    """
    if MOCK and not _notifiers_pkg.enabled_adapters():
        _mock_print(
            "AwaitingUpstream",
            format_awaiting_upstream(finding, hint),
        )
        _emit_notify_sent(finding, "awaiting_upstream")
        return
    try:
        await _dispatch_awaiting_upstream(finding, hint)
    except Exception as exc:
        _emit_notify_sent_failed(finding, "awaiting_upstream", exc)
        raise
    _emit_notify_sent(finding, "awaiting_upstream")


async def notify_snooze_expired(finding: Finding) -> None:
    """BC-089: distinct '⏰ Snooze expired' notification. Operator-visible path
    is `BEACONRY_SNOOZE_NOTIFY_ON_EXPIRE=1` (default). If the env is `0`,
    `snooze_expiry_sweep` audits the transition but doesn't call this."""
    if MOCK and not _notifiers_pkg.enabled_adapters():
        _mock_print("SnoozeExpired", format_snooze_expired(finding))
        _emit_notify_sent(finding, "snooze_expired")
        return
    try:
        await _dispatch_snooze_expired(finding)
    except Exception as exc:
        _emit_notify_sent_failed(finding, "snooze_expired", exc)
        raise
    _emit_notify_sent(finding, "snooze_expired")


async def notify_heartbeat(finding: Finding, open_since_ts: int) -> None:
    """BC-035: periodic reminder. Dispatched to all enabled adapters."""
    last_seen_ts = _load_last_seen(finding.id)
    if MOCK and not _notifiers_pkg.enabled_adapters():
        _mock_print(
            "Heartbeat",
            format_heartbeat(finding, open_since_ts, last_seen_ts=last_seen_ts),
        )
        _emit_notify_sent(finding, "heartbeat")
        return
    try:
        await _dispatch_heartbeat(finding, open_since_ts, last_seen_ts)
    except Exception as exc:
        _emit_notify_sent_failed(finding, "heartbeat", exc)
        raise
    _emit_notify_sent(finding, "heartbeat")


# BC-059: optional trailing CVE segment (back-compat with pre-BC-059 messages
# still in operators' chat history). Segment matches CVE-shaped primary ids
# — CVE-YYYY-NNNN, GO-YYYY-NNNNNN, AVG-NNNN, etc. — not arbitrary garbage.
CALLBACK_RE = re.compile(
    r"^(fix|snooze|ack|verify):[a-f0-9]{16}(?::\d+)?(?::[A-Z][A-Z0-9-]{2,30})?$"
)


def _esc(s: str) -> str:
    import html

    return html.escape(s, quote=False)


def _get_host_role(host: str) -> str:
    """BC-092: read `scouts.role` for a host; fall back to 'workstation' for
    unknown hosts (scout never heartbeated — shouldn't block, operator will
    see the issue elsewhere)."""
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute("SELECT role FROM scouts WHERE host = ?", (host,)).fetchone()
    except sqlite3.OperationalError:
        return "workstation"
    finally:
        con.close()
    return _normalize_role(row[0] if row else None)


def _staging_hosts_with_cve_verified(cve_id: str) -> list[str]:
    """BC-092: find staging hosts whose same CVE is in `fixed_verified`.
    Non-empty result means the canary gate can allow the production fix."""
    con = sqlite3.connect(DB_PATH)
    try:
        rows = con.execute(
            "SELECT DISTINCT f.host FROM findings f "
            "JOIN scouts s ON f.host = s.host "
            "WHERE f.cve_id = ? AND f.status = 'fixed_verified' "
            "AND s.role = 'staging'",
            (cve_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()
    return [r[0] for r in rows]


def _staging_hosts_in_fleet() -> list[str]:
    """BC-092: list every scout tagged `staging`. Used in the gate-block
    reply so the operator sees which scouts they could have fixed first."""
    con = sqlite3.connect(DB_PATH)
    try:
        rows = con.execute("SELECT host FROM scouts WHERE role = 'staging'").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()
    return [r[0] for r in rows]


async def _handle_fix(query, finding: Finding, finding_id: str, parts: list[str]) -> None:  # noqa: ARG001
    """Fix action: dispatch to the configured executor and edit the message.

    BC-066: `EXECUTOR` is a single policy choice (manual|docker) picked at
    hub startup. Manual mode logs operator intent + reminds in 1h; docker
    mode re-pulls the image + verifies via next scan reconcile.

    BC-092: canary-ring gate runs before dispatch. Production-role hosts
    need a staging-verified precedent for the same CVE unless the operator
    explicitly opts out of the gate or force-allows this fix.
    """
    if not FIX_ENABLED:
        await query.edit_message_text(
            f"⚙️ Fix execution disabled (BEACONRY_FIX_ENABLED=0) — "
            f"<code>{_esc(finding.cve_id)}</code> left as <code>open</code>",
            parse_mode="HTML",
        )
        return

    # BC-092: canary-ring gate.
    role = _get_host_role(finding.host)
    if CANARY_RING_ENABLED and role == "production":
        if CANARY_PRODUCTION_FORCE_ALLOW:
            _audit.append(
                "canary_gate_force_allowed",
                finding_id=finding.id,
                cve_id=finding.cve_id,
                host=finding.host,
                reason="BEACONRY_CANARY_PRODUCTION_FORCE_ALLOW=1",
            )
        else:
            staging_verified = _staging_hosts_with_cve_verified(finding.cve_id)
            if not staging_verified:
                staging_in_fleet = _staging_hosts_in_fleet()
                hint = (
                    f"staging hosts: <code>{_esc(', '.join(staging_in_fleet))}</code>"
                    if staging_in_fleet
                    else (
                        "no staging hosts configured — set "
                        "<code>SCOUT_HOST_ROLE=staging</code> on at least one scout, "
                        "or disable the gate with "
                        "<code>BEACONRY_CANARY_RING_ENABLED=0</code>"
                    )
                )
                _audit.append(
                    "canary_gate_blocked",
                    finding_id=finding.id,
                    cve_id=finding.cve_id,
                    host=finding.host,
                    staging_hosts=staging_in_fleet,
                )
                await query.edit_message_text(
                    f"🛑 <b>Canary gate blocked this fix</b>\n"
                    f"<code>{_esc(finding.cve_id)}</code> on <code>{_esc(finding.host)}</code> "
                    f"is production-role; no staging host has verified the same CVE yet.\n"
                    f"Verify on {hint} first, then re-tap.",
                    parse_mode="HTML",
                )
                return
            _audit.append(
                "canary_gate_passed",
                finding_id=finding.id,
                cve_id=finding.cve_id,
                host=finding.host,
                staging_hosts=staging_verified,
            )

    # BC-066: manual executor short-circuits — audit intent, log claim_ts,
    # show operator the command, schedule reminder. No execution.
    if EXECUTOR_NAME == "manual":
        now = int(time.time())
        _record_manual_claim(finding.id, now)
        command = EXECUTOR.describe(finding)
        _audit.append(
            "manual_fix_claimed",
            finding_id=finding.id,
            cve_id=finding.cve_id,
            host=finding.host,
            command=command,
            claim_ts=now,
        )
        reminder_note = (
            f"We'll re-check in {MANUAL_REMINDER_INTERVAL_S // 60}m."
            if MANUAL_REMINDER_INTERVAL_S > 0
            else "Reminders disabled."
        )
        await query.edit_message_text(
            f"📝 <b>Logged</b> · <code>{_esc(finding.cve_id)}</code> on "
            f"<code>{_esc(finding.host)}</code>\n"
            f"Run: <code>{_esc(command)}</code>\n"
            f"<i>{reminder_note}</i>",
            parse_mode="HTML",
        )
        return

    await query.edit_message_text(
        f"⏳ Fixing <code>{_esc(finding.cve_id)}</code> on <code>{_esc(finding.host)}</code>…",
        parse_mode="HTML",
    )
    # BC-116: flip to transient `fixing` status BEFORE the executor runs so
    # `make findings` and `/healthz` reflect "fix in flight". If hub crashes
    # between here and the next set_status, the stale-fixing sweep reverts
    # to open after BEACONRY_FIXING_TIMEOUT_S. The call is best-effort — a
    # ValueError (shouldn't happen since "fixing" is in _VALID_STATUSES)
    # or FindingNotFound shouldn't prevent the fix attempt.
    with contextlib.suppress(ValueError, FindingNotFound):
        set_status(finding.id, "fixing", source="telegram")
    result = await EXECUTOR.execute(finding)

    if not result.success:
        # BC-116: revert fixing → open since the executor failed and
        # operator action is needed again.
        with contextlib.suppress(ValueError, FindingNotFound):
            set_status(finding.id, "open", source="telegram")
        await query.edit_message_text(
            f"❌ <b>Fix failed</b>: <code>{_esc(result.message)}</code>\n"
            f"Image unchanged. Rollback tag still exists if you need to inspect.",
            parse_mode="HTML",
        )
        return

    # Non-docker findings: ManualAdapter printed the command; operator runs it,
    # not beaconry. Status stays open (manual action required).
    if finding.source_type != "docker":
        # BC-116: revert fixing → open — the executor didn't actually
        # perform the fix; the operator still has to run the command.
        with contextlib.suppress(ValueError, FindingNotFound):
            set_status(finding.id, "open", source="telegram")
        await query.edit_message_text(
            f"⚙️ <b>Manual action required</b>\n"
            f"CVE: <code>{_esc(finding.cve_id)}</code>\n"
            f"Run: <code>{_esc(result.command)}</code>\n"
            f"<i>Status stays open until you confirm externally.</i>",
            parse_mode="HTML",
        )
        return

    await query.edit_message_text(
        f"🔍 Fix applied — verifying…\n<code>{_esc(result.command)}</code>",
        parse_mode="HTML",
    )
    clean = await verify_fix(finding)

    if not clean:
        # BC-116: executor ran, but verify_fix says CVE still present →
        # revert to open (upstream hasn't patched).
        with contextlib.suppress(ValueError, FindingNotFound):
            set_status(finding.id, "open", source="telegram")
        await query.edit_message_text(
            f"⚠️ <b>Pulled, but CVE still present upstream</b>\n"
            f"CVE: <code>{_esc(finding.cve_id)}</code> in "
            f"<code>{_esc(finding.package)}</code>\n"
            f"Command: <code>{_esc(result.command)}</code>\n"
            f"<i>Upstream hasn't patched yet — status stays open.</i>",
            parse_mode="HTML",
        )
        return

    set_status(finding_id, "fixed")
    # BC-011: attach "🔍 Verify service health" button when a probe policy exists.
    fixed_text = (
        f"✅ <b>Fixed and verified</b>\n"
        f"CVE: <code>{_esc(finding.cve_id)}</code> on "
        f"<code>{_esc(finding.host)}</code>\n"
        f"Command: <code>{_esc(result.command)}</code>\n"
        f"Re-scan: clean ✓"
    )
    probe = _resolve_probe_for(finding.source_ref)
    if probe is None:
        await query.edit_message_text(fixed_text, parse_mode="HTML")
        return
    verify_keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔍 Verify service health",
                    callback_data=_cb_data("verify", finding),
                )
            ]
        ]
    )
    fixed_text += "\n\n<i>Restart your container, then tap below to probe the service.</i>"
    await query.edit_message_text(fixed_text, parse_mode="HTML", reply_markup=verify_keyboard)


async def _handle_snooze(query, finding: Finding, finding_id: str, parts: list[str]) -> None:
    """BC-089: parse hours, store `now + hours*3600` into `snooze_until_ts` so
    the periodic sweep can auto-re-open at expiry. Pre-BC-089 behaviour was
    'snooze stores nothing, stays indefinite' — now the label tells the truth.
    """
    hours = int(parts[2]) if len(parts) > 2 else 4
    now_ts = int(time.time())
    expiry_ts = now_ts + hours * 3600
    set_status(finding_id, "snoozed")
    _set_snooze_until(finding_id, expiry_ts)
    # Render the expiry time in operator-local format alongside the hour count
    # so the operator can sanity-check it against their wall clock.
    import datetime as _dt

    expiry_str = _dt.datetime.fromtimestamp(expiry_ts).strftime("%Y-%m-%d %H:%M")
    await query.edit_message_text(
        f"⏰ Snoozed {hours}h — <code>{_esc(finding.cve_id)}</code>\n"
        f"Returns at <b>{expiry_str}</b>",
        parse_mode="HTML",
    )


def _set_snooze_until(finding_id: str, snooze_until_ts: int) -> None:
    """BC-089: UPDATE the single column. Separate from set_status so the
    audit event emitted by set_status already fired for `snoozed` — this
    is pure metadata."""
    con = sqlite3.connect(DB_PATH)
    try:
        con.execute(
            "UPDATE findings SET snooze_until_ts = ? WHERE id = ?",
            (snooze_until_ts, finding_id),
        )
        con.commit()
    finally:
        con.close()


async def _handle_ack(query, finding: Finding, finding_id: str, parts: list[str]) -> None:  # noqa: ARG001
    set_status(finding_id, "accepted")
    await query.edit_message_text(
        f"✅ Risk accepted — <code>{_esc(finding.cve_id)}</code>",
        parse_mode="HTML",
    )


async def _handle_open_issue(query, finding: Finding, finding_id: str, parts: list[str]) -> None:  # noqa: ARG001
    """BC-117: operator tapped the fallback [📝 Open issue] callback button
    (shown only when the policy entry has no `issue_url` template — rare).
    Does NOT mutate the finding's status. Emits a `cross_repo_open_issue`
    audit event + shows the repo name as a terminal reply."""
    hint = load_cross_repo_hint(finding_id) or {}
    repo = hint.get("repo") or "unknown-upstream"
    _audit.append(
        "cross_repo_open_issue",
        finding_id=finding_id,
        host=finding.host,
        cve_id=finding.cve_id,
        repo=repo,
        policy_key=hint.get("policy_key"),
    )
    await query.edit_message_text(
        f"📝 Noted — fix lives in <code>{_esc(repo)}</code>\n"
        f"<i>No issue URL template configured; file the issue manually.</i>",
        parse_mode="HTML",
    )


async def _handle_verify(query, finding: Finding, finding_id: str, parts: list[str]) -> None:  # noqa: ARG001
    """BC-011: operator taps after restarting their service — run the configured probe."""
    if get_status(finding_id) == "fixed_verified":
        await query.edit_message_text(
            f"ℹ️ Already fixed_verified — <code>{_esc(finding.cve_id)}</code>",
            parse_mode="HTML",
        )
        return
    probe = _resolve_probe_for(finding.source_ref)
    if probe is None:
        await query.edit_message_text(
            f"⏭️ No probe configured for <code>{_esc(finding.source_ref)}</code>\n"
            f"<i>Set BEACONRY_HEALTH_PROBES to enable post-restart verification.</i>",
            parse_mode="HTML",
        )
        return
    await query.edit_message_text(
        f"⏳ Probing <code>{_esc(finding.source_ref)}</code> ({probe.probe_type}:{_esc(probe.probe_arg)})…",
        parse_mode="HTML",
    )
    # BC-011 fix: use the module-level _waterfall binding (dual-mode import
    # at the top of this file) rather than a fresh `from poc.hub.waterfall ...`
    # which fails inside the container (no `poc` package at /app).
    # BC-110: retry the probe N times with exponential backoff so a
    # 100ms-off-timing miss right after docker restart doesn't flag
    # verification_failed. The probe's own timeout (5s for tcp/http)
    # is unchanged; this just stacks attempts.
    result = await _waterfall.run_probe_with_retry(
        probe,
        max_attempts=VERIFY_PROBE_MAX_ATTEMPTS,
        base_s=VERIFY_PROBE_BASE_S,
    )
    if result.ok:
        set_status(finding_id, "fixed_verified")
        await query.edit_message_text(
            f"✅ <b>Service healthy — probe passed</b>\n"
            f"CVE: <code>{_esc(finding.cve_id)}</code>\n"
            f"Probe: <code>{_esc(probe.probe_type)}:{_esc(probe.probe_arg)}</code> → "
            f"{_esc(result.reason)}",
            parse_mode="HTML",
        )
        return
    set_status(finding_id, "verification_failed")
    base_name = finding.source_ref.split(":")[0]
    await query.edit_message_text(
        f"⚠️ <b>Probe failed:</b> <code>{_esc(result.reason)}</code>\n"
        f"CVE: <code>{_esc(finding.cve_id)}</code>\n"
        f"Rollback with: <code>docker tag {base_name}:rollback {_esc(finding.source_ref)}</code>\n"
        f"<i>Then restart the service and tap again.</i>",
        parse_mode="HTML",
    )


# Registry of callback-action handlers. Each handler takes (query, finding,
# finding_id, parts) and edits the message with its terminal state.
_ACTION_HANDLERS = {
    "fix": _handle_fix,
    "snooze": _handle_snooze,
    "ack": _handle_ack,
    "verify": _handle_verify,
    "open_issue": _handle_open_issue,  # BC-117
}


async def on_button_click(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:  # noqa: ARG001
    """BC-003: Telegram callback dispatcher. Validates, loads the finding,
    checks idempotence, routes to the per-action handler."""
    query = update.callback_query
    if query is None or query.data is None:
        return
    await query.answer()

    # BC-003: reject malformed callback_data before any DB access.
    if not CALLBACK_RE.match(query.data):
        log.warning("Rejected malformed callback_data: %r", query.data[:100])
        await query.edit_message_text("⚠️ Invalid request — malformed callback data.")
        return

    parts = query.data.split(":")
    action, finding_id = parts[0], parts[1]

    finding = load_finding(finding_id)
    if not finding:
        # BC-058 + BC-059: diagnosable error. Include the CVE from
        # callback_data when present (post-BC-059 messages); fall back
        # to the id prefix for pre-BC-059 messages still in the chat.
        short_id = finding_id[:8]
        verb = action.capitalize()
        cve_in_cb = parts[-1] if len(parts) >= 3 and parts[-1][:1].isalpha() else None
        if cve_in_cb:
            subject = f"<code>{_esc(cve_in_cb)}</code> (id <code>{short_id}…</code>)"
        else:
            subject = f"finding <code>{short_id}…</code>"
        await query.edit_message_text(
            f"⚠️ {verb} failed — {subject} is not in the current DB.\n"
            f"<i>Likely a stale notification from before a scan reset. "
            f"Safe to ignore.</i>",
            parse_mode="HTML",
        )
        return

    # BC-003: idempotence — if a Snooze/Accept tap lands on a finding already in
    # that state, show the current state and no-op the DB write.
    status_targets = {"snooze": "snoozed", "ack": "accepted"}
    if action in status_targets and get_status(finding_id) == status_targets[action]:
        await query.edit_message_text(
            f"ℹ️ Already {status_targets[action]} — <code>{_esc(finding.cve_id)}</code>",
            parse_mode="HTML",
        )
        return

    handler = _ACTION_HANDLERS.get(action)
    if handler is not None:
        await handler(query, finding, finding_id, parts)


# ── FastAPI + lifespan ────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(  # noqa: PLR0915 - orchestration function; each background task adds ~3 statements
    app: FastAPI,
):  # pragma: no cover - async Telegram startup/shutdown; exercised live via make demo + make test-e2e
    global tg_app, _startup_complete

    # BC-055: warn operators who exposed the hub to the LAN without a token.
    _warn_if_exposed_without_auth()

    # BC-143: optional python heap introspection. Default off (zero
    # overhead); operator enables during a leak hunt via
    # BEACONRY_TRACEMALLOC=1 and the /_tracemalloc/* endpoints.
    if os.environ.get("BEACONRY_TRACEMALLOC") == "1":
        import tracemalloc

        tracemalloc.start(25)  # 25-frame traceback limit
        log.info("BC-143: tracemalloc enabled (25-frame limit) — ~10-20%% CPU overhead")

    init_db()

    # BC-123: hydrate BC-122's integrity state (counter + per-host cache)
    # from SQLite so a hub restart doesn't lose the mismatch count and the
    # next scout heartbeat still cross-checks against the right hashes.
    # BC-130: returns (reload_ok, hosts_in_cache) + stamps _hub_boot_ts
    # as a side effect; we fold both into the hub_startup audit event so
    # every restart is a locatable boundary in the audit stream.
    reload_ok, hosts_in_cache = load_integrity_persistence()
    # BC-132: register the sidecar audit_index writer BEFORE emitting the
    # first audit event of this process so hub_startup is indexed. Then
    # bootstrap the index from audit.log if the table is empty (pre-BC-132
    # DBs or operator-rebuilt DB).
    # BC-139 + BC-140: spawn the background flush task so the hot path
    # only enqueues; one flusher process-wide owns the sqlite connection
    # and does all INSERTs.
    _audit.register_post_append_hook(_audit_index_append)
    _rebuild_audit_index_if_empty()
    global _audit_index_flush_task
    _audit_index_flush_task = asyncio.create_task(_audit_index_flush_loop_forever())
    _audit.append(
        "hub_startup",
        software_version=SOFTWARE_VERSION,
        api_version=API_VERSION,
        cache_reload_ok=reload_ok,
        hosts_in_cache=hosts_in_cache,
        mismatch_counter_at_boot=_pipeline_integrity_mismatches,
    )

    # BC-020: warm KEV in-memory from disk cache so the first scan already has
    # urgency scoring (even if the HTTP fetch is still pending). Also kicks off
    # the hourly refresh loop. Non-blocking: /readyz does NOT wait on KEV.
    _kev.warm_from_cache_if_any()
    _kev_task = asyncio.create_task(_kev.refresh_loop())

    # BC-011: parse policies once at startup; malformed → named error, do not boot.
    global HEALTH_POLICIES
    HEALTH_POLICIES = _waterfall.parse_policies(os.environ.get("BEACONRY_HEALTH_PROBES", ""))
    if HEALTH_POLICIES:
        log.info(
            "BC-011 health policies loaded: %s",
            {k: f"{v.probe_type}:{v.probe_arg}" for k, v in HEALTH_POLICIES.items()},
        )

    # BC-018: dial 1 — grype DB download. Skipped in MOCK or when the
    # dedicated BEACONRY_SKIP_GRYPE_DB flag is set (e.g., e2e stacks).
    # BC-109: single-shot replaced with retry loop. Try once synchronously
    # so the common case (healthy network) still finishes before
    # `_startup_complete = True`. On failure, spawn a background task
    # that keeps retrying with capped exponential backoff; /readyz stays
    # 503 for the grype_db provider (empty dir) until the task succeeds.
    _grype_db_task: asyncio.Task[None] | None = None
    if SKIP_GRYPE_DB:
        log.info("Skipping grype vulnerability database update (SKIP_GRYPE_DB=1)")
    else:
        log.info("Updating grype vulnerability database (first run: ~200MB download)…")
        ok, err = await _grype_db_update_once()
        if ok:
            log.info("Grype vulnerability database ready")
        else:
            log.warning(
                "grype db update failed (%s) — starting retry loop; /readyz will "
                "stay 503 for grype_db until it succeeds",
                err[:200],
            )
            _grype_db_task = asyncio.create_task(_grype_db_update_retry_loop_forever())
    _startup_complete = True

    # BC-018: dial 2 — Telegram wiring. Driven by TELEGRAM_BOT_TOKEN presence.
    # Empty token (or MOCK=1 with no token) → skip. BEACONRY_TELEGRAM_BASE_URL
    # points python-telegram-bot at a mock service for e2e / dev-without-bot.
    if not TELEGRAM_BOT_TOKEN:
        log.info("TELEGRAM_BOT_TOKEN empty — skipping Telegram startup")
        yield
        _kev_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _kev_task
        # BC-140: also drain the audit_index on the short-lifespan path.
        if _audit_index_flush_task is not None:
            _audit_index_flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _audit_index_flush_task
        _audit_index_shutdown_drain(timeout_s=2.0)
        _reset_audit_index_conn()
        return

    builder = Application.builder().token(TELEGRAM_BOT_TOKEN)
    if TELEGRAM_BASE_URL:
        log.info("BC-018: Telegram client pointed at %s", TELEGRAM_BASE_URL)
        builder = builder.base_url(f"{TELEGRAM_BASE_URL.rstrip('/')}/bot")
    _app = builder.build()
    _app.add_handler(CallbackQueryHandler(on_button_click))
    await _app.initialize()
    await _app.start()
    assert _app.updater is not None
    await _app.updater.start_polling()
    tg_app = _app
    log.info("Telegram bot polling started")

    # BC-035: register the Telegram notification adapter. Future adapters
    # (email, Reddit, SMS, …) register themselves here too, each gated by
    # its own BEACONRY_NOTIFIER_<NAME>_ENABLED env var.
    _telegram_adapter = TelegramAdapter(
        tg_app_getter=lambda: tg_app,
        chat_id_getter=lambda: TELEGRAM_CHAT_ID,
        formatters={
            "notification": format_notification,
            "regression": format_regression,
            "heartbeat": format_heartbeat,
            "digest": format_digest_body,
            "snooze_expired": format_snooze_expired,
            "auto_fix_regression": format_auto_fix_regression,
            # BC-117: awaiting-upstream body (fix lives in another repo).
            "awaiting_upstream": format_awaiting_upstream,
        },
        keyboard_builders={
            "finding": _kb_finding,
            "regression": _kb_regression,
            "heartbeat": _kb_finding,  # same actions as a first-fire
            # BC-117: [Open issue] + [Accept risk], no [Fix now].
            "awaiting_upstream": _kb_awaiting_upstream,
        },
        mock_renderer=_render_mock_telegram,
        # BC-104: hub-side persistent retry queue.
        pending_writer=_queue_pending_notification,
    )
    _register_adapter(_telegram_adapter)
    # Expose for the retry loop. Module-global so the loop closure can reach it.
    globals()["_telegram_adapter"] = _telegram_adapter

    # BC-035: periodic reminder loop for stale open findings.
    _heartbeat_task = asyncio.create_task(_heartbeat_loop_forever())

    # BC-089: periodic sweep of snoozed findings whose expiry has passed.
    _snooze_task = asyncio.create_task(_snooze_expiry_loop_forever())

    # BC-102: periodic sweep that detects scout outages, sends edge-triggered
    # Telegram alerts + emits audit events, and (when opt-in via
    # BEACONRY_AUTO_CLOSE_STALE_SCOUT=1 — default) auto-closes the stale
    # scout's open/regressed/snoozed/accepted findings.
    _scout_offline_task = asyncio.create_task(_scout_offline_sweep_loop_forever())

    # BC-104: periodic retry of Telegram deliveries that failed on first try.
    # Reads pending_notifications, replays via TelegramAdapter.replay().
    _notify_retry_task = asyncio.create_task(_notify_retry_loop_forever())

    # BC-116: revert stuck `fixing` findings (set when hub crashes between
    # the executor dispatch and the terminal set_status).
    _stale_fixing_task = asyncio.create_task(_stale_fixing_loop_forever())

    yield

    # BC-020: cancel KEV refresh loop on shutdown.
    _kev_task.cancel()
    _heartbeat_task.cancel()
    _snooze_task.cancel()
    _scout_offline_task.cancel()
    _notify_retry_task.cancel()
    _stale_fixing_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _kev_task
    with contextlib.suppress(asyncio.CancelledError):
        await _snooze_task
    with contextlib.suppress(asyncio.CancelledError):
        await _heartbeat_task
    with contextlib.suppress(asyncio.CancelledError):
        await _scout_offline_task
    with contextlib.suppress(asyncio.CancelledError):
        await _notify_retry_task
    with contextlib.suppress(asyncio.CancelledError):
        await _stale_fixing_task

    # BC-140: cancel the audit_index flush task + drain whatever is
    # still buffered. Bounded by 2 s so this never blocks docker-stop
    # grace (10 s total). audit.log retains any un-mirrored events.
    if _audit_index_flush_task is not None:
        _audit_index_flush_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _audit_index_flush_task
    _audit_index_shutdown_drain(timeout_s=2.0)
    _reset_audit_index_conn()

    assert tg_app is not None
    assert tg_app.updater is not None
    await tg_app.updater.stop()
    await tg_app.stop()
    await tg_app.shutdown()


api = FastAPI(title="Beaconry Hub", version=SOFTWARE_VERSION, lifespan=lifespan)


# BC-062: API version middleware.
# - Adds `X-Beaconry-API` to every response so clients can tell what
#   contract the hub serves.
# - Inspects `X-Beaconry-API-Expect` on requests. Missing → no-op
#   (unversioned client / curl). Present + different from API_VERSION:
#   log WARNING. If BEACONRY_STRICT_API=1 → short-circuit 412.
@api.middleware("http")
async def _api_version_middleware(request: _FastAPIRequest, call_next):  # type: ignore[no-untyped-def]
    expected = request.headers.get("X-Beaconry-API-Expect", "")
    if expected and expected != str(API_VERSION):
        log.warning(
            "BC-062: client api-version mismatch — client expects %r, hub serves %r",
            expected,
            API_VERSION,
        )
        if STRICT_API:
            from fastapi.responses import JSONResponse

            resp = JSONResponse(
                status_code=412,
                content={
                    "detail": "api version mismatch",
                    "client_expects": expected,
                    "hub_serves": API_VERSION,
                },
            )
            resp.headers["X-Beaconry-API"] = str(API_VERSION)
            return resp
    response = await call_next(request)
    response.headers["X-Beaconry-API"] = str(API_VERSION)
    return response


# BC-113 + BC-119: /scan payload guard. Two-layer:
#   1. Wire cap — BC-113. Reject if the on-the-wire Content-Length
#      exceeds BEACONRY_SCAN_MAX_PAYLOAD_BYTES, before the body is read.
#   2. Decompression cap — BC-119. If Content-Encoding: gzip, read the
#      wire body (bounded by cap 1), decompress, and reject if the
#      decoded size exceeds BEACONRY_SCAN_MAX_DECOMPRESSED_BYTES.
# Decompressed bodies replace the ASGI `receive` callable so the
# downstream `receive_scan(payload: dict)` sees plain JSON — no code
# change needed in the handler.
#
# Implemented as a pure ASGI middleware (not BaseHTTPMiddleware) because
# BaseHTTPMiddleware doesn't propagate a swapped receive through
# `call_next` — the downstream Request reads from the original ASGI
# scope, not the mutated middleware-local Request. Pure-ASGI lets us
# hand a replacement receive to the inner app directly.
#
# Only `/scan` is gated — gating `/healthz` would e.g. make `make status`
# fail on a tiny GET if header handling misfires.
def _scope_headers_lower(scope) -> dict[str, str]:  # type: ignore[no-untyped-def]
    """Flatten ASGI scope headers (list[(bytes, bytes)]) to a lowercase dict."""
    out: dict[str, str] = {}
    for raw_k, raw_v in scope.get("headers", []):
        key = raw_k.decode("latin-1").lower()
        if key not in out:
            out[key] = raw_v.decode("latin-1")
    return out


def _check_wire_cap(content_length_raw: str | None):  # type: ignore[no-untyped-def]
    """BC-113 cap. Returns a JSONResponse to send if over, else None."""
    if SCAN_MAX_PAYLOAD_BYTES <= 0 or not content_length_raw:
        return None
    try:
        declared = int(content_length_raw)
    except ValueError:
        declared = -1
    if declared <= SCAN_MAX_PAYLOAD_BYTES:
        return None
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=413,
        content={
            "detail": "scan payload too large",
            "declared_bytes": declared,
            "max_bytes": SCAN_MAX_PAYLOAD_BYTES,
        },
    )


async def _drain_body(receive) -> bytes | None:  # type: ignore[no-untyped-def]
    """Collect all http.request chunks. Returns None on disconnect."""
    body = b""
    more_body = True
    while more_body:
        msg = await receive()
        if msg["type"] != "http.request":
            return None
        body += msg.get("body", b"")
        more_body = msg.get("more_body", False)
    return body


def _decode_gzip_or_error(body: bytes):  # type: ignore[no-untyped-def]
    """Returns (decoded_bytes, error_response_or_None)."""
    from fastapi.responses import JSONResponse

    try:
        decoded = gzip.decompress(body)
    except (OSError, EOFError, gzip.BadGzipFile) as exc:
        return b"", JSONResponse(
            status_code=400,
            content={"detail": f"gzip decode failed: {exc}"},
        )
    if SCAN_MAX_DECOMPRESSED_BYTES > 0 and len(decoded) > SCAN_MAX_DECOMPRESSED_BYTES:
        return b"", JSONResponse(
            status_code=413,
            content={
                "detail": "decompressed scan payload too large",
                "decoded_bytes": len(decoded),
                "max_bytes": SCAN_MAX_DECOMPRESSED_BYTES,
            },
        )
    return decoded, None


def _scope_with_decoded_body(scope, decoded_len: int):  # type: ignore[no-untyped-def]
    """Strip Content-Encoding + rewrite Content-Length so downstream sees
    the decoded body as a plain identity-encoded request."""
    new_headers = [
        (raw_k, raw_v)
        for raw_k, raw_v in scope.get("headers", [])
        if raw_k.decode("latin-1").lower() not in ("content-encoding", "content-length")
    ]
    new_headers.append((b"content-length", str(decoded_len).encode("latin-1")))
    new_scope = dict(scope)
    new_scope["headers"] = new_headers
    return new_scope


def _make_replay_receive(decoded: bytes):  # type: ignore[no-untyped-def]
    """Return an ASGI receive callable emitting `decoded` once, then empty
    frames (NOT http.disconnect, which Starlette raises as ClientDisconnect)."""
    delivered = False

    async def receive() -> dict:
        nonlocal delivered
        if delivered:
            return {"type": "http.request", "body": b"", "more_body": False}
        delivered = True
        return {"type": "http.request", "body": decoded, "more_body": False}

    return receive


class _ScanPayloadMiddleware:
    def __init__(self, app):  # type: ignore[no-untyped-def]
        self.app = app

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope.get("type") != "http" or scope.get("path") != "/scan":
            await self.app(scope, receive, send)
            return

        headers_lower = _scope_headers_lower(scope)

        wire_reject = _check_wire_cap(headers_lower.get("content-length"))
        if wire_reject is not None:
            await wire_reject(scope, receive, send)
            return

        encoding = (headers_lower.get("content-encoding") or "").strip().lower()
        if encoding != "gzip":
            await self.app(scope, receive, send)
            return

        body = await _drain_body(receive)
        if body is None:
            await self.app(scope, receive, send)
            return

        decoded, error = _decode_gzip_or_error(body)
        if error is not None:
            await error(scope, receive, send)
            return

        new_scope = _scope_with_decoded_body(scope, len(decoded))
        await self.app(new_scope, _make_replay_receive(decoded), send)


api.add_middleware(_ScanPayloadMiddleware)


# ── BC-055: Bearer auth + HTTP management surface ─────────────────────────


def _check_bearer(request: _FastAPIRequest, expected: str) -> None:
    """Shared bearer check. Empty `expected` = auth disabled."""
    import hmac as _hmac

    if not expected:
        return
    header = request.headers.get("Authorization", "")
    prefix = "Bearer "
    if not header.startswith(prefix):
        raise HTTPException(status_code=401, detail="unauthorized")
    provided = header[len(prefix) :]
    if not _hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="unauthorized")


async def require_scout_token(request: _FastAPIRequest) -> None:
    """BC-055: gates `/scan` (scout → hub ingest). Reads `HUB_SCOUT_TOKEN`.
    Separate from the CLI token so a scout-side leak doesn't compromise
    the operator surface and vice versa.
    """
    _check_bearer(request, os.environ.get("HUB_SCOUT_TOKEN", ""))


async def require_cli_token(request: _FastAPIRequest) -> None:
    """BC-055: gates the operator surface (/findings, /audit, /fleet,
    /scan/trigger, PATCH /findings). Reads `HUB_CLI_TOKEN`.
    """
    _check_bearer(request, os.environ.get("HUB_CLI_TOKEN", ""))


_LOOPBACK_ADDRS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1", ""})


def _warn_if_exposed_without_auth() -> None:
    """BC-055 safety net: operator opened the hub to the LAN but forgot
    one of the tokens. Non-fatal — reverse proxy may terminate auth upstream.
    """
    publish = os.environ.get("HUB_PUBLISH_ADDR", "127.0.0.1")
    if publish in _LOOPBACK_ADDRS:
        return
    missing = [
        name for name in ("HUB_SCOUT_TOKEN", "HUB_CLI_TOKEN") if not os.environ.get(name, "")
    ]
    if missing:
        log.warning(
            "BC-055: hub bound to %r but %s empty — reachable without auth. "
            "Set the token(s) or terminate auth at a reverse proxy.",
            publish,
            " + ".join(missing),
        )


_FINDINGS_ENDPOINT_COLS = (
    "kev",
    "internet_facing",
    "cve_id",
    "severity",
    "cvss",
    "host",
    "source_ref",
    "package",
    "status",
    "tier",
    # Timestamp columns the CLI formats into First seen / Last change /
    # Last seen age cells. Pre-this-fix the endpoint omitted them, so
    # `beaconry findings` on a remote hub rendered those columns empty.
    "found_at",
    "last_status_change_ts",
    "last_seen_ts",
    # BC-105: close_reason powers the auto_fixed (<reason>) suffix.
    "close_reason",
    # BC-117: cross_repo_hint powers the awaiting_upstream (<policy_key>) suffix.
    "cross_repo_hint",
    # BC-122: absent_count — scans in a row this finding has NOT been
    # seen since its last sighting. Reaches AUTO_FIX_THRESHOLD → auto_fixed.
    # Operator question "how many runs haven't seen this?" answered in one cell.
    "absent_count",
)


@api.get("/findings", dependencies=[Depends(require_cli_token)])
async def http_findings(
    status: str | None = None,
    host: str | None = None,
    cve_id: str | None = None,
    severity: str | None = None,
    limit: int = 500,
) -> list[dict]:
    """BC-055: read-only JSON view of findings matching `make findings`.

    BC-123: `cve_id` filter matches `cve_id` column OR BC-043 `cve_alias`
    so operators can grep a GO-* / GHSA-* primary and still find its CVE
    twin in one shot.

    BC-127: `severity` filter — comma-separated title-cased severities
    (`Critical,High`) → SQL `WHERE severity IN (?, …)`."""
    if not DB_PATH.exists():
        return []
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        schema_cols = {row[1] for row in con.execute("PRAGMA table_info(findings)")}
        selected = [c for c in _FINDINGS_ENDPOINT_COLS if c in schema_cols]
        if not selected:
            # `findings` table absent or has none of the expected columns —
            # schema not initialized yet. Treat as empty, not SQL error.
            return []
        sql = f"SELECT {', '.join(selected)} FROM findings"
        conds: list[str] = []
        params: list[str | int] = []
        if status:
            conds.append("status = ?")
            params.append(status)
        if host:
            conds.append("host = ?")
            params.append(host)
        if cve_id:
            if "cve_alias" in schema_cols:
                conds.append("(cve_id = ? OR cve_alias = ?)")
                params.append(cve_id)
                params.append(cve_id)
            else:
                conds.append("cve_id = ?")
                params.append(cve_id)
        if severity:
            # BC-127: comma-separated severity filter. Normalize to
            # grype's canonical title case so `critical` / `CRITICAL`
            # match the stored `Critical`.
            sevs = [s.strip().title() for s in severity.split(",") if s.strip()]
            if sevs:
                placeholders = ",".join("?" for _ in sevs)
                conds.append(f"severity IN ({placeholders})")
                params.extend(sevs)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " LIMIT ?"
        params.append(max(1, min(limit, 10000)))
        rows: list[dict] = []
        for r in con.execute(sql, tuple(params)).fetchall():
            row = dict(zip(selected, r, strict=True))
            for mc in _FINDINGS_ENDPOINT_COLS:
                row.setdefault(mc, None)
            rows.append(row)
    finally:
        con.close()
    return rows


# BC-132 / BC-139 / BC-140: audit_index write path.
#
# History:
#   - BC-132 shipped per-event commits through a cached sqlite handle.
#     In-process tests passed; live fleet killed the VPS host within
#     14 min because 15 fsyncs/sec of concurrent writes starved a
#     reader-pinned WAL into unbounded growth.
#   - BC-139 added:
#       * SKIP_EVENTS filter (finding_filtered + heartbeat_received
#         = 95 % of audit volume operators never query by);
#       * module-level buffered writes with a 2-second background
#         flush task (one executemany + commit per flush window);
#       * WAL bounds (wal_autocheckpoint=100, journal_size_limit=10 MB).
#   - BC-140 added:
#       * bounded deque (prevents memory growth on sustained backlog);
#       * dropped-event counter surfaced on /healthz + rate-limited
#         audit event;
#       * graceful shutdown drain bounded by 2 s so docker-stop grace
#         isn't exceeded.
#
# Hot-path contract: `_audit_index_append` must never open a sqlite
# connection, never wait on IO, and never raise. All sqlite work
# happens inside `_flush_audit_index_batch_locked` under the single
# flush task in the lifespan.

_AUDIT_INDEX_SKIP_EVENTS = frozenset(
    {
        # BC-139: high-volume, low-query-interest event types that would
        # otherwise flood the index.
        "finding_filtered",
        "heartbeat_received",
        # BC-140: the overflow alert itself — skip it to prevent a feedback
        # loop where an overflow-triggered audit_index_dropped event also
        # tries to enter the (already-full) buffer, incrementing the drop
        # counter a second time. The event is still in audit.log for
        # forensics; file-tail fallback finds it.
        "audit_index_dropped",
    },
)
_AUDIT_INDEX_BATCH_SIZE = int(os.environ.get("BEACONRY_AUDIT_INDEX_BATCH_SIZE", "50"))
_AUDIT_INDEX_FLUSH_INTERVAL_S = float(
    os.environ.get("BEACONRY_AUDIT_INDEX_FLUSH_INTERVAL_S", "2.0"),
)
_AUDIT_INDEX_MAX_BUFFER = int(os.environ.get("BEACONRY_AUDIT_INDEX_MAX_BUFFER", "10000"))
_AUDIT_INDEX_DROPPED_AUDIT_RATE_LIMIT_S = 60  # 1/min max audit_index_dropped events

_audit_index_conn: sqlite3.Connection | None = None
# BC-140: `deque(maxlen=N)` auto-drops oldest on `append()` once full.
# The check-len-before-vs-after pattern in `_audit_index_append` detects
# drops so the counter + rate-limited audit event stay honest.
_audit_index_buffer: collections.deque = collections.deque(maxlen=_AUDIT_INDEX_MAX_BUFFER)
_audit_index_lock = threading.Lock()
_audit_index_flush_task: asyncio.Task | None = None
_audit_index_dropped_events: int = 0
_audit_index_last_dropped_audit_ts: int = 0


def _reset_audit_index_conn() -> None:
    """BC-132: close + null the module-level audit_index connection.
    Called on test teardown to avoid leaking handles across fixtures,
    and from error paths so a wedged connection doesn't poison
    subsequent flushes."""
    global _audit_index_conn
    if _audit_index_conn is not None:
        with contextlib.suppress(sqlite3.OperationalError):
            _audit_index_conn.close()
        _audit_index_conn = None


def _audit_index_append(event: dict) -> None:
    """BC-132 / BC-139 / BC-140: enqueue an audit event for the index.

    Hot path invariants:
      * no sqlite connection opened here
      * no IO performed here
      * never raises
      * O(1) + one short-held lock acquire

    BC-139: `_AUDIT_INDEX_SKIP_EVENTS` cuts 95 % of volume by skipping
    event types operators don't query by (they still land in audit.log).

    BC-140: buffer is a bounded `deque`; overflow drops oldest +
    bumps `_audit_index_dropped_events`. Rate-limited `audit_index_dropped`
    audit event (1/min) preserves the forensic trail without cascading
    writes under stress.
    """
    global _audit_index_dropped_events, _audit_index_last_dropped_audit_ts

    event_type = event.get("event", "")
    if event_type in _AUDIT_INDEX_SKIP_EVENTS:
        return

    row = (
        int(event.get("ts", 0)) if isinstance(event.get("ts"), int) else 0,
        str(event_type),
        event.get("host"),
        event.get("finding_id"),
        event.get("cve_id"),
        json.dumps(event, default=str),
    )

    dropped_now = False
    with _audit_index_lock:
        was_full = len(_audit_index_buffer) >= _audit_index_buffer.maxlen  # type: ignore[arg-type]
        _audit_index_buffer.append(row)
        if was_full:
            _audit_index_dropped_events += 1
            dropped_now = True

    if dropped_now:
        now = int(time.time())
        if now - _audit_index_last_dropped_audit_ts >= _AUDIT_INDEX_DROPPED_AUDIT_RATE_LIMIT_S:
            _audit_index_last_dropped_audit_ts = now
            # Write the alert to audit.log directly, bypassing our own hook
            # (prevents recursion + ensures the event survives even if the
            # flusher is wedged).
            with contextlib.suppress(Exception):
                _audit.append(
                    "audit_index_dropped",
                    dropped_total=_audit_index_dropped_events,
                    buffer_maxlen=_audit_index_buffer.maxlen,
                )


def _flush_audit_index_batch_locked() -> None:
    """BC-139 + BC-140: drain the audit_index buffer with one
    `executemany` + commit. Caller MUST hold `_audit_index_lock`.

    On `sqlite3.OperationalError`, the drained batch is re-queued at
    the LEFT of the deque so the next flush retries. If the deque is
    at maxlen, re-queueing may drop oldest entries — the drop counter
    captures that. Fail-open: never raises.
    """
    global _audit_index_conn
    if not _audit_index_buffer:
        return
    if not DB_PATH.exists():
        return

    batch = list(_audit_index_buffer)
    _audit_index_buffer.clear()

    try:
        if _audit_index_conn is None:
            _audit_index_conn = sqlite3.connect(DB_PATH, timeout=5)
            _audit_index_conn.execute("PRAGMA journal_mode=WAL")
            _audit_index_conn.execute("PRAGMA synchronous=NORMAL")
            # BC-139: cap WAL growth so a reader-pinned snapshot can't
            # grow the file unbounded under write pressure.
            _audit_index_conn.execute("PRAGMA wal_autocheckpoint=100")
            _audit_index_conn.execute("PRAGMA journal_size_limit=10485760")
        _audit_index_conn.executemany(
            "INSERT INTO audit_index (ts, event, host, finding_id, cve_id, body) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            batch,
        )
        _audit_index_conn.commit()
    except sqlite3.OperationalError as e:
        log.warning("BC-139: audit_index batch flush failed (%d events): %s", len(batch), e)
        _reset_audit_index_conn()
        # Re-queue at the left so the retry picks up oldest-first.
        # BC-140: deque.extendleft reverses order — undo by slicing reversed.
        for row in reversed(batch):
            _audit_index_buffer.appendleft(row)


async def _audit_index_flush_loop_forever() -> None:
    """BC-139 + BC-140: background task that periodically drains the
    buffer. One flusher process-wide keeps the sqlite connection busy
    without lock contention inside the flush path itself.

    Cancellation on shutdown is handled by the lifespan: it schedules a
    final drain + closes the connection.
    """
    while True:
        try:
            await asyncio.sleep(_AUDIT_INDEX_FLUSH_INTERVAL_S)
            with _audit_index_lock:
                _flush_audit_index_batch_locked()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — never kill the flusher
            log.warning("BC-139: unexpected flush-loop error: %s", e)


def _audit_index_shutdown_drain(timeout_s: float = 2.0) -> None:
    """BC-140: lifespan shutdown hook. Drains the buffer once, bounded
    by `timeout_s` so docker-stop grace (10 s) isn't exceeded.
    """
    import time as _time

    deadline = _time.time() + timeout_s
    while _time.time() < deadline:
        with _audit_index_lock:
            if not _audit_index_buffer:
                return
            _flush_audit_index_batch_locked()
        _time.sleep(0.01)


def _audit_index_metrics() -> dict:
    """BC-140: snapshot for `/healthz`. Non-blocking (no lock)."""
    return {
        "audit_index_queue_depth": len(_audit_index_buffer),
        "audit_index_dropped_events": _audit_index_dropped_events,
    }


def _memory_metrics() -> dict:
    """BC-142: current + peak process RSS + container memory cap.

    Stdlib only (no psutil dep). Reads `/proc/self/status` for VmRSS +
    VmPeak; `/sys/fs/cgroup/memory.max` (cgroup v2) with a v1 fallback
    for `memory.limit_in_bytes`. Fail-open — any read error → fields
    absent (operator sees "no memory signal", not an error).

    Returns up to three keys:
        rss_mb         current process RSS, rounded to MB
        rss_peak_mb    max RSS observed since process start
        mem_limit_mb   container cgroup limit (null when uncapped / N/A)
    """
    out: dict = {}
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    out["rss_mb"] = int(line.split()[1]) // 1024
                elif line.startswith("VmPeak:") or line.startswith("VmHWM:"):
                    # VmHWM = high-water-mark RSS (preferred).
                    # VmPeak = peak virtual (upper bound; fallback).
                    key = "rss_peak_mb"
                    if key not in out or line.startswith("VmHWM:"):
                        out[key] = int(line.split()[1]) // 1024
    except OSError:
        return out  # No /proc (macOS dev, etc.) → empty dict.

    # Container cgroup memory limit.
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path) as f:
                raw = f.read().strip()
            if raw == "max":
                out["mem_limit_mb"] = None  # Explicitly unbounded.
            else:
                limit_bytes = int(raw)
                # Kernel sentinel for "no limit" on v1 is 2**63-1 or similar huge.
                if limit_bytes > 2**60:
                    out["mem_limit_mb"] = None
                else:
                    out["mem_limit_mb"] = limit_bytes // (1024 * 1024)
            break
        except (OSError, ValueError):
            continue
    return out


def _rebuild_audit_index_if_empty() -> None:
    """BC-132: bootstrap the audit_index from audit.log if the index
    table is empty but the log has events. Runs at hub startup so a
    pre-BC-132 DB upgrades cleanly."""
    if not DB_PATH.exists():
        return
    audit_path = DATA_DIR / "audit.log"
    if not audit_path.exists():
        return
    try:
        con = sqlite3.connect(DB_PATH, timeout=10)
    except sqlite3.OperationalError:
        return
    try:
        row = con.execute("SELECT COUNT(*) FROM audit_index").fetchone()
        if row and row[0] > 0:
            return  # Index already populated.
        log.info("BC-132: audit_index empty — rebuilding from audit.log")
        batch: list[tuple] = []
        n = 0
        with audit_path.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                batch.append(
                    (
                        int(e.get("ts", 0)) if isinstance(e.get("ts"), int) else 0,
                        str(e.get("event", "")),
                        e.get("host"),
                        e.get("finding_id"),
                        e.get("cve_id"),
                        json.dumps(e, default=str),
                    ),
                )
                n += 1
                if len(batch) >= 5000:
                    con.executemany(
                        "INSERT INTO audit_index "
                        "(ts, event, host, finding_id, cve_id, body) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        batch,
                    )
                    batch.clear()
        if batch:
            con.executemany(
                "INSERT INTO audit_index "
                "(ts, event, host, finding_id, cve_id, body) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                batch,
            )
        con.commit()
        log.info("BC-132: audit_index rebuilt — %d events indexed", n)
    except sqlite3.OperationalError as e:
        log.warning("BC-132: audit_index rebuild failed: %s", e)
    finally:
        con.close()


def _build_audit_where(
    event_types: set[str] | None,
    host: str | None,
    finding_id: str | None,
    cve_id: str | None,
    since_ts: int | None,
) -> tuple[str, list]:
    """BC-132: assemble the WHERE clause + params for an audit_index
    query. Extracted so `_query_audit_index` stays under the
    complexity gate."""
    where: list[str] = []
    params: list = []
    if event_types:
        where.append(f"event IN ({','.join('?' * len(event_types))})")
        params.extend(event_types)
    if host:
        where.append("host = ?")
        params.append(host)
    if finding_id:
        where.append("finding_id = ?")
        params.append(finding_id)
    if cve_id:
        where.append("cve_id = ?")
        params.append(cve_id)
    if since_ts is not None:
        where.append("ts >= ?")
        params.append(since_ts)
    clause = " WHERE " + " AND ".join(where) if where else ""
    return clause, params


def _query_audit_index(
    matcher: Callable[[dict], bool],
    limit: int,
    *,
    event_types: set[str] | None = None,
    host: str | None = None,
    finding_id: str | None = None,
    cve_id: str | None = None,
    since_ts: int | None = None,
) -> list[dict] | None:
    """BC-132: indexed-fast `/audit*` read path. Returns `limit`
    matching events newest-first via SQL, or `None` if the index is
    unavailable OR empty (caller falls back to file-tail).

    Empty index triggers a file-tail fallback so pre-BC-132 DBs and
    test fixtures that write audit.log directly (bypassing
    `_audit.append`) still see results. The lifespan path calls
    `_rebuild_audit_index_if_empty()` on boot to populate the index
    from pre-existing audit.log entries so this fallback is a one-
    shot condition, not a repeated cost.
    """
    if not DB_PATH.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    except sqlite3.OperationalError:
        return None
    try:
        row = con.execute("SELECT COUNT(*) FROM audit_index LIMIT 1").fetchone()
        if not row or row[0] == 0:
            return None  # empty → caller falls back to file-tail
        clause, params = _build_audit_where(
            event_types,
            host,
            finding_id,
            cve_id,
            since_ts,
        )
        fetch_limit = max(limit * 2, limit + 10)
        sql = f"SELECT body FROM audit_index{clause} ORDER BY ts DESC LIMIT ?"
        matches: list[dict] = []
        for (body,) in con.execute(sql, [*params, fetch_limit]):
            try:
                e = json.loads(body)
            except json.JSONDecodeError:
                continue
            if matcher(e):
                matches.append(e)
                if len(matches) >= limit:
                    break
        return matches
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()


def _read_audit_events() -> list[dict]:
    """Legacy: reads the entire audit.log, parses every line, returns
    newest-first. Kept for utility use (re-indexing scripts, analytical
    tools). Production HTTP paths use `_tail_audit_events` instead
    (BC-131)."""
    audit_path = DATA_DIR / "audit.log"
    if not audit_path.exists():
        return []
    events: list[dict] = []
    for line in audit_path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    events.reverse()
    return events


def _tail_audit_events(
    matcher: Callable[[dict], bool],
    limit: int,
    chunk_size: int = 65536,
) -> list[dict]:
    """BC-131: read audit.log backward from EOF in `chunk_size` chunks,
    parse newest-first, early-exit after `limit` matches.

    The first line of every chunk (before the first \\n) might be a
    partial line truncated from a prior event. It becomes `leftover`
    prepended to the next (earlier) chunk's bytes so chunk-boundary
    events reassemble. At BOF the first line is complete too.

    Latency is bounded by the result set size plus the chunk that
    contains the oldest match, not by the full log size. For the
    common case (recent events match recent query), ~1 chunk read.
    """
    audit_path = DATA_DIR / "audit.log"
    if not audit_path.exists():
        return []
    cap = max(1, limit)
    matches: list[dict] = []
    leftover = b""

    with audit_path.open("rb") as f:
        f.seek(0, 2)
        pos = f.tell()

        while pos > 0 and len(matches) < cap:
            read_size = min(chunk_size, pos)
            pos -= read_size
            f.seek(pos)
            chunk = f.read(read_size) + leftover
            at_bof = pos == 0

            # Split by \n. Line 0 may be partial (becomes leftover for
            # the next earlier chunk); lines[1:] are known complete.
            # At BOF line 0 is also complete.
            lines = chunk.split(b"\n")
            if at_bof:
                complete_lines = lines
                leftover = b""
            else:
                leftover = lines[0]
                complete_lines = lines[1:]

            # Iterate newest within this chunk first (end-of-chunk is
            # the newer side of the file).
            for raw in reversed(complete_lines):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    e = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if matcher(e):
                    matches.append(e)
                    if len(matches) >= cap:
                        break

    return matches


def _enrich_findings_batch(events: list[dict]) -> None:
    """BC-131: one-shot batched replacement for the pre-BC-131
    per-call `_load_finding_lookup()` full-table scan. Collects the set
    of finding_id values from the matched events, issues ONE `SELECT
    cve_id, host, cve_alias FROM findings WHERE id IN (?, …)`, and
    applies `setdefault` on the matching events in-place.

    Zero DB roundtrips when no event carries `finding_id` (e.g. a
    page of hub_startup / scan_integrity / heartbeat_integrity_
    mismatch / transfer_hash_mismatch events)."""
    ids = {e["finding_id"] for e in events if e.get("finding_id")}
    if not ids:
        return
    if not DB_PATH.exists():
        return
    lookup: dict[str, tuple[str, str, str | None]] = {}
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            cols = {row[1] for row in con.execute("PRAGMA table_info(findings)")}
            has_alias = "cve_alias" in cols
            select_cols = "id, cve_id, host, cve_alias" if has_alias else "id, cve_id, host"
            placeholders = ",".join("?" * len(ids))
            for r in con.execute(
                f"SELECT {select_cols} FROM findings WHERE id IN ({placeholders})",
                tuple(ids),
            ):
                lookup[r[0]] = (r[1], r[2], r[3] if has_alias else None)
        finally:
            con.close()
    except sqlite3.Error:
        return
    for e in events:
        fid = e.get("finding_id")
        if fid and fid in lookup:
            cve_id, h, alias = lookup[fid]
            e.setdefault("cve_id", cve_id)
            e.setdefault("host", h)
            if alias is not None:
                e.setdefault("cve_alias", alias)


def _load_finding_lookup() -> dict[str, tuple[str, str, str | None]]:
    lookup: dict[str, tuple[str, str, str | None]] = {}
    if not DB_PATH.exists():
        return lookup
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            cols = {row[1] for row in con.execute("PRAGMA table_info(findings)")}
            has_alias = "cve_alias" in cols
            select_cols = "id, cve_id, host, cve_alias" if has_alias else "id, cve_id, host"
            for r in con.execute(f"SELECT {select_cols} FROM findings").fetchall():
                lookup[r[0]] = (r[1], r[2], r[3] if has_alias else None)
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return lookup


def _audit_event_matches(
    e: dict,
    *,
    since: int | None,
    until: int | None,
    event_types: set[str] | None,
    cve: str | None,
    host: str | None,
    finding: str | None,
) -> bool:
    ts = e.get("ts", 0)
    if since is not None and ts < since:
        return False
    if until is not None and ts > until:
        return False
    if event_types and e.get("event") not in event_types:
        return False
    if cve and e.get("cve_id") != cve and e.get("cve_alias") != cve:
        return False
    if host and e.get("host") != host:
        return False
    return not (finding and e.get("finding_id") != finding)


@api.get("/audit/integrity", dependencies=[Depends(require_cli_token)])
async def http_audit_integrity(
    since: str | None = None,
    host: str | None = None,
    limit: int = 500,
) -> list[dict]:
    """BC-126: scan_integrity audit events for the verify-integrity CLI.

    `since` accepts `24h` / `60m` / `7d` / `30s` (same parser the CLI uses).
    `host` narrows to a single scout. Response is a JSON list capped at
    10k rows to match /findings.

    BC-131: backed by `_tail_audit_events` for bounded-by-result-set
    latency. No finding-enrichment needed (scan_integrity carries no
    finding_id).
    """
    cap = max(1, min(limit, 10000))
    since_ts = _parse_since_spec(since) if since else None

    def matcher(e: dict) -> bool:
        if e.get("event") != "scan_integrity":
            return False
        if host and e.get("host") != host:
            return False
        if since_ts is not None:
            raw_ts = e.get("ts")
            if isinstance(raw_ts, int) and raw_ts < since_ts:
                return False
        return True

    # BC-132: try the indexed path first; fall back to file-tail if
    # the index is unavailable (test mode / pre-index DB).
    indexed = _query_audit_index(
        matcher,
        cap,
        event_types={"scan_integrity"},
        host=host,
        since_ts=since_ts,
    )
    if indexed is not None:
        return indexed
    return _tail_audit_events(matcher, cap)


def _parse_since_spec(spec: str) -> int | None:
    """BC-126: `24h` / `60m` / `7d` / `30s` → unix ts N seconds ago.
    Returns None for unparseable input (callers treat as no filter)."""
    import re as _re
    import time as _time

    m = _re.fullmatch(r"(\d+)\s*([smhd])", spec.strip())
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    secs = n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return int(_time.time()) - secs


@api.get("/audit", dependencies=[Depends(require_cli_token)])
async def http_audit(
    last: int = 50,
    since: int | None = None,
    until: int | None = None,
    event: str | None = None,
    cve: str | None = None,
    host: str | None = None,
    finding: str | None = None,
) -> list[dict]:
    """BC-055: enriched audit tail (newest first).

    BC-131: backed by `_tail_audit_events` (bounded-by-result-set
    latency) + `_enrich_findings_batch` (one SELECT instead of a
    full-table scan). Previously this path did two O(N) scans per
    request; now both are O(result-set) for the common case.
    """
    event_types = {e.strip() for e in event.split(",")} if event else None
    cap = max(1, min(last, 10000))

    # When cve is set, we can't push the cve check into the matcher
    # because some events only carry `finding_id` and get their cve_id
    # populated by `_enrich_findings_batch` AFTER the tail read. We
    # strip cve from the pre-enrichment matcher, over-fetch to absorb
    # the post-enrichment filter loss, then filter + trim. 4× is cheap
    # for recent-match queries (one chunk) and bounded for rare ones.
    overfetch = cap * 4 if cve else cap

    def matcher(e: dict) -> bool:
        return _audit_event_matches(
            e,
            since=since,
            until=until,
            event_types=event_types,
            cve=None,  # cve handled post-enrichment so finding_id-only events survive
            host=host,
            finding=finding,
        )

    # BC-132: try the indexed read path first; fall back to BC-131's
    # tail-chunked file read when the index is unavailable.
    matched = _query_audit_index(
        matcher,
        overfetch,
        event_types=event_types,
        host=host,
        finding_id=finding,
        since_ts=since,
    )
    if matched is None:
        matched = _tail_audit_events(matcher, overfetch)
    _enrich_findings_batch(matched)

    if cve:
        matched = [e for e in matched if e.get("cve_id") == cve or e.get("cve_alias") == cve]
    return matched[:cap]


@api.get("/fleet", dependencies=[Depends(require_cli_token)])
async def http_fleet() -> list[dict]:
    """BC-055/BC-061: per-host fleet summary.

    BC-061: driven by the `scouts` registry (LEFT JOIN findings) so zero-
    finding scouts are visible. Each row carries a liveness `status`
    computed from `now - last_posted_ts` against the configurable
    thresholds.
    """
    if not DB_PATH.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            schema_tables = {
                row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            # Pre-BC-061 DBs may not have the scouts table yet (upgrade in flight);
            # fall back to the findings-derived shape without liveness.
            if "scouts" not in schema_tables:
                rows = con.execute(
                    "SELECT host, MAX(last_seen_ts), "
                    "SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END), "
                    "COUNT(*) FROM findings GROUP BY host"
                ).fetchall()
                legacy = True
            else:
                # BC-063: four extra per-scout columns surface in /fleet.
                # Columns 7-10 are nullable (pre-BC-063 scouts); callers
                # treat them as optional / render "-" / "?" when missing.
                # BC-092: also surface s.role so `make status` can render
                # the canary ring position. Column index 11; None for pre-
                # BC-092 scouts (SELECT returns the DB default `workstation`
                # via ALTER TABLE in init_db).
                rows = con.execute("""
                    SELECT s.host,
                           s.first_seen_ts,
                           s.last_posted_ts,
                           s.last_sbom_count,
                           COALESCE(MAX(f.last_seen_ts), 0),
                           COALESCE(SUM(CASE WHEN f.status = 'open' THEN 1 ELSE 0 END), 0),
                           COUNT(f.id),
                           s.software_version,
                           s.api_version,
                           s.last_health,
                           s.last_scan_ts,
                           s.role
                    FROM scouts s
                    LEFT JOIN findings f ON f.host = s.host
                    GROUP BY s.host, s.first_seen_ts, s.last_posted_ts,
                             s.last_sbom_count, s.software_version,
                             s.api_version, s.last_health, s.last_scan_ts,
                             s.role
                """).fetchall()
                legacy = False
        finally:
            con.close()
    except sqlite3.Error:
        return []
    now = int(time.time())
    if legacy:
        out = [
            {
                "host": r[0],
                "last_seen_ts": int(r[1] or 0),
                "open_findings": int(r[2] or 0),
                "total_findings": int(r[3] or 0),
            }
            for r in rows
            if r[0]
        ]
        out.sort(key=lambda e: e["last_seen_ts"], reverse=True)
        return out
    # BC-064: heartbeat-stale threshold. 2× scout interval (default 60s)
    # with a 300s floor so operators who disabled heartbeats
    # (SCOUT_HEARTBEAT_INTERVAL_S=0) fall back to BC-061 scan-cadence
    # semantics instead of flapping every scout to stale instantly.
    _hb_interval = int(os.environ.get("SCOUT_HEARTBEAT_INTERVAL_S", "60"))
    _hb_stale_threshold = max(2 * _hb_interval, 300)
    out = [
        {
            "host": r[0],
            "first_seen_ts": int(r[1] or 0),
            "last_posted_ts": int(r[2] or 0),
            "last_sbom_count": int(r[3] or 0),
            # BC-055 legacy: findings-derived watermark. Kept in the response
            # for back-compat; `status.py` reads `last_heartbeat_ts` instead
            # since BC-064 (findings watermark was misleading in FLEET UX).
            "last_seen_ts": int(r[4] or 0),
            "open_findings": int(r[5] or 0),
            "total_findings": int(r[6] or 0),
            "status": _fleet_status(int(r[2] or 0), now),
            # BC-063: per-scout metadata. None for pre-BC-063 scouts.
            "software_version": r[7],
            "api_version": r[8],
            "last_health": r[9],
            "last_scan_ts": int(r[10]) if r[10] is not None else None,
            # BC-092: canary ring role. Falls back to 'workstation' for pre-
            # BC-092 scouts (the schema ALTER adds the column with that default).
            "role": r[11] if r[11] else "workstation",
            # BC-064: honest "last contact" + stale flag so the UI can
            # drop a cached last_health label that we can't trust anymore.
            "last_heartbeat_ts": int(r[2] or 0),
            "heartbeat_stale": bool(int(r[2] or 0) > 0 and now - int(r[2]) > _hb_stale_threshold),
        }
        for r in rows
        if r[0]
    ]
    out.sort(key=lambda e: e["last_posted_ts"], reverse=True)
    return out


# Operator-allowed PATCH targets. Reflects the states a human can
# transition a finding into — system states (`regressed`, `verification_failed`)
# are not operator-initiated.
_OPERATOR_MUTABLE_STATUSES: frozenset[str] = frozenset({"snoozed", "accepted", "fixed", "open"})


@api.patch("/findings/{finding_id}", dependencies=[Depends(require_cli_token)])
async def http_patch_finding(finding_id: str, payload: dict) -> dict:
    """BC-055: mutate finding status from a remote CLI.

    Body: `{"status": "snoozed" | "accepted" | "fixed" | "open"}`.
    Returns the updated row. 404 on unknown id, 400 on invalid status.
    """
    new_status = payload.get("status", "")
    if new_status not in _OPERATOR_MUTABLE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"invalid status {new_status!r}; must be one of "
            f"{sorted(_OPERATOR_MUTABLE_STATUSES)}",
        )
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute(
            "SELECT id, host, cve_id, status FROM findings WHERE id = ?",
            (finding_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"no finding with id={finding_id!r}")
        old_status = row[3]
        con.execute(
            "UPDATE findings SET status = ? WHERE id = ?",
            (new_status, finding_id),
        )
        con.commit()
    finally:
        con.close()
    _audit.append(
        "status_change",
        finding_id=finding_id,
        host=row[1],
        cve_id=row[2],
        old_status=old_status,
        new_status=new_status,
        source="http",
    )
    return {
        "id": finding_id,
        "host": row[1],
        "cve_id": row[2],
        "old_status": old_status,
        "status": new_status,
    }


def _scan_trigger_once(
    scout_url: str,
) -> tuple[int | None, str | None, str | None]:
    """BC-112: single-attempt POST to scout. Returns
    `(status_code, body_or_None, transport_error_or_None)`.

    Shared by the retry loop so first-try and retry go through the
    same code path. `status_code` is set on both success and 4xx-5xx
    (HTTPError.code); `transport_error` is set only when the socket
    layer fails (DNS, connection refused, timeout) — the kind of
    failure that justifies a retry.
    """
    import urllib.error
    import urllib.request

    req = urllib.request.Request(scout_url, method="POST", data=b"")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 — internal URL
            return resp.status, resp.read().decode() or "{}", None
    except urllib.error.HTTPError as exc:
        # 4xx/5xx is a real response from scout — don't retry on, e.g., 401.
        return exc.code, exc.read().decode()[:200], None
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
        return None, None, exc.__class__.__name__


@api.post("/scan/trigger", dependencies=[Depends(require_cli_token)])
async def http_scan_trigger() -> dict:
    """BC-055: proxy to the scout's local scan trigger.

    Scout stays bound inside the compose network — no host-side port
    exposure. The hub reaches it on `scout:8001` (Docker DNS).

    BC-112: retry on transport failure (DNS blip, connection refused,
    timeout) up to `BEACONRY_SCAN_TRIGGER_MAX_ATTEMPTS` with short
    backoff. 4xx/5xx from scout are NOT retried — those are real
    responses the operator should see.
    """
    scout_url = os.environ.get("SCOUT_TRIGGER_URL", "http://scout:8001/scan/trigger")
    last_err = "no attempts"
    for attempt in range(1, SCAN_TRIGGER_MAX_ATTEMPTS + 1):
        status_code, body, transport_err = await asyncio.to_thread(_scan_trigger_once, scout_url)
        if transport_err is None:
            # 2xx or 4xx/5xx — a real response. Success or non-retryable error.
            if status_code is not None and 200 <= status_code < 300:
                parsed: dict[str, object]
                try:
                    parsed = json.loads(body or "{}")
                except json.JSONDecodeError:
                    parsed = {"raw": (body or "")[:200]}
                parsed.setdefault("code", status_code)
                if attempt > 1:
                    parsed["retry_attempts"] = attempt
                return parsed
            return {
                "status": "error",
                "code": status_code,
                "detail": (body or "")[:200],
            }
        last_err = transport_err
        if attempt < SCAN_TRIGGER_MAX_ATTEMPTS:
            await asyncio.sleep(SCAN_TRIGGER_BASE_S * (2 ** (attempt - 1)))
    raise HTTPException(
        status_code=503,
        detail=f"scout unreachable after {SCAN_TRIGGER_MAX_ATTEMPTS} attempt(s): {last_err}",
    )


def _grype_db_dir() -> Path:
    return Path(os.environ.get("GRYPE_DB_CACHE_DIR", "/data/grype-db"))


async def _grype_db_update_once() -> tuple[bool, str]:
    """BC-109: single-attempt `grype db update`. Returns `(ok, error_tail)`.

    Pulled out of lifespan so the startup path AND the background retry
    loop share the exact same subprocess invocation — same exit-code
    interpretation, same stderr truncation.
    """
    global _grype_db_update_attempts, _grype_db_last_update_ts, _grype_db_last_error
    _grype_db_update_attempts += 1
    try:
        proc = await asyncio.create_subprocess_exec(
            "grype",
            "db",
            "update",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
    except (OSError, FileNotFoundError) as e:
        err = f"spawn failed: {e}"
        _grype_db_last_error = err[:400]
        return False, err
    if proc.returncode != 0:
        err = stderr.decode(errors="replace")[:400]
        _grype_db_last_error = err
        return False, err
    _grype_db_last_update_ts = int(time.time())
    _grype_db_last_error = ""
    return True, ""


def _next_grype_backoff(prev: int) -> int:
    """BC-109: doubling backoff clamped to [BASE_S, MAX_S]."""
    if prev <= 0:
        return GRYPE_DB_RETRY_BASE_S
    return min(prev * 2, GRYPE_DB_BACKOFF_MAX_S)


async def _grype_db_update_retry_loop_forever() -> (
    None
):  # pragma: no cover - infinite loop; tested via _grype_db_update_once
    """BC-109: keeps retrying `grype db update` with capped exponential
    backoff until it succeeds, then exits. Fired only when the startup
    single-shot fails — otherwise no task is spawned (saves resources).

    `/readyz` already returns 503 for `grype_db` when the cache dir is
    empty, so compose keeps the hub unhealthy and scout
    `depends_on: service_healthy` blocks downstream — no behavior change
    there. BC-109's job is to eventually resolve the 503 without manual
    hub restart.
    """
    backoff = 0
    while True:
        backoff = _next_grype_backoff(backoff)
        log.info(
            "BC-109: grype db retry in %ds (attempt=%d)", backoff, _grype_db_update_attempts + 1
        )
        await asyncio.sleep(backoff)
        ok, err = await _grype_db_update_once()
        if ok:
            log.info("BC-109: grype db ready after %d attempt(s)", _grype_db_update_attempts)
            return
        log.warning("BC-109: grype db retry %d failed: %s", _grype_db_update_attempts, err[:200])


def _telegram_check() -> str:
    if MOCK:
        return "mock"
    return "polling" if tg_app is not None else "not_running"


def _hub_readyz_providers() -> dict[str, str]:
    """Local prereq probes — must NOT include external services (restart-loop trap)."""
    return {
        "db": check_db(DB_PATH),
        "grype_db": check_dir_populated(_grype_db_dir()),
        "grype_binary": check_binary("grype"),
    }


def _hub_healthz_summary() -> dict:
    kev_summary = _kev.freshness()
    checks = {
        **_hub_readyz_providers(),
        "telegram": _telegram_check(),
        "last_scan_ts": _last_scan_ts,
        # BC-020: KEV freshness. Status is "ok" | "stale" | "unfetched".
        **kev_summary,
        # BC-066: configured executor (manual|docker). Lets operators
        # confirm `BEACONRY_EXECUTOR` is wired without reading env.
        "executor": EXECUTOR_NAME,
        # BC-086: configured auto-fix threshold (consecutive absent scans
        # before a finding flips to auto_fixed). Surfaced so `make status`
        # shows it without the operator having to read env.
        "auto_fix_threshold": AUTO_FIX_THRESHOLD,
        # BC-109: grype db retry diagnostics. Attempts > 1 means the
        # startup single-shot failed and the background retry loop had
        # to kick in. last_update_ts is the latest success; last_error is
        # the latest failure stderr tail (truncated to 400 chars).
        "grype_db_update_attempts": _grype_db_update_attempts,
        "grype_db_last_update_ts": _grype_db_last_update_ts,
        "grype_db_last_error": _grype_db_last_error,
        # BC-115: audit-log write health. `audit_degraded=True` means the
        # LAST write attempt failed (sticky until the next success).
        # `audit_write_failures` is cumulative since hub start — a non-zero
        # count that stabilizes means the audit layer recovered; a count
        # still climbing means the problem persists (disk full, perms).
        **_audit.status(),
        # BC-122: monotonic counter of /scan POSTs whose claimed
        # transfer_hash didn't match hub's recompute. Non-zero = silent
        # corruption somewhere on the scout→hub path; audit log has
        # per-event details. `beaconry status` surfaces this in DETAILS.
        "pipeline_integrity_mismatches": _pipeline_integrity_mismatches,
        # BC-140: audit_index observability. `audit_index_queue_depth` is
        # the current in-memory buffer size (should return to ~0 within
        # one flush interval); `audit_index_dropped_events` is cumulative
        # overflow count (0 under healthy load). Both are config echoes,
        # not health signals — excluded from the aggregate `degraded`
        # check below. A growing queue depth or climbing dropped count
        # means the flusher is falling behind; operators see it in
        # `beaconry status` DETAILS before any user-visible impact.
        **_audit_index_metrics(),
        # BC-143: is the heap-introspection tool armed? Operator-
        # visible so they remember to turn it off after an
        # investigation (it costs ~10-20%% CPU while on).
        "tracemalloc_enabled": _tracemalloc_enabled(),
        # BC-142: process memory. rss_mb climbing is an operator signal
        # that a leak is in progress; rss_peak_mb since boot shows the
        # worst case; mem_limit_mb is the BC-141 cgroup cap (null when
        # uncapped, e.g. tests). Pure /proc + /sys reads; no psutil.
        **_memory_metrics(),
        # BC-123: policy knobs echoed back so `beaconry status` can show
        # them in a POLICIES line. Operator sees running config without
        # `docker exec env` greps. These are config echoes, not health
        # signals — excluded from the aggregate `degraded` check below.
        "min_cvss": MIN_CVSS,
        "max_findings_per_run": int(os.environ.get("BEACONRY_MAX_FINDINGS_PER_RUN", "5")),
        "scan_interval_s": int(os.environ.get("SCAN_INTERVAL", "300")),
    }
    # KEV is non-fatal — stale/unfetched surface in /healthz but don't flip "degraded".
    # BC-066: executor is a policy label, not a health signal — exclude it too.
    # BC-086: auto_fix_threshold is a config echo, not a health signal — exclude.
    # BC-109: grype_db retry counters/last_error are informational — exclude.
    # BC-115: audit health surfaces separately; exclude from aggregate degraded
    # check (operators see `audit_degraded=True` directly in checks block).
    bool_checks = [
        v
        for k, v in checks.items()
        if k
        not in (
            "last_scan_ts",
            "kev",
            "kev_last_fetch_s",
            "kev_count",
            "executor",
            "auto_fix_threshold",
            "grype_db_update_attempts",
            "grype_db_last_update_ts",
            "grype_db_last_error",
            "audit_degraded",
            "audit_write_failures",
            "audit_last_error",
            # BC-122: counter, not a boolish check.
            "pipeline_integrity_mismatches",
            # BC-123: policy echoes, not health signals.
            "min_cvss",
            "max_findings_per_run",
            "scan_interval_s",
        )
    ]
    degraded = any(v not in ("ok", "polling", "mock") for v in bool_checks)
    return {
        "status": "degraded" if degraded else "ok",
        # BC-062: three independent version axes. Software is the shipped
        # release (VERSION file). API is the HTTP contract integer.
        # Schema is the SQLite PRAGMA user_version this binary expects.
        "version": {
            "software": SOFTWARE_VERSION,
            "api": API_VERSION,
            "schema": EXPECTED_SCHEMA_VERSION,
        },
        "checks": checks,
    }


api.include_router(
    build_router(
        livez_provider=lambda: "alive",
        readyz_providers=_hub_readyz_providers,
        startup_flag_getter=lambda: _startup_complete,
        healthz_summary_getter=_hub_healthz_summary,
    )
)


@api.get("/health")
async def health(response: _FastAPIResponse) -> dict:
    """Legacy alias — kept as a transitional compat endpoint for pre-BC-010
    monitors. Delegates to the same readyz logic via the shared provider.
    """
    checks = _hub_readyz_providers()
    failed = [k for k, v in checks.items() if v != "ok"]
    if failed:
        response.status_code = 503
        return {"status": "not_ready"}
    return {"status": "ready"}


# BC-143 — on-demand Python heap introspection via tracemalloc.
# Default off; operator enables during a leak hunt via
# BEACONRY_TRACEMALLOC=1. The endpoint reports top-N allocators by
# cumulative size. `_tracemalloc_snapshots` stores labeled snapshots
# so /_tracemalloc/diff can compare before/after a load window.

import tracemalloc as _tracemalloc_mod  # noqa: E402

_tracemalloc_snapshots: dict[str, _tracemalloc_mod.Snapshot] = {}


def _tracemalloc_enabled() -> bool:
    try:
        import tracemalloc

        return tracemalloc.is_tracing()
    except ImportError:
        return False


def _tracemalloc_top_payload(limit: int = 20) -> dict:
    try:
        import tracemalloc
    except ImportError:
        return {"enabled": False, "hint": "tracemalloc module unavailable"}
    if not tracemalloc.is_tracing():
        return {
            "enabled": False,
            "hint": "set BEACONRY_TRACEMALLOC=1 and restart the hub",
        }
    snap = tracemalloc.take_snapshot()
    stats = snap.statistics("lineno")
    total_bytes = sum(s.size for s in stats)
    return {
        "enabled": True,
        "total_mb": round(total_bytes / 1024 / 1024, 1),
        "top": [
            {
                "file": str(s.traceback[0].filename),
                "lineno": s.traceback[0].lineno,
                "size_mb": round(s.size / 1024 / 1024, 2),
                "count": s.count,
            }
            for s in stats[:limit]
        ],
    }


@api.get("/_tracemalloc/top", dependencies=[Depends(require_cli_token)])
async def http_tracemalloc_top(limit: int = 20) -> dict:
    """BC-143: top-N current allocators by cumulative size.

    Default off (returns `enabled: false` hint). When
    BEACONRY_TRACEMALLOC=1 at boot, returns top allocators per
    file:lineno — operator cross-references with the live BC list in
    `docs/operations/memory-leak-hunt.md`.
    """
    return _tracemalloc_top_payload(limit=max(1, min(limit, 200)))


@api.post("/_tracemalloc/snapshot", dependencies=[Depends(require_cli_token)])
async def http_tracemalloc_snapshot(label: str = "t0") -> dict:
    """BC-143: label the current allocation set. Used by the
    before/after workflow: snapshot 't0', run load, then diff."""
    try:
        import tracemalloc
    except ImportError:
        return {"enabled": False, "hint": "tracemalloc module unavailable"}
    if not tracemalloc.is_tracing():
        return {
            "enabled": False,
            "hint": "set BEACONRY_TRACEMALLOC=1 and restart the hub",
        }
    _tracemalloc_snapshots[label] = tracemalloc.take_snapshot()
    return {"enabled": True, "label": label, "stored": True}


@api.get("/_tracemalloc/diff", dependencies=[Depends(require_cli_token)])
async def http_tracemalloc_diff(label: str = "t0", limit: int = 20) -> dict:
    """BC-143: top growers vs a labeled snapshot.

    Paired with /_tracemalloc/snapshot: operator snapshots 't0',
    waits for a load cycle, then calls diff → top growing allocators
    highlighted.
    """
    try:
        import tracemalloc
    except ImportError:
        return {"enabled": False, "hint": "tracemalloc module unavailable"}
    if not tracemalloc.is_tracing():
        return {
            "enabled": False,
            "hint": "set BEACONRY_TRACEMALLOC=1 and restart the hub",
        }
    prior = _tracemalloc_snapshots.get(label)
    if prior is None:
        return {"enabled": True, "label": label, "hint": "no snapshot with that label"}
    now = tracemalloc.take_snapshot()
    diffs = now.compare_to(prior, "lineno")
    return {
        "enabled": True,
        "label": label,
        "top_growers": [
            {
                "file": str(s.traceback[0].filename),
                "lineno": s.traceback[0].lineno,
                "size_diff_mb": round(s.size_diff / 1024 / 1024, 3),
                "count_diff": s.count_diff,
                "size_mb": round(s.size / 1024 / 1024, 3),
                "count": s.count,
            }
            for s in diffs[:limit]
        ],
    }


# BC-096 — baked-in SBOM. Served from image-root `/sbom.json`.
# Tests monkeypatch `hub.SBOM_PATH` to point at a tempfile fixture.
# 503 when the file is missing so dev/host runs degrade cleanly instead
# of 500ing (no new env var — this constant is the one knob).
SBOM_PATH = "/sbom.json"


@api.get("/sbom")
async def sbom(response: _FastAPIResponse) -> "_FastAPIResponseOrDict":
    from fastapi.responses import FileResponse, JSONResponse

    if not os.path.isfile(SBOM_PATH):
        return JSONResponse(
            status_code=503,
            content={
                "status": "sbom_unavailable",
                "detail": (
                    "no /sbom.json baked into this image (dev/host run "
                    "without a built image — see BC-096)"
                ),
            },
        )
    return FileResponse(SBOM_PATH, media_type="application/json")


_FastAPIResponseOrDict = object  # noqa: N816


def dedup_and_cap(findings: list[Finding], cap: int) -> tuple[list[Finding], list[Finding]]:
    """Deduplicate by cve_id (keep highest-CVSS variant), rank by (tier,-cvss),
    return (top_cap, suppressed_rest)."""
    best: dict[str, Finding] = {}
    for f in findings:
        existing = best.get(f.cve_id)
        if existing is None or f.cvss > existing.cvss:
            best[f.cve_id] = f
    unique = sorted(best.values(), key=lambda f: (f.tier, -f.cvss))
    return unique[:cap], unique[cap:]


def format_digest_body(suppressed: list[Finding]) -> str:
    """BC-022 digest render — one HTML blob summarising cap-suppressed findings.
    Pure render; sending is the adapter's job.

    BC-086 post-ship: each bullet carries the source_ref (image/target) so
    the operator can tell which service the CVE belongs to without
    cross-referencing. The host header matches format_notification's style
    for visual consistency.
    """
    import html

    host = suppressed[0].host if suppressed else ""
    lines: list[str] = []
    if host:
        lines.append(f"🖥️ <code>{html.escape(host)}</code>")
    lines.append(f"📋 <b>{len(suppressed)} additional finding(s) suppressed this run</b>")
    kev_count = sum(1 for f in suppressed if f.kev)
    if kev_count:
        lines.append(
            f"⚠️ <b>{kev_count} suppressed finding(s) are KEV</b> — "
            f"raise <code>BEACONRY_MAX_FINDINGS_PER_RUN</code> to see them individually."
        )
    for f in suppressed[:10]:
        prefix = "🚨 " if f.kev else ""
        # Truncate source_ref if very long to keep the bullet readable.
        src = f.source_ref if len(f.source_ref) <= 40 else f.source_ref[:37] + "…"
        lines.append(
            f"• {prefix}<code>{html.escape(f.cve_id)}</code> {f.severity} "
            f"CVSS {f.cvss:.1f} — <code>{html.escape(f.package)}</code> "
            f"on <code>{html.escape(src)}</code>"
        )
    if len(suppressed) > 10:
        lines.append(f"… and {len(suppressed) - 10} more")
    lines.append("\n<i>Raise MIN_CVSS or lower BEACONRY_MAX_FINDINGS_PER_RUN to tune.</i>")
    return "\n".join(lines)


def _digest_hash(suppressed: list[Finding]) -> str:
    """BC-036: stable content hash of a suppressed set — sorted by finding id so
    order doesn't matter, truncated like `make_id` for consistency."""
    joined = ":".join(sorted(f.id for f in suppressed))
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def should_send_digest(host: str, suppressed: list[Finding], *, now: int) -> tuple[bool, str, str]:
    """BC-036: decide whether to send a digest for `host` at `now`.

    Returns (should_send, content_hash, reason). Reason strings are stable
    identifiers emitted to the audit log for forensics.

    Policy:
      - empty suppressed → never send (BC-022 preserved)
      - DIGEST_INTERVAL_S == 0 → always send (pre-BC-036 opt-out)
      - no prior send for this host → send (first_fire)
      - content hash differs from last send AND DIGEST_ON_CONTENT_CHANGE
        → send (content_changed). BC-065 adds the gate so noisy homelabs
        can keep the 24h throttle meaningful.
      - interval elapsed since last send → send (interval_elapsed)
      - otherwise → throttled
    """
    content_hash = _digest_hash(suppressed)
    if not suppressed:
        return False, content_hash, "empty"
    if DIGEST_INTERVAL_S == 0:
        return True, content_hash, "throttle_disabled"
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute(
            "SELECT last_sent_ts, last_hash FROM digest_state WHERE host=?", (host,)
        ).fetchone()
    finally:
        con.close()
    if row is None:
        return True, content_hash, "first_fire"
    last_sent_ts, last_hash = row
    if DIGEST_ON_CONTENT_CHANGE and last_hash != content_hash:
        return True, content_hash, "content_changed"
    if now - last_sent_ts >= DIGEST_INTERVAL_S:
        return True, content_hash, "interval_elapsed"
    return False, content_hash, "throttled"


def record_digest_sent(host: str, suppressed: list[Finding], *, now: int) -> None:
    """BC-036: persist last-sent state + emit `digest_sent` audit event.
    BC-058: also emit `notify_digest_sent` with the full list of
    suppressed finding_ids so operators can trace which items the
    digest covered."""
    content_hash = _digest_hash(suppressed)
    con = sqlite3.connect(DB_PATH)
    try:
        con.execute(
            "INSERT INTO digest_state (host, last_sent_ts, last_hash) VALUES (?,?,?) "
            "ON CONFLICT(host) DO UPDATE SET last_sent_ts=excluded.last_sent_ts, "
            "last_hash=excluded.last_hash",
            (host, now, content_hash),
        )
        con.commit()
    finally:
        con.close()
    _audit.append("digest_sent", host=host, hash=content_hash, count=len(suppressed))
    _audit.append(
        "notify_digest_sent",
        host=host,
        finding_ids=[f.id for f in suppressed],
        count=len(suppressed),
    )


def record_digest_throttled(host: str, suppressed: list[Finding], *, now: int, reason: str) -> None:
    """BC-036: emit `digest_throttled` audit event. No DB write — nothing changed."""
    _audit.append(
        "digest_throttled",
        host=host,
        hash=_digest_hash(suppressed),
        count=len(suppressed),
        reason=reason,
    )


async def send_digest(suppressed: list[Finding]) -> None:
    """BC-035: thin wrapper — all enabled notification adapters receive the digest.
    BC-060: audit on dispatch failure so operators can see which digests
    never landed. Exception is re-raised to preserve caller's existing
    error-handling (log.warning in process_sbom_entry)."""
    if not suppressed:
        return
    try:
        await _dispatch_digest(suppressed)
    except Exception as exc:
        _audit.append(
            "notify_digest_sent_failed",
            finding_ids=[f.id for f in suppressed],
            count=len(suppressed),
            reason=_format_fail_reason(exc),
        )
        raise


async def heartbeat_sweep(*, now_ts: int | None = None) -> int:
    """BC-035: scan the DB for stale open findings and emit a reminder for each.

    Returns the number of reminders sent. No-op when HEARTBEAT_ENABLED is False.
    `now_ts` injected for BC-038 scenarios; defaults to real clock.

    Qualifying criteria for a reminder:
      - status='open' (snoozed/accepted/fixed/regressed/fixed_verified skipped)
      - last_seen_ts > now - HEARTBEAT_LIVENESS_WINDOW_S (still in inventory;
        no point reminding about findings scout no longer sees — those will
        auto-close via BC-031 reconcile)
      - last_notified_ts < now - HEARTBEAT_INTERVAL_S (not recently poked)

    Writes `last_notified_ts = now` for each reminded finding so the next
    sweep doesn't re-poke until the interval elapses again. Audit event
    `heartbeat_reminder_sent` emitted per reminder (BC-029)."""
    if not HEARTBEAT_ENABLED:
        return 0
    con = sqlite3.connect(DB_PATH)
    try:
        now = now_ts if now_ts is not None else int(time.time())
        liveness_cutoff = now - HEARTBEAT_LIVENESS_WINDOW_S
        poke_cutoff = now - HEARTBEAT_INTERVAL_S
        rows = con.execute(
            "SELECT id, host, cve_id, package, version, fixed_version, severity, "
            "cvss, source_type, source_ref, description, tier, kev, found_at, "
            "last_notified_ts FROM findings "
            "WHERE status='open' AND last_seen_ts > ? "
            "AND (last_notified_ts = 0 OR last_notified_ts < ?)",
            (liveness_cutoff, poke_cutoff),
        ).fetchall()
    except sqlite3.OperationalError:
        con.close()
        return 0

    sent = 0
    for row in rows:
        finding = Finding(
            id=row[0],
            host=row[1],
            cve_id=row[2],
            package=row[3],
            version=row[4],
            fixed_version=row[5],
            severity=row[6],
            cvss=row[7],
            source_type=row[8],
            source_ref=row[9],
            description=row[10] or "",
            tier=row[11],
            kev=bool(row[12]),
        )
        open_since = row[13] or now
        try:
            await _dispatch_heartbeat(finding, open_since)
        except Exception as e:  # noqa: BLE001
            log.warning("heartbeat notify failed for %s: %s", finding.cve_id, e)
            continue
        con.execute(
            "UPDATE findings SET last_notified_ts = ? WHERE id = ?",
            (now, finding.id),
        )
        days_open = max(1, (now - open_since) // 86400)
        _audit.append(
            "heartbeat_reminder_sent",
            finding_id=finding.id,
            cve_id=finding.cve_id,
            days_open=days_open,
        )
        sent += 1
    con.commit()
    con.close()
    if sent:
        log.info("BC-035: heartbeat sweep sent %d reminder(s)", sent)
    return sent


def _record_manual_claim(finding_id: str, now_ts: int) -> None:
    """BC-066: write `last_claim_ts = now_ts` for a finding. Idempotent;
    tolerant of pre-BC-066 DBs where the column may not exist yet."""
    con = sqlite3.connect(DB_PATH)
    try:
        with contextlib.suppress(sqlite3.OperationalError):
            con.execute(
                "UPDATE findings SET last_claim_ts = ? WHERE id = ?",
                (now_ts, finding_id),
            )
            con.commit()
    finally:
        con.close()


async def manual_claim_sweep(*, now_ts: int | None = None) -> int:
    """BC-066: for every open finding with an overdue manual-fix claim,
    send a reminder notification and bump `last_claim_ts` so the next
    reminder lands one interval later.

    Returns the number of reminders sent. No-op when
    `MANUAL_REMINDER_INTERVAL_S == 0`.

    Qualifying criteria:
      - status='open' (reconcile's auto-close for `fixed_verified` is the
        natural off-switch — a confirmed fix stops the sweep)
      - last_claim_ts > 0 (operator actually tapped [Fix now])
      - now - last_claim_ts > MANUAL_REMINDER_INTERVAL_S

    Called from `_heartbeat_loop_forever` on the same tick as the BC-035
    sweep — one background loop, two policies.
    """
    if MANUAL_REMINDER_INTERVAL_S <= 0:
        return 0
    con = sqlite3.connect(DB_PATH)
    try:
        now = now_ts if now_ts is not None else int(time.time())
        cutoff = now - MANUAL_REMINDER_INTERVAL_S
        rows = con.execute(
            "SELECT id, host, cve_id, package, version, fixed_version, severity, "
            "cvss, source_type, source_ref, description, tier, kev, last_claim_ts "
            "FROM findings "
            "WHERE status='open' AND last_claim_ts > 0 AND last_claim_ts < ?",
            (cutoff,),
        ).fetchall()
    except sqlite3.OperationalError:
        con.close()
        return 0

    sent = 0
    for row in rows:
        finding = Finding(
            id=row[0],
            host=row[1],
            cve_id=row[2],
            package=row[3],
            version=row[4],
            fixed_version=row[5],
            severity=row[6],
            cvss=row[7],
            source_type=row[8],
            source_ref=row[9],
            description=row[10] or "",
            tier=row[11],
            kev=bool(row[12]),
        )
        claim_age_s = max(1, now - int(row[13] or 0))
        try:
            # Reuse the heartbeat notifier — a reminder "this is still open
            # N minutes after you claimed you'd fix it" is semantically the
            # same shape. The notifier adapter formats; the audit event name
            # distinguishes the two cadences for forensics.
            await notify_heartbeat(finding, now - claim_age_s)
        except Exception as e:  # noqa: BLE001
            log.warning("manual-claim reminder failed for %s: %s", finding.cve_id, e)
            continue
        con.execute(
            "UPDATE findings SET last_claim_ts = ?, last_notified_ts = ? WHERE id = ?",
            (now, now, finding.id),
        )
        _audit.append(
            "manual_fix_reminder_sent",
            finding_id=finding.id,
            cve_id=finding.cve_id,
            claim_age_s=claim_age_s,
        )
        sent += 1
    con.commit()
    con.close()
    if sent:
        log.info("BC-066: manual-claim sweep sent %d reminder(s)", sent)
    return sent


async def snooze_expiry_sweep(*, now_ts: int | None = None) -> int:
    """BC-089: find snoozed findings whose expiry has passed, flip to `open`,
    audit, optionally fire a distinct expiry notification.

    SQL filter `snooze_until_ts > 0` preserves pre-BC-089 legacy snoozes
    (which have `snooze_until_ts = 0` = indefinite). Returns the number of
    rows flipped — operator can observe via DEBUG logs or `make audit
    EVENT=snooze_expired`."""
    now = now_ts if now_ts is not None else int(time.time())
    con = sqlite3.connect(DB_PATH)
    try:
        try:
            rows = con.execute(
                "SELECT id, host, cve_id, package, version, fixed_version, severity, "
                "cvss, source_type, source_ref, description, tier, kev, "
                "snooze_until_ts FROM findings "
                "WHERE status = 'snoozed' AND snooze_until_ts > 0 "
                "AND snooze_until_ts <= ?",
                (now,),
            ).fetchall()
        except sqlite3.OperationalError:
            # init_db hasn't run or column missing on pre-BC-089 DB.
            return 0
        if not rows:
            return 0
        expired: list[tuple[Finding, int]] = []
        for row in rows:
            f = Finding(
                id=row[0],
                host=row[1],
                cve_id=row[2],
                package=row[3],
                version=row[4],
                fixed_version=row[5],
                severity=row[6],
                cvss=row[7],
                source_type=row[8],
                source_ref=row[9],
                description=row[10] or "",
                tier=row[11],
                kev=bool(row[12]),
            )
            expired.append((f, row[13]))
            con.execute(
                "UPDATE findings SET status = 'open', snooze_until_ts = 0 WHERE id = ?",
                (f.id,),
            )
        con.commit()
    finally:
        con.close()

    for f, prior_snooze_until in expired:
        _audit.append(
            "snooze_expired",
            finding_id=f.id,
            cve_id=f.cve_id,
            host=f.host,
            snooze_until_ts=prior_snooze_until,
        )
        if SNOOZE_NOTIFY_ON_EXPIRE:
            try:
                await notify_snooze_expired(f)
            except Exception as e:  # noqa: BLE001
                log.warning("BC-089 notify_snooze_expired failed for %s: %s", f.cve_id, e)
    log.debug("BC-089 snooze_expiry_sweep flipped=%d now_ts=%d", len(expired), now)
    return len(expired)


async def _snooze_expiry_loop_forever() -> None:  # pragma: no cover - infinite loop
    """BC-089: background task started by lifespan; polls every
    SNOOZE_SWEEP_INTERVAL_S (default 60s)."""
    while True:
        try:
            await snooze_expiry_sweep()
        except Exception as e:  # noqa: BLE001
            log.warning("BC-089: snooze expiry sweep failed: %s", e)
        await asyncio.sleep(SNOOZE_SWEEP_INTERVAL_S)


# ── BC-102: scout-offline detection + stale-scout reconcile ─────────────────
#
# One background task runs on `SCOUT_OFFLINE_SWEEP_INTERVAL_S` cadence. Per
# sweep tick:
#   1. For every scout, compare `now - last_posted_ts` vs
#      `SCOUT_OFFLINE_ALERT_THRESHOLD_S`:
#        - Below threshold + `last_offline_alert_ts > 0` → RECOVERY path:
#          emit `scout_online` audit, Telegram notify, clear the alert ts.
#        - Above threshold + `last_offline_alert_ts == 0` → OFFLINE path:
#          emit `scout_offline` audit, Telegram notify, stamp the alert ts.
#        - Above threshold + `last_offline_alert_ts > 0` → ongoing offline,
#          no alert, but if AUTO_CLOSE_STALE_SCOUT is on, bump absent_count
#          on the scout's findings. On the N-th bump (AUTO_FIX_THRESHOLD),
#          flip to `auto_fixed` with the `finding_auto_fixed_stale_scout`
#          audit so forensics can distinguish from BC-086's path.
#
# Edge-triggered via the `last_offline_alert_ts` column — survives hub
# restarts so we don't re-alert when hub comes back up to find a scout
# still dark. Never-POSTed scouts (last_posted_ts == 0) are ignored.


def scout_offline_sweep(
    *,
    now_ts: int | None = None,
    threshold_s: int | None = None,
    sweep_interval_s: int | None = None,
    auto_close: bool | None = None,
    threshold_ticks: int | None = None,
) -> dict[str, int]:
    """Pure sweep tick. Reads the scouts + findings tables, writes state
    changes + audit events, and returns a counts dict for logging.

    All kwargs resolve to the module-level config by default; tests
    pass explicit values + monkeypatch `time.time` to exercise all
    branches deterministically without clocks or Telegram.

    Returns: {"offline_alerts": N, "online_alerts": N,
              "findings_auto_closed": N}

    Note: this is a sync function that queues `notify_scout_*` as
    `asyncio` tasks (fire-and-forget, same pattern BC-086 uses for
    its auto-fix regressions). Callers don't need to await it.
    """
    now = now_ts if now_ts is not None else int(time.time())
    thr = threshold_s if threshold_s is not None else SCOUT_OFFLINE_ALERT_THRESHOLD_S
    _sweep = sweep_interval_s if sweep_interval_s is not None else SCOUT_OFFLINE_SWEEP_INTERVAL_S
    _ = _sweep  # reserved for future per-scout cadence
    ac = auto_close if auto_close is not None else AUTO_CLOSE_STALE_SCOUT
    at_threshold = threshold_ticks if threshold_ticks is not None else AUTO_FIX_THRESHOLD

    counts = {"offline_alerts": 0, "online_alerts": 0, "findings_auto_closed": 0}

    try:
        con = sqlite3.connect(DB_PATH)
    except sqlite3.OperationalError:
        return counts

    try:
        rows = con.execute(
            "SELECT host, last_posted_ts, last_offline_alert_ts, last_health "
            "FROM scouts "
            "WHERE last_posted_ts > 0"
        ).fetchall()

        for host, last_posted_ts, last_offline_alert_ts, last_health in rows:
            age = now - int(last_posted_ts or 0)
            is_offline_now = age >= thr
            was_alerted = int(last_offline_alert_ts or 0) > 0

            # ── RECOVERY: was alerted, now online ──
            if was_alerted and not is_offline_now:
                outage = now - int(last_offline_alert_ts or 0)
                con.execute("UPDATE scouts SET last_offline_alert_ts=0 WHERE host=?", (host,))
                _audit.append(
                    "scout_online",
                    host=host,
                    was_offline_duration_s=outage,
                    new_last_posted_ts=int(last_posted_ts),
                )
                asyncio.create_task(notify_scout_online(host, outage))
                counts["online_alerts"] += 1
                continue

            # ── OFFLINE transition: first time we notice ──
            if is_offline_now and not was_alerted:
                con.execute("UPDATE scouts SET last_offline_alert_ts=? WHERE host=?", (now, host))
                _audit.append(
                    "scout_offline",
                    host=host,
                    last_heartbeat_ts=int(last_posted_ts),
                    offline_duration_s=age,
                    last_health=last_health or "",
                )
                asyncio.create_task(
                    notify_scout_offline(host, int(last_posted_ts), age, last_health)
                )
                counts["offline_alerts"] += 1
                # First alert tick — don't also auto-close on the same pass;
                # the next sweep handles the "still offline" reconcile.
                continue

            # ── Ongoing offline — reconcile findings if enabled ──
            if is_offline_now and was_alerted and ac:
                counts["findings_auto_closed"] += _stale_scout_reconcile_tick(
                    con, host, now, at_threshold
                )

        con.commit()
    finally:
        con.close()

    return counts


def _stale_scout_reconcile_tick(
    con: sqlite3.Connection, host: str, now: int, threshold: int
) -> int:
    """Bump absent_count by 1 on `host`'s open/regressed/snoozed/accepted
    findings. Flip to `auto_fixed` when absent_count hits `threshold`.

    Returns count of findings flipped on this tick. Shared semantic with
    BC-086's POST-driven reconcile, just time-driven instead of scan-driven.
    """
    closed = 0
    rows = con.execute(
        "SELECT id, cve_id, absent_count FROM findings "
        "WHERE host=? AND status IN ('open','regressed','snoozed','accepted')",
        (host,),
    ).fetchall()
    for fid, cve_id, absent_count in rows:
        new_count = int(absent_count or 0) + 1
        if new_count >= threshold:
            # BC-105: stamp close_reason='stale_scout' + last_status_change_ts.
            con.execute(
                "UPDATE findings SET status='auto_fixed', auto_fixed_ts=?, absent_count=?, "
                "close_reason='stale_scout', last_status_change_ts=? "
                "WHERE id=?",
                (now, new_count, now, fid),
            )
            _audit.append(
                "finding_auto_fixed_stale_scout",
                finding_id=fid,
                cve_id=cve_id,
                host=host,
                absent_ticks=new_count,
                threshold=threshold,
            )
            closed += 1
        else:
            con.execute("UPDATE findings SET absent_count=? WHERE id=?", (new_count, fid))
    return closed


async def _scout_offline_sweep_loop_forever() -> None:  # pragma: no cover - infinite loop
    """BC-102: periodic sweep; cadence = SCOUT_OFFLINE_SWEEP_INTERVAL_S."""
    while True:
        try:
            scout_offline_sweep()
        except Exception as e:  # noqa: BLE001
            log.warning("BC-102: scout offline sweep failed: %s", e)
        await asyncio.sleep(SCOUT_OFFLINE_SWEEP_INTERVAL_S)


# ── BC-104: notification retry queue ────────────────────────────────────────
#
# When TelegramAdapter._send raises, it calls the hub-registered
# `_queue_pending_notification(kind, text, reply_markup_json, error)` hook
# which writes a row to `pending_notifications`. A background loop
# re-invokes `adapter.replay(text, reply_markup_json)` on due rows; success
# deletes the row + audit `notify_delivered`; failure bumps `attempts` +
# exponential-backoff next_retry_ts. After MAX_ATTEMPTS: audit
# `notify_abandoned` + delete.


def _queue_pending_notification(
    kind: str,
    text: str,
    reply_markup_json: str | None,
    error: str,
) -> None:
    """BC-104: persist a failed Telegram delivery to `pending_notifications`.

    Called from TelegramAdapter._send's exception branch. Idempotent on
    `(finding_id, kind)` — we store None for finding_id when the payload
    isn't finding-keyed (e.g. scout_offline), so repeat scout_offline
    failures create one row per transition.
    """
    now = int(time.time())
    try:
        con = sqlite3.connect(DB_PATH)
    except sqlite3.OperationalError:
        log.warning("BC-104: can't open DB to queue pending notification")
        return
    try:
        import json

        payload = json.dumps({"text": text, "reply_markup": reply_markup_json})
        con.execute(
            "INSERT OR IGNORE INTO pending_notifications "
            "(finding_id, kind, payload, attempts, next_retry_ts, last_error, created_at) "
            "VALUES (NULL, ?, ?, 0, ?, ?, ?)",
            (kind, payload, now + NOTIFY_RETRY_BASE_S, error[:400], now),
        )
        con.commit()
        _audit.append("notify_queued", kind=kind, error=error[:200])
    except sqlite3.OperationalError as e:
        log.warning("BC-104: failed to queue pending notification: %s", e)
    finally:
        con.close()


async def notify_retry_sweep(*, now_ts: int | None = None) -> dict[str, int]:
    """BC-104: process due rows in `pending_notifications`.

    For each row with `next_retry_ts <= now`:
      - call `_telegram_adapter.replay(text, reply_markup_json)`;
      - on success → DELETE + audit `notify_delivered`;
      - on failure → bump `attempts`; if `attempts >= MAX_ATTEMPTS`,
        DELETE + audit `notify_abandoned`; else update `next_retry_ts =
        now + base × 2^attempts`.

    Returns counts for logging/testing. Pure-ish — calls the adapter
    (which is a module global) so tests monkeypatch it.
    """
    now = now_ts if now_ts is not None else int(time.time())
    counts = {"delivered": 0, "requeued": 0, "abandoned": 0}

    try:
        con = sqlite3.connect(DB_PATH)
    except sqlite3.OperationalError:
        return counts

    try:
        rows = con.execute(
            "SELECT id, kind, payload, attempts FROM pending_notifications "
            "WHERE next_retry_ts <= ?",
            (now,),
        ).fetchall()
    except sqlite3.OperationalError:
        con.close()
        return counts

    import json

    adapter = globals().get("_telegram_adapter")
    for row_id, kind, payload_json, attempts in rows:
        try:
            payload = json.loads(payload_json)
            text = payload.get("text", "")
            rm_json = payload.get("reply_markup")
        except Exception as e:  # noqa: BLE001
            log.warning("BC-104: payload JSON corrupt for row %d: %s — abandoning", row_id, e)
            con.execute("DELETE FROM pending_notifications WHERE id=?", (row_id,))
            _audit.append("notify_abandoned", kind=kind, reason="payload_corrupt")
            counts["abandoned"] += 1
            continue

        ok = False
        if adapter is not None:
            try:
                ok = await adapter.replay(text, rm_json)
            except Exception as e:  # noqa: BLE001
                log.warning("BC-104: replay raised for row %d: %s", row_id, e)

        if ok:
            con.execute("DELETE FROM pending_notifications WHERE id=?", (row_id,))
            _audit.append("notify_delivered", kind=kind, retry_attempts=int(attempts) + 1)
            counts["delivered"] += 1
        else:
            new_attempts = int(attempts) + 1
            if new_attempts >= NOTIFY_RETRY_MAX_ATTEMPTS:
                con.execute("DELETE FROM pending_notifications WHERE id=?", (row_id,))
                _audit.append("notify_abandoned", kind=kind, attempts=new_attempts)
                counts["abandoned"] += 1
            else:
                # Exponential back-off: 30s, 60s, 120s, 240s, 480s.
                backoff = NOTIFY_RETRY_BASE_S * (2**new_attempts)
                con.execute(
                    "UPDATE pending_notifications SET attempts=?, next_retry_ts=? WHERE id=?",
                    (new_attempts, now + backoff, row_id),
                )
                counts["requeued"] += 1
    con.commit()
    con.close()
    return counts


async def _notify_retry_loop_forever() -> None:  # pragma: no cover - infinite loop
    """BC-104: background sweep. Cadence = NOTIFY_RETRY_SWEEP_INTERVAL_S."""
    while True:
        try:
            await notify_retry_sweep()
        except Exception as e:  # noqa: BLE001
            log.warning("BC-104: notify retry sweep failed: %s", e)
        await asyncio.sleep(NOTIFY_RETRY_SWEEP_INTERVAL_S)


def stale_fixing_sweep(*, now_ts: int | None = None) -> int:
    """BC-116: revert `fixing` rows older than FIXING_TIMEOUT_S back to open.

    A hub crash between `set_status("fixing")` and the terminal transition
    leaves the row stuck. Operators would see `fixing` forever without
    this sweep. Each flip emits a `fix_timeout` audit event so operators
    can trace which finding timed out when. Returns the number of rows
    reverted (for logging/tests).
    """
    now = now_ts if now_ts is not None else int(time.time())
    cutoff = now - FIXING_TIMEOUT_S
    try:
        con = sqlite3.connect(DB_PATH)
    except sqlite3.OperationalError:
        return 0
    try:
        try:
            stale = con.execute(
                "SELECT id, host, cve_id, last_status_change_ts "
                "FROM findings "
                "WHERE status='fixing' AND last_status_change_ts > 0 "
                "AND last_status_change_ts < ?",
                (cutoff,),
            ).fetchall()
        except sqlite3.OperationalError:
            return 0
        reverted = 0
        for row_id, host, cve_id, ts in stale:
            try:
                con.execute(
                    "UPDATE findings SET status='open', last_status_change_ts=? "
                    "WHERE id=? AND status='fixing'",
                    (now, row_id),
                )
                reverted += 1
                _audit.append(
                    "fix_timeout",
                    finding_id=row_id,
                    host=host,
                    cve_id=cve_id,
                    stuck_since=ts,
                    reverted_at=now,
                    timeout_s=FIXING_TIMEOUT_S,
                )
            except sqlite3.OperationalError as e:
                log.warning("BC-116: stale-fixing revert failed for %s: %s", row_id, e)
        con.commit()
        return reverted
    finally:
        con.close()


async def _stale_fixing_loop_forever() -> None:  # pragma: no cover - infinite loop
    """BC-116: background sweep. Cadence = FIXING_SWEEP_INTERVAL_S."""
    while True:
        try:
            n = await asyncio.to_thread(stale_fixing_sweep)
            if n > 0:
                log.warning("BC-116: reverted %d stale `fixing` finding(s) to open", n)
        except Exception as e:  # noqa: BLE001
            log.warning("BC-116: stale-fixing sweep failed: %s", e)
        await asyncio.sleep(FIXING_SWEEP_INTERVAL_S)


async def _heartbeat_loop_forever() -> (
    None
):  # pragma: no cover - infinite async loop; tested via sweep directly
    while True:
        # BC-067: run manual-claim sweep BEFORE the general heartbeat sweep.
        # manual_claim_sweep bumps both `last_claim_ts` AND `last_notified_ts`
        # on fire; heartbeat_sweep's WHERE clause filters on `last_notified_ts
        # < cutoff`. Running manual first means a finding overdue on both
        # timers emits ONE reminder (manual) and the heartbeat sweep sees the
        # fresh `last_notified_ts` and skips it — instead of double-firing
        # ~10ms apart on the same tick.
        try:
            await manual_claim_sweep()
        except Exception as e:  # noqa: BLE001
            log.warning("BC-066: manual-claim sweep failed: %s", e)
        try:
            await heartbeat_sweep()
        except Exception as e:  # noqa: BLE001
            log.warning("BC-035: heartbeat sweep failed: %s", e)
        await asyncio.sleep(HEARTBEAT_SWEEP_INTERVAL_S)


def _mark_scan_now() -> None:
    """BC-010: bump the last-scan timestamp surfaced via /healthz."""
    global _last_scan_ts
    _last_scan_ts = int(time.time())


@api.post("/scan", dependencies=[Depends(require_scout_token)])
async def receive_scan(payload: dict, request: _FastAPIRequest) -> dict:
    """BC-005: apply CVE dedup + per-run cap across the whole inventory before notifying.

    Previously each SBOM's findings were notified independently, flooding the
    operator (10 images × 15 CVEs = 150 messages). Now the handler collects
    candidates across every SBOM, deduplicates by CVE id (keeping the highest
    CVSS variant), ranks by (tier, -cvss), notifies the top
    BEACONRY_MAX_FINDINGS_PER_RUN (default 5), and sends a single digest for
    the rest.
    """
    _mark_scan_now()
    host = payload.get("host", "unknown")
    sboms: list[dict] = payload.get("sboms", [])
    # BC-030: optional per-image exposure map from scout — absent on older scouts.
    port_exposure: dict[str, bool] = payload.get("container_exposure") or {}
    exposed_count = sum(1 for v in port_exposure.values() if v)
    log.info(
        "Scan from %s: %d SBOM(s), %d exposed image(s)",
        host,
        len(sboms),
        exposed_count,
    )
    # BC-061: register the scout BEFORE any candidate processing so even
    # an empty-SBOM scan (or a scan that crashes grype downstream) still
    # shows the scout as active in /fleet.
    # BC-063: capture the scout's self-reported metadata (missing on
    # pre-BC-063 scouts → persisted as NULL).
    record_scout_post(
        host,
        now=int(time.time()),
        sbom_count=len(sboms),
        software_version=payload.get("software_version"),
        api_version=payload.get("api_version"),
        health=payload.get("health"),
        role=payload.get("role"),  # BC-092
    )
    # BC-042: audit every scan reception, even if 0 candidates. Closes the
    # "did scout even post?" blind spot — a silent scout and a scout-with-0
    # candidates were indistinguishable in the audit log pre-BC-042.
    # BC-075: metrics-fuel audit event — written ONLY when scout opts in via
    # `X-Beaconry-Metrics-Opt-In: 1`. Privacy-first default. CVE processing,
    # notifications, DB persistence, fleet view all keep working regardless.
    if request.headers.get("X-Beaconry-Metrics-Opt-In") == "1":
        _audit.append(
            "scan_received",
            host=host,
            sbom_count=len(sboms),
            exposed_count=exposed_count,
        )

    candidates: list[Finding] = []
    for entry in sboms:
        try:
            candidates.extend(await process_sbom_entry(entry, host, port_exposure=port_exposure))
        except Exception as e:  # noqa: BLE001
            log.error("Error processing SBOM entry: %s", e)
            # BC-123: audit the swallowed exception so operator can see
            # which SBOM failed (source_ref) + how many of N SBOMs this
            # scan lost. Pre-BC-123 this was log-only — the scan looked
            # clean but half the containers may have silently contributed
            # zero candidates.
            source_ref_hint = ""
            if isinstance(entry, dict):
                meta = entry.get("source") or {}
                source_ref_hint = (meta.get("image") if isinstance(meta, dict) else None) or ""
            _audit.append(
                "sbom_processing_failed",
                host=host,
                source_ref=source_ref_hint,
                error=str(e)[:400],
            )

    # BC-122: pipeline-integrity verification. Scout embeds an
    # `integrity` block with `iteration_hash`, `transfer_hash`, `n_sboms`
    # (pre-BC-122 scouts omit it → every field below becomes None, hub
    # degrades cleanly). We rebuild the canonical body WITHOUT the
    # integrity block (chicken-and-egg on the scout side) and compare
    # hashes; a mismatch increments the monotonic counter + surfaces on
    # /healthz.
    integrity = payload.get("integrity") or {}
    claimed_iteration = integrity.get("iteration_hash")
    claimed_transfer = integrity.get("transfer_hash")
    claimed_n_sboms = integrity.get("n_sboms")
    payload_without_integrity = {k: v for k, v in payload.items() if k != "integrity"}
    canonical = json.dumps(payload_without_integrity, sort_keys=True, separators=(",", ":"))
    computed_transfer = _compute_transfer_hash_hub(canonical)
    transfer_match = _verify_transfer_hash(canonical, claimed_transfer)
    if transfer_match is False:
        global _pipeline_integrity_mismatches
        _pipeline_integrity_mismatches += 1
        _persist_integrity_counter()  # BC-123: survive hub restart
        log.warning(
            "BC-122: transfer_hash MISMATCH on %s iteration=%s claimed=%s computed=%s",
            host,
            claimed_iteration,
            claimed_transfer,
            computed_transfer,
        )
        # BC-130: emit a dedicated transfer_hash_mismatch audit event
        # so operators grepping `audit?event=transfer_hash_mismatch`
        # see the forensic context without having to filter
        # scan_integrity by `transfer_match=false`. Symmetric with
        # heartbeat_integrity_mismatch's enrichment. Four correlation
        # fields match the heartbeat sibling so a single downstream
        # tool can consume both event types uniformly.
        now_ts = int(time.time())
        hub_uptime_s = max(0, now_ts - _hub_boot_ts) if _hub_boot_ts else 0
        _audit.append(
            "transfer_hash_mismatch",
            host=host,
            iteration_hash=claimed_iteration,
            transfer_hash_claimed=claimed_transfer,
            transfer_hash_computed=computed_transfer,
            hub_uptime_s=hub_uptime_s,
            last_hub_startup_ts=_hub_boot_ts or None,
            hub_cache_last_updated_ts=_get_cache_last_updated_ts(host),
            cache_source=_cache_source_per_host.get(host, "no_record"),
        )
        # BC-122: opt-in Telegram alert (default off until operator
        # baselines false-positive rate). Fire-and-forget — a failed
        # Telegram send must not block the scan response path.
        if os.environ.get("BEACONRY_PIPELINE_INTEGRITY_ALERT") == "1":
            with contextlib.suppress(Exception):
                await _dispatch_integrity_alert(
                    host=host,
                    iteration_hash=claimed_iteration,
                    claimed=claimed_transfer,
                    computed=computed_transfer,
                )

    return await _ingest_candidates(
        host,
        candidates,
        now_ts=int(time.time()),
        sbom_count=len(sboms),
        # BC-106: pass through scout's explicit counts when present.
        images_expected=int(payload.get("images_expected") or 0),
        images_collected=int(payload.get("images_collected") or 0),
        # BC-122: pipeline integrity context for the scan_integrity audit.
        integrity_ctx=_ScanIntegrityCtx(
            iteration_hash=claimed_iteration,
            transfer_hash_claimed=claimed_transfer,
            transfer_hash_computed=computed_transfer,
            transfer_match=transfer_match,
            n_sboms_claimed=claimed_n_sboms,
        ),
    )


@api.post("/heartbeat", dependencies=[Depends(require_scout_token)])
async def receive_heartbeat(payload: dict, request: _FastAPIRequest) -> dict:
    """BC-063: lightweight scout keepalive — host + version + health.

    No SBOMs. No candidate processing. Hub updates the scouts row's
    `last_posted_ts` + version + health, but leaves `last_scan_ts` +
    `last_sbom_count` untouched so FLEET's LAST SCAN column reflects
    real scan activity (not every 60s keepalive). Scout bearer token
    required — same auth surface as /scan.

    BC-075: `heartbeat_received` is a metrics-fuel audit event — written
    ONLY when scout opts in via `X-Beaconry-Metrics-Opt-In: 1`. Fleet
    health (scouts registry) still updates for every heartbeat regardless.
    """
    host = payload.get("host", "unknown")
    now = int(time.time())
    record_scout_post(
        host,
        now=now,
        sbom_count=0,  # ignored on heartbeat path
        software_version=payload.get("software_version"),
        api_version=payload.get("api_version"),
        health=payload.get("health"),
        bump_scan_ts=False,
        role=payload.get("role"),  # BC-092
    )
    if request.headers.get("X-Beaconry-Metrics-Opt-In") == "1":
        _audit.append(
            "heartbeat_received",
            host=host,
            health=payload.get("health") or "unknown",
        )
    # BC-122: cross-check scout's claimed "last delivered" hashes vs
    # hub's per-host cache of the most recent scan_integrity event.
    # Mismatch = silent transport loss on the /scan path (scout thinks
    # it delivered X, hub never saw X; the next heartbeat surfaces it).
    _check_heartbeat_integrity(host, payload)
    return {"ok": True, "host": host, "ts": now}


def _check_heartbeat_integrity(host: str, payload: dict) -> None:
    """BC-122: compare scout's claimed-delivered hashes against hub's
    per-host cache. Three outcomes:
      - scout has no claim (fresh boot or pre-BC-122) → silent pass.
      - claim matches cache → silent pass.
      - claim differs from cache → increment mismatch counter + WARN +
        audit `heartbeat_integrity_mismatch`. Covers the "scout
        believes it delivered X, hub never saw X" silent-loss class.

    BC-130: enriches the mismatch audit event with hub uptime + boot ts
    + cache-source + cache-last-updated ts so the operator can tell
    deploy-race events (sqlite_reload + small uptime) from actionable
    silent-transport-loss events (live_scan + large uptime).
    """
    claimed_iteration = payload.get("last_delivered_iteration_hash")
    claimed_transfer = payload.get("last_delivered_transfer_hash")
    if not (claimed_iteration and claimed_transfer):
        return
    cached = _last_scan_integrity_per_host.get(host)
    if cached is None:
        # Scout claims a delivery but hub has no record — silent loss
        # before this process started OR before scout's claimed scan
        # arrived. Still a mismatch; log + count.
        _record_heartbeat_mismatch(
            host=host,
            claimed_iteration=claimed_iteration,
            claimed_transfer=claimed_transfer,
            cached_iteration=None,
            cached_transfer=None,
            cache_source="no_record",
        )
        return
    cached_iteration = cached.get("iteration_hash")
    cached_transfer = cached.get("transfer_hash")
    if cached_iteration == claimed_iteration and cached_transfer == claimed_transfer:
        return
    _record_heartbeat_mismatch(
        host=host,
        claimed_iteration=claimed_iteration,
        claimed_transfer=claimed_transfer,
        cached_iteration=cached_iteration,
        cached_transfer=cached_transfer,
        cache_source=_cache_source_per_host.get(host, "no_record"),
    )


def _record_heartbeat_mismatch(
    *,
    host: str,
    claimed_iteration: str,
    claimed_transfer: str,
    cached_iteration: str | None,
    cached_transfer: str | None,
    cache_source: str,
) -> None:
    """BC-122: shared log + audit + counter path for heartbeat-integrity
    mismatches (both "no record on hub" and "record differs" variants).

    BC-130: enriches the audit payload with four correlation fields so
    each event self-diagnoses:
      - `hub_uptime_s`: how long this hub process has been running.
      - `last_hub_startup_ts`: unix ts the hub booted.
      - `hub_cache_last_updated_ts`: unix ts the integrity_state row
        for this host was last written (None if no row).
      - `cache_source`: `"sqlite_reload"` | `"live_scan"` | `"no_record"`.

    Deploy-race signature: `cache_source="sqlite_reload"` AND
    `hub_uptime_s` small. Actionable transport-loss signature:
    `cache_source="live_scan"` AND `hub_uptime_s` large.
    """
    global _pipeline_integrity_mismatches
    _pipeline_integrity_mismatches += 1
    _persist_integrity_counter()  # BC-123: survive hub restart
    now_ts = int(time.time())
    hub_uptime_s = max(0, now_ts - _hub_boot_ts) if _hub_boot_ts else 0
    cache_last_updated_ts = _get_cache_last_updated_ts(host)
    log.warning(
        "BC-122: heartbeat integrity MISMATCH host=%s claim_iter=%s claim_xfer=%s "
        "hub_iter=%s hub_xfer=%s cache_source=%s hub_uptime=%ds",
        host,
        claimed_iteration,
        claimed_transfer,
        cached_iteration,
        cached_transfer,
        cache_source,
        hub_uptime_s,
    )
    _audit.append(
        "heartbeat_integrity_mismatch",
        host=host,
        claimed_iteration_hash=claimed_iteration,
        claimed_transfer_hash=claimed_transfer,
        cached_iteration_hash=cached_iteration,
        cached_transfer_hash=cached_transfer,
        # BC-130 correlation fields.
        hub_uptime_s=hub_uptime_s,
        last_hub_startup_ts=_hub_boot_ts or None,
        hub_cache_last_updated_ts=cache_last_updated_ts,
        cache_source=cache_source,
    )


async def _dispatch_regression_notifications(
    host: str,
    regressed: list[Finding],
    regressed_from_auto_fix: list[Finding],
    auto_fixed: list[Finding],
) -> None:
    """BC-031 + BC-086: fire the two regression notifier paths + log the
    silent auto-fix closes. Extracted from `_ingest_candidates` to keep
    that function under the complexity gate; also makes the two regression
    classes trivially testable in isolation.

    `regressed` → BC-031 "🔥 FIX REGRESSED" (operator-initiated fix came back).
    `regressed_from_auto_fix` → BC-086 "🔥 AUTO-FIX REGRESSED" (system-inferred
    close came back — distinct message + audit event so operator can diff
    the two investigation paths).
    `auto_fixed` → silent close; just a log line here.
    """
    if regressed:
        log.warning("BC-031: %d regression(s) detected on %s", len(regressed), host)
    for f in regressed:
        con = sqlite3.connect(DB_PATH)
        row = con.execute("SELECT last_fixed_ts FROM findings WHERE id=?", (f.id,)).fetchone()
        con.close()
        last_fixed_ts = (row[0] if row else 0) or 0
        try:
            await notify_regression(f, last_fixed_ts)
        except Exception as e:  # noqa: BLE001
            log.warning("notify_regression failed for %s: %s", f.cve_id, e)
    if regressed_from_auto_fix:
        log.warning("BC-086: %d AUTO-FIX regression(s) on %s", len(regressed_from_auto_fix), host)
    for f in regressed_from_auto_fix:
        con = sqlite3.connect(DB_PATH)
        row = con.execute("SELECT auto_fixed_ts FROM findings WHERE id=?", (f.id,)).fetchone()
        con.close()
        auto_fixed_ts = (row[0] if row else 0) or 0
        try:
            await notify_auto_fix_regression(f, auto_fixed_ts)
        except Exception as e:  # noqa: BLE001
            log.warning("notify_auto_fix_regression failed for %s: %s", f.cve_id, e)
    if auto_fixed:
        log.info("BC-086: %d auto-fix close(s) on %s (silent)", len(auto_fixed), host)


async def _notify_top_n(host: str, to_notify: list[Finding], persisted_ids: list[str]) -> int:
    """BC-128 Phase 2 — notify loop extracted from _ingest_candidates.

    Only sends Telegram for findings that this run actually persisted
    (first-time saves). Dups suppressed. On exception, writes a
    `notify_failed` audit event (BC-123) + continues. 0.3s rate-limit
    between sends throttles Telegram bursts.
    """
    persisted_set = set(persisted_ids)
    new_findings = 0
    for f in to_notify:
        if f.id not in persisted_set:
            continue
        log.info(
            "New finding: %s (%s CVSS %.1f) in %s",
            f.cve_id,
            f.severity,
            f.cvss,
            f.source_ref,
        )
        try:
            await notify(f)
        except Exception as e:  # noqa: BLE001 — one bad notify must not kill the loop
            log.warning("notify failed for %s: %s", f.cve_id, e)
            _audit.append(
                "notify_failed",
                host=host,
                finding_id=f.id,
                cve_id=f.cve_id,
                error=str(e)[:400],
            )
            continue
        new_findings += 1
        await asyncio.sleep(0.3)  # mild rate-limiting vs. Telegram flood control
    return new_findings


async def _notify_tail_criticals(
    host: str, suppressed: list[Finding], persisted_ids: list[str]
) -> int:
    """BC-129 — SLA escape hatch: loud alert for newly-persisted Tier ≤ 1
    findings that landed in the suppressed tail.

    `_notify_top_n` only fires for findings in the top-N slice from
    `dedup_and_cap`. On hosts with more unique CVEs than
    `BEACONRY_MAX_FINDINGS_PER_RUN`, a fresh Tier 0 KEV or Tier 1
    CVSS≥9 internet-facing CVE can rank outside the top-N; pre-BC-129
    it only surfaced via the hash-throttled BC-036 digest body —
    which cannot deliver a 15-min SLA. This pass guarantees every
    newly-persisted Tier ≤ 1 finding gets an individual Telegram
    alert regardless of rank. Same 0.3 s rate-limit, same
    `notify_failed` audit path as `_notify_top_n`.
    """
    persisted_set = set(persisted_ids)
    tail_notified = 0
    for f in suppressed:
        if f.id not in persisted_set or f.tier > 1:
            continue
        log.info(
            "BC-129 tail-critical notify: %s (%s CVSS %.1f tier=%d) in %s",
            f.cve_id,
            f.severity,
            f.cvss,
            f.tier,
            f.source_ref,
        )
        try:
            await notify(f)
        except Exception as e:  # noqa: BLE001 — same resilience as _notify_top_n
            log.warning("tail-critical notify failed for %s: %s", f.cve_id, e)
            _audit.append(
                "notify_failed",
                host=host,
                finding_id=f.id,
                cve_id=f.cve_id,
                error=str(e)[:400],
            )
            continue
        tail_notified += 1
        await asyncio.sleep(0.3)
    return tail_notified


async def _ingest_candidates(
    host: str,
    candidates: list[Finding],
    *,
    now_ts: int,
    sbom_count: int | None = None,
    # BC-106: scout-reported per-scan completeness. Both default 0 =
    # "scout didn't report" → BC-067 baseline heuristic is the only check.
    images_expected: int = 0,
    images_collected: int = 0,
    # BC-122: pipeline-integrity context from receive_scan. None =
    # scenario / test-mode path that bypasses receive_scan — audit event
    # records pure-processing data with null hash fields.
    integrity_ctx: _ScanIntegrityCtx | None = None,
) -> dict:
    """BC-038: extracted ingest flow — dedup+cap, save+notify, digest, reconcile.

    Shared between `receive_scan` (real path, invokes `process_sbom_entry` first)
    and `/test/scan` (test path, candidates are pre-matched). `now_ts` is
    injected so scenarios can simulate clock advancement without real sleeps.

    BC-067: `sbom_count` is the number of SBOMs the scout POSTed on this
    scan — used by the partial-inventory guard to decide whether reconcile
    is safe. Scenario / test path doesn't pass it (always None); real
    `receive_scan` does.
    """
    cap = int(os.environ.get("BEACONRY_MAX_FINDINGS_PER_RUN", "5"))
    to_notify, suppressed = dedup_and_cap(candidates, cap)
    # BC-122: compute the dedup delta — unique CVEs minus candidates
    # count. Positive means multiple variants of the same CVE collapsed.
    n_unique_cves = len(to_notify) + len(suppressed)
    n_dedup = max(0, len(candidates) - n_unique_cves)
    log.info(
        "Scan summary: %d candidate(s), %d unique CVE(s), notifying top %d, suppressing %d",
        len(candidates),
        n_unique_cves,
        len(to_notify),
        len(suppressed),
    )

    # BC-128: two-phase ingestion. Phase 1 persists every unique CVE
    # (both top-N + tail) so the DB holds the complete identified
    # surface. Phase 2 notifies only top-N (operator inbox cap).
    # Pre-BC-128 the save loop was intertwined with notify + fired
    # only on top-N, so the tail (up to 218 CVEs/scan on server2) was
    # lost from the DB entirely. BC-128 keeps dedup_and_cap's ranking
    # for notification priority; it just stops conflating that ranking
    # with persistence.
    #
    # Phase 1 — persist every unique CVE. No Telegram rate-limit sleep
    # here; SQLite inserts are <1ms. `save_finding` is idempotent via
    # `INSERT OR IGNORE`; dups return False.
    persisted_ids: list[str] = []
    n_dropped_in_save = 0
    all_unique = [*to_notify, *suppressed]
    for f in all_unique:
        if save_finding(f, now_ts=now_ts):
            persisted_ids.append(f.id)
        else:
            n_dropped_in_save += 1

    # Phase 2 — notify only top-N (the actual operator inbox cap).
    new_findings = await _notify_top_n(host, to_notify, persisted_ids)

    # BC-129: SLA escape hatch — any newly-persisted Tier ≤ 1 finding
    # that landed in the suppressed tail must still fire an individual
    # Telegram alert. Without this, a fresh KEV can ride a hash-
    # throttled digest and miss its 15-min target.
    n_tail_criticals_notified = await _notify_tail_criticals(host, suppressed, persisted_ids)

    # BC-036: throttle digests. First-fires above are unaffected; this gate
    # is strictly digest-local. See `should_send_digest` for the policy.
    if suppressed:
        should_fire, _hash, reason = should_send_digest(host, suppressed, now=now_ts)
        if should_fire:
            await send_digest(suppressed)
            record_digest_sent(host, suppressed, now=now_ts)
        else:
            record_digest_throttled(host, suppressed, now=now_ts, reason=reason)

    # BC-031: reconcile this scan against DB — auto-close findings no longer
    # present, raise 🔥 FIX REGRESSED alarms for findings that returned after
    # being marked fixed. Fire-and-forget: a failed notification must not
    # block the scan response.
    scanned_ids = {c.id for c in candidates}
    # BC-034: bookkeeping — always, regardless of RECONCILE_ENABLED.
    bump_last_seen(host, scanned_ids, now_ts=now_ts)
    # BC-106: explicit scout-reported completeness — takes precedence over the
    # BC-067 baseline heuristic when the fields are present (pre-BC-106 scouts
    # omit them → falls through to BC-067). Scout reports how many images the
    # SCOUT_INCLUDE filter matched (expected) vs how many syft succeeded on
    # (collected); hub compares the ratio to PARTIAL_SCAN_MIN_RATIO.
    explicit_partial = False
    if images_expected > 0 and PARTIAL_SCAN_MIN_RATIO > 0:
        ratio = images_collected / images_expected
        if ratio < PARTIAL_SCAN_MIN_RATIO:
            explicit_partial = True
            _audit.append(
                "reconcile_skipped_partial_inventory",
                host=host,
                reason="bc_106_explicit_ratio",
                expected=images_expected,
                collected=images_collected,
                ratio=round(ratio, 3),
                threshold=PARTIAL_SCAN_MIN_RATIO,
            )
            log.warning(
                "BC-106: reconcile skipped for %s — scout collected %d/%d (ratio %.2f < %.2f)",
                host,
                images_collected,
                images_expected,
                ratio,
                PARTIAL_SCAN_MIN_RATIO,
            )
    # BC-067: partial-inventory guard. If the scout's SBOM count dropped
    # dramatically vs. the rolling baseline (socket hiccup, syft crashed on
    # one image), reconcile would mass-close everything missing from the
    # shrunk set — then re-flag them all as regressions on the next scan.
    # Skip reconcile when the signal looks like noise, but still save new
    # findings (candidates path above is unaffected). Applies only if BC-106
    # explicit check didn't already skip.
    if explicit_partial:
        regressed, auto_fixed, regressed_from_auto_fix = [], [], []
    elif _is_partial_inventory(host, sbom_count):
        _audit.append(
            "reconcile_skipped_partial_inventory",
            host=host,
            reason="bc_067_baseline",
            sbom_count=sbom_count or 0,
            baseline=_scout_sbom_baseline.get(host, 0),
        )
        log.warning(
            "BC-067: reconcile skipped for %s — sbom_count=%s vs baseline=%s (<50%%)",
            host,
            sbom_count,
            _scout_sbom_baseline.get(host, 0),
        )
        regressed, auto_fixed, regressed_from_auto_fix = [], [], []
    else:
        _update_scout_sbom_baseline(host, sbom_count)
        regressed, auto_fixed, regressed_from_auto_fix = reconcile_scan(host, scanned_ids)
    await _dispatch_regression_notifications(host, regressed, regressed_from_auto_fix, auto_fixed)

    # BC-122 + BC-128: emit scan_integrity audit event with full
    # accounting. BC-128 changed semantics: `n_persisted` now counts
    # EVERY unique CVE that went through save_finding + returned True
    # (both top-N and suppressed tail). `n_suppressed_from_notify`
    # replaces the old `n_capped` — these are findings the top-N cap
    # withheld from Telegram individual messages (they still landed
    # in the DB + the digest body). `n_notified` is the new count of
    # findings that actually went through notify().
    # Balance invariant (post-BC-128):
    #   n_candidates == n_persisted + n_dedup + n_dropped_in_save + n_filtered_other
    n_suppressed_from_notify = len(suppressed)
    processing_hash = _compute_processing_hash(persisted_ids)
    ctx = integrity_ctx
    # BC-122: cache the most recent scan-integrity state per host so the
    # next heartbeat can cross-check scout's claim.
    # BC-123: and flush to SQLite so the cache survives hub restart.
    # BC-130: persist-first ordering — SQLite commit before in-memory
    # cache mutation. If uvicorn is torn down between these two
    # statements (SIGTERM during deploy), the in-memory cache must not
    # be ahead of the durable SQLite row. Pre-BC-130 ordering was the
    # reverse and produced ~1 spurious heartbeat_integrity_mismatch per
    # deploy (counter ticked 0→6 over six deploys on 2026-11-16).
    cache_persisted_ok = False
    if ctx is not None:
        cache_persisted_ok = _persist_integrity_state(
            host, ctx.iteration_hash, ctx.transfer_hash_claimed
        )
        _last_scan_integrity_per_host[host] = {
            "iteration_hash": ctx.iteration_hash,
            "transfer_hash": ctx.transfer_hash_claimed,
        }
        _cache_source_per_host[host] = "live_scan"
    _audit.append(
        "scan_integrity",
        host=host,
        iteration_hash=ctx.iteration_hash if ctx else None,
        transfer_hash_claimed=ctx.transfer_hash_claimed if ctx else None,
        transfer_hash_computed=ctx.transfer_hash_computed if ctx else None,
        transfer_match=ctx.transfer_match if ctx else None,
        n_sboms_claimed=ctx.n_sboms_claimed if ctx else None,
        n_sboms_received=sbom_count,
        n_candidates=len(candidates),
        n_persisted=len(persisted_ids),
        n_notified=new_findings,
        # BC-129: count of tail-Critical loud alerts fired this scan.
        # Additive to BC-128's accounting; the balance invariant is
        # unchanged because tail-Critical notifications are already
        # accounted for in n_persisted (persistence) — this field
        # just makes the SLA escape hatch auditable.
        n_tail_criticals_notified=n_tail_criticals_notified,
        # BC-130: did the SQLite write for this scan's integrity_state
        # row succeed? False means in-memory advanced but disk didn't;
        # on hub restart the next heartbeat from this host will produce
        # a heartbeat_integrity_mismatch with cache_source="sqlite_
        # reload". Visible here so operators don't have to wait for the
        # follow-up event to notice.
        cache_persisted_ok=cache_persisted_ok,
        # BC-128 accounting: suppressed_from_notify are withheld from
        # the Telegram inbox; they ARE persisted. n_dropped_in_save
        # captures save_finding returning False (dupes). Balance:
        #   candidates = persisted + dedup + dropped_in_save + filtered_other
        n_dedup=n_dedup,
        n_suppressed_from_notify=n_suppressed_from_notify,
        n_dropped_in_save=n_dropped_in_save,
        n_filtered_other=max(
            0,
            len(candidates) - len(persisted_ids) - n_dedup - n_dropped_in_save,
        ),
        processing_hash=processing_hash,
    )

    return {
        "status": "ok",
        "findings": new_findings + n_tail_criticals_notified,
        "regressed": len(regressed),
        "auto_fixed": len(auto_fixed),
        "regressed_from_auto_fix": len(regressed_from_auto_fix),
    }


# ── BC-038: scenario-harness test-mode endpoints ─────────────────────────────
#
# Registered at import time ONLY when `BEACONRY_TEST_MODE=1`. When the flag
# is off (production default), these routes are not attached — requests to
# `/test/*` return 404 Not Found.
#
# Deliberate design: route registration is the gate, not a per-request check.
# A grep for "@api.post" shows exactly which endpoints are addressable; a
# future `/ultrareview` lint can enforce that no un-gated route starts with
# `/test/` (tracked in docs/plan/IDEAS.md).

if TEST_MODE:
    log.warning("BC-038: BEACONRY_TEST_MODE=1 — /test/* endpoints are LIVE on this hub")

    # BC-067: gate /test/* behind the CLI bearer so an operator who
    # forgets to unset BEACONRY_TEST_MODE in production doesn't expose
    # DB wipe, finding injection, and status forgery to anyone on the
    # LAN. The scenario harness in `poc/scenarios/*` already sends the
    # CLI bearer, so no test-stack behaviour change.
    @api.post("/test/wipe", dependencies=[Depends(require_cli_token)])
    async def test_wipe() -> dict:
        """BC-038: reset DB + audit log so each scenario starts clean."""
        if DB_PATH.exists():
            DB_PATH.unlink()
        audit_path = DATA_DIR / "audit.log"
        if audit_path.exists():
            audit_path.unlink()
        init_db()
        return {"status": "wiped"}

    @api.post("/test/scan", dependencies=[Depends(require_cli_token)])
    async def test_scan(payload: dict) -> dict:
        """BC-038: ingest pre-matched candidates, bypassing grype.

        Body shape:
            {
              "host": "h1",
              "candidates": [{"cve_id": "CVE-A", "cvss": 9.5, "severity": "Critical",
                              "package": "openssl", "version": "1.0",
                              "fixed_version": "1.1", "source_type": "docker",
                              "source_ref": "nginx:1.24", "description": "x",
                              "kev": false}],
              "port_exposure": {"nginx:1.24": true},   # optional
              "at": 1700000000                         # optional (defaults to now)
            }
        """
        host = payload.get("host", "scenario-host")
        port_exposure: dict[str, bool] = payload.get("port_exposure") or {}
        at = payload.get("at") or int(time.time())

        candidates: list[Finding] = []
        for c in payload.get("candidates", []):
            f = Finding(
                id=make_id(host, c["cve_id"], c["source_ref"], c["package"]),
                host=host,
                cve_id=c["cve_id"],
                package=c["package"],
                version=c["version"],
                fixed_version=c.get("fixed_version", "not available"),
                severity=c.get("severity", "High"),
                cvss=c["cvss"],
                source_type=c.get("source_type", "docker"),
                source_ref=c["source_ref"],
                description=c.get("description", ""),
                kev=bool(c.get("kev", False)),
            )
            # Honour the toggles the same way `process_sbom_entry` does.
            is_if = INTERNET_FACING_DETECTION_ENABLED and bool(
                port_exposure.get(f.source_ref, False)
            )
            f.internet_facing = is_if
            f.tier = _urgency.classify_tier(f, kev=f.kev, internet_facing=is_if)
            candidates.append(f)

        return await _ingest_candidates(host, candidates, now_ts=at)

    @api.post("/test/sweep", dependencies=[Depends(require_cli_token)])
    async def test_sweep(payload: dict) -> dict:
        """BC-038: invoke heartbeat_sweep with an injected `now` timestamp."""
        at = payload.get("at") or int(time.time())
        sent = await heartbeat_sweep(now_ts=at)
        return {"sent": sent, "at": at}

    @api.post("/test/set_status", dependencies=[Depends(require_cli_token)])
    async def test_set_status(payload: dict) -> dict:
        """BC-038: set a finding's status without going through the Telegram
        callback path. Scenarios use this to simulate `operator snoozed` /
        `operator accepted` / `operator fixed`. Must resolve the finding by
        (host, cve_id) since scenarios pin those but not the hashed `id`."""
        host = payload["host"]
        cve_id = payload["cve_id"]
        status = payload["status"]
        con = sqlite3.connect(DB_PATH)
        try:
            row = con.execute(
                "SELECT id FROM findings WHERE host=? AND cve_id=?", (host, cve_id)
            ).fetchone()
        finally:
            con.close()
        if row is None:
            from fastapi import HTTPException

            raise HTTPException(
                status_code=404, detail=f"no finding for host={host} cve_id={cve_id}"
            )
        set_status(row[0], status)
        return {"status": "ok", "finding_id": row[0]}


if __name__ == "__main__":
    # BC-124: HUB_HTTP_PORT lets operators run parallel hubs on one host
    # (shadow instance, test harness, multi-tenant dev). Default 8000
    # matches the pre-BC-124 behavior.
    _port = int(os.environ.get("HUB_HTTP_PORT", "8000"))
    uvicorn.run("hub:api", host="0.0.0.0", port=_port, log_level="info")

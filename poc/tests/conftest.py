"""Shared pytest fixtures.

Mocking rule (see memory/workflow.md): mock everything external —
syft, grype, Docker socket, Telegram.

This conftest also establishes BEACONRY_MOCK + DATA_DIR + sys.path tweaks that
hub.py and demo.py need to be importable from tests. By doing it here, test
modules can `import hub` or `from poc import demo` without each setting env.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("BEACONRY_MOCK", "1")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "mock-token")
os.environ.setdefault("TELEGRAM_CHAT_ID", "0")
os.environ.setdefault("MIN_CVSS", "0")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="beaconry-pytest-"))

# pytest-xdist workers inherit DATA_DIR from the controller process, which would
# put them all on one database. Give each worker its own subdirectory.
TEST_DATA_DIR = Path(os.environ["DATA_DIR"])
_worker = os.environ.get("PYTEST_XDIST_WORKER")
if _worker and TEST_DATA_DIR.name != _worker:
    TEST_DATA_DIR = TEST_DATA_DIR / _worker
    TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["DATA_DIR"] = str(TEST_DATA_DIR)

_HUB_DIR = Path(__file__).resolve().parents[1] / "hub"
if str(_HUB_DIR) not in sys.path:
    sys.path.insert(0, str(_HUB_DIR))

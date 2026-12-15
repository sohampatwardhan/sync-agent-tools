"""Make the skill's modules importable and isolate every test in a tmp home.

Two layers keep tests away from the real home directory:
1. Before any module is imported, AGENT_SYNC_HOME points at a throwaway dir, so
   even a test that loses the fixture below (e.g. a test file defining its own
   fixture of the same name) writes there, never to the user's real configs.
2. The per-test fixture gives each test its own tmp home.
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

_SESSION_HOME = Path(tempfile.mkdtemp(prefix="agent-sync-test-home-"))
os.environ["AGENT_SYNC_HOME"] = str(_SESSION_HOME)
for legacy in ("SKILLS_SYNC_HOME", "MCP_SYNC_HOME"):
    os.environ.pop(legacy, None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills/sync-agent-tools"))

import agent_sync_core as C  # noqa: E402

assert C.HOME == _SESSION_HOME, "tests must never run against the real home directory"


@pytest.fixture(autouse=True)
def _agent_sync_isolated_home(tmp_path, monkeypatch):
    """Point the shared core at a tmp home; both halves read C.HOME at call time.

    Install detection must see only the tmp home, so the host's app bundles and
    CLIs on PATH are hidden: tests run as Linux with no CLIs unless a test
    sets C.IS_MAC / C.IS_WIN or C._cli itself.
    """
    monkeypatch.setattr(C, "HOME", tmp_path)
    monkeypatch.setattr(C, "ASSUME_YES", False)
    monkeypatch.setattr(C, "IS_MAC", False)
    monkeypatch.setattr(C, "IS_WIN", False)
    monkeypatch.setattr(C, "_cli", lambda name: False)
    yield tmp_path
    assert C.HOME != Path.home()

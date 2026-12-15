"""Tests for sync_mcp.py (the MCP half of agent_sync.py) — round-trip fidelity across tool formats, plus the
secrets guard, install detection/override, and scope path resolution.

Run: scripts/test.sh   (from the repo root)

conftest.py points the shared core's HOME at a tmp dir, so nothing touches the
real config files. The registry/path lambdas read C.HOME at call time, so
reassigning it redirects every read and write.
"""
import pytest

import agent_sync_core as C
import sync_mcp as m

# Folder/JSON tools whose format we can round-trip through a file on disk.
# (codex/grok are TOML written via CLI/snippet and are covered separately.)
JSON_TOOLS = ["claude-code", "cursor", "kiro", "antigravity", "vscode", "copilot-cli"]


@pytest.fixture(autouse=True)
def _user_scope(monkeypatch):
    """User scope for every test (conftest already isolates HOME)."""
    monkeypatch.setattr(m, "_SCOPE", "user")
    monkeypatch.setattr(m, "_PROJECT_DIR", None)


@pytest.mark.parametrize("tool", JSON_TOOLS)
def test_roundtrip_remote_with_headers(tool):
    """A remote server with auth headers survives write→read for every JSON tool."""
    srv = m.remote("demo", "http", "https://x.example/mcp", {"Authorization": "Bearer TOKEN"})
    m.write_target(tool, [srv], apply=True)
    got = m.read_tool(tool)
    assert "demo" in got, f"{tool}: server not read back"
    g = got["demo"]
    assert g["transport"] == "http"
    assert g["url"] == "https://x.example/mcp"
    assert g["headers"] == {"Authorization": "Bearer TOKEN"}, f"{tool}: headers lost"


@pytest.mark.parametrize("tool", JSON_TOOLS)
def test_roundtrip_stdio_with_env(tool):
    """A stdio server with args and env survives write→read for every JSON tool."""
    srv = m.stdio("cli", "node", ["server.js", "--flag"], {"KEY": "VAL"})
    m.write_target(tool, [srv], apply=True)
    g = m.read_tool(tool)["cli"]
    assert g["transport"] == "stdio"
    assert g["command"] == "node"
    assert g["args"] == ["server.js", "--flag"]
    assert g["env"] == {"KEY": "VAL"}


def test_toml_roundtrip():
    """toml_block (codex/grok writer) → read_toml preserves a remote server + headers."""
    srv = m.remote("t", "http", "https://y.example/mcp", {"X-Api-Key": "abc"})
    cfg = C.HOME / "config.toml"
    cfg.write_text(m.toml_block(srv, "http_headers") + "\n")
    got = m.read_toml(cfg, "http_headers")["t"]
    assert got["url"] == "https://y.example/mcp"
    assert got["headers"] == {"X-Api-Key": "abc"}


def test_claude_desktop_remote_shim_roundtrip():
    """Remote → `npx mcp-remote` shim (desktop) → parsed back to the same remote."""
    srv = m.remote("d", "http", "https://z.example/mcp", {"Authorization": "Bearer K"})
    m.write_target("claude-desktop", [srv], apply=True)
    g = m.read_tool("claude-desktop")["d"]
    assert g["transport"] == "http"
    assert g["url"] == "https://z.example/mcp"
    assert g["headers"] == {"Authorization": "Bearer K"}


def test_secret_findings_flags_and_respects_env_refs():
    assert m.secret_findings([m.remote("x", "http", "u",
                                       {"Authorization": "Bearer abcdefghijklmnopqrstuvwxyz012345"})])
    assert m.secret_findings([m.stdio("y", "run", [], {"API_KEY": "short"})])  # key name signals it
    assert not m.secret_findings([m.remote("z", "http", "u", {"X-Env": "${env:TOK}"})])  # env ref is safe
    assert not m.secret_findings([m.stdio("w", "run", [], {"MODE": "fast"})])  # innocuous


def test_install_detection_and_override(tmp_path, monkeypatch):
    (tmp_path / ".cursor").mkdir()
    assert C.installed("cursor")
    assert not C.installed("kiro")  # no ~/.kiro in this tmp home
    cfg = tmp_path / ".config/agent-sync"
    cfg.mkdir(parents=True)
    (cfg / "tools.json").write_text('{"disabled": ["cursor"], "enabled": ["kiro"]}')
    assert not C.installed("cursor")  # override forces off despite the dir
    assert C.installed("kiro")        # override forces on


def test_scope_paths(monkeypatch):
    monkeypatch.setattr(m, "_SCOPE", "project")
    monkeypatch.setattr(m, "_PROJECT_DIR", C.HOME / "proj")
    assert m.effective_paths("cursor") == [C.HOME / "proj/.cursor/mcp.json"]
    assert m.effective_paths("claude-desktop") == []  # desktop has no project scope


def test_appdata_per_platform(tmp_path, monkeypatch):
    """VS Code / Claude Desktop config roots resolve correctly on each OS."""
    monkeypatch.setattr(C, "IS_MAC", True)
    monkeypatch.setattr(C, "IS_WIN", False)
    assert C.appdata("Code") == tmp_path / "Library/Application Support/Code"
    monkeypatch.setattr(C, "IS_MAC", False)  # Linux
    assert C.appdata("Code") == tmp_path / ".config/Code"
    monkeypatch.setattr(C, "IS_WIN", True)   # Windows
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData/Roaming"))
    assert C.appdata("Code") == tmp_path / "AppData/Roaming/Code"


def test_app_probes_are_os_gated(monkeypatch):
    """The .app / Program Files probes are no-ops off their platform, so
    install detection is driven by the cross-platform config-dir/CLI signals."""
    monkeypatch.setattr(C, "IS_MAC", False)
    assert C.mac_app("Anything.app") is False
    monkeypatch.setattr(C, "IS_WIN", False)
    assert C.win_app("Whatever/App.exe") is False


def test_backup_never_overwrites_an_earlier_backup(monkeypatch):
    """Regression: two writes in the same second used to share one backup name,
    so the second backup replaced the original."""
    import datetime
    import types
    frozen = datetime.datetime(2026, 1, 1, 12, 0, 0)
    fake_dt = types.SimpleNamespace(datetime=types.SimpleNamespace(now=lambda: frozen))
    monkeypatch.setattr(m, "_dt", fake_dt)  # only sync_mcp's view of the clock
    cfg = C.HOME / "cfg.json"
    cfg.write_text("original")
    first = m.backup(cfg)
    cfg.write_text("changed")
    second = m.backup(cfg)
    assert first != second
    assert first.read_text() == "original" and second.read_text() == "changed"


def test_suite_never_points_at_the_real_home():
    from pathlib import Path
    assert C.HOME != Path.home()

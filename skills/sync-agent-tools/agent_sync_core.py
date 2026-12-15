"""Shared core for sync-agent-tools: home/OS paths, installed-tool detection,
the user override file, and the overwrite prompt.

Both halves of the tool (sync_skills.py and sync_mcp.py) import this module and
read its globals at call time (`C.HOME`, `C.IS_MAC`, ...), so a test or the
AGENT_SYNC_HOME env var redirects every read and write in one place.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

# Home override for tests. The legacy per-script names still work.
HOME = Path(os.environ.get("AGENT_SYNC_HOME")
            or os.environ.get("SKILLS_SYNC_HOME")
            or os.environ.get("MCP_SYNC_HOME")
            or str(Path.home()))
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform.startswith("win")

ASSUME_YES = False  # set from --yes by whichever command runs

OVERRIDES_FILE = ".config/agent-sync/tools.json"


def appdata(sub: str) -> Path:
    """OS-appropriate application-data dir for `sub` (VS Code, Claude Desktop, ...)."""
    if IS_MAC:
        return HOME / "Library/Application Support" / sub
    if IS_WIN:
        return Path(os.environ.get("APPDATA", str(HOME))) / sub
    return HOME / ".config" / sub


def mac_app(name: str) -> bool:
    """True only on macOS when /Applications/<name> exists; a no-op elsewhere."""
    return IS_MAC and Path(f"/Applications/{name}").exists()


def win_app(*subpaths: str) -> bool:
    """True only on Windows when a subpath exists under LocalAppData / Program Files."""
    if not IS_WIN:
        return False
    roots = [os.environ.get(k) for k in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)")]
    return any((Path(base) / sp).exists() for base in roots if base for sp in subpaths)


def _cli(name: str) -> bool:
    return shutil.which(name) is not None


# One table for skills AND MCP servers. A config dir under HOME, an app bundle,
# or a CLI on PATH counts as installed. Codex is detected by its own config or
# CLI only: ~/.agents existing says nothing about whether Codex is installed.
INSTALL_MARKERS = {
    "shared": lambda: True,
    "claude-code": lambda: (HOME / ".claude").is_dir() or (HOME / ".claude.json").exists(),
    "claude-desktop": lambda: appdata("Claude").is_dir() or mac_app("Claude.app") or win_app("Claude/Claude.exe"),
    "codex": lambda: (HOME / ".codex").is_dir() or _cli("codex"),
    "cursor": lambda: (HOME / ".cursor").is_dir() or mac_app("Cursor.app") or win_app("Programs/cursor/Cursor.exe"),
    "kiro": lambda: (HOME / ".kiro").is_dir() or mac_app("Kiro.app") or win_app("Programs/Kiro/Kiro.exe"),
    "antigravity": lambda: (HOME / ".gemini").is_dir() or mac_app("Antigravity.app"),
    "vscode": lambda: (appdata("Code").is_dir() or mac_app("Visual Studio Code.app")
                       or win_app("Programs/Microsoft VS Code/Code.exe")),
    "copilot-cli": lambda: (HOME / ".copilot").is_dir() or _cli("copilot"),
    "copilot-jetbrains": lambda: (HOME / ".config/github-copilot/intellij").is_dir(),
    "copilot-xcode": lambda: (HOME / ".config/github-copilot/xcode").is_dir(),
    "copilot-eclipse": lambda: (HOME / ".config/github-copilot/eclipse").is_dir(),
    "grok": lambda: (HOME / ".grok").is_dir() or _cli("grok"),
}


def overrides() -> tuple[set, set]:
    """User override of auto-detection, ~/.config/agent-sync/tools.json:
    {"enabled": [...], "disabled": [...]}. The user's list wins over the
    filesystem heuristic (e.g. a deleted app's leftover config dir)."""
    try:
        d = json.loads((HOME / OVERRIDES_FILE).read_text())
        return set(d.get("enabled") or []), set(d.get("disabled") or [])
    except Exception:
        return set(), set()


def installed(tool: str) -> bool:
    enabled, disabled = overrides()
    if tool in enabled:
        return True
    if tool in disabled:
        return False
    fn = INSTALL_MARKERS.get(tool)
    return bool(fn and fn())


def allow_overwrite(name: str, where: str) -> bool:
    """Gate replacing something that already exists. --yes skips the prompt;
    a non-interactive run refuses, so a human stays in the loop."""
    if ASSUME_YES:
        return True
    if not sys.stdin.isatty():
        print(f"  ! {name} already exists in {where} — NOT overwritten (re-run with --yes to overwrite).")
        return False
    return input(f"  ? {name} already exists in {where}. Overwrite? [y/N] ").strip().lower() in ("y", "yes")


def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)

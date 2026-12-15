#!/usr/bin/env python3
"""Sync MCP servers between AI tools — in any direction.

Every tool speaks the same MCP protocol but stores servers in a different file, key, and
encoding. This tool READS servers from a source tool, converts them to a canonical form,
and WRITES them into one or more target tools' native formats. Source and target can be
any supported tool, so you can copy from any app into any other — including into the app
you're calling from (set --target to that app).

Supported tools: claude-code, claude-desktop, codex, cursor, kiro, antigravity, vscode,
copilot-cli, grok.

Every path is derived from the user's home directory (~) — no usernames are hardcoded.
Dry-run is the default; nothing is written until --apply. Files are backed up first, and an
existing server in a target is never overwritten without confirmation (--yes to force;
non-interactive runs refuse rather than clobber).

Usage:
    agent_sync.py mcp list [--source TOOL]
    agent_sync.py mcp sync --source TOOL --target TOOL... [--server NAME]... [--apply] [--yes]

    # copy the mermaid server FROM Codex INTO Cursor:
    agent_sync.py mcp sync --source codex --target cursor --server mermaid --apply
    # default source is claude-code, default target is every other tool.

Home override for testing: env AGENT_SYNC_HOME    Source file override: --from PATH
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import agent_sync_core as C

_SCOPE = "user"      # "user" | "project"; set by --scope
_PROJECT_DIR = None  # Path; set by --project-dir (defaults to CWD in project scope)

# Per-tool PROJECT-scope config locations, relative to the project dir. Tools
# absent here have no project scope (desktop app / CLI-global only).
PROJECT_PATHS = {
    "claude-code": lambda d: d / ".mcp.json",
    "codex": lambda d: d / ".codex/config.toml",
    "cursor": lambda d: d / ".cursor/mcp.json",
    "kiro": lambda d: d / ".kiro/settings/mcp.json",
    "antigravity": lambda d: d / ".agents/mcp_config.json",
    "vscode": lambda d: d / ".vscode/mcp.json",
    "grok": lambda d: d / ".grok/config.toml",
}


def resolve_scope(scope: str | None, project_dir: str | None) -> None:
    """Set the active scope. In project scope, prompt for confirmation of the dir
    when interactive and nothing was passed, so servers don't land somewhere
    unexpected."""
    global _SCOPE, _PROJECT_DIR
    if scope is None and sys.stdin.isatty() and project_dir is None:
        ans = input("Scope for MCP servers — [u]ser (global) or [p]roject? [U/p] ").strip().lower()
        scope = "project" if ans in ("p", "project") else "user"
    _SCOPE = "project" if scope == "project" else "user"
    if _SCOPE == "project":
        _PROJECT_DIR = Path(project_dir).expanduser().resolve() if project_dir else Path.cwd()


def effective_paths(tool: str) -> list[Path]:
    """Config file path(s) to read/write for a tool under the active scope."""
    if _SCOPE == "project":
        fn = PROJECT_PATHS.get(tool)
        return [fn(_PROJECT_DIR)] if fn else []
    if tool == "antigravity":
        return antigravity_paths()
    return [TOOLS[tool]["path"]()]


def antigravity_paths() -> list[Path]:
    candidates = [C.HOME / ".gemini/config/mcp_config.json",
                  C.HOME / ".gemini/antigravity/mcp_config.json",
                  C.HOME / ".gemini/antigravity-ide/mcp_config.json"]
    return [p for p in candidates if p.exists()] or [candidates[0]]


# --------------------------------------------------------------------------- #
# Canonical form
# --------------------------------------------------------------------------- #
def stdio(name, command, args, env) -> dict:
    return {"name": name, "transport": "stdio", "command": command,
            "args": list(args or []), "env": dict(env or {}), "url": None, "headers": {}}


def remote(name, transport, url, headers) -> dict:
    return {"name": name, "transport": transport, "url": url,
            "headers": dict(headers or {}), "command": None, "args": [], "env": {}}


def norm_json(name: str, e: dict, remote_keys=("url",)) -> dict | None:
    """Normalize one JSON server entry. command => stdio; a remote-url key => remote."""
    if e.get("command"):
        return stdio(name, e["command"], e.get("args"), e.get("env"))
    url = next((e[k] for k in remote_keys if e.get(k)), None)
    if url:
        transport = "sse" if e.get("type") == "sse" else "http"
        return remote(name, transport, url, e.get("headers"))
    return None


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text() or "{}")
    except json.JSONDecodeError:
        return {}


def _load_jsonc(path: Path) -> dict:
    """Like _load_json but tolerates full-line // comments (JetBrains ships a JSONC template)."""
    if not path.exists():
        return {}
    kept = [ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("//")]
    try:
        return json.loads("\n".join(kept) or "{}")
    except json.JSONDecodeError:
        return {}


# --------------------------------------------------------------------------- #
# Readers: tool config -> {name: canonical}
# --------------------------------------------------------------------------- #
def read_json_map(path: Path, root_key: str, remote_keys=("url",)) -> dict:
    out = {}
    for name, e in (_load_json(path).get(root_key) or {}).items():
        c = norm_json(name, e, remote_keys)
        if c:
            out[name] = c
    return out


def read_claude_desktop(path: Path) -> dict:
    """Reverse the `npx -y mcp-remote <url> [--header K: V]` shim back to a remote server."""
    out = {}
    for name, e in (_load_json(path).get("mcpServers") or {}).items():
        cmd, args = e.get("command") or "", e.get("args") or []
        if cmd.split("/")[-1].startswith("npx") and "mcp-remote" in args:
            rest, url, headers, i = args[args.index("mcp-remote") + 1:], None, {}, 0
            while i < len(rest):
                if rest[i] == "--header" and i + 1 < len(rest):
                    k, _, v = rest[i + 1].partition(":")
                    headers[k.strip()] = v.strip()
                    i += 2
                    continue
                if url is None and rest[i].startswith(("http://", "https://")):
                    url = rest[i]
                i += 1
            if url:
                out[name] = remote(name, "http", url, headers)
                continue
        c = norm_json(name, e)
        if c:
            out[name] = c
    return out


def read_toml(path: Path, headers_key: str) -> dict:
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError:
        return {}
    out = {}
    for name, e in (data.get("mcp_servers") or {}).items():
        if e.get("command"):
            out[name] = stdio(name, e["command"], e.get("args"), e.get("env"))
        elif e.get("url"):
            out[name] = remote(name, "http", e["url"], e.get(headers_key) or e.get("headers"))
    return out


def read_antigravity() -> dict:
    out = {}
    for p in antigravity_paths():
        for name, c in read_json_map(p, "mcpServers", ("serverUrl", "serverURL", "url")).items():
            out.setdefault(name, c)
    return out


def read_copilot_ide(path: Path) -> dict:
    """Copilot IDE plugins (JetBrains/Xcode/Eclipse): key `servers`, remote headers under
    requestInit.headers, and the file is JSONC (ships with // comments)."""
    out = {}
    for name, e in (_load_jsonc(path).get("servers") or {}).items():
        if e.get("command"):
            out[name] = stdio(name, e["command"], e.get("args"), e.get("env"))
        elif e.get("url"):
            headers = (e.get("requestInit") or {}).get("headers") or e.get("headers")
            out[name] = remote(name, "sse" if e.get("type") == "sse" else "http", e["url"], headers)
    return out


# --------------------------------------------------------------------------- #
# JSON encoders: canonical -> tool-specific dict
# --------------------------------------------------------------------------- #
def enc_claude_code(s):
    if s["transport"] == "stdio":
        o = {"command": s["command"], "args": s["args"]}
        if s["env"]:
            o["env"] = s["env"]
        return o
    o = {"type": s["transport"], "url": s["url"]}
    if s["headers"]:
        o["headers"] = s["headers"]
    return o


def enc_url(s):
    if s["transport"] == "stdio":
        o = {"command": s["command"], "args": s["args"]}
        if s["env"]:
            o["env"] = s["env"]
        return o
    o = {"url": s["url"]}
    if s["headers"]:
        o["headers"] = s["headers"]
    return o


def enc_antigravity(s):
    if s["transport"] == "stdio":
        o = {"command": s["command"], "args": s["args"]}
        if s["env"]:
            o["env"] = s["env"]
        return o
    o = {"serverUrl": s["url"]}
    if s["headers"]:
        o["headers"] = s["headers"]
    return o


def enc_vscode(s):
    if s["transport"] == "stdio":
        o = {"type": "stdio", "command": s["command"], "args": s["args"]}
        if s["env"]:
            o["env"] = s["env"]
        return o
    o = {"type": s["transport"], "url": s["url"]}
    if s["headers"]:
        o["headers"] = s["headers"]
    return o


def enc_copilot_ide(s):
    """JetBrains/Xcode/Eclipse Copilot: `servers`, remote headers under requestInit.headers."""
    if s["transport"] == "stdio":
        o = {"type": "stdio", "command": s["command"], "args": s["args"]}
        if s["env"]:
            o["env"] = s["env"]
        return o
    o = {"url": s["url"]}
    if s["headers"]:
        o["requestInit"] = {"headers": s["headers"]}
    return o


def enc_copilot_cli(s):
    if s["transport"] == "stdio":
        o = {"command": s["command"], "args": s["args"], "tools": ["*"]}
        if s["env"]:
            o["env"] = s["env"]
        return o
    o = {"type": s["transport"], "url": s["url"], "tools": ["*"]}
    if s["headers"]:
        o["headers"] = s["headers"]
    return o


def enc_claude_desktop(s):
    if s["transport"] == "stdio":
        o = {"command": s["command"], "args": s["args"]}
        if s["env"]:
            o["env"] = s["env"]
        return o
    args = ["-y", "mcp-remote", s["url"]]
    for k, v in (s["headers"] or {}).items():
        args += ["--header", f"{k}: {v}"]
    return {"command": "npx", "args": args}


ENCODERS = {"claude_code": enc_claude_code, "url": enc_url, "antigravity": enc_antigravity,
            "vscode": enc_vscode, "copilot_cli": enc_copilot_cli, "copilot_ide": enc_copilot_ide,
            "claude_desktop": enc_claude_desktop}


# --------------------------------------------------------------------------- #
# Tool registry (reader + writer)
# --------------------------------------------------------------------------- #
TOOLS: dict[str, dict] = {
    "claude-code": {"kind": "json", "root_key": "mcpServers", "encoder": "claude_code",
                    "path": lambda: C.HOME / ".claude.json",
                    "read": lambda p: read_json_map(p, "mcpServers"),
                    "note": "JSON mcpServers (writing reformats ~/.claude.json)."},
    "claude-desktop": {"kind": "json", "root_key": "mcpServers", "encoder": "claude_desktop",
                       "path": lambda: C.appdata("Claude/claude_desktop_config.json"),
                       "read": read_claude_desktop,
                       "note": "JSON mcpServers; remote via `npx -y mcp-remote`."},
    "codex": {"kind": "codex", "path": lambda: C.HOME / ".codex/config.toml",
              "read": lambda p: read_toml(p, "http_headers"),
              "note": "TOML [mcp_servers.N]; writes via `codex mcp add`."},
    "cursor": {"kind": "json", "root_key": "mcpServers", "encoder": "url",
               "path": lambda: C.HOME / ".cursor/mcp.json",
               "read": lambda p: read_json_map(p, "mcpServers"),
               "note": "JSON mcpServers; remote uses `url`."},
    "kiro": {"kind": "json", "root_key": "mcpServers", "encoder": "url",
             "path": lambda: C.HOME / ".kiro/settings/mcp.json",
             "read": lambda p: read_json_map(p, "mcpServers"),
             "note": "JSON mcpServers; remote uses `url`."},
    "antigravity": {"kind": "antigravity", "path": antigravity_paths,
                    "read": lambda p: read_json_map(p, "mcpServers", ("serverUrl", "serverURL", "url")),
                    "note": "JSON mcpServers to global+2.0+IDE; remote uses `serverUrl`."},
    "vscode": {"kind": "json", "root_key": "servers", "encoder": "vscode",
               "path": lambda: C.appdata("Code/User/mcp.json"),
               "read": lambda p: read_json_map(p, "servers"),
               "note": "JSON top-level `servers`; remote needs `type`."},
    "copilot-cli": {"kind": "json", "root_key": "mcpServers", "encoder": "copilot_cli",
                    "path": lambda: C.HOME / ".copilot/mcp-config.json",
                    "read": lambda p: read_json_map(p, "mcpServers"),
                    "note": "JSON mcpServers with `tools:['*']`; remote uses `type`+`url`."},
    "copilot-jetbrains": {"kind": "json", "root_key": "servers", "encoder": "copilot_ide",
                          "path": lambda: C.HOME / ".config/github-copilot/intellij/mcp.json",
                          "read": read_copilot_ide, "loader": _load_jsonc,
                          "note": "JetBrains (IntelliJ/WebStorm/…) Copilot: `servers`; remote headers under requestInit.headers."},
    "copilot-xcode": {"kind": "json", "root_key": "servers", "encoder": "copilot_ide",
                      "path": lambda: C.HOME / ".config/github-copilot/xcode/mcp.json",
                      "read": read_copilot_ide, "loader": _load_jsonc,
                      "note": "Copilot for Xcode: `servers`; remote headers under requestInit.headers."},
    "copilot-eclipse": {"kind": "json", "root_key": "servers", "encoder": "copilot_ide",
                        "path": lambda: C.HOME / ".config/github-copilot/eclipse/mcp.json",
                        "read": read_copilot_ide, "loader": _load_jsonc,
                        "note": "Eclipse Copilot: `servers`; remote headers under requestInit.headers."},
    "grok": {"kind": "grok", "path": lambda: C.HOME / ".grok/config.toml",
             "read": lambda p: read_toml(p, "headers"),
             "note": "TOML [mcp_servers.N]; also reads ~/.claude.json natively (snippet on write)."},
}


# --------------------------------------------------------------------------- #
# Cross-tool inventory (for status / catalog / reconcile)
# --------------------------------------------------------------------------- #
def read_tool(tool: str) -> dict[str, dict]:
    """All servers for a tool under the active scope ({} if none/absent)."""
    out: dict[str, dict] = {}
    for p in effective_paths(tool):
        for name, c in TOOLS[tool]["read"](p).items():
            out.setdefault(name, c)
    return out


def inventory(tools: list[str]) -> dict[str, dict[str, dict]]:
    return {t: read_tool(t) for t in tools}


def server_detail(s: dict) -> str:
    return s["url"] or (f"{s['command']} " + " ".join(s["args"])).strip()


# --------------------------------------------------------------------------- #
# Secrets guard — plaintext tokens in env/headers get fanned out across every
# target file. Detect likely secrets and refuse to WRITE them without opt-in.
# --------------------------------------------------------------------------- #
_SECRET_KEY = re.compile(r"key|token|secret|password|passwd|pwd|auth|bearer|credential", re.I)


def secret_findings(servers: list[dict]) -> list[tuple[str, str]]:
    hits = []
    for s in servers:
        for k, v in {**(s.get("env") or {}), **(s.get("headers") or {})}.items():
            if not isinstance(v, str) or not v or v.startswith("${"):
                continue  # empty or an env-var reference — safe
            if _SECRET_KEY.search(k) or re.search(r"[A-Za-z0-9_\-]{24,}", v):
                hits.append((s["name"], k))
    return hits


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #
def backup(path: Path) -> Path | None:
    """Copy `path` to `<name>.bak-<timestamp>` before it is rewritten. An existing
    backup is never overwritten: a second write in the same second gets `-2`,
    `-3`, ... so the earliest backup always holds the true original."""
    if not path.exists():
        return None
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest, n = path.with_name(f"{path.name}.bak-{stamp}"), 1
    while dest.exists():
        n += 1
        dest = path.with_name(f"{path.name}.bak-{stamp}-{n}")
    shutil.copy2(path, dest)
    return dest


def merge_json(path, root_key, encode, servers, apply, where=None, loader=_load_json) -> list[str]:
    where = where or str(path)
    data = loader(path)
    data.setdefault(root_key, {})
    lines, changed = [], False
    for s in servers:
        exists = s["name"] in data[root_key]
        if exists and apply and not C.allow_overwrite(s["name"], where):
            lines.append(f"  skip   {s['name']} (exists, not overwritten)")
            continue
        data[root_key][s["name"]] = encode(s)
        changed = True
        lines.append(f"  {'update' if exists else 'add':<6} {s['name']} ({s['transport']}) -> {path}")
    if apply and changed:
        b = backup(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n")
        lines.append(f"  wrote {path}" + (f" (backup: {b.name})" if b else " (new file)"))
    return lines


def toml_block(s, headers_key) -> str:
    def q(v):
        return json.dumps(v)
    out = [f"[mcp_servers.{s['name']}]"]
    if s["transport"] == "stdio":
        out.append(f"command = {q(s['command'])}")
        if s["args"]:
            out.append("args = [" + ", ".join(q(a) for a in s["args"]) + "]")
        if s["env"]:
            out.append("env = { " + ", ".join(f"{q(k)} = {q(v)}" for k, v in s["env"].items()) + " }")
    else:
        out.append(f"url = {q(s['url'])}")
        if s["headers"]:
            out.append(f"{headers_key} = {{ " + ", ".join(f"{q(k)} = {q(v)}" for k, v in s["headers"].items()) + " }")
    return "\n".join(out)


def write_codex(servers, apply) -> list[str]:
    paths = effective_paths("codex")
    if not paths:
        return ["  (codex has no project-scope config file; use --scope user)"]
    cfg = paths[0]
    project = _SCOPE == "project"
    # The `codex mcp add` CLI only writes the USER config, so in project scope we
    # emit a TOML snippet for the project file instead.
    have_cli = shutil.which("codex") is not None and not project
    existing = cfg.read_text() if cfg.exists() else ""
    lines = []
    for s in servers:
        if f"[mcp_servers.{s['name']}]" in existing and apply and not C.allow_overwrite(s["name"], f"codex ({cfg})"):
            lines.append(f"  skip   {s['name']} (exists, not overwritten)")
            continue
        # `codex mcp add` has no flag for remote auth headers, so using it for a
        # header-bearing remote server would silently drop them. Fall back to the
        # TOML snippet (which emits http_headers) in that case.
        remote_with_headers = s["transport"] != "stdio" and s["headers"]
        if have_cli and apply and not remote_with_headers:
            cmd = ["codex", "mcp", "add", s["name"]]
            cmd += (["--"] + [s["command"]] + s["args"]) if s["transport"] == "stdio" else ["--url", s["url"]]
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30)
                lines.append(f"  add    {s['name']} via `codex mcp add`")
            except subprocess.TimeoutExpired:
                lines.append(f"  ! codex mcp add {s['name']} timed out; add manually:")
                lines += ["      " + ln for ln in toml_block(s, "http_headers").splitlines()]
            except subprocess.CalledProcessError as e:
                lines.append(f"  ! codex mcp add {s['name']} failed: {e.stderr.strip()}")
        else:
            lines.append(f"  add    {s['name']} ({s['transport']}) — TOML for {cfg}:")
            lines += ["      " + ln for ln in toml_block(s, "http_headers").splitlines()]
            if project:
                lines.append(f"      (paste under {cfg})")
            elif not shutil.which("codex"):
                lines.append("      (install `codex` CLI to write this automatically)")
    return lines


def write_grok(servers, apply) -> list[str]:
    cfg = (effective_paths("grok") or [C.HOME / ".grok/config.toml"])[0]
    lines = [f"  Grok reads ~/.claude.json directly. To pin explicitly, add to {cfg}:"]
    for s in servers:
        lines += ["      " + ln for ln in toml_block(s, "headers").splitlines()]
    return lines


def write_target(tool, servers, apply) -> list[str]:
    spec = TOOLS[tool]
    kind = spec["kind"]
    if kind == "codex":
        return write_codex(servers, apply)
    if kind == "grok":
        return write_grok(servers, apply)
    paths = effective_paths(tool)
    if not paths:
        return [f"  (no {_SCOPE}-scope config location for {tool}; skipped)"]
    root = "mcpServers" if kind == "antigravity" else spec["root_key"]
    enc = enc_antigravity if kind == "antigravity" else ENCODERS[spec["encoder"]]
    lines = []
    for p in paths:
        where = f"{tool} ({p.parent.name})" if kind == "antigravity" else None
        lines += merge_json(p, root, enc, servers, apply, where=where, loader=spec.get("loader", _load_json))
    return lines


# --------------------------------------------------------------------------- #
# Reading a source
# --------------------------------------------------------------------------- #
def read_source(tool: str, override: Path | None) -> dict[str, dict]:
    servers = TOOLS[tool]["read"](override) if override else read_tool(tool)
    if not servers:
        loc = override or ", ".join(str(p) for p in effective_paths(tool)) or f"(no {_SCOPE}-scope path)"
        C.die(f"No MCP servers found in source '{tool}' ({loc}).")
    return servers


def _guard_secrets(servers: list[dict], allow: bool, apply: bool) -> None:
    hits = secret_findings(servers)
    if not hits:
        return
    where = ", ".join(f"{n}.{k}" for n, k in hits)
    if apply and not allow:
        C.die(f"plaintext secret(s) detected in {where}. These would be copied verbatim into "
            f"every target file. Re-run with --allow-secrets to proceed, or change the source "
            f"to env-var references like ${{env:VAR}}.")
    print(f"  ! secret(s) detected in: {where} — will be copied verbatim"
          f"{' (allowed)' if allow else '; add --allow-secrets to write'}.\n")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_list(args) -> None:
    """Show a source tool's servers and every tool's config location + install state."""
    src = args.source or "claude-code"
    servers = read_source(src, Path(args.__dict__["from"]) if args.__dict__.get("from") else None)
    print(f"Source [{src}]: {len(servers)} MCP server(s)  [scope: {_SCOPE}]\n")
    for name, s in servers.items():
        print(f"  • {name}  [{s['transport']}]  {server_detail(s)}")
    print("\nAll tools (● installed · ○ not detected):")
    for tool, spec in TOOLS.items():
        paths = effective_paths(tool)
        mark = "●" if C.installed(tool) else "○"
        loc = ", ".join(str(p) for p in paths) or f"(no {_SCOPE}-scope path)"
        print(f"  {mark} {tool:<16} {loc}")


def status_data() -> dict:
    """Server x tool presence across installed tools, as plain sorted data."""
    tools = [t for t in TOOLS if C.installed(t)]
    inv = inventory(tools)
    names = sorted({n for m in inv.values() for n in m})
    rows = []
    for name in names:
        sample = next(inv[t][name] for t in tools if name in inv[t])
        rows.append({"server": name, "transport": sample["transport"],
                     "tools": {t: ("present" if name in inv[t] else "missing") for t in tools}})
    return {"scope": _SCOPE, "tools": tools, "servers": rows}


def cmd_status(args) -> None:
    """Print a server x tool presence matrix across installed tools (read-only)."""
    data = status_data()
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, sort_keys=True))
        return
    tools = data["tools"]
    if not tools:
        C.die("No supported MCP tools detected as installed.")
    if not data["servers"]:
        C.die(f"No MCP servers found in any installed tool (scope: {_SCOPE}).")
    w = max([len(r["server"]) for r in data["servers"]] + [6])
    print(f"MCP server status  [scope: {_SCOPE}, installed tools only]:\n")
    print(f"{'server':<{w}}  " + "  ".join(f"{t[:12]:>12}" for t in tools))
    for r in data["servers"]:
        cells = ["✓" if r["tools"][t] == "present" else "—" for t in tools]
        print(f"{r['server']:<{w}}  " + "  ".join(f"{c:>12}" for c in cells))
    print("\n✓ present · — missing.  `catalog --into TOOL` shows what a tool is missing; "
          "`reconcile` fills the gaps.")


def cmd_catalog(args) -> None:
    """Discovery: list servers other installed agents have but `--into` is missing,
    each with the exact command to import it. Read-only."""
    into = args.into or "claude-code"
    if into not in TOOLS:
        C.die(f"Unknown --into tool '{into}'. Valid: {', '.join(TOOLS)}")
    others = [t for t in TOOLS if t != into and C.installed(t)]
    inv = inventory(others)
    have = set(read_tool(into))
    # server name -> tools that have it (but `into` doesn't)
    catalog: dict[str, list[str]] = {}
    for t in others:
        for name in inv[t]:
            if name not in have:
                catalog.setdefault(name, []).append(t)
    print(f"MCP catalog — servers available in other installed agents but missing from '{into}' "
          f"[scope: {_SCOPE}]:\n")
    if not catalog:
        print("  (nothing missing — every server elsewhere is already configured here.)")
        return
    for name in sorted(catalog):
        src = catalog[name][0]
        sample = inv[src][name]
        print(f"  • {name}  [{sample['transport']}]  {server_detail(sample)}")
        print(f"      found in: {', '.join(catalog[name])}")
        print(f"      import:   agent_sync.py mcp sync --source {src} --server {name} --target {into} --apply")


def cmd_sync(args) -> None:
    """Copy selected servers one-way from a source tool into target tools.

    Targets default to INSTALLED tools only (uninstalled apps aren't suggested);
    an explicit --target is honored with a warning. Refuses to write plaintext
    secrets without --allow-secrets.
    """
    C.ASSUME_YES = args.yes

    src = args.source or "claude-code"
    if src not in TOOLS:
        C.die(f"Unknown source '{src}'. Valid: {', '.join(TOOLS)}")
    source = read_source(src, Path(args.__dict__["from"]) if args.__dict__.get("from") else None)

    wanted = args.server or list(source.keys())
    if unknown := [n for n in wanted if n not in source]:
        C.die(f"Unknown server(s) in source '{src}': {', '.join(unknown)}. Run `list --source {src}`.")
    servers = [source[n] for n in wanted]

    if args.target:
        targets = [t for t in args.target if t != src]
        if unknown_t := [t for t in targets if t not in TOOLS]:
            C.die(f"Unknown target(s): {', '.join(unknown_t)}. Valid: {', '.join(TOOLS)}")
        for t in targets:
            if not C.installed(t):
                print(f"  note: target '{t}' is not detected as installed — writing anyway (you asked for it).")
    else:  # default to installed tools only — don't suggest uninstalled ones
        targets = [t for t in TOOLS if t != src and C.installed(t)]

    _guard_secrets(servers, args.allow_secrets, args.apply)

    mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to write)"
    print(f"== MCP sync [{mode}] ==\nSource:  {src}\nServers: {', '.join(wanted)}\n"
          f"Scope:   {_SCOPE}\nTargets: {', '.join(targets) or '(none installed)'}\n")
    for tool in targets:
        print(f"[{tool}]  {TOOLS[tool]['note']}")
        print("\n".join(write_target(tool, servers, args.apply)) + "\n")
    if not args.apply:
        print("Nothing was written. Re-run with --apply to commit these changes.")


def cmd_reconcile(args) -> None:
    """Bidirectional sync: union every installed tool's servers, then fill each
    tool with the ones it lacks. On a name conflict, `--prefer` wins."""
    C.ASSUME_YES = args.yes
    prefer = args.prefer or "claude-code"
    if prefer not in TOOLS:
        C.die(f"--prefer must be a valid tool: {', '.join(TOOLS)}")

    tools = [t for t in TOOLS if C.installed(t)]
    inv = inventory(tools)
    names = sorted({n for m in inv.values() for n in m})
    if not names:
        C.die(f"No MCP servers found to reconcile (scope: {_SCOPE}).")
    order = [prefer] + [t for t in tools if t != prefer]

    all_servers = [inv[next(t for t in order if n in inv[t])][n] for n in names]
    _guard_secrets(all_servers, args.allow_secrets, args.apply)

    mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to write)"
    print(f"== MCP reconcile [{mode}] ==\nUnion across installed: {', '.join(tools)}\n"
          f"Authoritative on conflict: {prefer}\nScope: {_SCOPE}\n")
    for name in names:
        src_tool = next(t for t in order if name in inv[t])
        s = inv[src_tool][name]
        print(f"• {name}  [{s['transport']}]  (source: {src_tool})")
        for t in tools:
            if t == src_tool:
                continue
            for ln in write_target(t, [s], args.apply):
                if ln.strip():
                    print(f"    {t:<14}{ln.strip()}")
    if not args.apply:
        print("\nNothing was written. Re-run with --apply to commit.")


def _add_scope_args(sp) -> None:
    sp.add_argument("--scope", choices=("user", "project"),
                    help="Config scope (default: prompt when interactive, else user).")
    sp.add_argument("--project-dir", help="Project root for --scope project (default: CWD).")


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog, description="Sync MCP servers between AI tools (any direction).")
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("list", help="Show servers in a source tool and all tool locations.")
    pl.add_argument("--source", help=f"Source tool (default claude-code): {', '.join(TOOLS)}")
    pl.add_argument("--from", dest="from", help="Override the source config file path.")
    _add_scope_args(pl)
    pl.set_defaults(func=cmd_list)

    pst = sub.add_parser("status", help="Cross-tool matrix of which installed tools have which servers.")
    pst.add_argument("--json", action="store_true", help="Machine-readable output.")
    _add_scope_args(pst)
    pst.set_defaults(func=cmd_status)

    pc = sub.add_parser("catalog", help="Servers configured in other installed agents but missing from --into.")
    pc.add_argument("--into", help="The agent to find missing servers for (default claude-code).")
    _add_scope_args(pc)
    pc.set_defaults(func=cmd_catalog)

    ps = sub.add_parser("sync", help="Copy server(s) from a source tool to target tool(s).")
    ps.add_argument("--source", help="Source tool (default claude-code).")
    ps.add_argument("--target", action="append", help="Target tool (repeatable; default all INSTALLED others).")
    ps.add_argument("--server", action="append", help="Server name (repeatable; default all).")
    ps.add_argument("--from", dest="from", help="Override the source config file path.")
    ps.add_argument("--apply", action="store_true", help="Write changes (default is dry-run).")
    ps.add_argument("--yes", action="store_true", help="Overwrite existing servers without prompting.")
    ps.add_argument("--allow-secrets", action="store_true", help="Permit copying plaintext secrets.")
    _add_scope_args(ps)
    ps.set_defaults(func=cmd_sync)

    pr = sub.add_parser("reconcile", help="Bidirectional: fill every installed tool with the union of all servers.")
    pr.add_argument("--prefer", help="Authoritative tool on conflict (default claude-code).")
    pr.add_argument("--apply", action="store_true", help="Write changes (default is dry-run).")
    pr.add_argument("--yes", action="store_true", help="Overwrite conflicting servers without prompting.")
    pr.add_argument("--allow-secrets", action="store_true", help="Permit copying plaintext secrets.")
    _add_scope_args(pr)
    pr.set_defaults(func=cmd_reconcile)

    return p


def main(argv: list[str] | None = None, prog: str | None = None) -> None:
    args = build_parser(prog).parse_args(argv)
    resolve_scope(getattr(args, "scope", None), getattr(args, "project_dir", None))
    args.func(args)


if __name__ == "__main__":
    main()

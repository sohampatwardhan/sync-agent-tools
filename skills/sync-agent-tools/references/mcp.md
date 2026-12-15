# Syncing MCP Servers Across AI Tools

## Overview

Every tool speaks the same MCP protocol but stores server config in a **different file, key, and encoding**. The concept is identical; the JSON/TOML shape is not. This skill **reads servers from a source tool, converts them to a canonical form, and writes them into one or more target tools** — in **any direction**. Source and target can be any supported tool, so you can copy from any app into any other, **including into the app you're calling from**.

**Core principle:** one canonical intermediate, N encodings both ways. Never hand-transcribe a server between tools — the key name (`mcpServers` vs `servers`), the remote URL field (`url` vs `serverUrl`), and the file format (JSON vs TOML) differ per tool and are exactly what people get wrong.

**Direction:** `--source` defaults to `claude-code`; `--target` defaults to every other tool. To pull *into* the tool you're working in, set `--target` to that tool (e.g. an agent running in Antigravity that's asked to import Codex's servers runs `--source codex --target antigravity`).

## When to Use

- You added a server in one tool and want it in others (either direction).
- A server works in one editor and is missing/broken in another.
- Onboarding a new tool, or importing another tool's servers into your current one.

**When NOT to use:** installing a brand-new server you don't have anywhere yet (add it in the tool of your choice first), or syncing *skills* (see `skills.md`).

## Quick Reference — where each tool stores MCP servers (paths under `~`)

| Tool | User-scope config file | Key | Remote encoding |
|------|------------------------|-----|-----------------|
| **Claude Code** (SOURCE) | `~/.claude.json` (also project `.mcp.json`) | `mcpServers` | `type:"http"/"sse"` + `url` (+ `headers`) |
| Claude Desktop | `~/Library/Application Support/Claude/claude_desktop_config.json` | `mcpServers` | stdio file → `npx -y mcp-remote <url>` |
| Codex | `~/.codex/config.toml` (**TOML**) | `[mcp_servers.NAME]` | `url` + `http_headers` |
| Cursor | `~/.cursor/mcp.json` | `mcpServers` | `url` (+ `headers`) |
| Kiro | `~/.kiro/settings/mcp.json` | `mcpServers` | `url` (+ `headers`) |
| Antigravity | `~/.gemini/config/mcp_config.json` **+** `~/.gemini/antigravity/mcp_config.json` (2.0 app) **+** `~/.gemini/antigravity-ide/mcp_config.json` (IDE) | `mcpServers` | **`serverUrl`** (+ `headers`) |
| VS Code (Copilot ext.) | `~/Library/Application Support/Code/User/mcp.json` | **`servers`** | `type:"http"/"sse"` + `url` |
| GitHub Copilot CLI | `~/.copilot/mcp-config.json` | `mcpServers` (+ `tools:["*"]`) | `type` + `url` |
| Copilot for JetBrains / Xcode / Eclipse | `~/.config/github-copilot/{intellij,xcode,eclipse}/mcp.json` (JSONC) | **`servers`** | `url` + `requestInit.headers` |
| Grok CLI | `~/.grok/config.toml` (**TOML**) — *but reads `~/.claude.json` natively* | `[mcp_servers.NAME]` | `url` + `headers` |

stdio servers everywhere use `command` + `args` (+ `env`). Project-scoped equivalents exist for most tools (`./.mcp.json`, `./.codex/config.toml`, `./.cursor/mcp.json`, `./.kiro/settings/mcp.json`, `./.agents/mcp_config.json`, `./.vscode/mcp.json`, `./.grok/config.toml`).

## How to Sync

Use `agent_sync.py mcp` (`T` as set in SKILL.md). **Dry-run is the default** — it prints exactly what would change and writes nothing until you add `--apply`. Every file it writes is backed up first (`<file>.bak-<timestamp>`), and existing servers/keys are preserved (merge, not overwrite).

**Overwrite protection:** if a server of the same name already exists in a target, `--apply` **prompts for confirmation** before replacing it (new servers are added without prompting). Pass `--yes` to overwrite without prompting. When run non-interactively (e.g. by an agent), an existing server is **never** overwritten unless `--yes` is given — it is skipped with a warning, so the human stays in the loop.

```bash
# See servers in a source tool (default claude-code) and where every tool stores config
python3 $T mcp list --source codex

# Preview a full sync from Claude Code to all other tools (writes nothing)
python3 $T mcp sync

# Copy ONE server FROM one tool INTO specific tools, then commit
python3 $T mcp sync \
    --source codex --server mermaid --target cursor --target antigravity --apply

# Overwrite a server that already exists in the target (skip the prompt)
python3 $T mcp sync \
    --server mermaid --target antigravity --apply --yes

# Cross-tool matrix of which installed tool has which server (read-only)
python3 $T mcp status

# CATALOG: servers configured in OTHER installed agents but missing here
python3 $T mcp catalog --into claude-code

# Bidirectional: give every installed tool the union of all servers
python3 $T mcp reconcile --apply

# Write to a PROJECT config instead of user-global
python3 $T mcp sync \
    --server mermaid --scope project --project-dir . --target cursor --apply
```

Tools (valid for both `--source` and `--target`): `claude-code`, `claude-desktop`, `codex`, `cursor`, `kiro`, `antigravity`, `vscode`, `copilot-cli`, `copilot-jetbrains`, `copilot-xcode`, `copilot-eclipse`, `grok`. Omit `--source` for `claude-code`; omit `--server`/`--target` for "all". A tool is never synced to itself. Always dry-run first and read the diff.

**Commands:** `list` · `status` (matrix) · `catalog` (what am I missing) · `sync` (one-way) · `reconcile` (bidirectional union).

## Scope: user vs project

Every command takes `--scope user|project`. `user` (default) targets each tool's global config; `project` targets its per-project file relative to `--project-dir` (default CWD): `./.mcp.json`, `./.codex/config.toml`, `./.cursor/mcp.json`, `./.kiro/settings/mcp.json`, `./.agents/mcp_config.json`, `./.vscode/mcp.json`, `./.grok/config.toml`. Tools with no project scope (Claude Desktop, Copilot IDE plugins) are skipped in project scope. When run interactively without `--scope`, the tool **prompts** so servers don't land somewhere unexpected.

## Installed-tool detection and catalog

`status`, `catalog`, and `sync`'s default targets only consider tools that appear **installed** (config dir present or CLI on PATH) — uninstalled apps like a never-installed Cursor aren't suggested. An explicit `--target X` is still honored with a note. A deleted app can leave a config dir behind and look installed; override in `~/.config/agent-sync/tools.json` (shared with the skills half): `{"disabled": ["kiro"], "enabled": []}`.

`catalog --into TOOL` is the discovery view: it aggregates servers from every *other* installed agent and lists the ones missing from `TOOL`, each with the exact `sync … --apply` command to import it — so you can pull a server another agent has into the one you're using.

## Bidirectional reconcile

`reconcile` unions the servers across every installed tool and writes each one into every tool missing it (no single source). Existing servers are preserved; on a name conflict, `--prefer TOOL` (default `claude-code`) wins.

## Secrets guard

`env`/`headers` values that look like plaintext secrets (key names like `token`/`api_key`, or long high-entropy strings) are **refused on `--apply`** unless you pass `--allow-secrets`; dry-runs warn but never print the values. `${env:VAR}` references are recognized as safe. Prefer env-var references in the source so you don't fan out plaintext credentials across every tool's config file.

## Cross-platform

Works on macOS, Windows, and Linux. Dotfile configs (`~/.codex`, `~/.cursor`, `~/.claude.json`, …) are resolved relative to the home directory via `pathlib`, so separators are handled per-OS. App-data configs are resolved per-OS: **macOS** `~/Library/Application Support/…`, **Windows** `%APPDATA%\…`, **Linux** `~/.config/…` (see `_appdata`). Install detection uses cross-platform signals (config dir present, or CLI on PATH); the `.app`/`Program Files` probes only fire on their own OS.

## Format Gotchas (why manual copying fails)

- **VS Code uses `servers`, not `mcpServers`**, and remote servers need an explicit `"type": "http"|"sse"`.
- **Antigravity uses `serverUrl`** (not `url`) for remote, and lives at `~/.gemini/config/mcp_config.json` (shared with Gemini CLI) **plus** per-surface files for the 2.0 app and the IDE. The script writes every one of these that exists. (Some existing files show a `serverURL` capital-URL variant — the script writes the documented `serverUrl` and leaves other servers untouched.)
- **Codex and Grok are TOML** (`[mcp_servers.NAME]`); Codex puts remote headers under `http_headers`, Grok under `headers`. The script prefers the `codex mcp add` CLI for Codex; for Grok it prints a snippet because Grok already reads `~/.claude.json`.
- **Grok reads `~/.claude.json` directly** — servers already appear in Grok with zero action. The TOML snippet is only for pinning a server explicitly or for a project-scoped `.grok/config.toml`.
- **Copilot CLI** (`~/.copilot/`, a separate product from the VS Code extension) uses `mcpServers` with a `tools:["*"]` field per server and `type:"local"/"http"`.
- **Claude Desktop's file is stdio-oriented** — remote servers are wrapped in `npx -y mcp-remote <url>` (headers become `--header "K: V"`), or added via the Connectors UI.
- **Secrets:** `env`/`headers` tokens are copied verbatim into each file. Prefer env-var references (`${env:VAR}`) in the source so you're not fanning out plaintext secrets.

## Common Mistakes

- Editing a target by hand with the wrong key/URL field → server silently fails to load. Use the converter.
- Forgetting to restart the target app; most read MCP config only at startup.
- Copying to Grok/Cursor when they already read Claude Code's config — redundant, not harmful.
- Syncing a project-scoped server as global. The default source is Claude Code's user-scope `mcpServers`; pass `--from ./.mcp.json` to sync from a project file.

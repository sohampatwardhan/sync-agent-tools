# Syncing Agent Skills Across AI Tools

## Overview

`SKILL.md` is a shared open standard (agentskills.io): a folder with a `SKILL.md` (YAML frontmatter `name` + `description`, then a Markdown body) plus optional `scripts/`, `references/`, `assets/`.

**Core principle:** one real folder per skill, in the shared folder **`~/.agents/skills/`** (tool name `shared`). Each tool that keeps its own skills dir holds a **symlink** to it, so an edit anywhere is the same file and copies can't drift. Tools that read an existing folder (Codex, Cursor, Grok, VS Code) need nothing. `--copy` writes independent copies instead (and is the automatic fallback where the OS refuses symlinks; copies can drift, which `status` shows as `stale`).

**Direction:** `--source` defaults to `shared`; `--target` defaults to every installed tool.

## Quick Reference — where each tool reads skills (paths under `~`)

| Tool | Skills location | What sync does |
|------|-----------------|----------------|
| **shared** (SOURCE) | `~/.agents/skills/<name>/` | holds the real folder |
| Codex | reads `~/.agents/skills/` directly | **nothing** — same folder as shared |
| Claude Code | `~/.claude/skills/<name>/` (follows symlinks, loads each target once) | link |
| Antigravity | `~/.gemini/config/skills/<name>/` | link |
| Kiro | `~/.kiro/skills/<name>/` | link |
| GitHub Copilot CLI | `~/.copilot/skills/<name>/` | link |
| Cursor, Grok CLI | read `~/.claude/skills/` directly | **nothing** once Claude Code has the link |
| VS Code Copilot | reads `~/.claude/skills`, `~/.copilot/skills`, `~/.agents/skills` (Agent Skills GA 1.109+) | **nothing** |
| Claude Chat (claude.ai) | uploaded via UI | package `.zip`, upload manually |
| VS Code (legacy instructions) | `Code/User/prompts/*.instructions.md` or `.github/instructions/` | `vscode-instructions` convert |

**Not handled here:** gstack skills — any skill whose `SKILL.md` resolves into a `gstack` checkout (check with `readlink -f <dir>/SKILL.md`) — are installed per host by gstack's own `./setup`, which builds a different variant for each tool. The sync ignores them (they don't appear in `list` or `status`), and it ignores `.bak-*` and dot folders.

## How to Sync

Use `agent_sync.py skills` (`T` as set in SKILL.md). **Dry-run is the default** — nothing is written until `--apply`. A replaced target folder is moved to **`~/.agents/skill-backups/<timestamp>/<skills dir>/`**, never left beside the skill (a `.bak-*` sibling would load as a duplicate skill). Differing folders are never overwritten without confirmation (`--yes` to force; non-interactive runs refuse).

```bash
# New skill: create ~/.agents/skills/<name>/SKILL.md, then link it into every installed tool
python3 $T skills sync --skill my-skill --apply

# Link into specific tools only (repeat --target)
python3 $T skills sync --skill mermaid --target copilot-cli --target kiro --apply

# Remove a skill from ONE tool (only its link; the shared folder is untouched)
python3 $T skills unlink --skill mermaid --target kiro --apply

# Matrix: ✓ linked · copy = identical duplicate · stale = differs from shared · — missing
python3 $T skills status

# Put a skill that exists only in one tool into shared and link it everywhere
python3 $T skills reconcile --apply

python3 $T skills list                     # skills in shared + every target location
python3 $T skills package --skill mermaid --apply                         # Agent Plugin
python3 $T skills import-plugin ~/agent-plugins/mermaid --apply            # installs into shared, links targets
```

Targets: `shared`, `claude-code`, `codex`, `antigravity`, `kiro`, `copilot-cli`, `cursor`, `grok`, plus `claude-chat` (zip), `vscode` (no-op) and `vscode-instructions` (legacy convert). A tool that reads the source folder itself (`codex` when the source is `shared`) is silently skipped. `cursor`/`grok` print a no-op note when `claude-code` is also a target; targeted alone, they get their own link. `--no-deps` stops dependency skills being pulled in.

## Reconcile

`reconcile` takes the **union** of skills across installed tools. A skill missing from `~/.agents/skills` is **adopted**: its folder moves into shared and a link is left in its place. Every installed tool then gets a link to the shared copy — so reconcile spreads **every** skill to **every** tool. To keep a skill in only some tools, use `sync --target` instead. On a content conflict, `--prefer TOOL` (default `shared`) wins and the losing copy goes to skill-backups.

## Installed-tool detection

`sync` defaults, `status`, and `reconcile` only touch tools that look installed (config dir present or CLI on PATH). Explicit `--target X` is honored with a note. Override in `~/.config/agent-sync/tools.json` (shared with the MCP half): `{ "disabled": ["kiro"], "enabled": [] }` — your list wins over the heuristic.

## Dependencies and update-checking

Syncing a skill also pulls in skills it depends on (transitively; header shows `Deps:`). Detection uses only high-precision signals, never bare prose (names like `review`, `ship` are ordinary words):
1. Frontmatter `dependencies:` / `requires:` (inline or block list) — the surest form.
2. A `REQUIRED SUB-SKILL:` / `REQUIRED BACKGROUND:` marker naming the skill on that line.
3. The exact name in backticks — `` `mermaid` ``.
4. A slash-command reference — `/mermaid`.

A target that already links to the shared copy reports `ok (up to date)` and is untouched.

## Agent Plugins

`package` bundles skills plus the MCP servers they call into an [Agent Plugin 1.0.0](https://agent-plugins.org) dir (`plugin.json`, `skills/<name>/`, `mcp.json`). MCP servers are detected from `mcp__<server>__tool` references or the server name in backticks, matched against `~/.claude.json`. `import-plugin` copies the skills once into shared, links them into targets, and prints the `agent_sync.py mcp sync --from <plugin>/mcp.json` command for its servers. Output defaults to `~/agent-plugins/<name>` (`AGENT_PLUGIN_OUT` or `--out`).

A plugin is meant to be shared, so `package --apply` refuses to write MCP servers whose `env` or `headers` hold plaintext secrets unless you pass `--allow-secrets`. Use `${env:VAR}` references in the source config instead.

**Links:** copies, claude.ai zips and plugins never follow links out of a skill. A link to a file inside the same skill is copied as that file. A link pointing outside it, or any linked folder, is skipped and listed in the output, so a stray link (to `~/.ssh`, say) can't leak into something you share.

## Cross-platform

macOS, Windows, Linux; Python 3.11+, standard library only. On Windows, symlinks need Developer Mode — without it the tool copies instead.

## Common Mistakes

- **Creating the skill in a tool's own folder** (e.g. `~/.claude/skills/x/` as a real dir). Create it in `~/.agents/skills/`, then `sync`. If it already happened, `reconcile` adopts it.
- **Using `--copy` by habit.** Copies drift; links can't. Use it only for a tool that can't follow symlinks.
- **Backups inside a skills dir.** A folder like `review.bak-20260801` or `review.bak` in any tool's skills dir loads as a duplicate skill. The tool never creates these; `agent_sync.py doctor --apply` moves any it finds to `~/.agents/skill-backups/`.
- **Syncing gstack skills.** gstack builds a separate variant per tool; run its `./setup` instead.
- Expecting scripts to work in VS Code Copilot instructions (legacy convert) — they don't carry over.
- Forgetting a tool must reload/restart to pick up a newly added skill.

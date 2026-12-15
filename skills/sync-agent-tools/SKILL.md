---
name: sync-agent-tools
description: Use when Agent Skills (SKILL.md folders) or MCP servers need to be shared, mirrored or checked across AI tools — Claude Code, Claude Desktop, Codex, Antigravity, Kiro, Cursor, VS Code, GitHub Copilot (CLI, JetBrains, Xcode, Eclipse), Grok CLI, or claude.ai. Triggers include "sync my skills", "sync my MCP servers", "make this skill available in Codex/Kiro", "add this MCP server to Cursor too", "why does this MCP work in Claude but not VS Code", a skill or server present in one tool but missing or different in another, duplicate or stale skills, validating a new skill, updating skills installed with npx skills, or bundling a skill for claude.ai.
---

# Sync Agent Tools

One CLI for the two things every AI tool configures differently: **Agent Skills** (one real folder per skill in `~/.agents/skills`, linked into each tool) and **MCP servers** (one canonical form, converted into each tool's file, key and encoding).

**Core rule:** run the script, never hand-edit a tool's skills dir or MCP config. Every decision below (which tools are installed, where each reads from, whether a copy is stale, whether a skill is valid) is made by the script, so the answer is the same every time. Read its output; when you need to parse it, use `--json`.

```bash
T=~/.agents/skills/sync-agent-tools/agent_sync.py
```

## Start here

```bash
python3 $T status            # skills matrix + MCP matrix for every installed tool (read-only)
python3 $T status --json     # same, as data
python3 $T doctor            # backup folders / broken links in skills dirs; exit 1 if any
```

## Commands

| Goal | Command (dry-run until `--apply`) |
|------|-----------------------------------|
| Check a new or edited skill against the Agent Skills spec | `python3 $T skills validate --skill NAME` (exit 1 if invalid) |
| Link a skill from `~/.agents/skills` into every installed tool | `python3 $T skills sync --skill NAME --apply` |
| ... into specific tools only | `python3 $T skills sync --skill NAME --target kiro --target copilot-cli --apply` |
| Remove a skill from one tool (shared copy untouched) | `python3 $T skills unlink --skill NAME --target kiro --apply` |
| Adopt skills found in only one tool, link everything everywhere | `python3 $T skills reconcile --apply` |
| How each skill is kept up to date (npx-skills, git repo, or nothing) | `python3 $T skills sources` |
| Updates for skills installed with `npx skills` | `python3 $T skills check`, then `python3 $T skills update --apply` |
| Bundle a skill for claude.ai upload | `python3 $T skills sync --skill NAME --target claude-chat --apply` |
| Package skills + the MCP servers they call as an Agent Plugin | `python3 $T skills package --skill NAME --apply` |
| Copy MCP servers from one tool into others | `python3 $T mcp sync --source codex --server NAME --target cursor --apply` |
| Which servers other tools have that this one lacks | `python3 $T mcp catalog --into claude-code` |
| Give every tool the union of all MCP servers | `python3 $T mcp reconcile --apply` |
| Clean up what `doctor` found | `python3 $T doctor --apply` |

Always run the dry-run first and read what it would change. Existing skills or servers are never overwritten without a prompt; non-interactive runs refuse unless `--yes`. MCP writes and `skills package` refuse plaintext secrets unless `--allow-secrets`. Copies, zips and plugins never include links that point outside the skill (they are listed as skipped). Restart the target app afterwards: most tools read skills and MCP config only at startup.

## Keeping skills up to date — npx-first

Every skill, including your own, should come from a GitHub repo and be installed with Vercel's `skills` CLI. It records each skill's source in `~/.agents/.skill-lock.json`, so `skills update` refreshes all of them in one go. `skills sources` shows where each skill stands:

- **npx-skills**: installed by the CLI. Update only through `skills check` / `skills update`, which run the CLI version pinned in this skill's `package.json`. Local edits are overwritten on the next update.
- **git-repo**: the folder is, or links into, a git checkout. It changes only when that checkout does. Move it to npx-skills once the repo is pushed.
- **local-only**: a plain folder that nothing updates. Publish it to a GitHub repo (layout `skills/<name>/SKILL.md`), then install it from there.

Moving a skill to npx-skills:

1. Check that the published copy has everything the local folder has (`diff -r`). The install replaces the folder outright, and a dev link with it.
2. Install it with your usual agents, one `-a` per agent: `npx skills add <owner>/<repo> -g -y --skill <name> -a claude-code -a codex ...`. With `-y` alone, the CLI picks only the agent it runs inside.
3. Run `python3 $T skills sync --skill <name> --apply` to link any tool the CLI doesn't cover, such as Antigravity's `~/.gemini/config/skills`.

To change your own skill afterwards, edit it in its repo, push, then `skills update`.

gstack skills are built per host by gstack's own `./setup`; this tool ignores them.

## Details

- Skills — where each tool reads skills, reconcile, dependency detection, Agent Plugins, common mistakes: `references/skills.md`
- MCP servers — per-tool file/key/encoding table, scopes, catalog, secrets guard, format gotchas: `references/mcp.md`

Installed-tool detection is shared by both halves and can be overridden in `~/.config/agent-sync/tools.json`: `{"enabled": [], "disabled": ["kiro"]}`.

# sync-agent-tools

An [Agent Skill](https://agentskills.io) that keeps **Agent Skills** and **MCP servers** in step across AI tools: Claude Code, Claude Desktop, Codex, Antigravity, Kiro, Cursor, VS Code, GitHub Copilot (CLI, JetBrains, Xcode, Eclipse), Grok CLI and claude.ai.

It replaces two earlier local skills, `syncing-agent-skills` and `syncing-mcp-servers`, which are now deprecated (see below).

## Install

Install with the [`skills` CLI](https://github.com/vercel-labs/skills) (Node.js 22.20 or later). It records the source, so `npx skills update` keeps the skill current:

```bash
# every agent you have installed
npx skills add sohampatwardhan/sync-agent-tools -g

# only some agents
npx skills add sohampatwardhan/sync-agent-tools -g -a claude-code -a codex

# later: pull the latest version
npx skills update -g
```

To work on the skill itself, link the skill folder from a clone instead:

```bash
ln -s ~/GitRepos/sync-agent-tools/skills/sync-agent-tools ~/.agents/skills/sync-agent-tools
python3 ~/.agents/skills/sync-agent-tools/agent_sync.py skills sync --skill sync-agent-tools --apply
```

(Running `npx skills add` for this skill later replaces that link with a copy.)

## Use

```bash
T=~/.agents/skills/sync-agent-tools/agent_sync.py
python3 $T status              # skills + MCP matrices for every installed tool
python3 $T skills validate     # Agent Skills spec check, exit 1 if invalid
python3 $T skills sync --skill NAME --apply
python3 $T mcp catalog --into claude-code
python3 $T doctor              # stray backups / broken links in skills dirs
```

Every write is a dry-run until `--apply`. See [`skills/sync-agent-tools/SKILL.md`](skills/sync-agent-tools/SKILL.md) for all commands.

## Layout

```
skills/sync-agent-tools/   the skill (what `npx skills add` installs)
  SKILL.md                 entry point for agents
  references/              skills.md, mcp.md: per-tool details
  agent_sync.py            CLI: skills | mcp | status | doctor
  agent_sync_core.py       shared paths, install detection, prompts
  sync_skills.py           skills half
  sync_mcp.py              MCP half
  package.json             pins the `skills` CLI used by `skills check|update`
tests/                     pytest suite (not shipped with the skill)
scripts/test.sh            runs the suite
```

Python 3.11+, standard library only. Node.js is needed only for `skills check` / `skills update`.

## Determinism

Everything an agent would otherwise decide from prose is a script command with fixed exit codes:
- `skills validate` checks a skill against the spec.
- `doctor` finds leftovers.
- `skills unlink` removes a skill from one tool.
- `status --json` gives the full state as data.

The `skills` CLI runs at the exact version in `package.json`, and Dependabot proposes bumps.

## Tests

```bash
scripts/test.sh
```

## Deprecated predecessors

| Old skill | Replaced by |
|-----------|-------------|
| `syncing-agent-skills` (`sync_skills.py ...`) | `agent_sync.py skills ...` |
| `syncing-mcp-servers` (`sync_mcp.py ...`) | `agent_sync.py mcp ...` |

The command arguments are unchanged. `SKILLS_SYNC_HOME` / `MCP_SYNC_HOME` still work as `AGENT_SYNC_HOME`.

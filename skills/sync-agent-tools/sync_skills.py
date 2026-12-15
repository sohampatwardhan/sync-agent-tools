#!/usr/bin/env python3
"""Sync Agent Skills between AI tools from one shared source.

`SKILL.md` is a shared open standard (agentskills.io): a folder with a SKILL.md plus optional
scripts/references/assets. The single source of truth is the shared folder `~/.agents/skills`
(tool name `shared`); every folder-based tool gets a symlink to the shared copy, so there is
one real folder per skill and nothing can drift. `--copy` makes independent copies instead
(also the automatic fallback where symlinks aren't allowed, e.g. Windows without dev mode).

Folder-based tools (can be source OR target):
    shared (~/.agents/skills, the default source), claude-code, codex, antigravity, kiro,
    copilot-cli, cursor, grok
Target-only (no local skills folder to read from):
    claude-chat  -> packaged as an uploadable .zip bundle
    vscode       -> converted to a .github/instructions/*.instructions.md file

Every path is derived from the user's home directory (~) — no usernames are hardcoded.
Dry-run is the default; nothing is written until --apply. A target folder that gets replaced
is moved to ~/.agents/skill-backups/<timestamp>/ (never left beside the skill, where tools
would load it as a duplicate), and is never overwritten without confirmation (--yes to force;
non-interactive runs refuse rather than clobber). Skills managed by another installer
(gstack) and `.bak-*` / dot folders are ignored.

Dependency-aware: syncing a skill also pulls in the skills it depends on (transitively),
detected via frontmatter `dependencies:`, `REQUIRED SUB-SKILL:` markers, backticked names,
or /slash-command references (--no-deps to disable). Update-aware: a target copy identical
to the source reports "up to date" and is left untouched; only changed skills are rewritten.

Usage:
    agent_sync.py skills list [--source TOOL]
    agent_sync.py skills sync --source TOOL --target TOOL... [--skill NAME]... [--apply] [--yes] [--no-deps]

    # link the mermaid skill from the shared folder into Kiro:
    agent_sync.py skills sync --target kiro --skill mermaid --apply
    # default source is shared (~/.agents/skills), default target is every installed tool.

Home override for testing: env AGENT_SYNC_HOME    Source dir override: --from DIR
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import agent_sync_core as C
import sync_mcp

# Folder-based tools: a skills directory that holds <name>/SKILL.md. Source or target.
# `shared` is the single source of truth; codex reads that same folder natively.
SKILL_DIRS = {
    "shared": lambda: C.HOME / ".agents/skills",
    "claude-code": lambda: C.HOME / ".claude/skills",
    "codex": lambda: C.HOME / ".agents/skills",
    "antigravity": lambda: C.HOME / ".gemini/config/skills",
    "kiro": lambda: C.HOME / ".kiro/skills",
    "copilot-cli": lambda: C.HOME / ".copilot/skills",
    "cursor": lambda: C.HOME / ".cursor/skills",
    "grok": lambda: C.HOME / ".grok/skills",
}

# Tools that read ~/.claude/skills (and other user skill dirs) DIRECTLY, so there
# is nothing to copy — the skills are already visible:
#   - cursor, grok: documented to load ~/.claude/skills
#   - vscode: Agent Skills GA in VS Code 1.109 (enabled by default); the default
#     chat.agentSkillsLocations includes ~/.claude/skills and ~/.copilot/skills
NATIVE_READ_TOOLS = ("cursor", "grok", "vscode")

# Export/convert targets that produce an artifact rather than copying a folder:
#   - claude-chat: a .zip to upload at claude.ai
#   - vscode-instructions: LEGACY .instructions.md conversion for VS Code before
#     Agent Skills GA (or when you specifically want always-on instructions)
TARGET_ONLY = ("claude-chat", "vscode-instructions")
# vscode is not a folder tool but is a valid (no-op) native-read target.
ALL_TARGETS = list(SKILL_DIRS) + ["vscode"] + list(TARGET_ONLY)

DEFAULT_SOURCE = "shared"
_LINK = True  # cleared by --copy: write independent copies instead of symlinks

# Skills whose SKILL.md resolves into one of these checkouts are installed and
# updated by that project's own setup (gstack builds a different variant per
# host), so syncing them would only recreate stale duplicates.
MANAGED_ELSEWHERE = ("gstack",)


def _backup_root() -> Path:
    return C.HOME / ".agents/skill-backups"


def same_dir_as(a: str, b: str) -> bool:
    """True when two tools read the same skills folder (codex and shared do)."""
    return SKILL_DIRS[a]().resolve() == SKILL_DIRS[b]().resolve()


def is_syncable(entry: Path) -> bool:
    """A skill folder this tool should see: has SKILL.md, isn't a backup or dot
    folder, and isn't managed by another installer."""
    name = entry.name
    if name.startswith(".") or ".bak-" in name or not entry.is_dir():
        return False
    skill_md = entry / "SKILL.md"
    if not skill_md.is_file():
        return False
    return not any(part in MANAGED_ELSEWHERE for part in skill_md.resolve().parts)


def _bundle_out() -> Path:
    return Path(os.environ.get("SKILLS_BUNDLE_OUT", str(C.HOME / "claude-skill-bundles")))


def _instructions_out() -> Path:
    return Path(os.environ.get("SKILLS_INSTRUCTIONS_OUT", str(C.HOME / "copilot-instructions-export")))


# --------------------------------------------------------------------------- #
# Source discovery + frontmatter
# --------------------------------------------------------------------------- #
def source_dir(tool: str, override: str | None) -> Path:
    root = Path(override) if override else SKILL_DIRS[tool]()
    if not root.is_dir():
        C.die(f"Source skills dir for '{tool}' not found: {root}")
    return root


def discover(root: Path) -> dict[str, Path]:
    out = {c.name: c for c in sorted(root.iterdir()) if is_syncable(c)}
    if not out:
        C.die(f"No skills (subdirs with SKILL.md) found under {root}.")
    return out


# --------------------------------------------------------------------------- #
# Dependency detection — a skill "depends on" another skill in the same source
# when it declares or references it. Dependencies are pulled along so a synced
# skill's cross-referenced skills land in the target too.
#
# To avoid false positives (many skill names — "review", "guard", "ship",
# "browse" — are also ordinary words), detection uses ONLY high-precision,
# case-sensitive signals, never a bare prose mention:
#   1. frontmatter `dependencies:` / `requires:` (inline list, authoritative)
#   2. a `REQUIRED SUB-SKILL:` / `REQUIRED BACKGROUND:` marker (superpowers
#      convention for a hard dependency) naming the skill on that same line
#   3. the exact skill name in backticks: `code-documenting`
#   4. a slash-command reference: /code-documenting
# --------------------------------------------------------------------------- #
_CUE = re.compile(r"REQUIRED\s+SUB-SKILLS?\b|REQUIRED\s+BACKGROUND\b", re.IGNORECASE)


def _parse_dep_list(val) -> list[str]:
    if not val:
        return []
    if isinstance(val, list):  # YAML block sequence, already parsed
        return [str(t).strip() for t in val if str(t).strip()]
    return [t for t in re.split(r"[\s,\[\]'\"]+", val.strip()) if t]


def _token_in(hay: str, tok: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(tok)}(?![\w-])", hay) is not None


def direct_deps(name: str, skills: dict[str, Path]) -> list[str]:
    fm, body = split_frontmatter((skills[name] / "SKILL.md").read_text(errors="ignore"))
    others = [o for o in skills if o != name]
    deps: set[str] = set()

    # 1. explicit frontmatter declaration
    for d in _parse_dep_list(fm.get("dependencies") or fm.get("requires") or ""):
        if d in skills and d != name:
            deps.add(d)

    # 2. REQUIRED SUB-SKILL / BACKGROUND markers — scan the rest of the marker's line
    for m in _CUE.finditer(body):
        eol = body.find("\n", m.end())
        clause = body[m.end(): eol if eol != -1 else len(body)]
        deps.update(o for o in others if _token_in(clause, o))

    # 3. backticked exact name  and  4. /slash-command reference
    for o in others:
        if re.search(rf"`{re.escape(o)}`", body) or re.search(rf"(?<![\w-])/{re.escape(o)}(?![\w-])", body):
            deps.add(o)

    return sorted(deps)


def expand_with_deps(wanted: list[str], skills: dict[str, Path]) -> tuple[list[str], dict[str, str]]:
    """Return (wanted + all transitive deps, {dep: first-skill-that-required-it})."""
    resolved, origin, queue = list(wanted), {}, list(wanted)
    while queue:
        cur = queue.pop(0)
        for dep in direct_deps(cur, skills):
            if dep not in resolved:
                resolved.append(dep)
                origin[dep] = cur
                queue.append(dep)
    return resolved, origin


# --------------------------------------------------------------------------- #
# Content comparison — is a target copy identical to the source (up to date)?
# --------------------------------------------------------------------------- #
def _rel_files(root: Path) -> dict[Path, Path]:
    return {p.relative_to(root): p for p in root.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts}


def dirs_equal(a: Path, b: Path) -> bool:
    fa, fb = _rel_files(a), _rel_files(b)
    if set(fa) != set(fb):
        return False
    return all(fa[rel].read_bytes() == fb[rel].read_bytes() for rel in fa)


def split_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    fm_lines = text[3:end].strip("\n").splitlines()
    body = text[end + 4:].lstrip("\n")
    fm, i = {}, 0
    while i < len(fm_lines):
        line = fm_lines[i]
        if ":" in line and not line.startswith((" ", "\t")):
            key, _, val = line.partition(":")
            key, val = key.strip(), val.strip()
            if val in (">", "|", ">-", "|-", ">+", "|+"):
                collected, i = [], i + 1
                while i < len(fm_lines) and (fm_lines[i].startswith((" ", "\t")) or fm_lines[i] == ""):
                    collected.append(fm_lines[i].strip())
                    i += 1
                fm[key] = " ".join(c for c in collected if c).strip()
                continue
            if val == "":
                # A YAML block sequence: following indented "- item" lines become a list.
                seq, j = [], i + 1
                while j < len(fm_lines) and fm_lines[j].startswith((" ", "\t")):
                    stripped = fm_lines[j].strip()
                    if stripped.startswith("- "):
                        seq.append(stripped[2:].strip().strip("'\""))
                    elif stripped:
                        break
                    j += 1
                if seq:
                    fm[key], i = seq, j
                    continue
            fm[key] = val.strip("'\"")
        i += 1
    return fm, body


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #
def backup_path(path: Path, skills_dir: bool = False) -> Path | None:
    """Move `path` aside before it is replaced. A skill folder goes under
    ~/.agents/skill-backups/<timestamp>/<its skills dir>/ — a `.bak-*` sibling
    inside a skills dir would be loaded by every tool as a duplicate skill."""
    if not (path.exists() or path.is_symlink()):
        return None
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    if skills_dir:
        try:
            label = str(path.parent.relative_to(C.HOME)).replace(os.sep, "_")
        except ValueError:
            label = path.parent.name
        dest = _backup_root() / stamp / label / path.name
        dest.parent.mkdir(parents=True, exist_ok=True)
    else:
        dest = path.with_name(path.name + f".bak-{stamp}")
    shutil.move(str(path), str(dest))
    return dest


def skill_files(skill_dir: Path) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Files that may leave a skill folder, as sorted (relative path, real file) pairs,
    plus notes on what was skipped.

    Every copy and export goes through this so nothing outside the skill can leak
    out: the walk never follows links; a link to a file is kept only when it
    resolves inside the same skill; linked folders are not followed. A link to
    ~/.ssh placed in a skill therefore never ends up in a zip, plugin or copy.
    """
    root = skill_dir.resolve()
    files: list[tuple[Path, Path]] = []
    skipped: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):  # followlinks=False
        d = Path(dirpath)
        for name in sorted(dirnames):
            if (d / name).is_symlink():
                skipped.append(f"{(d / name).relative_to(root)}/ (linked folder, not followed)")
        dirnames[:] = sorted(n for n in dirnames if n != "__pycache__" and not (d / n).is_symlink())
        for name in sorted(filenames):
            f = d / name
            rel = f.relative_to(root)
            if f.is_symlink():
                target = f.resolve()
                if not (target.is_relative_to(root) and target.is_file()):
                    skipped.append(f"{rel} (link points outside the skill)")
                    continue
                files.append((rel, target))
            else:
                files.append((rel, f))
    return files, skipped


def copy_skill(skill_dir: Path, dest: Path) -> list[str]:
    """Copy a skill's files (per skill_files) into a new folder `dest`; return skip notes."""
    files, skipped = skill_files(skill_dir)
    for rel, src in files:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest / rel)
    dest.mkdir(parents=True, exist_ok=True)
    return skipped


def _place(skill_dir: Path, dest: Path) -> str:
    """Put the skill at `dest`: a relative symlink to the shared entry, or a
    copy with --copy (or where the OS refuses symlinks)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if _LINK:
        try:
            dest.symlink_to(os.path.relpath(skill_dir, dest.parent), target_is_directory=True)
            return "linked"
        except OSError:
            pass  # e.g. Windows without developer mode — fall back to a copy
    skipped = copy_skill(skill_dir, dest)
    return "copied" + (f" (skipped: {'; '.join(skipped)})" if skipped else "")


def copy_native(tool: str, name: str, skill_dir: Path, apply: bool) -> list[str]:
    dest = SKILL_DIRS[tool]() / name
    exists = dest.exists() or dest.is_symlink()
    if exists and dest.resolve() == skill_dir.resolve():
        return [f"  ok     {name} (up to date)"]
    same = exists and dirs_equal(skill_dir, dest)
    if same and not _LINK:
        return [f"  ok     {name} (up to date)"]
    if exists and not same and apply and not C.allow_overwrite(name, tool):
        return [f"  skip   {name} (exists, differs, not overwritten)"]
    if not exists:
        label, note = ("link" if _LINK else "add"), ""
    elif same:
        label, note = "link", "  (replaces identical copy)"
    else:
        label, note = "update", "  (source changed)"
    lines = [f"  {label:<6} {name} -> {dest}{note}"]
    if apply:
        b = backup_path(dest, skills_dir=True)
        how = _place(skill_dir, dest)
        lines.append(f"  {how} {name}/" + (f" (backup: {b})" if b else ""))
    return lines


def write_claude_chat(name: str, skill_dir: Path, apply: bool) -> list[str]:
    zip_path = _bundle_out() / f"{name}.zip"
    lines = [f"  bundle {name} -> {zip_path}  (upload via claude.ai Settings > Capabilities > Skills)"]
    files, skipped = skill_files(skill_dir)
    lines += [f"    skip  {s}" for s in skipped]
    if apply:
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for rel, src in files:
                zf.write(src, arcname=str(Path(name) / rel))
        lines.append(f"  wrote {zip_path}")
    return lines


def _vscode_user_prompts_dir() -> Path:
    """VS Code's user-profile folder for prompt/instructions files (auto-scanned
    at user scope), resolved per-OS from the VS Code User data dir."""
    return C.appdata("Code/User/prompts")


def write_vscode_instructions(name: str, skill_dir: Path, apply: bool, scope: str) -> list[str]:
    """LEGACY: convert a SKILL.md to a VS Code `.instructions.md` file.

    Prefer native Agent Skills (VS Code 1.109+ reads ~/.claude/skills directly).
    Use this only for older VS Code, or when you want always-on `applyTo`
    instructions instead of on-demand skills.

    `scope="user"` writes to the VS Code user-profile prompts folder (auto-loaded
    for all workspaces); `scope="project"` writes to a staging export dir to drop
    into a repo's `.github/instructions/`. The conversion is lossy: only SKILL.md
    text becomes the instruction; scripts/references/assets do not carry over.
    """
    fm, body = split_frontmatter((skill_dir / "SKILL.md").read_text())
    desc = fm.get("description", "")
    if isinstance(desc, list):
        desc = " ".join(desc)
    desc = desc.replace("'", "’")
    user = scope == "user"
    dest = (_vscode_user_prompts_dir() if user else _instructions_out()) / f"{name}.instructions.md"
    content = f"---\ndescription: '{desc}'\napplyTo: '**'\n---\n\n{body}"
    if dest.exists() and dest.read_text(errors="ignore") == content:
        return [f"  ok     {name} (up to date)"]
    action = "update" if dest.exists() else "add"
    where = "VS Code user profile — auto-loaded" if user else "staging; drop into .github/instructions/"
    lines = [f"  {action:<6} {name} -> {dest}  ({where})"]
    if extra := [p.name for p in skill_dir.iterdir() if p.name not in ("SKILL.md", "__pycache__")]:
        lines.append(f"    note: supporting files not portable to instructions: {', '.join(extra)}")
    if apply:
        dest.parent.mkdir(parents=True, exist_ok=True)
        backup_path(dest)
        dest.write_text(content)
        lines.append(f"  wrote {dest}")
        if user:
            lines.append("    ensure this dir is scanned: chat.instructionsFilesLocations "
                         f'{{ "{dest.parent}": true }}  (user prompts dir is on by default)')
    return lines


# --------------------------------------------------------------------------- #
# Cross-tool inventory (for status + reconcile)
# --------------------------------------------------------------------------- #
# cursor & grok read ~/.claude/skills directly, so their own dirs are usually
# empty and writing to them is redundant — they mirror claude-code.
MIRROR_TOOLS = ("cursor", "grok")
# codex reads the shared folder itself, so it is never a separate write target.
RECONCILE_TOOLS = [t for t in SKILL_DIRS if t not in MIRROR_TOOLS and t != "codex"]


def read_tool_skills(tool: str) -> dict[str, Path]:
    root = SKILL_DIRS[tool]()
    if not root.is_dir():
        return {}
    return {c.name: c for c in sorted(root.iterdir()) if is_syncable(c)}


def _tools_in_use() -> list[str]:
    return [t for t in RECONCILE_TOOLS if t in ("shared", "claude-code") or C.installed(t)]


# --------------------------------------------------------------------------- #
# Skills installed by Vercel's `skills` CLI (`npx skills add ...`). That CLI
# records them in ~/.agents/.skill-lock.json and owns their updates
# (`npx skills update` deletes and rewrites the folder), so they are reported
# as managed by it and updated through it, never edited in place.
# --------------------------------------------------------------------------- #
def npx_lock() -> dict[str, dict]:
    """Lock entries of skills the `skills` CLI installed globally ({} if none)."""
    try:
        data = json.loads((C.HOME / ".agents/.skill-lock.json").read_text())
    except Exception:
        return {}
    return dict(data.get("skills") or {})


def managed_by(name: str, lock: dict[str, dict]) -> str:
    """Who installs and updates a skill: "npx-skills" (with its source) or "local"."""
    entry = lock.get(name)
    return f"npx-skills:{entry.get('source', '?')}" if entry else "local"


def _git(path: Path, *argv: str) -> str | None:
    """Output of `git -C path argv...`, or None if git fails or is missing."""
    try:
        r = subprocess.run(["git", "-C", str(path), *argv], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def redact_remote(url: str | None) -> str | None:
    """A git remote URL without any credentials in it.

    https://user:token@host/owner/repo -> https://host/owner/repo. SSH forms such
    as git@github.com:owner/repo carry no secret and are returned unchanged.
    """
    if not url or "://" not in url:
        return url
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    host = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def skill_source(entry: Path, lock: dict[str, dict]) -> dict:
    """Where one skill in the shared folder comes from, and so how it gets updated.

    kind is one of:
      npx-skills  installed by the `skills` CLI; `skills update` keeps it current
      git-repo    the folder (or a link) lives in a git checkout; updated by git
      local-only  a plain folder with no recorded source; nothing updates it
    """
    name = entry.name
    if name in lock:
        e = lock[name]
        return {"skill": name, "kind": "npx-skills", "source": e.get("source"),
                "commit": (e.get("commit") or "")[:7] or None, "update": "skills update"}
    real = entry.resolve()
    top = _git(real, "rev-parse", "--show-toplevel")
    if top:
        remote = redact_remote(_git(Path(top), "remote", "get-url", "origin"))
        unpushed = _git(Path(top), "rev-list", "--count", "@{u}..HEAD")
        return {"skill": name, "kind": "git-repo", "source": remote, "repo": top,
                "path_in_repo": os.path.relpath(real, top),
                "dirty": bool(_git(Path(top), "status", "--porcelain")),
                "unpushed": int(unpushed) if unpushed and unpushed.isdigit() else None,
                "update": "git pull in the repo" if remote else "none (repo has no remote)"}
    return {"skill": name, "kind": "local-only", "source": None, "update": "none"}


def sources_data() -> list[dict]:
    lock = npx_lock()
    return [skill_source(e, lock) for e in read_tool_skills("shared").values()]


def cmd_sources(args) -> None:
    """How each shared skill is kept up to date (read-only)."""
    rows = sources_data()
    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return
    w = max([len(r["skill"]) for r in rows] + [5])
    for kind in ("npx-skills", "git-repo", "local-only"):
        group = [r for r in rows if r["kind"] == kind]
        if not group:
            continue
        print(f"\n{kind} ({len(group)}):")
        for r in group:
            extra = ""
            if kind == "npx-skills":
                extra = f"{r['source']}@{r['commit']}"
            elif kind == "git-repo":
                flags = [f for f, on in (("dirty", r["dirty"]), (f"{r['unpushed']} unpushed", r["unpushed"])) if on]
                extra = f"{r['source'] or '(no remote)'}  {r['path_in_repo']}" + (f"  [{', '.join(flags)}]" if flags else "")
            print(f"  {r['skill']:<{w}}  {extra}")
    counts = {k: sum(r["kind"] == k for r in rows) for k in ("npx-skills", "git-repo", "local-only")}
    print(f"\n{counts['npx-skills']} kept current by `skills update`, {counts['git-repo']} by git, "
          f"{counts['local-only']} by nothing. Publish a local skill to GitHub and install it with "
          f"`npx skills add <owner>/<repo> -g` to move it to npx-skills.")


def status_data() -> dict:
    """Skill x tool presence matrix, as plain data (sorted, so output is stable).

    Each cell is one of: "linked" (resolves to the shared copy), "copy"
    (identical independent copy), "stale" (differs from shared), "missing".
    """
    tools = _tools_in_use()
    inv = {t: read_tool_skills(t) for t in tools}
    names = sorted({n for m in inv.values() for n in m})
    ref = inv["shared"]
    lock = npx_lock()
    rows, totals = [], {"linked": 0, "copy": 0, "stale": 0, "missing": 0}
    for name in names:
        cells = {}
        for t in tools:
            d = inv[t].get(name)
            if d is None:
                state = "missing"
            elif t == "shared" or name not in ref or d.resolve() == ref[name].resolve():
                state = "linked"
            elif dirs_equal(ref[name], d):
                state = "copy"
            else:
                state = "stale"
            cells[t] = state
            totals[state] += 1
        rows.append({"skill": name, "managed_by": managed_by(name, lock), "tools": cells})
    return {"tools": tools, "skills": rows, "totals": totals}


_CELL = {"linked": "✓", "copy": "copy", "stale": "stale", "missing": "—"}


def cmd_status(args) -> None:
    """Print a skill x tool presence matrix across installed tools (read-only)."""
    data = status_data()
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, sort_keys=True))
        return
    if not data["skills"]:
        C.die("No skills found in any folder-based tool.")
    tools = data["tools"]
    w = max([len(r["skill"]) for r in data["skills"]] + [5])
    print("Skill sync status:\n")
    print(f"{'skill':<{w}}  " + "  ".join(f"{t[:10]:>10}" for t in tools) + "  managed by")
    for r in data["skills"]:
        cells = "  ".join(f"{_CELL[r['tools'][t]]:>10}" for t in tools)
        print(f"{r['skill']:<{w}}  {cells}  {r['managed_by']}")
    tot = data["totals"]
    print("\n✓ linked to the shared copy · copy = identical duplicate · stale = differs from shared · — missing")
    print(f"{tot['missing']} missing, {tot['copy']} duplicate, {tot['stale']} stale cell(s) across {len(tools)} tools. "
          f"`reconcile` turns them all into links. ({', '.join(MIRROR_TOOLS)} read ~/.claude/skills; "
          f"codex reads ~/.agents/skills.)")


# --------------------------------------------------------------------------- #
# validate — check SKILL.md frontmatter against the Agent Skills spec
# (agentskills.io/specification) before a skill is synced anywhere.
# --------------------------------------------------------------------------- #
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def validate_skill(entry: Path) -> list[str]:
    """Spec problems with one skill folder (empty list = valid)."""
    skill_md = entry / "SKILL.md"
    if not skill_md.is_file():
        return ["no SKILL.md"]
    text = skill_md.read_text(errors="ignore")
    if not text.startswith("---"):
        return ["SKILL.md has no YAML frontmatter"]
    fm, _ = split_frontmatter(text)
    problems = []
    name = fm.get("name")
    if not isinstance(name, str) or not name:
        problems.append("frontmatter `name` is missing")
    else:
        if len(name) > 64:
            problems.append(f"`name` is {len(name)} characters (max 64)")
        if not _NAME_RE.match(name):
            problems.append(f"`name` {name!r} must be lowercase a-z, 0-9 and single hyphens, "
                            "not starting or ending with a hyphen")
        if name != entry.name:
            problems.append(f"`name` {name!r} does not match its folder {entry.name!r}")
    desc = fm.get("description")
    if isinstance(desc, list):
        desc = " ".join(desc)
    if not isinstance(desc, str) or not desc.strip():
        problems.append("frontmatter `description` is missing or empty")
    elif len(desc) > 1024:
        problems.append(f"`description` is {len(desc)} characters (max 1024)")
    compat = fm.get("compatibility")
    if isinstance(compat, str) and len(compat) > 500:
        problems.append(f"`compatibility` is {len(compat)} characters (max 500)")
    return problems


def cmd_validate(args) -> None:
    """Validate skills in a source (default shared). Exit 1 if any is invalid."""
    src = args.source or DEFAULT_SOURCE
    root = source_dir(src, args.__dict__.get("from"))
    entries = {c.name: c for c in sorted(root.iterdir())
               if c.is_dir() and not c.name.startswith(".") and ".bak-" not in c.name}
    if args.skill:
        if unknown := [n for n in args.skill if n not in entries]:
            C.die(f"Unknown skill(s) in {root}: {', '.join(unknown)}")
        entries = {n: entries[n] for n in args.skill}
    results = {n: validate_skill(d) for n, d in entries.items()
               if (d / "SKILL.md").is_file() or args.skill}
    bad = {n: p for n, p in results.items() if p}
    if args.json:
        print(json.dumps({"checked": len(results), "invalid": bad}, indent=2, sort_keys=True))
    else:
        for n, probs in bad.items():
            print(f"✗ {n}")
            for pr in probs:
                print(f"    {pr}")
        print(f"{len(results) - len(bad)}/{len(results)} skill(s) valid in {root}.")
    if bad:
        sys.exit(1)


# --------------------------------------------------------------------------- #
# unlink — take a skill out of ONE tool without touching the shared copy.
# Only removes a symlink; a real folder is moved to skill-backups instead.
# --------------------------------------------------------------------------- #
def cmd_unlink(args) -> None:
    C.ASSUME_YES = args.yes
    if not args.target:
        C.die("unlink needs at least one --target (it never removes from every tool by default).")
    if bad := [t for t in args.target if t not in SKILL_DIRS or same_dir_as(t, "shared")]:
        C.die(f"Cannot unlink from {', '.join(bad)}: not a separate skills folder "
              f"(codex and shared are ~/.agents/skills itself).")
    mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to write)"
    print(f"== Skills unlink [{mode}] ==")
    for t in args.target:
        for name in args.skill:
            dest = SKILL_DIRS[t]() / name
            if not (dest.exists() or dest.is_symlink()):
                print(f"  {t:<12}absent {name}")
            elif dest.is_symlink():
                print(f"  {t:<12}unlink {name} -> {os.readlink(dest)}")
                if args.apply:
                    dest.unlink()
            elif args.apply and not C.allow_overwrite(name, f"{t} (a real folder, not a link)"):
                print(f"  {t:<12}skip   {name} (real folder kept)")
            else:
                print(f"  {t:<12}remove {name} (real folder; moved to {_backup_root()})")
                if args.apply:
                    backup_path(dest, skills_dir=True)
    if not args.apply:
        print("Nothing was written. Re-run with --apply to commit.")


# --------------------------------------------------------------------------- #
# doctor — find problems no sync command should leave behind: backup folders
# inside a skills dir (every tool loads them as duplicate skills) and links
# that point nowhere. --apply moves backups out and removes broken links.
# --------------------------------------------------------------------------- #
_BACKUP_NAME = re.compile(r"\.bak(-|$)|\.orig$|~$")


def doctor_findings() -> list[dict]:
    seen: set[Path] = set()
    found = []
    for tool, dirfn in SKILL_DIRS.items():
        root = dirfn()
        if not root.is_dir() or root.resolve() in seen:
            continue
        seen.add(root.resolve())
        for e in sorted(root.iterdir()):
            if e.is_symlink() and not e.exists():
                found.append({"tool": tool, "path": str(e), "problem": "broken-link",
                              "fix": "remove the link"})
            elif e.is_dir() and _BACKUP_NAME.search(e.name):
                found.append({"tool": tool, "path": str(e), "problem": "backup-in-skills-dir",
                              "fix": f"move to {_backup_root()}"})
    return found


def cmd_doctor_skills(args) -> list[dict]:
    """Return findings; with apply, fix them. Printing is left to the caller."""
    found = doctor_findings()
    if args.apply:
        for f in found:
            p = Path(f["path"])
            if f["problem"] == "broken-link":
                p.unlink()
            else:
                backup_path(p, skills_dir=True)
            f["fixed"] = True
    return found


# --------------------------------------------------------------------------- #
# check / update — delegate to Vercel's `skills` CLI for the skills it installed.
# The CLI version is pinned in this skill's package.json, so every machine runs
# the same release (and GitHub / Dependabot can see and bump the dependency).
# --------------------------------------------------------------------------- #
def skills_cli_version() -> str:
    """The `skills` version pinned in package.json next to this file."""
    pkg = json.loads((Path(__file__).resolve().parent / "package.json").read_text())
    return pkg["dependencies"]["skills"]


def skills_cli_cmd(*argv: str) -> list[str]:
    return ["npx", "--yes", f"skills@{skills_cli_version()}", *argv]


def cmd_npx(args) -> None:
    """Run `skills check` or `skills update` for global skills; pass its exit code on."""
    if args.cmd == "check":
        cmd = skills_cli_cmd("check")
    else:
        cmd = skills_cli_cmd("update", "-g", "-y", *(args.skill or []))
    print("$ " + " ".join(cmd), flush=True)
    if not args.apply and args.cmd == "update":
        print("DRY-RUN: pass --apply to run it. `check` first shows what would change.")
        return
    if shutil.which("npx") is None:
        C.die("npx not found on PATH; install Node.js to use the skills CLI.")
    sys.exit(subprocess.run(cmd).returncode)


def _adopt(name: str, src_dir: Path, apply: bool) -> tuple[Path, str]:
    """Move a skill found only in one tool into the shared folder, leaving a
    link behind, so the shared folder holds the one real copy."""
    dest = SKILL_DIRS["shared"]() / name
    if not apply:
        return src_dir, f"    {'shared':<12}adopt  {name} <- {src_dir}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src_dir.is_symlink():  # already a link (e.g. into a repo): share that target
        dest.symlink_to(src_dir.resolve(), target_is_directory=True)
    else:
        shutil.move(str(src_dir), str(dest))
        src_dir.symlink_to(os.path.relpath(dest, src_dir.parent), target_is_directory=True)
    return dest, f"    {'shared':<12}adopted {name} <- {src_dir}"


def cmd_reconcile(args) -> None:
    """Bring every installed tool onto the shared folder: union all skills,
    move any skill missing from ~/.agents/skills into it, then link every tool
    to that one copy. On a content conflict, `--prefer` wins."""
    global _LINK
    C.ASSUME_YES = args.yes
    _LINK = not getattr(args, "copy", False)
    prefer = args.prefer or DEFAULT_SOURCE
    if prefer not in SKILL_DIRS:
        C.die(f"--prefer must be a folder-based tool: {', '.join(SKILL_DIRS)}")

    tools = _tools_in_use()
    inv = {t: read_tool_skills(t) for t in tools}
    names = sorted({n for m in inv.values() for n in m})
    if not names:
        C.die("No skills found to reconcile.")
    order = [prefer] + [t for t in tools if t != prefer]

    mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to write)"
    print(f"== Skills reconcile [{mode}] ==\nUnion across: {', '.join(tools)}\n"
          f"Authoritative on conflict: {prefer}\n")
    for name in names:
        src_tool = next(t for t in order if name in inv[t])
        src_dir = inv[src_tool][name]
        holders = [t for t in tools if name in inv[t]]
        conflicts = [t for t in holders if t != src_tool and not dirs_equal(src_dir, inv[t][name])]
        tag = f" [conflict; {src_tool} wins over {', '.join(conflicts)}]" if conflicts else ""
        print(f"• {name}  (source: {src_tool}){tag}")
        if _LINK and src_tool != "shared" and name not in inv["shared"]:
            src_dir, line = _adopt(name, src_dir, args.apply)
            print(line)
            src_tool = "shared"
        for t in tools:
            if t == src_tool:
                continue
            for ln in copy_native(t, name, src_dir, args.apply):
                print(f"    {t:<12}{ln.strip()}")
    if not args.apply:
        print("\nNothing was written. Re-run with --apply to commit.")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_list(args) -> None:
    """List a source tool's skills with each one's detected dependencies."""
    src = args.source or DEFAULT_SOURCE
    if src not in SKILL_DIRS:
        C.die(f"Source must be a folder-based tool: {', '.join(SKILL_DIRS)}")
    root = source_dir(src, args.__dict__.get("from"))
    skills = discover(root)
    print(f"Source [{src}]: {len(skills)} skill(s) in {root}\n")
    for name, d in skills.items():
        fm, _ = split_frontmatter((d / "SKILL.md").read_text())
        print(f"  • {name} — {fm.get('description', '(no description)')[:84]}")
        if deps := direct_deps(name, skills):
            print(f"      ↳ depends on: {', '.join(deps)}")
    print("\nTargets:")
    for tool, dirfn in SKILL_DIRS.items():
        p = dirfn()
        native = "  [also read natively by VS Code]" if tool in ("shared", "claude-code", "copilot-cli") else ""
        if tool == "codex":
            native = "  [same folder as shared — Codex reads it directly]"
        print(f"  {tool:<18} folder  {'(exists) ' if p.exists() else '(absent) '}{p}{native}")
    print(f"  {'vscode':<18} native  reads ~/.claude, ~/.copilot, ~/.agents skills directly (Agent Skills GA 1.109+)")
    print(f"  {'claude-chat':<18} bundle  {_bundle_out()}  (.zip for manual upload)")
    print(f"  {'vscode-instructions':<18} convert {_instructions_out()}  (.instructions.md; legacy, --scope user|project)")


def cmd_sync(args) -> None:
    """Link (or with --copy, copy) selected skills from a source into target tools.

    Referenced dependency skills are auto-included (unless --no-deps), and
    targets default to INSTALLED apps only plus the always-available export
    formats (claude-chat, vscode). A tool that reads the source folder itself
    (codex, for shared) is never a target.
    """
    global _LINK
    C.ASSUME_YES = args.yes
    _LINK = not args.copy

    src = args.source or DEFAULT_SOURCE
    if src not in SKILL_DIRS:
        C.die(f"Source must be a folder-based tool: {', '.join(SKILL_DIRS)}")
    skills = discover(source_dir(src, args.__dict__.get("from")))

    wanted = args.skill or list(skills.keys())
    if unknown := [n for n in wanted if n not in skills]:
        C.die(f"Unknown skill(s) in source '{src}': {', '.join(unknown)}. Run `list --source {src}`.")

    dep_note = ""
    if not args.no_deps:
        requested = list(wanted)
        wanted, origin = expand_with_deps(wanted, skills)
        if added := [d for d in wanted if d not in requested]:
            dep_note = "Deps:    " + ", ".join(f"{d} (required by {origin[d]})" for d in added) + "\n"
    else:
        dep_note = "Deps:    dependency resolution disabled (--no-deps)\n"

    if args.target:
        if unknown_t := [t for t in args.target if t not in ALL_TARGETS]:
            C.die(f"Unknown target(s): {', '.join(unknown_t)}. Valid: {', '.join(ALL_TARGETS)}")
        targets = [t for t in args.target if not (t in SKILL_DIRS and same_dir_as(t, src))]
        for t in targets:  # honor explicit targets even if not detected, but say so
            if t in SKILL_DIRS and t not in MIRROR_TOOLS and not C.installed(t):
                print(f"note: target '{t}' is not detected as installed — writing anyway (you asked for it).")
    else:  # default: installed apps + native VS Code + the always-available zip
        # (vscode-instructions is legacy/opt-in, so it's excluded from defaults)
        default_pool = list(SKILL_DIRS) + ["vscode", "claude-chat"]
        targets = [t for t in default_pool
                   if not (t in SKILL_DIRS and same_dir_as(t, src))
                   and (t == "claude-chat" or C.installed(t))]

    scope = getattr(args, "scope", None) or "project"
    mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to write)"
    print(f"== Skills sync [{mode}] ==\nSource:  {src}\nSkills:  {', '.join(wanted)}\n{dep_note}Targets: {', '.join(targets)}\n")

    for tool in targets:
        print(f"[{tool}]")
        # VS Code reads the shared user skill dirs directly (Agent Skills GA, 1.109+):
        # a skill is visible there as soon as it lands in any of ~/.claude, ~/.copilot,
        # or ~/.agents skills — no separate copy.
        if tool == "vscode":
            print(f"  VS Code reads ~/.claude/skills, ~/.copilot/skills, ~/.agents/skills directly "
                  f"(Agent Skills GA in 1.109+, on by default) —")
            print(f"  {len(wanted)} skill(s) available there once synced to any of those. No separate copy.\n")
            continue
        # Cursor & Grok read ~/.claude/skills directly, so they need nothing of their own
        # once the skill is in (or linked into) ~/.claude/skills.
        if tool in MIRROR_TOOLS and (src == "claude-code" or "claude-code" in targets):
            print(f"  {tool} reads ~/.claude/skills directly — {len(wanted)} skill(s) available there. No action.\n")
            continue
        for name in wanted:
            skill_dir = skills[name]
            if tool in SKILL_DIRS:
                lines = copy_native(tool, name, skill_dir, args.apply)
            elif tool == "claude-chat":
                lines = write_claude_chat(name, skill_dir, args.apply)
            elif tool == "vscode-instructions":
                lines = write_vscode_instructions(name, skill_dir, args.apply, scope)
            print("\n".join(lines))
        print()

    if not args.apply:
        print("Nothing was written. Re-run with --apply to commit these changes.")


# --------------------------------------------------------------------------- #
# Agent Plugin packaging (agent-plugins.org 1.0.0)
#
# An Agent Plugin bundles skills AND the MCP servers they call into one portable
# directory, so a skill like `mermaid` (which drives the mermaid MCP) travels
# with its server as a single unit:
#     <plugin>/plugin.json          { $schema, name }
#     <plugin>/skills/<name>/...     each packaged skill's folder, verbatim
#     <plugin>/mcp.json             { mcpServers: {...} }  servers the skills use
# --------------------------------------------------------------------------- #
PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"


def _plugin_out() -> Path:
    return Path(os.environ.get("AGENT_PLUGIN_OUT", str(C.HOME / "agent-plugins")))


def _claude_mcp_servers() -> dict[str, dict]:
    """Raw MCP server entries from Claude Code's ~/.claude.json (name -> config).

    Read here directly, rather than via the MCP-sync tool, to keep this script
    self-contained; ~/.claude.json is the canonical user-scope MCP source.
    Returns an empty dict if the file is missing or unparseable.
    """
    try:
        data = json.loads((C.HOME / ".claude.json").read_text())
    except Exception:
        return {}
    return dict(data.get("mcpServers") or {})


def skill_mcp_deps(skill_dir: Path, known: set[str]) -> list[str]:
    """MCP server names a skill calls, restricted to servers that actually exist.

    Detected from two high-precision signals in the skill's SKILL.md: a
    `mcp__<server>__tool` tool reference, or the exact server name in backticks
    (e.g. the mermaid skill's "`mermaid` MCP entry"). Only names present in
    `known` (the resolvable MCP servers) are returned, so prose coincidences and
    servers we can't bundle are dropped.
    """
    text = (skill_dir / "SKILL.md").read_text(errors="ignore")
    found = set(re.findall(r"mcp__([A-Za-z0-9_-]+?)__", text))
    for name in known:
        if re.search(rf"`{re.escape(name)}`", text):
            found.add(name)
    return sorted(found & known)


def cmd_package(args) -> None:
    """Bundle one or more skills (+ the MCP servers they call) into a plugin dir."""
    skills = discover(source_dir(DEFAULT_SOURCE, None))
    if not args.skill:
        C.die("package requires at least one --skill (e.g. --skill mermaid).")
    if unknown := [n for n in args.skill if n not in skills]:
        C.die(f"Unknown skill(s): {', '.join(unknown)}. Run `list`.")

    wanted = list(args.skill)
    if not args.no_deps:
        wanted, _ = expand_with_deps(wanted, skills)
    name = args.name or (args.skill[0] if len(args.skill) == 1 else "plugin")
    out = Path(args.out).expanduser() if args.out else (_plugin_out() / name)

    mcp_all = _claude_mcp_servers()
    known = set(mcp_all)
    servers: dict[str, dict] = {}
    server_origin: dict[str, str] = {}
    for sk in wanted:
        for srv in skill_mcp_deps(skills[sk], known):
            servers.setdefault(srv, mcp_all[srv])
            server_origin.setdefault(srv, sk)

    mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to write)"
    print(f"== Package plugin '{name}' [{mode}] ==\nOutput: {out}\n")
    print(f"Skills ({len(wanted)}): " + ", ".join(wanted))
    if servers:
        print("MCP servers (auto-included, called by the skills):")
        for s in servers:
            print(f"  • {s}  (used by {server_origin[s]})")
    else:
        print("MCP servers: none detected in the packaged skills.")
    for sk in wanted:
        for note in skill_files(skills[sk])[1]:
            print(f"  skip  {sk}/{note}")
    print()

    # A plugin is made to be shared, so plaintext tokens in the servers' env or
    # headers must not be written into its mcp.json without an explicit opt-in.
    hits = sync_mcp.secret_findings(
        [{"name": n, "env": s.get("env"), "headers": s.get("headers")} for n, s in servers.items()])
    if hits:
        where = ", ".join(f"{n}.{k}" for n, k in hits)
        if args.apply and not args.allow_secrets:
            C.die(f"plaintext secret(s) in {where} would be written into the plugin's mcp.json, "
                  f"which is meant to be shared. Change them to env-var references like "
                  f"${{env:VAR}} in the source config, or re-run with --allow-secrets.")
        print(f"  ! secret(s) in: {where} — will be written to mcp.json verbatim"
              f"{' (allowed)' if args.allow_secrets else '; --apply refuses without --allow-secrets'}.\n")

    if not args.apply:
        print("Nothing was written. Re-run with --apply to build the plugin.")
        return

    if out.exists():
        backup_path(out)
    (out / "skills").mkdir(parents=True, exist_ok=True)
    (out / "plugin.json").write_text(json.dumps({"$schema": PLUGIN_SCHEMA, "name": name}, indent=2) + "\n")
    for sk in wanted:
        copy_skill(skills[sk], out / "skills" / sk)
    if servers:
        (out / "mcp.json").write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n")
    print(f"Wrote plugin to {out}")
    print(f"  plugin.json, skills/ ({len(wanted)}), " + (f"mcp.json ({len(servers)} server(s))" if servers else "no mcp.json"))


def cmd_import_plugin(args) -> None:
    """Install an Agent Plugin's skills into the shared folder (and MCP servers),
    then link them into target tools."""
    global _LINK
    C.ASSUME_YES = args.yes
    plugin = Path(args.plugin).expanduser()
    if not (plugin / "plugin.json").is_file():
        C.die(f"Not an Agent Plugin (no plugin.json): {plugin}")
    pj = json.loads((plugin / "plugin.json").read_text())
    skills_root = plugin / "skills"
    plugin_skills = discover(skills_root) if skills_root.is_dir() else {}
    mcp_file = plugin / "mcp.json"

    targets = args.target or [t for t in _tools_in_use() if t != "shared"]
    targets = [t for t in targets if not same_dir_as(t, "shared")]
    mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to write)"
    print(f"== Import plugin '{pj.get('name', plugin.name)}' [{mode}] ==\nTargets: shared, {', '.join(targets)}\n")

    # The plugin's folders are copied once into the shared folder; tools link to that.
    print("[shared]")
    _LINK = False
    for sk_name, sk_dir in plugin_skills.items():
        for ln in copy_native("shared", sk_name, sk_dir, args.apply):
            print(ln)
    print()
    _LINK = not args.copy
    shared = SKILL_DIRS["shared"]()
    for tool in targets:
        print(f"[{tool}]")
        for sk_name, sk_dir in plugin_skills.items():
            src = shared / sk_name if (_LINK and args.apply) else sk_dir
            for ln in copy_native(tool, sk_name, src, args.apply):
                print(ln)
        print()

    if mcp_file.is_file():
        entry = Path(__file__).resolve().parent / "agent_sync.py"
        print("MCP servers in this plugin (mcp.json) — install them into your agents with:")
        print(f"    python3 {entry} mcp sync --source claude-code --from {mcp_file} --apply")


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog, description="Sync Agent Skills between AI tools (any direction).")
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("list", help="Show skills in a source tool and all target locations.")
    pl.add_argument("--source", help=f"Source tool (default shared): {', '.join(SKILL_DIRS)}")
    pl.add_argument("--from", dest="from", help="Override the source skills dir path.")
    pl.set_defaults(func=cmd_list)
    ps = sub.add_parser("sync", help="Link skill(s) from a source tool into target tool(s).")
    ps.add_argument("--source", help="Source tool (default shared, i.e. ~/.agents/skills).")
    ps.add_argument("--target", action="append", help="Target tool (repeatable; default all installed).")
    ps.add_argument("--copy", action="store_true", help="Write independent copies instead of symlinks.")
    ps.add_argument("--skill", action="append", help="Skill name (repeatable; default all).")
    ps.add_argument("--from", dest="from", help="Override the source skills dir path.")
    ps.add_argument("--apply", action="store_true", help="Write changes (default is dry-run).")
    ps.add_argument("--yes", action="store_true", help="Overwrite existing skills without prompting.")
    ps.add_argument("--no-deps", action="store_true",
                    help="Do not auto-include skills referenced by the selected skill(s).")
    ps.add_argument("--scope", choices=("user", "project"),
                    help="For the vscode-instructions target: user profile (auto-loaded) or "
                         "project staging dir. Default project. Ignored by other targets.")
    ps.set_defaults(func=cmd_sync)

    pst = sub.add_parser("status", help="Cross-tool matrix: which skills each tool has (read-only).")
    pst.add_argument("--json", action="store_true", help="Machine-readable output.")
    pst.set_defaults(func=cmd_status)

    pv = sub.add_parser("validate", help="Check SKILL.md frontmatter against the Agent Skills spec (exit 1 if invalid).")
    pv.add_argument("--source", help="Folder-based tool to check (default shared).")
    pv.add_argument("--from", dest="from", help="Override the skills dir path.")
    pv.add_argument("--skill", action="append", help="Skill name (repeatable; default all).")
    pv.add_argument("--json", action="store_true", help="Machine-readable output.")
    pv.set_defaults(func=cmd_validate)

    pu = sub.add_parser("unlink", help="Remove skill(s) from specific tool(s); the shared copy is untouched.")
    pu.add_argument("--skill", action="append", required=True, help="Skill name (repeatable).")
    pu.add_argument("--target", action="append", help="Tool to remove it from (repeatable; required).")
    pu.add_argument("--apply", action="store_true", help="Write changes (default is dry-run).")
    pu.add_argument("--yes", action="store_true", help="Also move a real (non-link) folder aside without prompting.")
    pu.set_defaults(func=cmd_unlink)

    for name, help_ in (("check", "Ask the `skills` CLI which npx-installed skills have updates (exit 1 if any)."),
                        ("update", "Update npx-installed global skills with the pinned `skills` CLI.")):
        pn = sub.add_parser(name, help=help_)
        if name == "update":
            pn.add_argument("--skill", action="append", help="Skill name (repeatable; default all).")
            pn.add_argument("--apply", action="store_true", help="Run it (default prints the command only).")
        else:
            pn.set_defaults(apply=True, skill=None)
        pn.set_defaults(func=cmd_npx)

    pso = sub.add_parser("sources", help="How each shared skill is kept up to date: npx-skills, git repo, or nothing.")
    pso.add_argument("--json", action="store_true", help="Machine-readable output.")
    pso.set_defaults(func=cmd_sources)

    pr = sub.add_parser("reconcile", help="Move every tool's skills into the shared folder and link them everywhere.")
    pr.add_argument("--prefer", help="Authoritative tool when copies conflict (default shared).")
    pr.add_argument("--copy", action="store_true", help="Fill tools with copies instead of links (no adoption).")
    pr.add_argument("--apply", action="store_true", help="Write changes (default is dry-run).")
    pr.add_argument("--yes", action="store_true", help="Overwrite conflicting copies without prompting.")
    pr.set_defaults(func=cmd_reconcile)

    pp = sub.add_parser("package", help="Bundle skill(s) + the MCP servers they call into an Agent Plugin dir.")
    pp.add_argument("--skill", action="append", help="Skill to package (repeatable; required).")
    pp.add_argument("--name", help="Plugin name (default: the skill name).")
    pp.add_argument("--out", help="Output dir (default ~/agent-plugins/<name>).")
    pp.add_argument("--no-deps", action="store_true", help="Do not include skill→skill dependencies.")
    pp.add_argument("--apply", action="store_true", help="Write the plugin (default is dry-run).")
    pp.add_argument("--allow-secrets", action="store_true",
                    help="Permit writing plaintext secrets from env/headers into the plugin's mcp.json.")
    pp.set_defaults(func=cmd_package)

    pi = sub.add_parser("import-plugin", help="Install an Agent Plugin's skills (and MCP servers) into tools.")
    pi.add_argument("plugin", help="Path to the plugin directory (contains plugin.json).")
    pi.add_argument("--target", action="append", help="Target tool (repeatable; default installed others).")
    pi.add_argument("--apply", action="store_true", help="Write changes (default is dry-run).")
    pi.add_argument("--yes", action="store_true", help="Overwrite existing skills without prompting.")
    pi.add_argument("--copy", action="store_true", help="Give targets copies instead of links.")
    pi.set_defaults(func=cmd_import_plugin)

    return p


def main(argv: list[str] | None = None, prog: str | None = None) -> None:
    args = build_parser(prog).parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()

"""Tests for sync_skills.py (the skills half of agent_sync.py) — dependency detection (including the false-positive
regression), frontmatter parsing, content comparison, install override, and
skill→MCP detection for Agent Plugin packaging.

Run: scripts/test.sh   (from the repo root)

conftest.py points HOME at a tmp dir so nothing touches real skills.
"""
import agent_sync_core as C
import sync_skills as s


def _mk_skill(root, name, body="", extra_fm=""):
    d = root / name
    d.mkdir(parents=True)
    fm = f"---\nname: {name}\ndescription: demo\n{extra_fm}---\n{body}\n"
    (d / "SKILL.md").write_text(fm)
    return d


def _skills(root):
    return {c.name: c for c in sorted(root.iterdir()) if (c / "SKILL.md").is_file()}


def test_dep_signals_detected(tmp_path):
    root = tmp_path / ".claude/skills"
    for n in ("code-documenting", "mermaid", "review"):
        _mk_skill(root, n)
    _mk_skill(root, "a", body="See the `code-documenting` skill and /mermaid.\n"
                                "**REQUIRED SUB-SKILL:** review")
    deps = s.direct_deps("a", _skills(root))
    assert set(deps) == {"code-documenting", "mermaid", "review"}


def test_prose_words_are_not_deps(tmp_path):
    """Regression: skill names that are common words must NOT match bare prose."""
    root = tmp_path / ".claude/skills"
    for n in ("review", "guard", "ship"):
        _mk_skill(root, n)
    _mk_skill(root, "b", body="We review the code, guard against errors, and ship it.")
    assert s.direct_deps("b", _skills(root)) == []


def test_frontmatter_block_list_deps(tmp_path):
    root = tmp_path / ".claude/skills"
    _mk_skill(root, "code-documenting")
    _mk_skill(root, "mermaid")
    _mk_skill(root, "c", extra_fm="dependencies:\n  - code-documenting\n  - mermaid\n")
    assert set(s.direct_deps("c", _skills(root))) == {"code-documenting", "mermaid"}


def test_frontmatter_inline_list_deps(tmp_path):
    root = tmp_path / ".claude/skills"
    _mk_skill(root, "foo")
    _mk_skill(root, "d", extra_fm="requires: [foo]\n")
    assert s.direct_deps("d", _skills(root)) == ["foo"]


def test_expand_with_deps_transitive(tmp_path):
    root = tmp_path / ".claude/skills"
    _mk_skill(root, "leaf")
    _mk_skill(root, "mid", body="**REQUIRED SUB-SKILL:** leaf")
    _mk_skill(root, "top", body="**REQUIRED SUB-SKILL:** mid")
    resolved, origin = s.expand_with_deps(["top"], _skills(root))
    assert set(resolved) == {"top", "mid", "leaf"}
    assert origin["leaf"] == "mid"


def test_dirs_equal(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        (d / "sub").mkdir(parents=True)
        (d / "SKILL.md").write_text("same")
        (d / "sub" / "x.txt").write_text("x")
    assert s.dirs_equal(a, b)
    (b / "sub" / "x.txt").write_text("different")
    assert not s.dirs_equal(a, b)


def test_install_override(tmp_path):
    (tmp_path / ".codex").mkdir()
    assert C.installed("codex")
    assert not C.installed("kiro")
    cfg = tmp_path / ".config/agent-sync"
    cfg.mkdir(parents=True)
    (cfg / "tools.json").write_text('{"disabled": ["codex"]}')
    assert not C.installed("codex")


def test_vscode_install_detection(tmp_path, monkeypatch):
    # Simulate Linux so the host's real /Applications bundle can't leak in.
    monkeypatch.setattr(C, "IS_MAC", False)
    monkeypatch.setattr(C, "IS_WIN", False)
    assert not C.installed("vscode")
    (tmp_path / ".config/Code").mkdir(parents=True)  # Linux VS Code user data dir
    assert C.installed("vscode")


def test_vscode_instructions_scope_locations(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "IS_MAC", True)
    monkeypatch.setattr(C, "IS_WIN", False)
    root = tmp_path / ".claude/skills"
    d = _mk_skill(root, "demo", body="Body text.")
    user_lines = s.write_vscode_instructions("demo", d, apply=True, scope="user")
    proj_lines = s.write_vscode_instructions("demo", d, apply=True, scope="project")
    user_dest = tmp_path / "Library/Application Support/Code/User/prompts/demo.instructions.md"
    assert user_dest.is_file(), "user scope should write to the VS Code user profile"
    assert any("chat.instructionsFilesLocations" in ln for ln in user_lines)
    assert (s._instructions_out() / "demo.instructions.md").is_file(), "project scope → export dir"
    # the converted file carries the description and applies globally
    assert "applyTo: '**'" in user_dest.read_text()


def test_default_source_is_shared_dir(tmp_path):
    assert s.DEFAULT_SOURCE == "shared"
    assert s.SKILL_DIRS["shared"]() == tmp_path / ".agents/skills"


def test_link_target_to_shared_source(tmp_path):
    src = _mk_skill(tmp_path / ".agents/skills", "demo")
    s.copy_native("kiro", "demo", src, apply=True)
    dest = tmp_path / ".kiro/skills/demo"
    assert dest.is_symlink(), "folder targets get a link to the shared copy, not a copy"
    assert dest.resolve() == src.resolve()
    # re-running is a no-op
    assert "up to date" in s.copy_native("kiro", "demo", src, apply=True)[0]


def test_link_replaces_identical_copy_and_backs_it_up_outside(tmp_path):
    src = _mk_skill(tmp_path / ".agents/skills", "demo")
    _mk_skill(tmp_path / ".kiro/skills", "demo")  # identical stale copy
    s.copy_native("kiro", "demo", src, apply=True)
    assert (tmp_path / ".kiro/skills/demo").is_symlink()
    assert sorted(p.name for p in (tmp_path / ".kiro/skills").iterdir()) == ["demo"], \
        "no .bak-* folder may be left inside a skills dir"
    backups = list((tmp_path / ".agents/skill-backups").rglob("demo"))
    assert backups, "the replaced copy is kept under ~/.agents/skill-backups"


def test_copy_mode_still_copies(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "_LINK", False)
    src = _mk_skill(tmp_path / ".agents/skills", "demo")
    s.copy_native("kiro", "demo", src, apply=True)
    dest = tmp_path / ".kiro/skills/demo"
    assert dest.is_dir() and not dest.is_symlink()


def test_discovery_skips_backups_and_gstack(tmp_path):
    root = tmp_path / ".agents/skills"
    _mk_skill(root, "real")
    _mk_skill(root, "real.bak-20260101-000000")
    _mk_skill(root, ".hidden")
    gstack_src = _mk_skill(tmp_path / "GitRepos/gstack", "review")
    (root / "review").mkdir()
    (root / "review/SKILL.md").symlink_to(gstack_src / "SKILL.md")
    assert list(s.read_tool_skills("shared")) == ["real"]


def test_tool_sharing_the_source_dir_is_not_a_target(tmp_path):
    # codex reads ~/.agents/skills itself, so syncing from shared skips it
    assert s.same_dir_as("codex", "shared")
    assert not s.same_dir_as("kiro", "shared")


def test_reconcile_adopts_into_shared_then_links(tmp_path, monkeypatch):
    for d in (".kiro", ".copilot"):
        (tmp_path / d).mkdir()
    _mk_skill(tmp_path / ".kiro/skills", "only-in-kiro")
    args = type("A", (), {"apply": True, "yes": True, "prefer": None, "copy": False})()
    s.cmd_reconcile(args)
    shared = tmp_path / ".agents/skills/only-in-kiro"
    assert shared.is_dir() and not shared.is_symlink(), "the real copy moves into ~/.agents/skills"
    for d in (".kiro", ".copilot", ".claude"):
        link = tmp_path / d / "skills/only-in-kiro"
        assert link.is_symlink() and link.resolve() == shared.resolve()


def test_skill_mcp_deps(tmp_path):
    (tmp_path / ".claude.json").write_text('{"mcpServers": {"mermaid": {"type": "http", "url": "u"}}}')
    root = tmp_path / ".claude/skills"
    d = _mk_skill(root, "mermaid", body="Uses the `mermaid` MCP; call mcp__mermaid__render.")
    known = set(s._claude_mcp_servers())
    assert s.skill_mcp_deps(d, known) == ["mermaid"]
    # a skill that never references an MCP yields nothing
    d2 = _mk_skill(root, "plain", body="No servers here.")
    assert s.skill_mcp_deps(d2, known) == []

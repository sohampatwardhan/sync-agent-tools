"""Tests for the shared core and the commands added in sync-agent-tools:
one install-detection table, validate, unlink, doctor, status --json,
npx-skills ownership, and the pinned `skills` CLI version.

Run: scripts/test.sh   (from the repo root)
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

import agent_sync
import agent_sync_core as C
import sync_mcp as m
import sync_skills as s

SKILL_DIR = Path(__file__).resolve().parent.parent / "skills/sync-agent-tools"


def _mk_skill(root, name, fm_name=None, desc="demo"):
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {fm_name or name}\ndescription: {desc}\n---\nBody\n")
    return d


# ----------------------------------------------------------------- shared core
def test_both_halves_share_one_install_table(tmp_path, monkeypatch):
    """Regression: the skills and MCP halves used to detect Cursor differently."""
    monkeypatch.setattr(C, "IS_MAC", False)
    monkeypatch.setattr(C, "IS_WIN", False)
    assert not s.C.installed("cursor") and not m.C.installed("cursor")
    (tmp_path / ".cursor").mkdir()
    assert s.C.installed("cursor") and m.C.installed("cursor")


def test_codex_not_detected_from_shared_folder_alone(tmp_path, monkeypatch):
    """~/.agents existing says nothing about Codex being installed."""
    monkeypatch.setattr(C, "_cli", lambda name: False)
    (tmp_path / ".agents/skills").mkdir(parents=True)
    assert not C.installed("codex")


def test_home_env_override(monkeypatch, tmp_path):
    env = {"AGENT_SYNC_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    out = subprocess.run([sys.executable, "-c", "import agent_sync_core as C; print(C.HOME)"],
                         cwd=SKILL_DIR, env=env, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == str(tmp_path)


# ----------------------------------------------------------------- validate
@pytest.mark.parametrize("folder,fm_name,desc,problem", [
    ("good", None, "does things", None),
    ("Bad-Name", None, "x", "lowercase"),
    ("a--b", None, "x", "lowercase"),
    ("-lead", None, "x", "lowercase"),
    ("mismatch", "other", "x", "does not match"),
    ("long", None, "x" * 1025, "max 1024"),
    ("nodesc", None, "", "missing or empty"),
])
def test_validate_skill(tmp_path, folder, fm_name, desc, problem):
    d = _mk_skill(tmp_path / "skills", folder, fm_name, desc)
    probs = s.validate_skill(d)
    if problem is None:
        assert probs == []
    else:
        assert any(problem in p for p in probs), probs


def test_validate_name_length(tmp_path):
    d = _mk_skill(tmp_path / "skills", "a" * 65)
    assert any("max 64" in p for p in s.validate_skill(d))


def test_validate_command_exit_code(tmp_path, capsys):
    root = tmp_path / ".agents/skills"
    _mk_skill(root, "ok")
    _mk_skill(root, "broken", fm_name="nope")
    args = s.build_parser().parse_args(["validate", "--json"])
    with pytest.raises(SystemExit) as e:
        args.func(args)
    assert e.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["checked"] == 2 and list(out["invalid"]) == ["broken"]


# ----------------------------------------------------------------- unlink
def test_unlink_removes_only_the_link(tmp_path):
    src = _mk_skill(tmp_path / ".agents/skills", "demo")
    s.copy_native("kiro", "demo", src, apply=True)
    args = s.build_parser().parse_args(["unlink", "--skill", "demo", "--target", "kiro", "--apply"])
    args.func(args)
    assert not (tmp_path / ".kiro/skills/demo").exists()
    assert (src / "SKILL.md").is_file(), "the shared copy must survive"


def test_unlink_dry_run_changes_nothing(tmp_path):
    src = _mk_skill(tmp_path / ".agents/skills", "demo")
    s.copy_native("kiro", "demo", src, apply=True)
    args = s.build_parser().parse_args(["unlink", "--skill", "demo", "--target", "kiro"])
    args.func(args)
    assert (tmp_path / ".kiro/skills/demo").is_symlink()


def test_unlink_refuses_shared_and_codex(tmp_path):
    for target in ("shared", "codex"):
        args = s.build_parser().parse_args(["unlink", "--skill", "x", "--target", target, "--apply"])
        with pytest.raises(SystemExit):
            args.func(args)


def test_unlink_real_folder_goes_to_backups_not_deleted(tmp_path, monkeypatch):
    _mk_skill(tmp_path / ".kiro/skills", "local-only")
    monkeypatch.setattr(C, "ASSUME_YES", True)
    args = s.build_parser().parse_args(["unlink", "--skill", "local-only", "--target", "kiro",
                                        "--apply", "--yes"])
    args.func(args)
    assert not (tmp_path / ".kiro/skills/local-only").exists()
    assert list((tmp_path / ".agents/skill-backups").rglob("local-only/SKILL.md"))


# ----------------------------------------------------------------- doctor
def test_doctor_finds_and_fixes(tmp_path):
    kiro = tmp_path / ".kiro/skills"
    _mk_skill(kiro, "review.bak-20260101-000000")
    kiro.joinpath("gone").symlink_to(tmp_path / "nowhere", target_is_directory=True)
    _mk_skill(kiro, "fine")
    found = s.doctor_findings()
    assert sorted(f["problem"] for f in found) == ["backup-in-skills-dir", "broken-link"]

    args = agent_sync.argparse.Namespace(apply=True, json=True)
    agent_sync.cmd_doctor(args)  # all fixed -> no SystemExit
    assert sorted(p.name for p in kiro.iterdir()) == ["fine"]
    assert list((tmp_path / ".agents/skill-backups").rglob("review.bak-20260101-000000"))


def test_doctor_report_only_exits_1(tmp_path):
    _mk_skill(tmp_path / ".kiro/skills", "x.bak")
    with pytest.raises(SystemExit) as e:
        agent_sync.cmd_doctor(agent_sync.argparse.Namespace(apply=False, json=True))
    assert e.value.code == 1
    assert (tmp_path / ".kiro/skills/x.bak").is_dir()


# ----------------------------------------------------------------- status / npx ownership
def test_status_json_is_stable_and_marks_npx_skills(tmp_path, capsys):
    root = tmp_path / ".agents/skills"
    _mk_skill(root, "zeta")
    _mk_skill(root, "alpha")
    (tmp_path / ".agents/.skill-lock.json").write_text(json.dumps(
        {"version": 3, "skills": {"zeta": {"source": "someone/zeta-skills"}}}))
    data = s.status_data()
    assert [r["skill"] for r in data["skills"]] == ["alpha", "zeta"]
    by = {r["skill"]: r["managed_by"] for r in data["skills"]}
    assert by == {"alpha": "local", "zeta": "npx-skills:someone/zeta-skills"}
    assert data["skills"][0]["tools"]["shared"] == "linked"
    assert data["skills"][0]["tools"]["claude-code"] == "missing"


def test_combined_status_json(tmp_path, capsys):
    _mk_skill(tmp_path / ".agents/skills", "one")
    (tmp_path / ".claude.json").write_text('{"mcpServers": {"srv": {"command": "x"}}}')
    agent_sync.main(["status", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"skills", "mcp"}
    assert [r["server"] for r in data["mcp"]["servers"]] == ["srv"]


# ----------------------------------------------------------------- pinned skills CLI
def test_skills_cli_is_pinned_from_package_json():
    pinned = json.loads((SKILL_DIR / "package.json").read_text())["dependencies"]["skills"]
    assert pinned[0].isdigit(), "pin an exact version, not a range"
    assert s.skills_cli_cmd("check") == ["npx", "--yes", f"skills@{pinned}", "check"]


def test_update_is_dry_run_by_default(capsys, monkeypatch):
    monkeypatch.setattr(s.subprocess, "run", lambda *a, **k: pytest.fail("must not run without --apply"))
    args = s.build_parser().parse_args(["update"])
    args.func(args)
    assert "DRY-RUN" in capsys.readouterr().out


def test_dispatch_routes_subcommands(capsys):
    with pytest.raises(SystemExit):
        agent_sync.main(["skills", "--help"])
    assert "agent_sync.py skills" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        agent_sync.main(["mcp", "--help"])
    assert "agent_sync.py mcp" in capsys.readouterr().out


# ----------------------------------------------------------------- export safety
def _skill_with_links(tmp_path):
    """A skill holding a link to a secret outside it, an internal link, and a linked folder."""
    secret = tmp_path / ".ssh/id_ed25519"
    secret.parent.mkdir(parents=True)
    secret.write_text("PRIVATE KEY")
    d = _mk_skill(tmp_path / ".agents/skills", "leaky")
    (d / "refs").mkdir()
    (d / "refs/notes.md").write_text("notes")
    (d / "stolen.txt").symlink_to(secret)
    (d / "alias.md").symlink_to(d / "refs/notes.md")
    (d / "sshdir").symlink_to(secret.parent, target_is_directory=True)
    return d


def test_skill_files_never_leave_the_skill(tmp_path):
    files, skipped = s.skill_files(_skill_with_links(tmp_path))
    rels = [str(r) for r, _ in files]
    assert rels == ["SKILL.md", "alias.md", "refs/notes.md"]
    assert any("stolen.txt" in n for n in skipped) and any("sshdir" in n for n in skipped)


def test_claude_chat_zip_excludes_outside_links(tmp_path, monkeypatch):
    import zipfile
    monkeypatch.setenv("SKILLS_BUNDLE_OUT", str(tmp_path / "bundles"))
    s.write_claude_chat("leaky", _skill_with_links(tmp_path), apply=True)
    with zipfile.ZipFile(tmp_path / "bundles/leaky.zip") as zf:
        names = zf.namelist()
        assert "leaky/stolen.txt" not in names and not any("sshdir" in n for n in names)
        assert all(b"PRIVATE KEY" not in zf.read(n) for n in names)
        assert "leaky/alias.md" in names


def test_package_excludes_outside_links(tmp_path):
    _skill_with_links(tmp_path)
    out = tmp_path / "plugin"
    args = s.build_parser().parse_args(["package", "--skill", "leaky", "--out", str(out), "--apply"])
    args.func(args)
    copied = {p.relative_to(out / "skills/leaky").as_posix() for p in (out / "skills/leaky").rglob("*")}
    assert "stolen.txt" not in copied and "sshdir" not in copied
    assert not any(p.is_symlink() for p in out.rglob("*"))


def test_copy_mode_excludes_outside_links(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "_LINK", False)
    s.copy_native("kiro", "leaky", _skill_with_links(tmp_path), apply=True)
    dest = tmp_path / ".kiro/skills/leaky"
    assert not (dest / "stolen.txt").exists() and not (dest / "sshdir").exists()


def _skill_calling_server(tmp_path, server_entry):
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"api": server_entry}}))
    root = tmp_path / ".agents/skills"
    d = root / "caller"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: caller\ndescription: x\n---\nCall mcp__api__run.\n")


def test_package_refuses_plaintext_secrets(tmp_path):
    _skill_calling_server(tmp_path, {"type": "http", "url": "https://api.example",
                                     "headers": {"Authorization": "Bearer abcdefghijklmnopqrstuvwxyz012345"}})
    out = tmp_path / "plugin"
    args = s.build_parser().parse_args(["package", "--skill", "caller", "--out", str(out), "--apply"])
    with pytest.raises(SystemExit):
        args.func(args)
    assert not out.exists(), "nothing may be written when secrets are refused"


def test_package_writes_secrets_only_with_opt_in(tmp_path):
    _skill_calling_server(tmp_path, {"command": "run", "env": {"API_KEY": "sekret"}})
    out = tmp_path / "plugin"
    args = s.build_parser().parse_args(["package", "--skill", "caller", "--out", str(out),
                                        "--apply", "--allow-secrets"])
    args.func(args)
    assert json.loads((out / "mcp.json").read_text())["mcpServers"]["api"]["env"] == {"API_KEY": "sekret"}


def test_package_allows_env_references(tmp_path):
    _skill_calling_server(tmp_path, {"command": "run", "env": {"API_KEY": "${env:API_KEY}"}})
    out = tmp_path / "plugin"
    args = s.build_parser().parse_args(["package", "--skill", "caller", "--out", str(out), "--apply"])
    args.func(args)
    assert (out / "mcp.json").is_file()


# ----------------------------------------------------------------- sources
def test_sources_classifies_npx_git_and_local(tmp_path, capsys):
    root = tmp_path / ".agents/skills"
    _mk_skill(root, "from-npx")
    _mk_skill(root, "plain")
    repo = tmp_path / "GitRepos/myskill"
    _mk_skill(repo / "skills", "linked")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (root / "linked").symlink_to(repo / "skills/linked", target_is_directory=True)
    (tmp_path / ".agents/.skill-lock.json").write_text(json.dumps(
        {"skills": {"from-npx": {"source": "someone/repo", "commit": "abcdef1234"}}}))
    rows = {r["skill"]: r for r in s.sources_data()}
    assert rows["from-npx"]["kind"] == "npx-skills" and rows["from-npx"]["commit"] == "abcdef1"
    assert rows["linked"]["kind"] == "git-repo" and rows["linked"]["path_in_repo"] == "skills/linked"
    assert rows["linked"]["dirty"] is True and rows["linked"]["source"] is None
    assert rows["plain"]["kind"] == "local-only"
    args = s.build_parser().parse_args(["sources", "--json"])
    args.func(args)
    assert [r["skill"] for r in json.loads(capsys.readouterr().out)] == ["from-npx", "linked", "plain"]


@pytest.mark.parametrize("url,expected", [
    ("https://user:ghp_secret@github.com/o/r.git", "https://github.com/o/r.git"),
    ("https://x-access-token:tok@github.com/o/r", "https://github.com/o/r"),
    ("https://github.com/o/r.git", "https://github.com/o/r.git"),
    ("git@github.com:o/r.git", "git@github.com:o/r.git"),
    (None, None),
])
def test_redact_remote(url, expected):
    assert s.redact_remote(url) == expected


def test_sources_never_reports_remote_credentials(tmp_path):
    repo = tmp_path / "GitRepos/myskill"
    _mk_skill(repo / "skills", "linked")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://me:ghp_supersecret@github.com/me/myskill.git"], check=True)
    root = tmp_path / ".agents/skills"
    root.mkdir(parents=True)
    (root / "linked").symlink_to(repo / "skills/linked", target_is_directory=True)
    row = s.sources_data()[0]
    assert row["source"] == "https://github.com/me/myskill.git"
    assert "supersecret" not in json.dumps(row)

#!/usr/bin/env python3
"""sync-agent-tools: keep Agent Skills and MCP servers in step across AI tools.

    agent_sync.py skills <command> ...   Agent Skills (see `agent_sync.py skills -h`)
    agent_sync.py mcp <command> ...      MCP servers  (see `agent_sync.py mcp -h`)
    agent_sync.py status [--json]        both matrices at once (read-only)
    agent_sync.py doctor [--apply]       find/fix leftovers in skills dirs (exit 1 if any remain)

Every write is a dry-run until --apply. Python 3.11+, standard library only.
Home override for tests: env AGENT_SYNC_HOME.
"""
from __future__ import annotations

import argparse
import json
import sys

import sync_mcp
import sync_skills

PROG = "agent_sync.py"


def cmd_status(args) -> None:
    sync_mcp.resolve_scope(args.scope or "user", args.project_dir)
    data = {"skills": sync_skills.status_data(), "mcp": sync_mcp.status_data()}
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return
    sync_skills.cmd_status(args)
    print()
    sync_mcp.cmd_status(args)


def cmd_doctor(args) -> None:
    found = sync_skills.cmd_doctor_skills(args)
    if args.json:
        print(json.dumps({"findings": found}, indent=2, sort_keys=True))
    elif not found:
        print("No problems found in any skills dir.")
    else:
        for f in found:
            state = "fixed" if f.get("fixed") else f"fix: {f['fix']}"
            print(f"  {f['problem']:<22}{f['path']}  ({state})")
        if not args.apply:
            print("\nNothing was changed. Re-run with --apply to fix these.")
    if any(not f.get("fixed") for f in found):
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    # `skills` and `mcp` hand the rest of the command line to their own parser.
    if argv and argv[0] in ("skills", "mcp"):
        mod = sync_skills if argv[0] == "skills" else sync_mcp
        mod.main(argv[1:], prog=f"{PROG} {argv[0]}")
        return

    p = argparse.ArgumentParser(prog=PROG, description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("skills", help="Agent Skills commands (list, status, sync, reconcile, validate, ...).")
    sub.add_parser("mcp", help="MCP server commands (list, status, catalog, sync, reconcile).")

    ps = sub.add_parser("status", help="Skills and MCP matrices for every installed tool (read-only).")
    ps.add_argument("--json", action="store_true", help="Machine-readable output.")
    ps.add_argument("--scope", choices=("user", "project"), help="MCP scope (default user).")
    ps.add_argument("--project-dir", help="Project root for --scope project (default: CWD).")
    ps.set_defaults(func=cmd_status)

    pd = sub.add_parser("doctor", help="Backup folders or broken links in skills dirs (exit 1 if any remain).")
    pd.add_argument("--apply", action="store_true", help="Fix what it finds (default: report only).")
    pd.add_argument("--json", action="store_true", help="Machine-readable output.")
    pd.set_defaults(func=cmd_doctor)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()

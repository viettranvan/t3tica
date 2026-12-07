"""t3tica command line."""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import config, member, service, state
from .watcher import find_agent, run_multica

LEGACY_LINKS = Path.home() / ".local" / "state" / "t3-multica-links.json"
SKILL_NAME = "multica-issue-context"
# Provider skill folders that get a link to ~/.agents/skills/<SKILL_NAME> when they exist.
SKILL_DIRS = (".claude/skills", ".codex/skills", ".cursor/skills", ".gemini/skills", ".gemini/antigravity/skills")
SKILL = """---
name: multica-issue-context
description: Load a Multica issue before working on it. Use when the user's message starts with `multica <ISSUE-KEY>` (also `@multica`, `/multica`, `#multica`, `multica:`), e.g. `multica ABC-36 fix the login bug`.
---

# Multica issue context

t3tica links this T3 thread to the Multica issue named after `multica`. Before you answer the first such message in a thread, read the issue:

```sh
{mc} issue get <ISSUE-KEY> --output json
{mc} issue comment list <ISSUE-KEY> --output json
```

Use its title, description and discussion as the task's context. The request is the rest of the message.

- Read only. Do not post comments or change the issue unless the user asks: t3tica already mirrors this thread's prompts and answers to the issue.
- In later messages of the same thread, fetch again only when the user asks about new activity on the issue.
- If a command fails (not logged in, unknown key), say so in one line and continue with the message as given.
"""


def install_skill(cfg: dict[str, Any]) -> str:
    """Teach T3's agents to read the issue on `multica <KEY>`: the t3 CLI can only queue a message, so t3tica cannot inject it into the first turn."""
    mc = " ".join([config.multica_bin(cfg) or "multica", *config.profile_args(cfg)])
    src = Path.home() / ".agents" / "skills" / SKILL_NAME
    src.mkdir(parents=True, exist_ok=True)
    (src / "SKILL.md").write_text(SKILL.format(mc=mc), encoding="utf-8")
    for d in SKILL_DIRS:
        link = Path.home() / d / SKILL_NAME
        if link.parent.is_dir() and not link.exists() and not link.is_symlink():
            try:
                link.symlink_to(src, target_is_directory=True)
            except OSError:  # Windows without symlink rights
                shutil.copytree(src, link)
    return f"skill: {src}"


def _version(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, text=True, capture_output=True, timeout=20).stdout.strip().splitlines()[0]
    except Exception as exc:
        return f"error: {exc}"


def ask(label: str, default: str = "") -> str:
    if not sys.stdin.isatty():
        return default
    return input(f"{label}{f' [{default}]' if default else ''}: ").strip() or default


def pick(label: str, rows: list[tuple[str, str]], current: str, optional: bool = False) -> str:
    """rows: (value, display). Returns the chosen value, `current` on Enter, "" if skipped."""
    if not rows or not sys.stdin.isatty():
        return current
    print(f"\n{label}:")
    for i, (value, display) in enumerate(rows, 1):
        print(f"  {i}. {display}{'  <- current' if value == current else ''}")
    while True:
        v = ask(f"Pick 1-{len(rows)}" + (", 0 = none" if optional else ""), str(next((i for i, r in enumerate(rows, 1) if r[0] == current), 0 if optional else 1)))
        if optional and v == "0":
            return ""
        if v.isdigit() and 1 <= int(v) <= len(rows):
            return rows[int(v) - 1][0]


def resolve_agent(cfg: dict[str, Any], ref: str) -> dict[str, Any]:
    return find_agent(cfg, ref) or sys.exit(f"agent not found in this workspace: {ref}")


def this_runtime_id(cfg: dict[str, Any]) -> str:
    """The claude runtime the local daemon registered (matched by ~/.multica/daemon.id); waits for registration."""
    try:
        daemon_id = (Path.home() / ".multica" / "daemon.id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    for _ in range(15):
        for r in run_multica(cfg, ["runtime", "list", "--output", "json"]) or []:
            if r.get("daemon_id") == daemon_id and r.get("provider") == "claude":
                return r["id"]
        time.sleep(2)
    return ""


def cmd_setup(args: argparse.Namespace) -> int:
    cfg = config.load()
    mc = config.multica_bin(cfg)
    if not mc or not config.t3_bin(cfg):
        raise SystemExit("Install T3 Code (`t3`) and the Multica CLI first.")
    for key in ("mode", "lifecycle", "provider", "model"):
        if getattr(args, key) is not None:
            cfg[key] = getattr(args, key)

    profiles = sorted(p.name for p in (Path.home() / ".multica" / "profiles").glob("*") if p.is_dir())
    cfg["profile"] = args.profile if args.profile is not None else ask(
        f"Multica profile ({', '.join(profiles) or 'none yet'}; empty = default)", cfg["profile"])
    if subprocess.run([mc, *config.profile_args(cfg), "auth", "status"], capture_output=True).returncode != 0:
        print("Not logged in to Multica; opening `multica login`...")
        subprocess.run([mc, *config.profile_args(cfg), "login"], check=True)

    projects = state._query("SELECT project_id, title, workspace_root FROM projection_projects WHERE deleted_at IS NULL ORDER BY title", ())
    cfg["default_project_id"] = args.project_id or pick("T3 project for new issue threads",
                                                        [(p, f"{t}  ({r})") for p, t, r in projects], cfg["default_project_id"])
    if not cfg["default_project_id"]:
        raise SystemExit("No T3 project: open a project in T3 Code once, then rerun `t3tica setup`.")

    if args.mode is None:
        cfg["mode"] = pick("Mode", [("member", "member: no Multica agent; only YOUR `t3:` comments reach T3, replies post as you"),
                                    ("agent", "agent: @mention your private Multica agent; runs started by anyone else are refused on this machine")],
                           cfg["mode"])
    agents = [] if cfg["mode"] == "member" else \
        [a for a in run_multica(cfg, ["agent", "list", "--output", "json"]) or [] if not a.get("archived_at")]
    if cfg["mode"] == "member":
        agent = None
        cfg["device"] = args.device or ask("This machine's name (comment `t3 <name>: …` to send work here)", member.device(cfg))
        cfg["primary"] = args.primary if args.primary is not None else \
            ask(f"Primary machine: takes a bare `t3: …` on issues no machine worked on yet? (y/N)",
                "y" if cfg.get("primary") else "n").lower().startswith("y")
    elif args.agent:
        agent = resolve_agent(cfg, args.agent)
    else:
        aid = pick("Your Multica agent (mentioned when you prompt from T3)", [(a["id"], a["name"]) for a in agents], cfg["agent_id"], optional=True)
        agent = next((a for a in agents if a["id"] == aid), None)
    if cfg["mode"] != "member":
        cfg["agent_id"], cfg["agent_name"] = (agent["id"], agent["name"]) if agent else ("", "")
        access = args.access or pick("Who may run tasks on this machine through the agent", [
            ("personal", "personal: only you; runs anyone else starts are refused on this machine"),
            ("shared", "shared: anyone the agent's Multica permission allows (share it in Multica)")],
            "personal" if cfg.get("owner_only", True) else "shared")
        cfg["owner_only"] = access == "personal"
        if not cfg["owner_only"] and agent and agent.get("permission_mode") == "private":
            print(f"[info] {agent['name']} is private in Multica; to let teammates use it: "
                  f"multica agent update {agent['id']} --permission-mode public_to --public-to-workspace "
                  "(or --public-to-member <user-id>)")
    print(f"\nconfig: {config.save(cfg)}")
    print(install_skill(cfg))

    new_links = state.links_path()
    if LEGACY_LINKS.exists() and not new_links.exists():
        new_links.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(LEGACY_LINKS, new_links)
        print(f"migrated links: {LEGACY_LINKS} -> {new_links}")

    # t3tica runs this profile's daemon itself; a daemon started elsewhere would race it for tasks.
    subprocess.run([mc, *config.profile_args(cfg), "daemon", "stop"], capture_output=True)
    print(service.install())
    if shutil.which("loginctl"):
        subprocess.run(["loginctl", "enable-linger"], capture_output=True)  # keep the user service alive after logout

    if agent:
        rid = this_runtime_id(cfg)
        if not rid:
            print("[warn] this machine's runtime did not register yet; bind the agent later in Multica")
        elif agent.get("runtime_id") != rid:
            yes = args.bind or ask(f"Agent {agent['name']} runs on another machine. Move it to this machine? (y/N)", "n").lower().startswith("y")
            if yes:
                run_multica(cfg, ["agent", "update", agent["id"], "--runtime-id", rid, "--output", "json"])
                print(f"agent {agent['name']} now runs on this machine")
            else:
                print(f"[info] agent {agent['name']} stays on its current machine; tasks for it will not run here")
    print()
    return cmd_doctor(args)


def cmd_doctor(_args: argparse.Namespace) -> int:
    cfg = config.load()
    bad = 0

    def check(ok: bool, label: str, detail: str = "") -> None:
        nonlocal bad
        bad += not ok
        print(f"[{'ok' if ok else 'FAIL'}] {label}{': ' + detail if detail else ''}")

    check(config.config_path().exists(), "config", str(config.config_path()))
    t3 = config.t3_bin(cfg)
    check(bool(t3), "t3 CLI", f"{t3} ({_version([t3, '--version'])})" if t3 else "not found; set t3_bin")
    db = config.t3_db(cfg)
    try:
        con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
        con.execute("SELECT 1 FROM orchestration_v2_projection_turn_items LIMIT 1")
        con.close()
        check(True, "T3 state db", str(db))
    except (sqlite3.Error, ValueError) as exc:
        check(False, "T3 state db", f"{db}: {exc}")
    check(service.t3_running(cfg) or cfg["lifecycle"] == "follow-t3", "T3 server",
          "running" if service.t3_running(cfg) else "not running (daemon waits for it)")
    check(bool(cfg.get("default_project_id")), "default_project_id", cfg.get("default_project_id") or "unset; pick one from `t3tica projects`")
    mc = config.multica_bin(cfg)
    check(bool(mc), "multica CLI", f"{mc} ({_version([mc, 'version'])})" if mc else "not found")
    if mc:
        res = subprocess.run([mc, *config.profile_args(cfg), "auth", "status"], text=True, capture_output=True, timeout=20)
        check(res.returncode == 0, f"multica auth (profile {cfg['profile'] or 'default'})", (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr).strip() else "")
    claude = config.claude_bin(cfg)
    print(f"[info] mode: {cfg['mode']}" + (f"   device: t3 {member.device(cfg)}:{' (primary)' if cfg.get('primary') else ''}"
                                             if cfg["mode"] == "member" else
                                             f"   access: {'personal (owner only)' if cfg.get('owner_only', True) else 'shared'}"))
    if cfg["mode"] == "member":
        print(f"lifecycle: {cfg['lifecycle']}   state: {config.state_dir()}")
        return 1 if bad else 0
    check(True, "claude CLI", f"{claude} ({_version([claude, '--version'])})" if claude else "not found; bridge answers --version itself")
    bridge = config.own_script("t3tica-bridge")
    check(bool(bridge), "bridge", bridge or "t3tica-bridge not found")
    print(f"[info] fallback agent: {cfg.get('agent_name') or 'unset (links carry their own agent)'}")
    print(f"lifecycle: {cfg['lifecycle']}   state: {config.state_dir()}")
    return 1 if bad else 0


def cmd_link(args: argparse.Namespace) -> int:
    cfg = config.load()
    if not state.t3_thread_exists(args.thread_id):
        print(f"T3 thread not found: {args.thread_id}", file=sys.stderr)
        return 1
    issue = run_multica(cfg, ["issue", "get", args.issue, "--output", "json"])
    if not isinstance(issue, dict) or not issue.get("id"):
        print(f"Multica issue not found: {args.issue}", file=sys.stderr)
        return 1
    aid = aname = None
    if cfg["mode"] != "member":
        agent = resolve_agent(cfg, args.agent or issue.get("assignee_id") or cfg.get("agent_id") or "")
        aid, aname = agent["id"], agent["name"]
    cursor = state.get_thread_latest_user_ordinal(args.thread_id)
    state.link_thread_to_issue(args.thread_id, issue["id"], issue_identifier=issue.get("identifier"), agent_id=aid, agent_name=aname,
                               workspace_id=issue.get("workspace_id"), last_synced_user_ordinal=cursor, primary=True)
    print(f"Linked {args.thread_id} <-> {issue.get('identifier')} (agent={aname}, cursor={cursor})")
    return 0


def cmd_projects(_args: argparse.Namespace) -> int:
    for pid, title, root in state._query("SELECT project_id, title, workspace_root FROM projection_projects WHERE deleted_at IS NULL ORDER BY title", ()):
        print(f"{pid}  {title}  ({root})")
    return 0


def cmd_unlink(args: argparse.Namespace) -> int:
    def _mutate(d: dict[str, Any]) -> bool:
        e = d["threads"].pop(args.thread_id, None)
        heir = next((t for t, i in d["threads"].items() if e and i.get("issue_id") == e.get("issue_id")), None)
        for k in (e or {}).get("issue_id"), (e or {}).get("issue_identifier"):
            if k and d["issues"].get(k) == args.thread_id:
                d["issues"].pop(k) if heir is None else d["issues"].__setitem__(k, heir)  # a side thread becomes primary
        return e is not None

    print("Unlinked." if state.update_links(_mutate) else "Thread was not linked.")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    links = state.read_links()
    threads = links.get("threads") or {}
    for tid, i in threads.items():
        role = "primary" if links["issues"].get(i.get("issue_id")) == tid else "side"
        print(f"{i.get('issue_identifier') or i.get('issue_id')} <-> {tid} [{role}] (agent={i.get('agent_name') or i.get('agent_id')}, "
              f"cursor={i.get('last_synced_user_ordinal')}, reported_turns={len(i.get('reported_provider_turn_ids') or [])})")
    if not threads:
        print("No linked threads.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="t3tica", description="Multica <-> T3 Code bridge")
    sub = p.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("setup", help="one-step setup: login, pick project/agent, install the service, run doctor")
    pi.add_argument("--profile")
    pi.add_argument("--project-id", help="default T3 project id (`t3tica projects`)")
    pi.add_argument("--agent", help="fallback Multica agent id or name for T3->Multica mirrors")
    pi.add_argument("--mode", choices=["member", "agent"], help="member: no Multica agent needed (default prompt); agent: run via a Multica agent")
    pi.add_argument("--device", help="member mode: this machine's name for `t3 <name>: …` (default: hostname)")
    pi.add_argument("--access", choices=["personal", "shared"],
                    help="agent mode: personal = only you can run tasks here (enforced locally); shared = Multica's permission decides")
    pi.add_argument("--primary", action=argparse.BooleanOptionalAction, default=None, help="member mode: take bare `t3: …` on new issues")
    pi.add_argument("--lifecycle", choices=["follow-t3", "always"])
    pi.add_argument("--provider")
    pi.add_argument("--model")
    pi.add_argument("--bind", action="store_true", help="move the agent to this machine's runtime without asking")
    sub.add_parser("doctor", help="check binaries, auth, T3 server and config")
    sub.add_parser("run", help="run the sync loop in the foreground (agent mode also supervises the multica daemon)")
    ps = sub.add_parser("service", help="install/uninstall the login service that runs `t3tica run`")
    ps.add_argument("action", choices=["install", "uninstall"])
    pl = sub.add_parser("link", help="link an existing T3 thread to a Multica issue")
    pl.add_argument("thread_id")
    pl.add_argument("issue")
    pl.add_argument("--agent")
    pu = sub.add_parser("unlink", help="unlink a T3 thread")
    pu.add_argument("thread_id")
    sub.add_parser("list", help="list linked threads")
    sub.add_parser("projects", help="list T3 project ids")
    args = p.parse_args()

    if args.cmd == "run":
        return service.run()
    if args.cmd == "service":
        print(service.install() if args.action == "install" else service.uninstall())
        return 0
    return {"setup": cmd_setup, "doctor": cmd_doctor, "link": cmd_link, "unlink": cmd_unlink, "list": cmd_list, "projects": cmd_projects}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())

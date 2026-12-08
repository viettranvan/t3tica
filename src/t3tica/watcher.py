"""T3 -> Multica: prompts typed in a linked T3 thread become a Multica comment that triggers a mirror run."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import hashlib
import shutil
import tempfile
from pathlib import Path
from typing import Any

from . import config, state
from .state import get_new_user_messages, link_thread_to_issue, read_links, update_links

log = config.make_logger("t3tica.log", echo=sys.stdout.isatty())  # services already capture t3tica.log


def run_multica(cfg: dict[str, Any], args: list[str], *, stdin_text: str | None = None, timeout: int = 20) -> Any:
    cmd = [config.multica_bin(cfg) or "multica", *config.profile_args(cfg), *args]
    res = subprocess.run(cmd, input=stdin_text, text=True, encoding="utf-8", capture_output=True, timeout=timeout, check=True)
    out = res.stdout.strip()
    return json.loads(out) if out else None


# `multica ABC-35 fix the login bug` (also `@multica`, `/multica`, `#multica`, `multica:`) typed in an unlinked T3 thread.
START_RE = re.compile(r"^\s*[@/#]?multica\b[:\s]+([A-Za-z][A-Za-z0-9]*-\d+|[0-9a-f]{8}-[0-9a-f-]{27})\b", re.IGNORECASE)
# `multica done` on its own, typed in a linked thread: stop syncing that thread.
DONE_RE = re.compile(r"^\s*[@/#]?multica\b[:\s]+done\s*[.!]?\s*$", re.IGNORECASE)


def find_agent(cfg: dict[str, Any], ref: str) -> dict[str, Any] | None:
    return next((a for a in run_multica(cfg, ["agent", "list", "--output", "json"]) or [] if ref in (a.get("id"), a.get("name"))), None)


def link_started_threads(cfg: dict[str, Any]) -> None:
    """Link unlinked T3 threads whose prompt starts with `multica <issue>`; process_linked_threads then mirrors that prompt."""
    top = state.max_turn_item_rowid()
    links = read_links()
    seen = links.get("scan_rowid")
    if seen is None or seen > top:  # first run, or T3 rebuilt its tables: only look at messages from now on
        update_links(lambda d: d.__setitem__("scan_rowid", top))
        return
    for msg in state.user_messages_after_rowid(seen):
        if DONE_RE.match(msg["text"]):  # runs before the mirror pass, so this prompt itself is never synced
            ident = (links["threads"].get(msg["thread_id"]) or {}).get("issue_identifier")
            if state.unlink_thread(msg["thread_id"]):
                links = read_links()
                log(f"Unlinked T3 thread {msg['thread_id']} from {ident} (`multica done`)")
            continue
        m = START_RE.match(msg["text"])
        if m and msg["thread_id"] not in links["threads"]:
            try:
                issue = run_multica(cfg, ["issue", "get", m[1], "--output", "json"])
                if state.issue_closed(issue):
                    log(f"Not linking T3 thread {msg['thread_id']}: {issue.get('identifier')} is {issue.get('status')}")
                    continue
                agent = {"id": None, "name": None}  # member mode: you post the comments yourself
                if cfg.get("mode") != "member":
                    agent = (find_agent(cfg, issue["assignee_id"]) if issue.get("assignee_type") == "agent" else None) or \
                        {"id": cfg.get("agent_id"), "name": cfg.get("agent_name")}
                if cfg.get("mode") != "member" and not agent["id"]:
                    raise ValueError("issue has no agent assignee and no agent in config (`t3tica setup`)")
                # Cursor just before this prompt so it is mirrored to the issue like any later prompt.
                link_thread_to_issue(msg["thread_id"], issue["id"], issue_identifier=issue.get("identifier"), agent_id=agent["id"],
                                     agent_name=agent["name"], workspace_id=issue.get("workspace_id"),
                                     last_synced_user_ordinal=msg["ordinal"] - 1)
                links = read_links()
                log(f"Linked T3 thread {msg['thread_id']} -> {issue.get('identifier')} (started from T3, agent={agent['name'] or 'none, member mode'})")
            except Exception as exc:
                log(f"Cannot start {m[1]} from T3 thread {msg['thread_id']}: {exc}")
    if top > seen:  # rows past `top` are rechecked next tick; linked threads are skipped
        update_links(lambda d: d.__setitem__("scan_rowid", top))


def unlink_closed_issues(cfg: dict[str, Any]) -> None:
    """Stop syncing every thread of an issue that is done or cancelled; `multica <KEY>` links a thread again once it reopens."""
    threads = read_links().get("threads") or {}
    for issue_id in {i.get("issue_id") for i in threads.values()} - {None, ""}:
        try:
            issue = run_multica(cfg, ["issue", "get", issue_id, "--output", "json"]) or {}
        except subprocess.CalledProcessError as exc:
            if "not found" not in (exc.stderr or "").lower():  # network or auth trouble: keep the links
                log(f"Cannot check status of issue {issue_id}: {(exc.stderr or str(exc)).strip()[:200]}")
                continue
            issue = {"status": "deleted", "status_category": "cancelled"}
        except Exception as exc:
            log(f"Cannot check status of issue {issue_id}: {exc}")
            continue
        if state.issue_closed(issue):
            tids = [t for t, i in threads.items() if i.get("issue_id") == issue_id]
            for tid in tids:
                state.unlink_thread(tid)
            log(f"Unlinked {issue.get('identifier') or issue_id} ({issue.get('status')}): threads {', '.join(tids)}")


def has_active_issue_run(cfg: dict[str, Any], issue_id: str) -> bool:
    try:
        runs = run_multica(cfg, ["issue", "runs", issue_id, "--active", "--output", "json"])
        return isinstance(runs, list) and len(runs) > 0
    except Exception:
        return False


def quote(text: str, limit: int) -> str:
    preview = "\n".join(f"> {ln.rstrip()}" if ln.strip() else ">" for ln in text[:limit].splitlines())
    return preview + ("\n> ..." if len(text) > limit else "")


def mirror_comment(mirror_id: str, text: str, agent_id: str, agent_name: str) -> str:
    return f"[T3_MIRROR:{mirror_id}] Prompted from T3 Code:\n\n{quote(text, len(text))}\n\n[@{agent_name}](mention://agent/{agent_id})"


def stage_attachments(cfg: dict[str, Any], attachments: list[dict], directory: Path) -> tuple[list[str], list[str]]:
    root = (config.t3_home(cfg) / "userdata" / "attachments").resolve()
    args, missing = [], []
    for index, attachment in enumerate(attachments):
        name = Path(attachment.get("name") or "attachment").name
        attachment_id = attachment.get("id") or ""
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", attachment_id):
            missing.append(name)
            continue
        source = next((p for p in root.glob(f"{attachment_id}.*")
                       if not p.is_symlink() and p.is_file()), root / attachment_id)
        if not source.is_file() or source.is_symlink() or name in ("", ".", ".."):
            missing.append(name)
            continue
        target = directory / str(index) / name
        target.parent.mkdir()
        shutil.copyfile(source, target)
        args += ["--attachment", str(target)]
    return args, missing


def process_linked_threads(cfg: dict[str, Any]) -> None:
    now = time.time()
    for tid, info in (read_links().get("threads") or {}).items():
        issue_id = info.get("issue_id")
        if not issue_id:
            continue
        new_msgs = get_new_user_messages(tid, int(info.get("last_synced_user_ordinal") or 0))
        for msg in new_msgs:
            text = msg["text"].strip()
            ordinal = msg["ordinal"]
            # Prompts the bridge itself sent into T3 are not mirrored back.
            if text.startswith("[Multica-T3 Bridge") or now < float(info.get("bridge_sending_until") or 0):
                link_thread_to_issue(tid, issue_id, last_synced_user_ordinal=ordinal)
                log(f"Skipped bridge-originated message on {tid} ordinal={ordinal}")
                continue
            if has_active_issue_run(cfg, issue_id):
                log(f"Deferring mirror for {tid} ordinal={ordinal}: issue {issue_id} has an active run")
                break
            aid = info.get("agent_id") or cfg.get("agent_id")
            aname = info.get("agent_name") or cfg.get("agent_name") or "agent"
            if not aid:
                log(f"Cannot mirror {tid} ordinal={ordinal}: no agent_id on link or in config")
                break
            mirror_id = hashlib.sha256(f"{tid}:{msg['turn_item_id']}".encode()).hexdigest()[:24]

            def _register(d: dict[str, Any]) -> None:
                d["mirror_requests"].setdefault(mirror_id, {
                    "mirror_id": mirror_id, "thread_id": tid, "issue_id": issue_id,
                    "turn_start_ordinal": ordinal, "run_id": msg.get("run_id"),
                    "trigger_comment_id": None, "created_at": time.time(),
                })

            update_links(_register)
            try:
                with tempfile.TemporaryDirectory(prefix="t3tica-upload-") as directory:
                    args, missing = stage_attachments(cfg, msg["attachments"], Path(directory))
                    body = mirror_comment(mirror_id, text, aid, aname)
                    if len(body.encode()) > 64000:
                        prompt_file = Path(directory) / "t3-prompt.txt"
                        prompt_file.write_text(text, encoding="utf-8")
                        args += ["--attachment", str(prompt_file)]
                        body = mirror_comment(mirror_id, "Full prompt in t3-prompt.txt.", aid, aname)
                    if missing:
                        body += "\n\nUnavailable T3 attachments: " + ", ".join(missing)
                    res = run_multica(cfg, [
                        "issue", "comment", "add", issue_id, "--content-stdin", "--output", "json",
                        "--idempotency-key", f"t3tica-mirror-{mirror_id}", "--allow-external-file", *args,
                    ], stdin_text=body, timeout=60)
                cid = res.get("id") if isinstance(res, dict) else None
                if not cid:
                    raise RuntimeError("Multica did not acknowledge the mirror comment")
                update_links(lambda d: d["mirror_requests"].get(mirror_id, {}).update(trigger_comment_id=cid))
                state.remember_comment_thread(cid, tid)
                link_thread_to_issue(tid, issue_id, last_synced_user_ordinal=ordinal)
                log(f"Triggered mirror run: mirror_id={mirror_id} thread={tid} issue={info.get('issue_identifier') or issue_id} "
                    f"ordinal={ordinal} comment_id={cid}")
            except Exception as exc:
                log(f"ERROR posting mirror comment for {tid} ordinal={ordinal}: {exc}")
            break

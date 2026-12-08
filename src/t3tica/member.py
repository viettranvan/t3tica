"""Member mode: sync linked T3 threads with Multica issues as the logged-in user, without a Multica agent or daemon.

T3 -> Multica: each prompt in a linked thread is posted as your comment; T3's answer is posted as a reply when its run ends.
Multica -> T3: only YOUR comments starting with `t3 <device>:` (that machine) or `t3:` (the machine that last worked on the
issue, else your primary machine) are sent to the issue's T3 thread (a new thread if unlinked): a reply under a prompt posted from a side thread goes to
that thread, everything else to the issue's primary thread.
While T3 runs, a "running" reply sits under the prompt; it is edited into T3's answer when the run ends.
"""
from __future__ import annotations

import json
import re
import socket
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any

from . import config, state
from .bridge import derive_title, resolve_project_id
from .state import get_new_user_messages, link_thread_to_issue, read_links, update_links
from .watcher import log, quote, run_multica

FROM_MULTICA = "[Multica-T3 Bridge"  # prefix of prompts t3tica itself sends into T3; never echoed back as a prompt comment
DONE = ("completed", "failed", "interrupted", "cancelled", "rolled_back")
_me: str | None = None


# `t3: …`, `t3 mac: …`, `t3-mac: …`. No `@`: in Multica that reads as a mention/assign. The colon is required.
TRIGGER_RE = re.compile(r"^\s*t3(?:[\s-]+([a-z0-9][\w-]*))?\s*:\s*(.+)", re.IGNORECASE | re.DOTALL)
# Device stamp on every comment t3tica posts, so a bare `t3:` goes back to the machine that last worked on the issue.
STAMP_RE = re.compile(r"^\[(?:T3_PROMPT|Synced from T3 Code) @([\w-]+)\]")


def device(cfg: dict[str, Any]) -> str:
    return (cfg.get("device") or socket.gethostname().split(".")[0]).lower()


def last_device(comments: list[dict[str, Any]], before: str = "~") -> str | None:
    """Device of the newest stamp older than `before`, so every machine routes a comment the same way whenever it polls."""
    stamps = [(c.get("created_at") or "", m[1].lower()) for c in comments
              if (m := STAMP_RE.match(c.get("content") or "")) and (c.get("created_at") or "") < before]
    return max(stamps)[1] if stamps else None


def my_user_id(cfg: dict[str, Any]) -> str:
    global _me
    if not _me:
        _me = run_multica(cfg, ["user", "profile", "get", "--output", "json"])["id"]
    return _me


def _t3(cfg: dict[str, Any], args: list[str], stdin: str) -> str:
    t3 = config.t3_bin(cfg) or "t3"
    return subprocess.run([t3, *args], input=stdin, text=True, encoding="utf-8", capture_output=True, check=True, timeout=120).stdout


def _post(cfg: dict[str, Any], issue_id: str, body: str, parent: str | None = None, key: str | None = None) -> str | None:
    args = ["issue", "comment", "add", issue_id, "--content-stdin", "--output", "json"]
    args += ["--parent", parent] if parent else []
    args += ["--idempotency-key", key] if key else []
    try:
        res = run_multica(cfg, args, stdin_text=body)
    except ValueError:  # posted, but the CLI printed something other than JSON
        return None
    return res.get("id") if isinstance(res, dict) else None


def _edit(cfg: dict[str, Any], comment_id: str, body: str) -> bool:
    """Replace our "running" comment (revision 1); False if it was deleted or edited by someone, so the caller posts anew."""
    try:
        run_multica(cfg, ["issue", "comment", "update", comment_id, "--content-stdin", "--expected-revision", "1",
                          "--output", "json"], stdin_text=body)
        return True
    except (subprocess.CalledProcessError, ValueError):
        return False


def _usage_line(tid: str) -> str:
    links = read_links()
    reported = set(((links.get("threads") or {}).get(tid) or {}).get("reported_provider_turn_ids") or [])
    model_usage, totals, newly = state.collect_t3_delta_usage(tid, reported)
    update_links(lambda d: d["threads"].get(tid, {}).__setitem__(
        "reported_provider_turn_ids", sorted(reported | set(newly))))
    if not model_usage:
        return ""
    return (f"\n\n_T3 Code · {', '.join(model_usage)} · {totals['input_tokens']:,} in · {totals['output_tokens']:,} out · "
            f"{totals['cache_read_input_tokens'] + totals['cache_creation_input_tokens']:,} cache tokens_")


def sync_t3_to_multica(cfg: dict[str, Any]) -> None:
    for tid, info in (read_links().get("threads") or {}).items():
        issue_id = info.get("issue_id")
        if not issue_id:
            continue
        for msg in get_new_user_messages(tid, int(info.get("last_synced_user_ordinal") or 0)):
            from_multica = msg["text"].startswith(FROM_MULTICA)

            def _register(d: dict[str, Any], msg=msg, from_multica=from_multica) -> str | None:
                # Advance the cursor before posting so a crash never posts the same prompt twice.
                e = d["threads"][tid]
                e["last_synced_user_ordinal"] = msg["ordinal"]
                parent = e["pending_parents"].pop(0) if from_multica and e.get("pending_parents") else None
                e.setdefault("replies", []).append({"turn_item_id": msg["turn_item_id"], "parent": parent})
                return parent

            update_links(_register)
            if not from_multica:
                cid = _post(cfg, issue_id, f"[T3_PROMPT @{device(cfg)}] Prompted from T3 Code:\n\n{quote(msg['text'], 4000)}",
                            key=f"t3tica-prompt-{msg['turn_item_id']}")
                update_links(lambda d, msg=msg, cid=cid: [r.update(parent=cid) for r in d["threads"][tid]["replies"]
                                                          if r["turn_item_id"] == msg["turn_item_id"]])
                state.remember_comment_thread(cid, tid)
                log(f"Posted T3 prompt to {info.get('issue_identifier') or issue_id} thread={tid} ordinal={msg['ordinal']}")

        stamp = f"[Synced from T3 Code @{device(cfg)}]"
        for r in list(((read_links().get("threads") or {}).get(tid) or {}).get("replies") or []):
            status, text = state.user_message_reply(r["turn_item_id"])
            if status not in DONE:
                if "status_id" not in r:  # show the run is under way until the answer replaces this comment
                    sid = _post(cfg, issue_id, f"{stamp}\n\n_⏳ Running in T3 Code…_", parent=r.get("parent"),
                                key=f"t3tica-status-{r['turn_item_id']}")
                    update_links(lambda d, r=r, sid=sid: [x.update(status_id=sid) for x in d["threads"][tid]["replies"]
                                                          if x["turn_item_id"] == r["turn_item_id"]])
                continue
            body = text.strip() or f"(T3 run ended with status {status} and no text reply)"
            if len(body) > 15000:
                body = body[:15000] + "\n\n...(truncated; full reply is in the T3 Code thread)"
            if status != "completed":
                body = f"**T3 run {status}.**\n\n{body}"
            final = f"{stamp}\n\n{body}{_usage_line(tid)}"
            if not (r.get("status_id") and _edit(cfg, r["status_id"], final)):
                _post(cfg, issue_id, final, parent=r.get("parent"), key=f"t3tica-reply-{r['turn_item_id']}")
            update_links(lambda d, r=r: d["threads"][tid]["replies"].remove(r))
            log(f"Posted T3 reply to {info.get('issue_identifier') or issue_id} thread={tid} status={status}")


def _send_to_t3(cfg: dict[str, Any], issue: dict[str, Any], comment_id: str, text: str, comments: list[dict[str, Any]]) -> None:
    ident = issue.get("identifier") or issue["id"]
    if state.issue_closed(issue):
        _post(cfg, issue["id"], f"t3tica: {ident} is {issue.get('status')}, so this was not sent to T3 Code. Reopen the issue to continue.",
              parent=comment_id, key=f"t3tica-closed-{comment_id}")
        log(f"Not sending comment {comment_id}: {ident} is {issue.get('status')}")
        return
    tid = state.thread_for_comment(issue["id"], comment_id, comments)
    header = f"{FROM_MULTICA} · {ident}]\n"
    if tid:
        update_links(lambda d: d["threads"][tid].setdefault("pending_parents", []).append(comment_id))
        _t3(cfg, ["thread", "send", tid, "-"], header + text)
        log(f"Sent Multica comment {comment_id} on {ident} to T3 thread {tid}")
        return
    meta = run_multica(cfg, ["issue", "get", issue["id"], "--output", "json"]) or {}
    combined = f"{ident}\n{meta.get('title') or ''}\n{meta.get('description') or ''}\n{text}"
    project = resolve_project_id(combined, cfg.get("project_map") or {}, cfg.get("default_project_id") or "")
    if not project:
        raise RuntimeError("no T3 project: set default_project_id (`t3tica setup`)")
    prompt = (f"{header}- Issue: {ident} — {meta.get('title') or ''}\n- Started by your Multica comment {comment_id}.\n\n"
              f"{(meta.get('description') or '').strip()[:6000]}\n\n---\n{text}")
    args = ["thread", "start", "--provider", cfg["provider"], "--model", cfg["model"]]
    for opt in cfg.get("options") or []:
        args += ["--option", opt]
    tid = json.loads(_t3(cfg, [*args, "--title", derive_title(text, meta), "--json", project, "-"], prompt))["threadId"]
    link_thread_to_issue(tid, issue["id"], issue_identifier=meta.get("identifier"), workspace_id=meta.get("workspace_id"))
    update_links(lambda d: d["threads"][tid].__setitem__("pending_parents", [comment_id]))
    log(f"Started T3 thread {tid} for {ident} from Multica comment {comment_id}")


def poll_multica(cfg: dict[str, Any]) -> None:
    """Send your new `t3:` comments addressed to this machine to T3. Cursor = newest issue updated_at seen (server clock), so local clock skew is harmless."""
    links = read_links()
    cursor = links.get("member_cursor")
    if not cursor:  # first run: only comments from now on
        update_links(lambda d: d.__setitem__("member_cursor", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
        return
    since = (datetime.fromisoformat(cursor.replace("Z", "+00:00")) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    until = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # shortcut: first 100 updated issues only; page with --offset if a workspace sees >100 updates per poll.
    res = run_multica(cfg, ["issue", "list", "--updated-since", since, "--updated-until", until, "--limit", "100",
                            "--output", "json", "--fields", "id,identifier,updated_at,status,status_category"]) or {}
    issues = res.get("issues") or []
    if not issues:
        return
    me = my_user_id(cfg)
    done = set(links.get("member_seen_comments") or [])
    mine = device(cfg)
    for issue in issues:
        history = None
        for c in run_multica(cfg, ["issue", "comment", "list", issue["id"], "--since", since, "--output", "json"]) or []:
            # Security boundary: only the logged-in member's own comments ever reach T3.
            if c["id"] in done or c.get("author_type") != "member" or c.get("author_id") != me:
                continue
            m = TRIGGER_RE.match(c.get("content") or "")
            if not m:
                continue
            if (m[1] is None or c.get("parent_id")) and history is None:
                history = run_multica(cfg, ["issue", "comment", "list", issue["id"], "--full", "--output", "json"]) or []
            target = (m[1] or last_device(history, c.get("created_at") or "~") or "").lower()
            if target != mine and not (not target and cfg.get("primary")):
                continue
            done.add(c["id"])
            update_links(lambda d, cid=c["id"]: d.__setitem__("member_seen_comments", ((d.get("member_seen_comments") or []) + [cid])[-200:]))
            try:
                _send_to_t3(cfg, issue, c["id"], m[2].strip(), history or [])
            except Exception as exc:
                log(f"Cannot send comment {c['id']} on {issue.get('identifier')} to T3: {exc}")
    newest = max(i["updated_at"] for i in issues)
    update_links(lambda d: d.__setitem__("member_cursor", max(newest, d.get("member_cursor") or "")))

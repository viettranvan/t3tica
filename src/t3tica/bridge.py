"""Claude-CLI stand-in for the multica daemon (MULTICA_CLAUDE_PATH): runs each task as a T3 Code thread.

Speaks Claude's stream-json protocol on stdin/stdout. Any other invocation (e.g. `--version`) is passed to
the real Claude CLI.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import config
from .state import (
    collect_t3_delta_usage,
    get_run_status,
    get_thread_latest_user_ordinal,
    get_thread_max_ordinal,
    get_turn_items,
    issue_closed,
    link_thread_to_issue,
    read_links,
    subagent_results,
    t3_thread_exists,
    thread_for_comment,
    update_links,
)

log = config.make_logger("bridge.log")
CFG: dict[str, Any] = {}
FALLBACK_CLAUDE_VERSION = "2.1.337 (Claude Code)"
ENV_FILE_NAME = ".t3tica_env.sh"


def emit(obj: dict[str, Any]) -> None:
    # No session_id to multica: a stored one makes the next run a --resume, and multica then
    # distrusts result.modelUsage (drops output tokens). The issue->thread link table resumes T3.
    obj.pop("session_id", None)
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def get_arg(argv: list[str], flag: str) -> str | None:
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def is_stream_json(argv: list[str]) -> bool:
    return get_arg(argv, "--output-format") == "stream-json"


def multica_cli() -> str:
    return os.environ.get("MULTICA_CLI_PATH") or config.multica_bin(CFG) or "multica"


def t3() -> str:
    found = config.t3_bin(CFG)
    if not found:
        raise RuntimeError("t3 CLI not found; set t3_bin in t3tica config")
    return found


def build_subagent_override_note() -> str:
    raw = (os.environ.get("T3_BRIDGE_SUBAGENT_OVERRIDE") or CFG.get("subagent_override") or "").strip()
    if not raw or raw in ("0", "false", "off"):
        return ""
    parts = [p.strip() for p in raw.split(":")]
    sp, sm, sopt = (parts + ["", "", ""])[:3]
    if not sp or not sm:
        log(f"subagent_override ignored, expected provider:model[:options], got {raw!r}")
        return ""
    opt_clause = f" with options `{sopt}`" if sopt else ""
    return (
        f"- Subagent model override (ACTIVE FOR THIS RUN): Ignore `shared/subagents.md` Claude defaults "
        f"(`sonnet`, `opus`, `claudeAgent`) and ignore other providers. "
        f"For ALL `gather`, `analyse`, and review subagents, use `{sp}` / `{sm}`{opt_clause} "
        f"(use native `invoke_subagent` if matching your current provider/model/settings, otherwise `delegate_task`).\n"
    )


def resolve_provider_model() -> tuple[str, str, list[str]]:
    provider = os.environ.get("T3_BRIDGE_PROVIDER") or CFG["provider"]
    model = os.environ.get("T3_BRIDGE_MODEL") or CFG["model"]
    if "T3_BRIDGE_OPTIONS" in os.environ:
        opts = [o.strip() for o in os.environ["T3_BRIDGE_OPTIONS"].split(",") if "=" in o]
    else:
        opts = list(CFG.get("options") or [])
    return provider, model, opts


def has_task_auth() -> bool:
    # multica >= 0.14 omits MULTICA_TOKEN and points its CLI at a JSON overlay file instead.
    return bool(os.environ.get("MULTICA_TOKEN") or os.environ.get("MULTICA_TASK_ENV_FILE"))


def write_task_env_file() -> Path | None:
    """Persist task-scoped MULTICA_* env (incl. token) outside workdir so T3 shells can source it."""
    exported = {k: v for k, v in os.environ.items() if (k.startswith('MULTICA_') and k != "MULTICA_CLAUDE_PATH") or k == "CLAUDE_CONFIG_DIR"}
    if not has_task_auth():
        return None
    cwd = Path.cwd()
    env_path = (cwd.parent if cwd.name == "workdir" else cwd) / ENV_FILE_NAME
    try:
        env_path.write_text("".join(f"export {k}={shlex.quote(v)}\n" for k, v in sorted(exported.items())), encoding="utf-8", newline="\n")
        os.chmod(env_path, 0o600)
        log(f"Wrote task env file={env_path} keys={sorted(exported)}")
        return env_path
    except OSError as exc:
        log(f"write_task_env_file error: {exc}")
        return None


def extract_issue_id(prompt: str) -> str | None:
    if os.environ.get("MULTICA_ISSUE_ID"):
        return os.environ["MULTICA_ISSUE_ID"].strip()
    ctx_path = Path.cwd() / ".multica" / "daemon_task_context.json"
    try:
        ctx = json.loads(ctx_path.read_text(encoding="utf-8"))
        if ctx.get("issue_id"):
            return str(ctx["issue_id"]).strip()
    except (OSError, ValueError):
        pass
    for pat in (r"assigned issue ID is:\s*([0-9a-f-]{36})", r"issue\s+(?:get|comment\s+\w+|status|update)\s+([0-9a-f-]{36})"):
        m = re.search(pat, prompt, re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def fetch_issue_meta(issue_id: str | None) -> dict[str, Any]:
    if not issue_id or not has_task_auth():
        return {}
    try:
        res = subprocess.run([multica_cli(), "issue", "get", issue_id, "--output", "json"], text=True, encoding="utf-8", capture_output=True, timeout=15, check=True)
        data = json.loads(res.stdout)
        if isinstance(data, dict):
            log(f"Fetched issue meta id={issue_id} identifier={data.get('identifier')}")
            return data
    except Exception as exc:
        log(f"fetch_issue_meta error: {exc}")
    return {}


def caller_refusal(issue_id: str | None) -> str | None:
    """Owner-only guard enforced on this machine (Multica's private permission has been bypassed in practice).

    Every live run of this agent on the issue must be started (initiator) and originated (originator) by the agent's owner.
    Returns why the task is refused, or None. Fails closed: anything unverifiable is refused.
    """
    if not CFG.get("owner_only", True):
        return None
    aid = os.environ.get("MULTICA_AGENT_ID")
    if aid != CFG.get("agent_id"):  # e.g. an old or restored agent still bound to this runtime
        return f"agent {os.environ.get('MULTICA_AGENT_NAME') or aid} is not this machine's agent ({CFG.get('agent_name') or 'none set'})"
    if not issue_id or not aid:
        return "cannot verify who started this task (no issue or agent id); chat tasks are not supported with owner_only"
    try:
        def cli(*args: str) -> Any:
            return json.loads(subprocess.run([multica_cli(), *args, "--output", "json"], text=True, encoding="utf-8",
                                             capture_output=True, timeout=15, check=True).stdout)
        owner = cli("agent", "get", aid)["owner_id"]
        live = [r for r in cli("issue", "runs", issue_id, "--active") or [] if r.get("agent_id") == aid]
    except Exception as exc:
        return f"cannot verify who started this task: {exc}"
    if not live:
        return "cannot verify who started this task: no active run of this agent on the issue"
    for r in live:
        att = r.get("attribution") or {}
        people = [att.get(k) or {} for k in ("initiator", "originator")]
        if any(p.get("id") != owner for p in people):
            who = ", ".join(sorted({p.get("name") or p.get("id") or "unknown" for p in people}))
            return f"this agent only takes work from its owner; run {r.get('id')} was started by {who}"
    return None


def resolve_project_id(text: str, project_map: dict[str, str], default: str) -> str:
    if project_map:
        m = re.search(r"\b(" + "|".join(map(re.escape, project_map)) + r")-\d+\b", text)
        if m:
            return project_map[m.group(1)]
    return default


def trigger_comment_id(prompt: str, issue_id: str | None) -> str | None:
    """The comment that triggered this run: the daemon tells the agent to reply with `--parent <it>`."""
    m = re.search(r"comment add \S+ --parent ([0-9a-f-]{36})", prompt)
    return m.group(1) if m and issue_id else None


def issue_comments(issue_id: str) -> list[dict[str, Any]]:
    try:
        res = subprocess.run([multica_cli(), "issue", "comment", "list", issue_id, "--full", "--output", "json"],
                             text=True, encoding="utf-8", capture_output=True, timeout=20, check=True)
        out = json.loads(res.stdout or "[]")
        return out if isinstance(out, list) else []
    except Exception as exc:  # routing then falls back to the issue's primary thread
        log(f"comment list {issue_id} failed: {exc}")
        return []


def derive_title(prompt: str, issue_meta: dict[str, Any]) -> str:
    ident, ititle = issue_meta.get("identifier") or "", issue_meta.get("title") or ""
    if ident and ititle:
        return f"[{ident}] {ititle}"[:80]
    for line in prompt.splitlines():
        s = line.strip().lstrip("#*- ").strip()
        if s and not s.startswith("[Multica-T3 Bridge"):
            return (f"[{ident}] {s}" if ident else s)[:80]
    return ident or "Multica task"


def extract_user_text(frame: dict[str, Any]) -> str:
    msg = frame.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                (c.get("text", "") if isinstance(c, dict) and c.get("type") == "text" else c) for c in content if isinstance(c, (dict, str))
            )
    return frame["content"] if isinstance(frame.get("content"), str) else ""


def _assistant(model: str, seq: list[int], content: list[dict[str, Any]], **extra: Any) -> None:
    seq[0] += 1
    emit({"type": "assistant", "message": {"id": f"msg_{seq[0]}", "role": "assistant", "model": model, "content": content, **extra}})


def poll_t3_turn_items(thread_id, model, seen, text_lens, seq, *, min_ordinal=0, run_id_filter=None) -> str:
    """Stream tool calls, reasoning and assistant text of the current turn to multica."""
    last_assistant = ""
    for _ordinal, item_id, itype, istatus, row_run_id, raw in get_turn_items(thread_id, min_ordinal):
        if run_id_filter and row_run_id and row_run_id != run_id_filter:
            continue
        if itype in ("checkpoint", "thread_created"):
            continue
        try:
            p = json.loads(raw)
        except ValueError:
            continue
        if itype == "user_message":
            # A prompt typed in T3 mid-run belongs to its own mirror run, which reports its answer.
            if not run_id_filter and not (p.get("text") or "").startswith("[Multica-T3 Bridge"):
                break
            continue

        if itype == "assistant_message":
            full = p.get("text") or ""
            prev = text_lens.get(item_id, 0)
            if len(full) > prev:
                text_lens[item_id] = len(full)
                _assistant(model, seq, [{"type": "text", "text": full[prev:]}])
            if full:
                last_assistant = full
            continue

        prev_status = seen.get(item_id)
        if prev_status == istatus:
            continue
        if itype == "reasoning":
            continue
        if itype not in ("command_execution", "dynamic_tool", "file_change", "subagent"):
            seen[item_id] = istatus
            continue

        tool_use_id = f"toolu_{item_id}"
        if prev_status is None:
            if itype == "command_execution":
                tname, tinput = "Bash", {"command": (p.get("input") or p.get("command") or "")[:1000]}
            elif itype == "dynamic_tool":
                tname, tinput = p.get("toolName") or p.get("title") or "Tool", {"input": str(p.get("input") or "")[:1000]}
            elif itype == "file_change":
                tname, tinput = "Edit", {"file_path": p.get("fileName") or p.get("title") or ""}
            else:
                tname, tinput = "Agent", {"description": p.get("title") or "Subagent", "model": p.get("providerInstanceId") or p.get("driver") or ""}
            _assistant(model, seq, [{"type": "tool_use", "id": tool_use_id, "name": tname, "input": tinput}])
        if istatus in ("completed", "failed", "error", "cancelled"):
            out = p.get("output") or p.get("result") or p.get("fileName") or f"status={istatus}"
            emit({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_use_id, "content": str(out)[:2000], "is_error": istatus != "completed"}
            ]}})
        seen[item_id] = istatus
    return last_assistant


def _t3(args: list[str], stdin: str | None = None) -> str:
    res = subprocess.run([t3(), *args], input=stdin, text=True, encoding="utf-8", capture_output=True, check=True, timeout=120)
    return res.stdout


def run_t3_start(project_id: str, provider: str, model: str, options: list[str], title: str, prompt: str) -> str:
    args = ["thread", "start", "--provider", provider, "--model", model]
    for opt in options:
        args += ["--option", opt]
    data = json.loads(_t3([*args, "--title", title, "--json", project_id, "-"], prompt))
    log(f"t3 thread start -> threadId={data.get('threadId')} project_id={project_id} title={title!r}")
    return data["threadId"]


def run_t3_send(thread_id: str, text: str) -> None:
    _t3(["thread", "send", thread_id, "-"], text)
    log(f"t3 thread send -> threadId={thread_id} len={len(text)}")


def post_mirror_reply_comment(issue_id: str, parent_comment_id: str | None, reply_text: str) -> None:
    if not issue_id or not reply_text.strip() or not has_task_auth():
        return
    cli = multica_cli()
    if parent_comment_id:  # the agent may already have replied itself
        try:
            res = subprocess.run([cli, "issue", "comment", "list", issue_id, "--thread", parent_comment_id, "--output", "json"],
                                 text=True, encoding="utf-8", capture_output=True, timeout=15, check=True)
            comments = json.loads(res.stdout)
            agent_id = os.environ.get("MULTICA_AGENT_ID")
            if isinstance(comments, list) and any(c.get("id") != parent_comment_id and (not agent_id or c.get("author_id") == agent_id) for c in comments):
                log(f"Mirror reply already exists under parent={parent_comment_id}; skipping")
                return
        except Exception as exc:
            log(f"Mirror comment check warning: {exc}")
    body = reply_text.strip()
    cmd = [cli, "issue", "comment", "add", issue_id, "--content-stdin", "--output", "json"]
    if parent_comment_id:
        cmd += ["--parent", parent_comment_id]
    try:
        with tempfile.TemporaryDirectory(prefix="t3tica-reply-") as directory:
            if len(body.encode()) > 64000:
                attachment = Path(directory) / "t3-result.txt"
                attachment.write_text(body, encoding="utf-8")
                cmd += ["--allow-external-file", "--attachment", str(attachment)]
                body = "Full result in t3-result.txt."
            subprocess.run(cmd, input=f"[Synced from T3 Code]\n\n{body}", text=True,
                           encoding="utf-8", capture_output=True, timeout=60, check=True)
        log(f"Posted mirror reply to issue={issue_id} parent={parent_comment_id}")
    except Exception as exc:
        log(f"post_mirror_reply_comment error: {exc}")


def record_reported_turns(thread_id: str, newly_reported: list[str]) -> None:
    # The sync cursor stays put: prompts typed in T3 while this run was active are still mirrored by the watcher.
    def _mutate(data: dict[str, Any]) -> None:
        e = data["threads"].get(thread_id)
        if not e:
            return
        e["reported_provider_turn_ids"] = sorted(set(e.get("reported_provider_turn_ids") or []) | set(newly_reported))
        e["bridge_sending_until"] = 0
        e["updated_at"] = time.time()

    update_links(_mutate)


def run_finished(turn_done: bool, th: dict[str, Any], bg_since: float | None, now: float, timeout: float) -> tuple[bool, float | None, str]:
    """(finished, bg_since, note). Background tasks hold the run only up to `timeout` s; a thread wait holds it always."""
    if not turn_done or th.get("blockedOnThreadWait"):
        return False, None, ""
    if not th.get("pendingBackgroundTasks"):
        return True, None, ""
    bg_since = bg_since if bg_since is not None else now
    if timeout > 0 and now - bg_since >= timeout:
        return True, bg_since, f"Background task still running in T3; Multica run ended after waiting {int(timeout)}s for it."
    return False, bg_since, ""


def passthrough(argv: list[str]) -> int:
    real = config.claude_bin(CFG)
    if real:
        return subprocess.run([real, *argv]).returncode
    if "--version" in argv or "-v" in argv:
        # shortcut: fixed version so multica's claude min-version gate passes on machines without Claude Code;
        # update when multica raises its floor.
        print(FALLBACK_CLAUDE_VERSION)
        return 0
    print("t3tica-bridge: real Claude CLI not found (set claude_bin in t3tica config)", file=sys.stderr)
    return 1


def main() -> int:
    global CFG
    CFG = config.load()
    argv = sys.argv[1:]
    if not is_stream_json(argv):
        return passthrough(argv)
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stdin.reconfigure(encoding="utf-8")

    start_ts = time.monotonic()
    provider, model, options = resolve_provider_model()
    task_env_file = write_task_env_file()
    log(f"START pid={os.getpid()} cwd={os.getcwd()} provider={provider} model={model} env_file={task_env_file} env_keys={sorted(k for k in os.environ if k.startswith('MULTICA_'))} argv={argv}")

    if os.environ.get("T3_BRIDGE_DRY_RUN") == "1":
        return dry_run(model)

    stop_flag = False

    def handle_sig(signum: int, _frame: Any) -> None:
        nonlocal stop_flag
        stop_flag = True
        log(f"SIGNAL {signum}")

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handle_sig)

    q: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def stdin_reader() -> None:
        try:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    q.put(json.loads(line))
                    log(f"STDIN FRAME: {line[:600]}")
                except ValueError as exc:
                    log(f"STDIN PARSE ERR: {exc} raw={line[:200]}")
        finally:
            q.put(None)

    threading.Thread(target=stdin_reader, daemon=True).start()

    thread_id: str | None = None
    start_ordinal = 0
    mirror_mode = False
    mirror_id_active = mirror_run_id = mirror_issue_id = mirror_parent_comment_id = None
    seen_items: dict[str, str] = {}
    text_lens: dict[str, int] = {}
    seq = [0]
    last_assistant_text = ""
    stdin_eof = False
    warned_pending = False
    bg_since: float | None = None
    agent_id = os.environ.get("MULTICA_AGENT_ID")
    agent_name = os.environ.get("MULTICA_AGENT_NAME")

    def init_frame() -> None:
        emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), "model": model})

    while not stop_flag:
        while True:
            try:
                frame = q.get(timeout=0.1 if thread_id is None else 0.05)
            except queue.Empty:
                break
            if frame is None:
                stdin_eof = True
                break
            ftype = frame.get("type")
            if ftype == "control_request":
                emit({"type": "control_response", "response": {"subtype": "success", "request_id": frame.get("request_id", ""),
                      "response": {"commands": [], "output_style": "default", "available_output_styles": ["default"]}}})
                if (frame.get("request") or {}).get("subtype") == "interrupt":
                    stop_flag = True
                    log("Received interrupt control_request from multica")
                    break
                continue
            if ftype != "user":
                continue
            text = extract_user_text(frame)
            if not text:
                continue
            if thread_id is None and frame.get("uuid"):
                # Claude Code >= 2.1.206 acks each prompt by uuid; multica drops the result of an unacked prompt.
                emit({"type": "command_lifecycle", "command_uuid": frame["uuid"], "state": "started"})

            if thread_id is None and (refusal := caller_refusal(extract_issue_id(text))):
                log(f"REFUSED: {refusal}")
                emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "duration_ms": int((time.monotonic() - start_ts) * 1000), "result": f"Refused by t3tica: {refusal}"})
                return 1

            if thread_id is not None:  # steer an in-flight turn
                if not mirror_mode:
                    try:
                        link_thread_to_issue(thread_id, extract_issue_id(text) or "", bridge_sending_until=time.time() + 20.0)
                        run_t3_send(thread_id, f"[Multica-T3 Bridge · Steer]\n{text}")
                    except Exception as exc:
                        log(f"t3 send steer error: {exc}")
                continue

            # A run triggered by the watcher to mirror a turn the user started in T3.
            m_mirror = re.search(r"\[T3_MIRROR:([a-zA-Z0-9_-]+)\]", text)
            mreq = ((read_links().get("mirror_requests") or {}).get(m_mirror.group(1)) or {}) if m_mirror else {}
            if mreq and t3_thread_exists(mreq.get("thread_id", "")):
                mirror_mode = True
                mirror_id_active = m_mirror.group(1)
                thread_id = mreq["thread_id"]
                start_ordinal = int(mreq.get("turn_start_ordinal") or 0)
                mirror_run_id = mreq.get("run_id")
                mirror_issue_id = mreq.get("issue_id") or extract_issue_id(text)
                m_par = re.search(r"--parent\s+([0-9a-f-]{36})", text)
                mirror_parent_comment_id = (m_par.group(1) if m_par else None) or mreq.get("trigger_comment_id")
                log(f"MIRROR MODE mid={mirror_id_active} threadId={thread_id} start_ordinal={start_ordinal} run_id={mirror_run_id}")
                init_frame()
                continue

            issue_id = extract_issue_id(text)
            meta = fetch_issue_meta(issue_id)
            if issue_closed(meta):
                log(f"REFUSED: {meta.get('identifier')} is {meta.get('status')}")
                emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "duration_ms": int((time.monotonic() - start_ts) * 1000),
                      "result": f"Refused by t3tica: {meta.get('identifier')} is {meta.get('status')}. Reopen the issue to continue in T3 Code."})
                return 1
            combined = "\n".join(str(meta.get(k) or "") for k in ("identifier", "title", "description")) + "\n" + text
            proj_id = resolve_project_id(combined, CFG.get("project_map") or {}, CFG.get("default_project_id") or "")
            subagent_note = build_subagent_override_note()
            env_note = (
                f"- Multica CLI auth helper: BEFORE running ANY `multica` CLI command, load task-scoped credentials in the "
                f"same command: `set -a && . \"{task_env_file.as_posix()}\" && set +a && multica ...`. (Never print or echo MULTICA_TOKEN.)\n"
                if task_env_file else ""
            )
            issue_note = f"- Issue: {meta.get('identifier')} — {meta.get('title')}\n" if meta.get("identifier") else ""
            trig = trigger_comment_id(text, issue_id)
            mapped = thread_for_comment(issue_id, trig, issue_comments(issue_id) if trig else []) if issue_id else None
            link_kw = dict(issue_identifier=meta.get("identifier"), agent_id=agent_id or meta.get("assignee_id"), agent_name=agent_name,
                           workspace_id=os.environ.get("MULTICA_WORKSPACE_ID") or meta.get("workspace_id"),
                           bridge_sending_until=time.time() + 20.0)
            try:
                if mapped and t3_thread_exists(mapped):
                    thread_id = mapped
                    start_ordinal = get_thread_max_ordinal(thread_id)
                    link_thread_to_issue(thread_id, issue_id or "", last_synced_user_ordinal=start_ordinal, **link_kw)
                    run_t3_send(thread_id, f"[Multica-T3 Bridge · Follow-up]\n- Multica task cwd: {os.getcwd()}\n{env_note}{subagent_note}\n{text}")
                else:
                    if not proj_id:
                        raise RuntimeError("no T3 project: set default_project_id in t3tica config (see `t3tica projects`)")
                    wrapped = (
                        "[Multica-T3 Bridge · Autonomous mode]\n"
                        f"{issue_note}- Multica task cwd: {os.getcwd()}\n{env_note}"
                        "- Do NOT stop for AskUserQuestion or confirmation prompts.\n"
                        "- Execute autonomously (using delegate_task or invoke_subagent when the skill calls for it), "
                        "and post any required comments/attachments back to the Multica issue if instructed below.\n"
                        "- For handoff, summarize decisions, short rationale, rejected alternatives and open points when relevant.\n"
                        f"{subagent_note}\n{text}"
                    )
                    start_ordinal = 0
                    thread_id = run_t3_start(proj_id, provider, model, options, derive_title(text, meta), wrapped)
                    if issue_id:
                        link_thread_to_issue(thread_id, issue_id, last_synced_user_ordinal=get_thread_latest_user_ordinal(thread_id), **link_kw)
            except Exception as exc:
                detail = getattr(exc, "stderr", None) or ""
                err = f"Failed to start/resume T3 thread: {exc} {detail}".strip()
                log(err)
                emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "duration_ms": int((time.monotonic() - start_ts) * 1000), "result": err})
                return 1
            init_frame()

        if stop_flag:
            break
        if thread_id is None:
            if stdin_eof:
                break
            continue

        run_filter = mirror_run_id if mirror_mode else None
        latest = poll_t3_turn_items(thread_id, model, seen_items, text_lens, seq, min_ordinal=start_ordinal, run_id_filter=run_filter)
        last_assistant_text = latest or last_assistant_text

        try:
            snap = json.loads(_t3(["thread", "show", thread_id, "--messages", "1", "--json"]))
        except Exception as exc:
            log(f"t3 show error: {exc}")
            time.sleep(2.0)
            continue

        th = snap.get("thread") or {}
        if th.get("pendingRequestCount", 0) > 0 and not warned_pending:
            warned_pending = True
            log(f"WARNING threadId={thread_id} pendingRequestCount={th.get('pendingRequestCount')}")
        status = th.get("status")
        done = ("completed", "failed", "interrupted", "cancelled")
        if mirror_mode and mirror_run_id:
            rstatus = get_run_status(mirror_run_id)
            turn_done, is_err = rstatus in done, rstatus != "completed"
        else:
            turn_done, is_err = status in done and not th.get("activeRunId"), status != "completed"
        finished, bg_since, bg_note = run_finished(turn_done, th, bg_since, time.monotonic(), float(CFG.get("bg_wait_timeout") or 0))

        if not finished:
            time.sleep(2.0)
            continue

        latest = poll_t3_turn_items(thread_id, model, seen_items, text_lens, seq, min_ordinal=start_ordinal, run_id_filter=run_filter)
        last_assistant_text = latest or last_assistant_text
        activity_run = mirror_run_id if mirror_mode else th.get("latestRunId")
        results = subagent_results(thread_id, activity_run) if activity_run else []
        evidence = "\n\n".join(
            f"- {title or 'Subagent'} ({child_status}): {result or 'No result recorded'}"
            for child_status, title, result in results
        )
        if evidence:
            evidence = "Subagent results\n\n" + evidence
            _assistant(model, seq, [{"type": "text", "text": "\n\n" + evidence}])
            last_assistant_text = "\n\n".join(filter(None, [last_assistant_text, evidence]))
        if bg_note:
            log(f"BG TIMEOUT threadId={thread_id}: {bg_note}")
            _assistant(model, seq, [{"type": "text", "text": "\n\n" + bg_note}])
            last_assistant_text = "\n\n".join(filter(None, [last_assistant_text, bg_note]))
        if mirror_mode and mirror_issue_id and last_assistant_text:
            if not mirror_parent_comment_id and mirror_id_active:
                mirror_parent_comment_id = ((read_links().get("mirror_requests") or {}).get(mirror_id_active) or {}).get("trigger_comment_id")
            post_mirror_reply_comment(mirror_issue_id, mirror_parent_comment_id, last_assistant_text)

        reported = set(((read_links().get("threads") or {}).get(thread_id) or {}).get("reported_provider_turn_ids") or [])
        model_usage, totals, newly = collect_t3_delta_usage(thread_id, reported)
        record_reported_turns(thread_id, newly)

        if mirror_mode:
            def _cleanup(d: dict[str, Any]) -> None:
                now = time.time()
                reqs = d.get("mirror_requests") or {}
                for k in list(reqs):
                    if k == mirror_id_active or now - float(reqs[k].get("created_at") or now) > 3600:
                        reqs.pop(k, None)
            update_links(_cleanup)

        # Per-message usage is multica's fallback when it distrusts result.modelUsage (legacy --resume runs);
        # an authoritative modelUsage replaces it, so this never double counts.
        for m_name, mu in model_usage.items():
            _assistant(m_name, seq, [], usage={"input_tokens": mu["inputTokens"], "output_tokens": mu["outputTokens"],
                                               "cache_read_input_tokens": mu["cacheReadInputTokens"],
                                               "cache_creation_input_tokens": mu["cacheCreationInputTokens"]})
        duration_ms = int((time.monotonic() - start_ts) * 1000)
        err = snap.get("error")
        err_msg = err.get("message") if isinstance(err, dict) else err
        emit({"type": "result", "subtype": "error_during_execution" if is_err else "success", "is_error": is_err,
              "duration_ms": duration_ms, "result": err_msg or last_assistant_text or f"T3 thread {thread_id} finished with status={status}",
              "modelUsage": model_usage, "usage": totals})
        log(f"DONE threadId={thread_id} mirror={mirror_mode} status={status} duration_ms={duration_ms} totals={totals}")
        return 1 if is_err else 0

    return 1 if stop_flag else 0


def dry_run(model: str) -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        frame = json.loads(line)
        if frame.get("type") == "control_request":
            emit({"type": "control_response", "response": {"subtype": "success", "request_id": frame.get("request_id", ""),
                  "response": {"commands": [], "output_style": "default"}}})
        elif frame.get("type") == "user":
            emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), "model": model})
            emit({"type": "assistant", "message": {"id": "msg_1", "role": "assistant", "model": model,
                  "content": [{"type": "text", "text": f"[DRY RUN] prompt len={len(extract_user_text(frame))}"}]}})
            emit({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10, "result": "DRY_RUN_OK",
                  "modelUsage": {model: {"inputTokens": 10, "outputTokens": 5, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}},
                  "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}})
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

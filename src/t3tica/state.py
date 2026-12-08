"""Issue<->thread link table (locked JSON) and read-only queries on T3's statev2.sqlite."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from . import config

if config.IS_WINDOWS:
    import msvcrt
else:
    import fcntl


def links_path() -> Path:
    return config.state_dir() / "links.json"


def _default_state() -> dict[str, Any]:
    return {"threads": {}, "issues": {}, "mirror_requests": {}, "comment_threads": {}}


@contextmanager
def _locked():
    path = links_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as f:
        if config.IS_WINDOWS:
            f.seek(0)
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:  # LK_LOCK gives up after ~10s; keep waiting
                    continue
        else:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if config.IS_WINDOWS:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _load_unlocked() -> dict[str, Any]:
    try:
        data = json.loads(links_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        data = None
    if not isinstance(data, dict):
        data = _default_state()
    for k, v in _default_state().items():
        data.setdefault(k, v)
    return data


def read_links() -> dict[str, Any]:
    with _locked():
        return _load_unlocked()


def update_links(mutator: Callable[[dict[str, Any]], Any]) -> Any:
    with _locked():
        data = _load_unlocked()
        result = mutator(data)
        tmp = links_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, links_path())
        return result


def _query(sql: str, params: tuple, *, one: bool = False) -> Any:
    db = config.t3_db(config.load())
    if not db.exists():
        return None if one else []
    try:
        con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=2.0)
        try:
            cur = con.execute(sql, params)
            return cur.fetchone() if one else cur.fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None if one else []


def t3_thread_exists(thread_id: str) -> bool:
    if not thread_id:
        return False
    return _query(
        "SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id=? AND deleted_at IS NULL",
        (thread_id,),
        one=True,
    ) is not None


def get_thread_max_ordinal(thread_id: str) -> int:
    row = _query("SELECT COALESCE(MAX(ordinal),0) FROM orchestration_v2_projection_turn_items WHERE thread_id=?", (thread_id,), one=True)
    return int(row[0] or 0) if row else 0


def get_thread_latest_user_ordinal(thread_id: str) -> int:
    row = _query(
        "SELECT COALESCE(MAX(ordinal),0) FROM orchestration_v2_projection_turn_items WHERE thread_id=? AND type='user_message'",
        (thread_id,),
        one=True,
    )
    return int(row[0] or 0) if row else 0


def get_run_status(run_id: str) -> str | None:
    if not run_id:
        return None
    row = _query("SELECT status FROM orchestration_v2_projection_runs WHERE run_id=? LIMIT 1", (run_id,), one=True)
    return row[0] if row else None


def get_turn_items(thread_id: str, after_ordinal: int) -> list[tuple]:
    return _query(
        "SELECT ordinal, turn_item_id, type, status, run_id, payload_json FROM orchestration_v2_projection_turn_items "
        "WHERE thread_id=? AND ordinal > ? ORDER BY ordinal ASC",
        (thread_id, after_ordinal),
    )


def get_new_user_messages(thread_id: str, after_ordinal: int) -> list[dict[str, Any]]:
    rows = _query(
        "SELECT ordinal, turn_item_id, run_id, payload_json FROM orchestration_v2_projection_turn_items "
        "WHERE thread_id=? AND type='user_message' AND ordinal > ? ORDER BY ordinal ASC",
        (thread_id, after_ordinal),
    )
    out = []
    for ordinal, item_id, run_id, raw in rows:
        try:
            p = json.loads(raw)
        except ValueError:
            p = {}
        out.append({"ordinal": int(ordinal), "turn_item_id": item_id, "run_id": run_id or p.get("runId"), "text": p.get("text") or "", "attachments": p.get("attachments") or []})
    return out


def subagent_results(thread_id: str, run_id: str) -> list[tuple]:
    return _query(
        "SELECT status, json_extract(payload_json, '$.title'), json_extract(payload_json, '$.result') "
        "FROM orchestration_v2_projection_subagents WHERE thread_id=? AND run_id=? "
        "ORDER BY completed_at, subagent_id",
        (thread_id, run_id),
    )


def collect_t3_delta_usage(root_thread_id: str, reported: set[str] | None = None):
    """Token usage of not-yet-reported completed provider turns in the thread and its subagent child threads."""
    reported = reported or set()
    newly: list[str] = []
    model_usage: dict[str, dict[str, int]] = {}
    totals = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    if not root_thread_id:
        return model_usage, totals, newly

    seen: set[str] = set()
    stack = [root_thread_id]
    while stack:
        tid = stack.pop()
        if not tid or tid in seen:
            continue
        seen.add(tid)
        stack.extend(r[0] for r in _query("SELECT child_thread_id FROM orchestration_v2_projection_subagents WHERE thread_id=?", (tid,)))
        row = _query(
            "SELECT json_extract(payload_json,'$.modelSelection.model'), json_extract(payload_json,'$.model'), "
            "json_extract(payload_json,'$.modelSelection.instanceId'), json_extract(payload_json,'$.providerInstanceId') "
            "FROM orchestration_v2_projection_threads WHERE thread_id=?",
            (tid,),
            one=True,
        )
        fallback_model = (row and (row[0] or row[1])) or "unknown"
        provider_instance = (row and (row[2] or row[3])) or ""
        for pt_id, raw in _query(
            "SELECT provider_turn_id, payload_json FROM orchestration_v2_projection_provider_turns WHERE thread_id=? AND status='completed'",
            (tid,),
        ):
            if pt_id in reported:
                continue
            newly.append(pt_id)
            try:
                p = json.loads(raw)
            except ValueError:
                continue
            tu = p.get("turnTokenUsage")
            if not isinstance(tu, dict):
                continue
            model = p.get("model") or (tu.get("models") or [None])[0] or fallback_model
            turn_provider = p.get("providerInstanceId") or provider_instance
            if model == "composer-2.5" and (turn_provider == "cursor" or turn_provider.startswith("cursor_")):
                model = "cursor/composer-2.5"
            # T3's inputTokens already includes cachedInputTokens and cacheCreationTokens.
            cread = int(tu.get("cachedInputTokens") or 0)
            cwrite = int(tu.get("cacheCreationTokens") or 0)
            inp = max(0, int(tu.get("inputTokens") or 0) - cread - cwrite)
            out = int(tu.get("outputTokens") or 0)
            e = model_usage.setdefault(model, {"inputTokens": 0, "outputTokens": 0, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0})
            e["inputTokens"] += inp
            e["outputTokens"] += out
            e["cacheReadInputTokens"] += cread
            e["cacheCreationInputTokens"] += cwrite
            totals["input_tokens"] += inp
            totals["output_tokens"] += out
            totals["cache_read_input_tokens"] += cread
            totals["cache_creation_input_tokens"] += cwrite
    return model_usage, totals, newly


def user_message_reply(turn_item_id: str) -> tuple[str | None, str]:
    """(status of the run this user message started, that run's last assistant text)."""
    row = _query(
        "SELECT r.status, (SELECT json_extract(a.payload_json,'$.text') FROM orchestration_v2_projection_turn_items a "
        "WHERE a.run_id=r.run_id AND a.type='assistant_message' ORDER BY a.ordinal DESC LIMIT 1) "
        "FROM orchestration_v2_projection_turn_items t JOIN orchestration_v2_projection_runs r ON r.run_id=t.run_id "
        "WHERE t.turn_item_id=? LIMIT 1",
        (turn_item_id,),
        one=True,
    )
    return (row[0], row[1] or "") if row else (None, "")


def max_turn_item_rowid() -> int:
    row = _query("SELECT COALESCE(MAX(rowid),0) FROM orchestration_v2_projection_turn_items", (), one=True)
    return int(row[0] or 0) if row else 0


def user_messages_after_rowid(rowid: int) -> list[dict[str, Any]]:
    rows = _query(
        "SELECT rowid, thread_id, ordinal, payload_json FROM orchestration_v2_projection_turn_items "
        "WHERE rowid > ? AND type='user_message' ORDER BY rowid ASC",
        (rowid,),
    )
    out = []
    for rid, tid, ordinal, raw in rows:
        try:
            text = json.loads(raw).get("text") or ""
        except ValueError:
            text = ""
        out.append({"rowid": int(rid), "thread_id": tid, "ordinal": int(ordinal), "text": text})
    return out


def link_thread_to_issue(
    thread_id: str,
    issue_id: str,
    *,
    issue_identifier: str | None = None,
    agent_id: str | None = None,
    agent_name: str | None = None,
    workspace_id: str | None = None,
    last_synced_user_ordinal: int | None = None,
    bridge_sending_until: float | None = None,
    primary: bool = False,
) -> None:
    """`issues` maps an issue to its primary thread: the first linked one, unless `primary` or that thread is gone.
    Other threads on the same issue are side threads, reached only by replies under their own comments."""
    def _mutate(data: dict[str, Any]) -> None:
        e = data["threads"].setdefault(thread_id, {})
        e["thread_id"] = thread_id
        for k, v in (("issue_id", issue_id), ("issue_identifier", issue_identifier), ("agent_id", agent_id), ("agent_name", agent_name), ("workspace_id", workspace_id)):
            if v:
                e[k] = v
        if last_synced_user_ordinal is not None:
            e["last_synced_user_ordinal"] = max(int(e.get("last_synced_user_ordinal") or 0), int(last_synced_user_ordinal))
        if bridge_sending_until is not None:
            e["bridge_sending_until"] = bridge_sending_until
        e.setdefault("reported_provider_turn_ids", [])
        e["updated_at"] = time.time()
        current = data["issues"].get(issue_id) if issue_id else None
        if primary or current in (None, thread_id) or not t3_thread_exists(current):
            for k in (issue_id, issue_identifier):
                if k:
                    data["issues"][k] = thread_id

    update_links(_mutate)


def issue_closed(issue: dict[str, Any]) -> bool:
    """Done or cancelled, including custom statuses in those categories (e.g. `staging_passed` is in_progress)."""
    return (issue.get("status_category") or issue.get("status")) in ("done", "cancelled")


def unlink_thread(thread_id: str) -> bool:
    """Stop syncing this thread. If it was the issue's primary, another linked thread takes over. False if not linked."""
    def _mutate(d: dict[str, Any]) -> bool:
        e = d["threads"].pop(thread_id, None)
        heir = next((t for t, i in d["threads"].items() if e and i.get("issue_id") == e.get("issue_id")), None)
        for k in (e or {}).get("issue_id"), (e or {}).get("issue_identifier"):
            if k and d["issues"].get(k) == thread_id:
                d["issues"].pop(k) if heir is None else d["issues"].__setitem__(k, heir)
        return e is not None

    return bool(update_links(_mutate))


def remember_comment_thread(comment_id: str | None, thread_id: str) -> None:
    """Replies under this comment (a prompt posted from that T3 thread) go back to that thread."""
    if not comment_id:
        return

    def _mutate(data: dict[str, Any]) -> None:
        ct = data["comment_threads"]
        ct[comment_id] = thread_id
        for old in list(ct)[:-500]:  # shortcut: keeps the newest 500 prompt comments; older side-thread chains fall back to the primary.
            ct.pop(old)

    update_links(_mutate)


def thread_for_comment(issue_id: str, comment_id: str | None, comments: list[dict[str, Any]]) -> str | None:
    """Live T3 thread for a comment: the thread that posted any comment above it in its reply chain, else the issue's primary."""
    links = read_links()
    parents = {c.get("id"): c.get("parent_id") for c in comments}
    cid, hops = comment_id, 0
    while cid and hops < 50:
        tid = links["comment_threads"].get(cid)
        if tid and t3_thread_exists(tid):
            return tid
        cid, hops = parents.get(cid), hops + 1
    tid = links["issues"].get(issue_id)
    return tid if tid and t3_thread_exists(tid) else None

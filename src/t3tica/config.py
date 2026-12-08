"""Config file, per-OS paths, binary discovery and logging."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

IS_WINDOWS = os.name == "nt"

DEFAULTS: dict[str, Any] = {
    "mode": "agent",  # agent: a Multica agent runs tasks via the daemon; member: no agent, t3tica syncs as you (your `t3:` comments only)
    "profile": "",  # multica --profile; "" = multica's default profile
    "lifecycle": "follow-t3",  # follow-t3: run the multica daemon only while T3 Code is running; always: keep it up
    "provider": "claudeAgent",
    "model": "claude-opus-5-5",
    "options": [],  # T3 `--option key=value` list for new threads
    "subagent_override": "",  # "provider:model[:options]" forced on skill subagents; "" = off
    "default_project_id": "",  # T3 project for issues not matched by project_map (`t3tica projects`)
    "project_map": {},  # {"WEB": "<t3 project id>"}: issue text containing WEB-123 opens in that project
    "agent_id": "",  # fallback Multica agent to mention on T3->Multica mirrors
    "agent_name": "",
    "interval": 1.5,  # seconds between watcher/lifecycle ticks
    "bg_wait_timeout": 120,  # seconds a finished turn may wait on T3 background tasks (dev servers, watchers) before its Multica run ends; 0 = no limit
    "owner_only": True,  # agent mode: refuse tasks not started by the agent's owner (checked on this machine)
    "device": "",  # member mode: this machine's name for `t3 <device>: …`; "" = hostname
    "primary": False,  # member mode: this machine takes a bare `t3: …` on issues no machine has worked on yet
    "poll_seconds": 10,  # member mode: seconds between Multica comment polls
    "t3_home": "",  # default: $T3CODE_HOME or ~/.t3
    "t3_bin": "",
    "multica_bin": "",
    "claude_bin": "",
}


def _dir(override: str, win_var: str, xdg_var: str, xdg_default: str) -> Path:
    if os.environ.get(override):
        return Path(os.environ[override])
    if IS_WINDOWS:
        return Path(os.environ.get(win_var) or Path.home()) / "t3tica"
    return Path(os.environ.get(xdg_var) or xdg_default).expanduser() / "t3tica"


def config_dir() -> Path:
    return _dir("T3TICA_CONFIG_DIR", "APPDATA", "XDG_CONFIG_HOME", "~/.config")


def state_dir() -> Path:
    return _dir("T3TICA_STATE_DIR", "LOCALAPPDATA", "XDG_STATE_HOME", "~/.local/state")


def config_path() -> Path:
    return config_dir() / "config.json"


def load() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cfg.update(data)
    except FileNotFoundError:
        pass
    return cfg


def save(cfg: dict[str, Any]) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def t3_home(cfg: dict[str, Any]) -> Path:
    return Path(cfg.get("t3_home") or os.environ.get("T3CODE_HOME") or Path.home() / ".t3").expanduser()


def t3_db(cfg: dict[str, Any]) -> Path:
    return t3_home(cfg) / "userdata" / "statev2.sqlite"


def _find(explicit: str, name: str, *fallbacks: Path) -> str | None:
    if explicit:
        return explicit
    found = shutil.which(name)
    if found:
        return found
    for p in fallbacks:
        for cand in (p, p.with_suffix(".exe"), p.with_suffix(".cmd")):
            if cand.is_file():
                return str(cand)
    return None


def t3_bin(cfg: dict[str, Any]) -> str | None:
    return _find(cfg.get("t3_bin", ""), "t3", t3_home(cfg) / "bin" / "t3", Path.home() / ".local" / "bin" / "t3")


def multica_bin(cfg: dict[str, Any]) -> str | None:
    return _find(cfg.get("multica_bin", ""), "multica", Path.home() / ".local" / "bin" / "multica")


def claude_bin(cfg: dict[str, Any]) -> str | None:
    """The real Claude Code CLI, never the bridge (multica sets PATH-independent MULTICA_CLAUDE_PATH)."""
    found = _find(cfg.get("claude_bin", ""), "claude", Path.home() / ".local" / "bin" / "claude")
    if found and "t3tica" in Path(found).name:
        return None
    return found


def own_script(name: str) -> str | None:
    """Path of an entrypoint installed next to this interpreter (uv tool venv), else on PATH."""
    bindir = Path(sys.executable).parent
    for cand in (bindir / name, bindir / f"{name}.exe"):
        if cand.is_file():
            return str(cand)
    return shutil.which(name)


def profile_args(cfg: dict[str, Any]) -> list[str]:
    return ["--profile", cfg["profile"]] if cfg.get("profile") else []


def make_logger(filename: str, echo: bool = False):
    path = state_dir() / filename

    def log(msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        if echo:
            print(line, flush=True)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    return log

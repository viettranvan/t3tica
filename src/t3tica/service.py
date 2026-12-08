"""`t3tica run` supervisor (multica daemon + watcher) and OS login-service install."""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import config, member
from .watcher import link_started_threads, log, process_linked_threads, unlink_closed_issues

LABEL = "dev.t3tica"
OTHER_PROVIDERS = ("AMP ANTIGRAVITY CODEARTS CODEBUDDY CODEX COPILOT CURSOR DEVECO DEVIN DIM DROID DSH GROK HERMES KIMI KIRO MCODE "
                   "MUSE OPENCLAW OPENCODE PI QODERCLICN QODER QWENPAW QWEN REASONIX TRAECLI ZCODE ZEROCLAW").split()


def t3_running(cfg: dict[str, Any]) -> bool:
    """T3 Code server is up: its runtime file names a port that accepts connections."""
    try:
        rt = json.loads((config.t3_home(cfg) / "userdata" / "server-runtime.json").read_text(encoding="utf-8"))
        host = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}.get(rt.get("host") or "", rt.get("host"))
        with socket.create_connection((host, int(rt["port"])), timeout=1.0):
            return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def daemon_env(cfg: dict[str, Any]) -> dict[str, str]:
    bridge = config.own_script("t3tica-bridge")
    if not bridge:
        raise RuntimeError("t3tica-bridge entrypoint not found")
    # Other providers would run their CLI directly, skipping the bridge's owner guard: point them at nothing so the daemon doesn't register them.
    # shortcut: list copied from multica 0.14.1's MULTICA_*_PATH vars; re-check after a multica upgrade.
    off = {f"MULTICA_{p}_PATH": os.devnull + ".t3tica-disabled" for p in OTHER_PROVIDERS}
    return {**os.environ, **off, "MULTICA_CLAUDE_PATH": bridge}


def start_daemon(cfg: dict[str, Any]) -> subprocess.Popen:
    cmd = [config.multica_bin(cfg) or "multica", *config.profile_args(cfg), "daemon", "start", "--foreground"]
    logf = (config.state_dir() / "daemon.log").open("a", encoding="utf-8")  # shortcut: no rotation; add when logs grow
    proc = subprocess.Popen(cmd, env=daemon_env(cfg), stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    log(f"multica daemon started pid={proc.pid}")
    return proc


def stop_daemon(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()  # SIGTERM on POSIX lets multica deregister; TerminateProcess on Windows
    try:
        proc.wait(20)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    log(f"multica daemon stopped pid={proc.pid} rc={proc.returncode}")


def run() -> int:
    stop = False

    def _sig(*_: Any) -> None:
        nonlocal stop
        stop = True

    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, _sig)

    cfg = config.load()
    is_member = cfg.get("mode") == "member"
    log(f"t3tica run: mode={cfg.get('mode')} profile={cfg['profile'] or '(default)'} lifecycle={cfg['lifecycle']}")
    daemon: subprocess.Popen | None = None
    retry_at = next_poll = next_status_check = 0.0
    was_up = None
    try:
        while not stop:
            up = cfg["lifecycle"] == "always" or t3_running(cfg)
            if up != was_up:
                log("T3 Code is running" if up else "T3 Code is not running; sync paused")
                was_up = up
            if up and time.time() >= next_status_check:
                next_status_check = time.time() + 60
                try:
                    unlink_closed_issues(cfg)
                except Exception as exc:
                    log(f"issue status check error: {exc}")
            if up and is_member:  # no agent, no daemon: t3tica posts as you
                try:
                    link_started_threads(cfg)
                    member.sync_t3_to_multica(cfg)
                    if time.time() >= next_poll:
                        next_poll = time.time() + float(cfg["poll_seconds"])
                        member.poll_multica(cfg)
                except Exception as exc:
                    log(f"member sync error: {exc}")
            elif up:
                if daemon is not None and daemon.poll() is not None:
                    log(f"multica daemon exited rc={daemon.returncode}; restarting in 15s (see daemon.log)")
                    daemon, retry_at = None, time.time() + 15
                if daemon is None and time.time() >= retry_at:
                    daemon = start_daemon(cfg)
                try:
                    link_started_threads(cfg)
                    process_linked_threads(cfg)
                except Exception as exc:
                    log(f"watcher error: {exc}")
            elif daemon is not None:
                stop_daemon(daemon)
                daemon = None
            time.sleep(float(cfg["interval"]))
    finally:
        if daemon is not None:
            stop_daemon(daemon)
        log("t3tica run stopped")
    return 0


# --- login service -------------------------------------------------------------------------------

def _exe() -> str:
    exe = config.own_script("t3tica")
    if not exe:
        raise RuntimeError("t3tica entrypoint not found")
    return exe


def launchd_plist(exe: str, path_env: str, log_path: Path) -> str:
    from xml.sax.saxutils import escape as e
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key><array><string>{e(exe)}</string><string>run</string></array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>{e(path_env)}</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{e(str(log_path))}</string>
  <key>StandardErrorPath</key><string>{e(str(log_path))}</string>
</dict></plist>
"""


def systemd_unit(exe: str, path_env: str) -> str:
    return f"""[Unit]
Description=t3tica: Multica <-> T3 Code bridge
After=network-online.target

[Service]
ExecStart="{exe}" run
Environment="PATH={path_env}"
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, text=True, capture_output=True, check=check)


def install() -> str:
    exe = _exe()
    path_env = os.environ.get("PATH", "")
    config.state_dir().mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        domain = f"gui/{os.getuid()}"
        _run(["launchctl", "bootout", domain, str(plist)], check=False)
        plist.write_text(launchd_plist(exe, path_env, config.state_dir() / "service.log"), encoding="utf-8")
        _run(["launchctl", "bootstrap", domain, str(plist)])
        return f"launchd agent {LABEL} loaded ({plist})"
    if config.IS_WINDOWS:
        # shortcut: Task Scheduler at logon runs a console window; switch to a pythonw launcher if it bothers users.
        _run(["schtasks", "/Create", "/F", "/TN", "t3tica", "/SC", "ONLOGON", "/RL", "LIMITED", "/TR", f'"{exe}" run'])
        _run(["schtasks", "/Run", "/TN", "t3tica"])
        return "Task Scheduler task 't3tica' created and started (runs at logon)"
    unit = Path.home() / ".config" / "systemd" / "user" / "t3tica.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(systemd_unit(exe, path_env), encoding="utf-8")
    _run(["systemctl", "--user", "daemon-reload"])
    _run(["systemctl", "--user", "enable", "t3tica.service"])
    _run(["systemctl", "--user", "restart", "t3tica.service"])
    hint = "" if shutil.which("loginctl") is None else " (run `loginctl enable-linger` so it survives logout)"
    return f"systemd user unit t3tica.service enabled ({unit}){hint}"


def uninstall() -> str:
    if sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        _run(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist)], check=False)
        plist.unlink(missing_ok=True)
        return f"launchd agent {LABEL} removed"
    if config.IS_WINDOWS:
        _run(["schtasks", "/End", "/TN", "t3tica"], check=False)
        _run(["schtasks", "/Delete", "/F", "/TN", "t3tica"], check=False)
        return "Task Scheduler task 't3tica' removed"
    _run(["systemctl", "--user", "disable", "--now", "t3tica.service"], check=False)
    (Path.home() / ".config" / "systemd" / "user" / "t3tica.service").unlink(missing_ok=True)
    _run(["systemctl", "--user", "daemon-reload"], check=False)
    return "systemd user unit t3tica.service removed"

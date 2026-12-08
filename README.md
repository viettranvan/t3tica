# t3tica

Runs Multica issue tasks inside **T3 Code** threads, keeps both sides in sync, and reports
per-run token usage back to Multica. macOS, Linux and Windows. Python 3.10+, no dependencies.

## Modes

- **`member`** — no Multica agent and no daemon. t3tica talks to Multica as **you**: prompts you type in a linked T3
  thread are posted as your comments and T3's answer is posted as your reply (with token usage). On Multica, only
  **your own** comments that start with `t3` + colon are sent to T3, so nobody else can make your machine run anything:
  - `t3 <device>: …` (e.g. `t3 mac: …`, `t3 vps: …`): that machine continues the issue (`device` = hostname by default).
  - `t3: …`: the machine that last worked on the issue (every synced comment is stamped `@<device>`), else your
    `primary` machine.
  - No `@`: Multica would read it as a mention. While T3 runs, a "⏳ Running in T3 Code…" reply appears under your
    comment and is edited into T3's answer when the run ends.
  Several people on one issue: each person's t3tica only reacts to that person's comments. Multica → T3 lag is about
  `poll_seconds` (10 s).
- **`agent`** (default for existing configs; recommended) — a private Multica agent per machine (e.g. `alice-mac`,
  `alice-vps`) is only a trigger: `@`-mention or assign it and the daemon runs the task in T3 on that machine, with
  Multica's autocomplete, live run view and per-run usage. **Owner-only is enforced on your machine** (`owner_only`,
  on by default): before doing anything, the bridge reads the run's `attribution` and refuses it unless both the
  initiator and the originator are the agent's owner, so a bypass of Multica's own permission cannot run anything here.
  Only the agent set in `agent_id` may run here (an old agent still bound to this runtime is refused).
  Runs another agent started for you are refused too; chat tasks (no issue) are refused while `owner_only` is on.
  The daemon t3tica starts registers only the Claude runtime (routed through this guard); Codex, Cursor, Antigravity
  and other providers are switched off so they can't run on your machine unguarded.
  Want teammates to use your agent? Pick **shared** in setup (`--access shared`) and share the agent in Multica;
  then Multica's own permission decides who can run tasks on your machine.

Pick with `t3tica setup` (or `--mode member|agent`).

## How it works (agent mode)

```
Multica server ──run──▶ multica daemon ──spawns──▶ t3tica-bridge ──t3 thread start/send──▶ T3 Code thread
      ▲                (MULTICA_CLAUDE_PATH)        (speaks Claude stream-json)                  │
      │                                                                                          │
      └──── comment "[T3_MIRROR:…] @agent" ◀── watcher (in `t3tica run`) ◀── you type in T3 ─────┘
```

- **Multica → T3**: the daemon thinks it is running Claude Code; `t3tica-bridge` opens a T3 thread for the
  issue (or continues the linked one), streams tool calls and text back, and ends with the run's token usage
  (thread + subagent threads, read from T3's `statev2.sqlite`).
- **T3 → Multica**: when you type in a linked thread, the watcher posts a `[T3_MIRROR:id]` comment that
  mentions the agent; the resulting run attaches to the same T3 turn and posts the reply as a comment.
- **Start from T3** (both modes): in any T3 thread, start the prompt with `multica ABC-35 …` (or `@multica`, `multica:`).
  The thread is linked to that issue (agent mode: agent = the issue's assigned agent, else your configured agent) and
  the prompt is synced like above; later prompts on either side continue in this thread.
  `t3tica setup` installs the `multica-issue-context` skill (in `~/.agents/skills`, linked into each provider's skill folder),
  so the agent reads the issue and its comments before answering that first prompt.
- **Several threads on one issue**: the first linked thread is the issue's primary thread; later ones are side threads.
  A Multica reply in the comment chain under a prompt posted from a side thread goes to that side thread; every other
  comment or run goes to the primary. `t3tica link` makes a thread primary; `t3tica list` shows each thread's role.
- **Stop syncing**: type `multica done` in a linked thread to unlink it (that prompt is not synced). When an issue moves to
  done or cancelled (status category, so custom statuses count), every thread on it is unlinked within a minute; new runs
  and `t3:` comments on it are refused with a reply, and `multica <KEY>` does not link it. Reopen the issue to continue.
- **`t3tica run`** is the one long-running process (both modes); in agent mode it supervises `multica daemon start --foreground` with
  `MULTICA_CLAUDE_PATH` set, and runs the watcher. With `"lifecycle": "follow-t3"` (default) the daemon only
  runs while the T3 Code server is up, so starting T3 starts the bridge; `"always"` keeps it up regardless.

## Install

Prerequisites: T3 Code (`t3`), Multica CLI ≥ 0.14 and `uv`. Then:

```sh
uv tool install git+<repo-url>
t3tica setup
```

`setup` asks for the Multica profile (and runs `multica login` if needed), the T3 project new issue threads open in,
the mode, and (agent mode) your agent; then it stops any other daemon for that profile, installs the login service (launchd / systemd
--user with linger / Task Scheduler), offers to move the agent to this machine's runtime, and runs `doctor`.
Rerun it any time to change answers. Non-interactive: `t3tica setup --mode member --device mac --primary --profile P --project-id ID`, or
`t3tica setup --mode agent --access personal --profile P --project-id ID --agent NAME --bind`.

Update: `uv tool upgrade t3tica && t3tica setup` (Enter through the prompts to keep current answers).

## Config

`~/.config/t3tica/config.json` (Windows: `%APPDATA%\t3tica\config.json`):

| key | default | meaning |
|---|---|---|
| `mode` | `agent` | `member` (no agent) or `agent` |
| `owner_only` | `true` | agent mode: `true` = **personal** (refuse runs not started and originated by the agent's owner); `false` = **shared** (Multica's agent permission decides). Set with `t3tica setup --access personal\|shared` |
| `device` | hostname | member mode: `t3 <device>: …` sends work to this machine |
| `primary` | `false` | member mode: this machine takes a bare `t3: …` on issues no machine worked on yet |
| `poll_seconds` | `10` | member mode: Multica comment poll interval |
| `bg_wait_timeout` | `120` | seconds a finished T3 turn may wait on background tasks (dev servers, watchers) before its Multica run ends with a note; `0` = no limit. Waits on delegated threads are never cut |
| `profile` | `""` | multica `--profile` |
| `lifecycle` | `follow-t3` | `follow-t3` or `always` |
| `provider`, `model`, `options` | `claudeAgent`, `claude-opus-5-5`, `[]` | T3 provider/model/`--option k=v` for new threads |
| `default_project_id` | — | T3 project for new threads |
| `project_map` | `{}` | `{"WEB": "<project id>"}`: issues mentioning `WEB-123` open there |
| `agent_id`, `agent_name` | — | agent to mention on mirrors when a link has none |
| `subagent_override` | `""` | `provider:model[:options]` forced on skill subagents |
| `t3_home`, `t3_bin`, `multica_bin`, `claude_bin` | auto | overrides for discovery |

Env `T3_BRIDGE_PROVIDER`, `T3_BRIDGE_MODEL`, `T3_BRIDGE_OPTIONS`, `T3_BRIDGE_SUBAGENT_OVERRIDE` override per daemon.

## Commands

`t3tica setup` · `t3tica doctor` · `t3tica run` · `t3tica service install|uninstall` · `t3tica link <thread> <issue>` ·
`t3tica unlink <thread>` · `t3tica list` · `t3tica projects`

Logs and the link table live in `~/.local/state/t3tica/` (Windows: `%LOCALAPPDATA%\t3tica\`). Logs contain
prompts; don't share them. Each task workdir gets `.t3tica_env.sh` (mode 600) that T3 shells source to call `multica` as the task (it points at the daemon's per-turn token file on multica ≥ 0.14).

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests
```

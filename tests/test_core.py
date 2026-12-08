import contextlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["T3TICA_CONFIG_DIR"] = os.path.join(TMP, "cfg")
os.environ["T3TICA_STATE_DIR"] = os.path.join(TMP, "state")
T3_HOME = Path(TMP) / "t3home"
(T3_HOME / "userdata").mkdir(parents=True)

from t3tica import bridge, config, member, service, state, watcher  # noqa: E402

config.save({"t3_home": str(T3_HOME), "default_project_id": "p-default", "project_map": {"WEB": "p-web"}})


def make_db() -> None:
    con = sqlite3.connect(T3_HOME / "userdata" / "statev2.sqlite")
    con.executescript("""
      CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT, payload_json TEXT, deleted_at TEXT);
      CREATE TABLE orchestration_v2_projection_subagents(thread_id TEXT, child_thread_id TEXT);
      CREATE TABLE orchestration_v2_projection_provider_turns(provider_turn_id TEXT, thread_id TEXT, status TEXT, payload_json TEXT);
      CREATE TABLE orchestration_v2_projection_turn_items(thread_id TEXT, ordinal INT, turn_item_id TEXT, type TEXT, status TEXT, run_id TEXT, payload_json TEXT);
      CREATE TABLE orchestration_v2_projection_runs(run_id TEXT, thread_id TEXT, status TEXT);
    """)
    con.execute("INSERT INTO orchestration_v2_projection_threads(thread_id, payload_json) VALUES('root', '{\"model\":\"opus\"}')")
    con.execute("INSERT INTO orchestration_v2_projection_threads(thread_id, payload_json) VALUES('child', '{\"model\":\"gemini\"}')")
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES('deleted', '{}', '2026-12-07T16:47:05Z')"
    )
    con.execute("INSERT INTO orchestration_v2_projection_subagents VALUES('root','child')")
    usage = lambda i, o: json.dumps({"turnTokenUsage": {"inputTokens": i, "outputTokens": o, "cachedInputTokens": 30, "cacheCreationTokens": 10}})
    con.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES('t1','root','completed',?)", (usage(100, 7),))
    con.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES('t2','child','completed',?)", (usage(50, 3),))
    con.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES('t3','root','running',?)", (usage(999, 999),))
    con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES('root',1,'u1','user_message','completed','r1','{\"text\":\"hi\"}')")
    con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES('root',2,'a1','assistant_message','completed','r1','{\"text\":\"yo\"}')")
    con.commit()
    con.close()


make_db()


class StateTest(unittest.TestCase):
    def test_link_roundtrip_keeps_issue_on_blank_steer(self):
        state.link_thread_to_issue("root", "issue-1", issue_identifier="ABC-1", last_synced_user_ordinal=3)
        state.link_thread_to_issue("root", "", bridge_sending_until=1.0)  # steer without an issue id
        d = state.read_links()
        self.assertEqual(d["threads"]["root"]["issue_id"], "issue-1")
        self.assertEqual(d["issues"]["ABC-1"], "root")
        self.assertEqual(d["threads"]["root"]["last_synced_user_ordinal"], 3)

    def test_delta_usage_includes_subagents_and_skips_reported(self):
        mu, totals, newly = state.collect_t3_delta_usage("root", {"t2"})
        self.assertEqual(newly, ["t1"])
        self.assertEqual(mu, {"opus": {"inputTokens": 60, "outputTokens": 7, "cacheReadInputTokens": 30, "cacheCreationInputTokens": 10}})
        mu, totals, newly = state.collect_t3_delta_usage("root")
        self.assertEqual(sorted(newly), ["t1", "t2"])
        self.assertEqual(totals["output_tokens"], 10)

    def test_usage_falls_back_to_selected_model_not_provider_instance(self):
        database = T3_HOME / "userdata" / "statev2.sqlite"
        with sqlite3.connect(database) as con:
            con.execute(
                "INSERT INTO orchestration_v2_projection_threads(thread_id, payload_json) VALUES(?, ?)",
                ("codex-root", json.dumps({"providerInstanceId": "codex_instance",
                                          "modelSelection": {"model": "gpt-6.2-sol"}})),
            )
            con.execute(
                "INSERT INTO orchestration_v2_projection_provider_turns VALUES(?,?,?,?)",
                ("codex-turn", "codex-root", "completed", json.dumps({"turnTokenUsage": {"inputTokens": 11}})),
            )
        usage, _, _ = state.collect_t3_delta_usage("codex-root")
        self.assertEqual(set(usage), {"gpt-6.2-sol"})
        self.assertEqual(usage["gpt-6.2-sol"]["inputTokens"], 11)

    def test_cursor_usage_uses_multica_pricing_key(self):
        database = T3_HOME / "userdata" / "statev2.sqlite"
        with sqlite3.connect(database) as con:
            con.execute(
                "INSERT INTO orchestration_v2_projection_threads(thread_id, payload_json) VALUES(?, ?)",
                ("cursor-root", json.dumps({"modelSelection": {"instanceId": "cursor", "model": "composer-2.5"}})),
            )
            con.execute(
                "INSERT INTO orchestration_v2_projection_provider_turns VALUES(?,?,?,?)",
                ("cursor-turn", "cursor-root", "completed", json.dumps({"turnTokenUsage": {"inputTokens": 11}})),
            )
        usage, _, _ = state.collect_t3_delta_usage("cursor-root")
        self.assertEqual(set(usage), {"cursor/composer-2.5"})
        self.assertEqual(usage["cursor/composer-2.5"]["inputTokens"], 11)

    def test_thread_queries(self):
        self.assertTrue(state.t3_thread_exists("root"))
        self.assertFalse(state.t3_thread_exists("nope"))
        self.assertFalse(state.t3_thread_exists("deleted"))
        self.assertEqual(state.get_thread_max_ordinal("root"), 2)
        self.assertEqual(state.get_new_user_messages("root", 0)[0]["text"], "hi")


class BridgeTest(unittest.TestCase):
    def test_project_and_title(self):
        self.assertEqual(bridge.resolve_project_id("fix WEB-12 now", {"WEB": "p-web"}, "d"), "p-web")
        self.assertEqual(bridge.resolve_project_id("XWEB-12", {"WEB": "p-web"}, "d"), "d")
        self.assertEqual(bridge.derive_title("x", {"identifier": "ABC-9", "title": "Do it"}), "[ABC-9] Do it")
        self.assertEqual(bridge.derive_title("## First line\nmore", {}), "First line")

    def test_mirror_keeps_full_prompt_and_stages_real_attachments(self):
        text = "x" * 900 + "prompt-end"
        self.assertIn("prompt-end", watcher.mirror_comment("mirror", text, "agent", "name"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "userdata" / "attachments"
            root.mkdir(parents=True)
            (root / "file-id.txt").write_text("contents")
            staging = Path(tmp) / "staging"
            staging.mkdir()
            args, missing = watcher.stage_attachments(
                {"t3_home": tmp},
                [{"id": "file-id", "name": "notes.txt"}, {"id": "../unsafe", "name": "missing.png"}],
                staging,
            )
            self.assertEqual(args[::2], ["--attachment"])
            self.assertEqual(Path(args[1]).read_text(), "contents")
            self.assertEqual(missing, ["missing.png"])

    def test_run_finished_caps_background_wait(self):
        bg, wait = {"pendingBackgroundTasks": ["t"]}, {"blockedOnThreadWait": True}
        self.assertEqual(bridge.run_finished(False, {}, None, 0, 120), (False, None, ""))
        self.assertEqual(bridge.run_finished(True, {}, None, 0, 120), (True, None, ""))
        self.assertEqual(bridge.run_finished(True, bg, None, 10, 120), (False, 10, ""))
        done, since, note = bridge.run_finished(True, bg, 10, 130, 120)
        self.assertTrue(done and note and since == 10)
        self.assertFalse(bridge.run_finished(True, bg, 10, 10_000, 0)[0])  # 0 = no limit
        self.assertFalse(bridge.run_finished(True, wait, 10, 10_000, 120)[0])  # delegate waits are never cut

    def test_run_end_keeps_prompts_typed_in_t3_mid_run(self):
        state.link_thread_to_issue("mid", "issue-mid", last_synced_user_ordinal=1)
        con = sqlite3.connect(T3_HOME / "userdata" / "statev2.sqlite")
        rows = [(1, "u1", "user_message", '{"text":"[Multica-T3 Bridge · Follow-up]\\ngo"}'),
                (2, "a1", "assistant_message", '{"text":"bridge answer"}'),
                (3, "u2", "user_message", '{"text":"typed in T3"}'),
                (4, "a2", "assistant_message", '{"text":"t3 answer"}')]
        con.executemany("INSERT INTO orchestration_v2_projection_turn_items VALUES('mid',?,?,?,'completed','r',?)", rows)
        con.commit()
        con.close()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bridge.poll_t3_turn_items("mid", "m", {}, {}, [0]), "bridge answer")
        bridge.record_reported_turns("mid", [])
        self.assertEqual(state.read_links()["threads"]["mid"]["last_synced_user_ordinal"], 1)
        self.assertEqual([m["text"] for m in state.get_new_user_messages("mid", 1)], ["typed in T3"])

    def test_dry_run_protocol(self):
        env = {**os.environ, "T3_BRIDGE_DRY_RUN": "1", "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
        frames = [{"type": "control_request", "request_id": "c1", "request": {"subtype": "initialize"}},
                  {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]}}]
        res = subprocess.run([sys.executable, "-m", "t3tica.bridge", "--output-format", "stream-json"], env=env,
                             input="".join(json.dumps(f) + "\n" for f in frames), text=True, capture_output=True, timeout=30)
        out = [json.loads(line) for line in res.stdout.splitlines()]
        self.assertEqual([o["type"] for o in out], ["control_response", "system", "assistant", "result"])
        self.assertTrue(all("session_id" not in o for o in out))
        self.assertEqual(out[-1]["modelUsage"]["claude-opus-5-5"]["outputTokens"], 5)


class OwnerGuardTest(unittest.TestCase):
    def test_caller_refusal(self):
        bridge.CFG = {**config.load(), "agent_id": "ag"}
        os.environ["MULTICA_AGENT_ID"] = "old"
        self.assertIn("not this machine's agent", bridge.caller_refusal("iss"))
        os.environ["MULTICA_AGENT_ID"] = "ag"
        me, other = {"id": "owner", "name": "alice"}, {"id": "x", "name": "mallory"}
        runs = []

        def fake_run(cmd, **_):
            out = {"owner_id": "owner"} if cmd[1:3] == ["agent", "get"] else runs
            return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

        orig, bridge.subprocess.run = bridge.subprocess.run, fake_run
        try:
            self.assertIn("no active run", bridge.caller_refusal("iss"))
            runs[:] = [{"id": "r1", "agent_id": "ag", "attribution": {"initiator": me, "originator": me}}]
            self.assertIsNone(bridge.caller_refusal("iss"))
            runs.append({"id": "r2", "agent_id": "ag", "attribution": {"initiator": other, "originator": other}})
            self.assertIn("mallory", bridge.caller_refusal("iss"))
            runs[1:] = [{"id": "r3", "agent_id": "ag", "attribution": {"initiator": me, "originator": other}}]  # e.g. via another agent
            self.assertIn("mallory", bridge.caller_refusal("iss"))
            runs[1:] = [{"id": "r4", "agent_id": "ag", "attribution": None}]
            self.assertIn("unknown", bridge.caller_refusal("iss"))
            runs[1:] = [{"id": "r5", "agent_id": "other-agent", "attribution": None}]  # another agent's run: not ours to judge
            self.assertIsNone(bridge.caller_refusal("iss"))
            self.assertIn("cannot verify", bridge.caller_refusal(None))
        finally:
            bridge.subprocess.run = orig
            del os.environ["MULTICA_AGENT_ID"]


class RoutingTest(unittest.TestCase):
    def test_primary_pinned_and_reply_chains_reach_side_threads(self):
        state.link_thread_to_issue("root", "iss-r", issue_identifier="ABC-50")
        state.link_thread_to_issue("child", "iss-r", issue_identifier="ABC-50")  # second thread: side
        self.assertEqual(state.read_links()["issues"]["ABC-50"], "root")
        state.remember_comment_thread("p-child", "child")
        state.remember_comment_thread("p-dead", "deleted")
        chain = [{"id": "p-child", "parent_id": None}, {"id": "r1", "parent_id": "p-child"}, {"id": "r2", "parent_id": "r1"},
                 {"id": "top", "parent_id": None}, {"id": "p-dead", "parent_id": None}, {"id": "r3", "parent_id": "p-dead"}]
        self.assertEqual(state.thread_for_comment("iss-r", "r2", chain), "child")  # reply under the side thread's prompt
        self.assertEqual(state.thread_for_comment("iss-r", "top", chain), "root")  # anything else: primary
        self.assertEqual(state.thread_for_comment("iss-r", "r3", chain), "root")  # side thread deleted: primary
        self.assertEqual(state.thread_for_comment("iss-r", None, []), "root")
        state.link_thread_to_issue("child", "iss-r", primary=True)  # `t3tica link` re-pins
        self.assertEqual(state.read_links()["issues"]["iss-r"], "child")
        state.update_links(lambda d: d["issues"].__setitem__("iss-r", "deleted"))
        state.link_thread_to_issue("root", "iss-r")  # a deleted primary is replaced by the next linked thread
        self.assertEqual(state.read_links()["issues"]["iss-r"], "root")
        self.assertIsNone(state.thread_for_comment("iss-none", "x", []))
        self.assertEqual(bridge.trigger_comment_id(
            "multica issue comment add ABC-50 --parent 0e1c2a3b-4d5e-6f70-8192-a3b4c5d6e7f8 --content-file ./reply.md", "iss-r"),
            "0e1c2a3b-4d5e-6f70-8192-a3b4c5d6e7f8")
        self.assertIsNone(bridge.trigger_comment_id("assigned: start work", "iss-r"))


class SkillTest(unittest.TestCase):
    def test_install_skill_links_into_existing_provider_dirs(self):
        from unittest import mock
        from t3tica import cli
        home = Path(tempfile.mkdtemp())
        (home / ".claude" / "skills").mkdir(parents=True)
        with mock.patch.object(Path, "home", return_value=home):
            cli.install_skill({"profile": "p1", "multica_bin": "/bin/echo"})
            cli.install_skill({"profile": "p1", "multica_bin": "/bin/echo"})  # rerun is harmless
        body = (home / ".claude" / "skills" / cli.SKILL_NAME / "SKILL.md").read_text()
        self.assertIn("--profile p1 issue get <ISSUE-KEY>", body)
        self.assertFalse((home / ".codex").exists())


class StartFromT3Test(unittest.TestCase):
    def test_prefix_links_thread_and_queues_prompt(self):
        from unittest import mock
        from t3tica import watcher
        self.assertEqual(watcher.START_RE.match("@multica: ABC-35 fix it")[1], "ABC-35")
        self.assertIsNone(watcher.START_RE.match("please see multica ABC-35"))
        watcher.link_started_threads(config.load())  # first tick only sets the watermark
        con = sqlite3.connect(T3_HOME / "userdata" / "statev2.sqlite")
        con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES('fresh',7000001,'u7','user_message','completed','r7','{\"text\":\"multica ABC-35 fix the bug\"}')")
        con.commit()
        con.close()
        issue = {"id": "iss-35", "identifier": "ABC-35", "assignee_type": "agent", "assignee_id": "ag-1", "workspace_id": "w"}
        fake = lambda cfg, args, **kw: issue if args[:2] == ["issue", "get"] else [{"id": "ag-1", "name": "bot"}]
        with mock.patch.object(watcher, "run_multica", side_effect=fake):
            watcher.link_started_threads(config.load())
        link = state.read_links()["threads"]["fresh"]
        self.assertEqual((link["issue_id"], link["agent_name"], link["last_synced_user_ordinal"]), ("iss-35", "bot", 7000000))
        self.assertEqual(state.get_new_user_messages("fresh", 7000000)[0]["ordinal"], 7000001)

    def test_done_unlinks_thread_and_closed_issues_stop_syncing(self):
        from unittest import mock
        self.assertTrue(watcher.DONE_RE.match("@multica: Done."))
        self.assertIsNone(watcher.DONE_RE.match("multica done with login, now fix X"))
        con = sqlite3.connect(T3_HOME / "userdata" / "statev2.sqlite")
        con.executemany("INSERT INTO orchestration_v2_projection_threads(thread_id, payload_json) VALUES(?, '{}')", [("t-done",), ("t-side",)])
        con.commit()
        issues = {"iss-closed": {"id": "iss-closed", "identifier": "ABC-62", "status": "shipped", "status_category": "done"},
                  "ABC-61": {"id": "iss-61", "identifier": "ABC-61", "status": "cancelled"},
                  "iss-open": {"id": "iss-open", "status": "staging_passed", "status_category": "in_progress"}}
        def fake(cfg, args, **kw):
            if args[2] in ("iss-gone", "iss-flaky"):
                raise subprocess.CalledProcessError(4 if args[2] == "iss-gone" else 1, args,
                                                    stderr="The requested resource was not found." if args[2] == "iss-gone" else "timeout")
            return issues.get(args[2], {})
        with mock.patch.object(watcher, "run_multica", side_effect=fake):
            watcher.link_started_threads(config.load())  # watermark
            state.link_thread_to_issue("t-done", "iss-d", issue_identifier="ABC-60")
            state.link_thread_to_issue("t-side", "iss-d", issue_identifier="ABC-60")
            con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES('t-done',9000001,'u9','user_message','completed','r9','{\"text\":\"multica done\"}')")
            con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES('t-new',1,'u10','user_message','completed','r10','{\"text\":\"multica ABC-61 why?\"}')")
            con.commit()
            con.close()
            watcher.link_started_threads(config.load())
            d = state.read_links()
            self.assertNotIn("t-done", d["threads"])
            self.assertEqual(d["issues"]["ABC-60"], "t-side")  # the side thread takes over
            self.assertNotIn("t-new", d["threads"])  # cancelled issue: not linked

            state.link_thread_to_issue("t-c1", "iss-closed", issue_identifier="ABC-62")
            state.link_thread_to_issue("t-o1", "iss-open", issue_identifier="ABC-63")
            state.link_thread_to_issue("t-g1", "iss-gone", issue_identifier="ABC-64")
            state.link_thread_to_issue("t-f1", "iss-flaky", issue_identifier="ABC-65")
            watcher.unlink_closed_issues(config.load())
        d = state.read_links()
        self.assertNotIn("t-g1", d["threads"])  # issue deleted on Multica
        self.assertIn("t-f1", d["threads"])  # transient error: keep
        self.assertNotIn("t-c1", d["threads"])
        self.assertNotIn("ABC-62", d["issues"])
        self.assertIn("t-o1", d["threads"])


CFG = {"device": "mac", "primary": True}


class MemberModeTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        member._me = "me"

        def fake_multica(_cfg, args, stdin_text=None, **_):
            self.calls.append((args, stdin_text))
            if args[:2] == ["issue", "list"]:
                return {"issues": [{"id": "iss-m", "identifier": "ABC-9", "updated_at": "2026-12-07T15:00:00Z"}]}
            if args[:3] == ["issue", "comment", "list"]:
                return [{"id": "c1", "author_type": "member", "author_id": "someone-else", "content": "t3: rm -rf /"},
                        {"id": "c2", "author_type": "member", "author_id": "me", "content": "just a note about t3"},
                        {"id": "c3", "author_type": "member", "author_id": "me", "content": "t3: fix the bug"},
                        {"id": "c4", "author_type": "member", "author_id": "me", "content": "t3 vps: not for this machine"}]
            return {"id": f"posted-{len(self.calls)}"}

        self.sent = []
        self.orig = member.run_multica, member._t3
        member.run_multica = fake_multica
        member._t3 = lambda _cfg, args, stdin: self.sent.append((args, stdin)) or ""

    def tearDown(self):
        member.run_multica, member._t3 = self.orig

    def db(self, *rows):
        con = sqlite3.connect(T3_HOME / "userdata" / "statev2.sqlite")
        for r in rows:
            con.execute(*r)
        con.commit()
        con.close()

    def posts(self):
        return [(a, t) for a, t in self.calls if a[:3] == ["issue", "comment", "add"] and a[3] == "iss-m"]

    def test_closed_issue_is_not_sent_to_t3(self):
        member._send_to_t3(CFG, {"id": "iss-m", "identifier": "ABC-9", "status": "done"}, "c9", "fix it", [])
        self.assertEqual(self.sent, [])
        (args, body), = self.posts()
        self.assertEqual(args[args.index("--parent") + 1], "c9")
        self.assertIn("ABC-9 is done", body)

    def test_member_round_trip(self):
        self.db(("INSERT INTO orchestration_v2_projection_threads(thread_id, payload_json) VALUES('mt', '{}')",),
                ("INSERT INTO orchestration_v2_projection_turn_items VALUES('mt',1,'mu1','user_message','completed','mr1','{\"text\":\"why?\"}')",),
                ("INSERT INTO orchestration_v2_projection_turn_items VALUES('mt',2,'ma1','assistant_message','completed','mr1','{\"text\":\"because\"}')",),
                ("INSERT INTO orchestration_v2_projection_runs VALUES('mr1','mt','running')",))
        state.link_thread_to_issue("mt", "iss-m", issue_identifier="ABC-9")
        member.sync_t3_to_multica(CFG)
        (prompt_args, prompt), (status_args, status) = self.posts()  # run not finished yet: a "running" reply
        self.assertIn("> why?", prompt)
        self.assertNotIn("mention://", prompt)
        self.assertEqual(status_args[status_args.index("--parent") + 1], f"posted-{self.calls.index((prompt_args, prompt)) + 1}")
        self.assertIn("Running in T3 Code", status)
        member.sync_t3_to_multica(CFG)  # still running: nothing new
        self.assertEqual(len(self.posts()), 2)
        self.db(("UPDATE orchestration_v2_projection_runs SET status='completed' WHERE run_id='mr1'",))
        member.sync_t3_to_multica(CFG)
        self.assertEqual(len(self.posts()), 2)  # the answer edits the running comment instead of posting
        [(edit_args, reply)] = [(a, t) for a, t in self.calls if a[:3] == ["issue", "comment", "update"]]
        self.assertEqual(edit_args[3], f"posted-{self.calls.index((status_args, status)) + 1}")
        self.assertTrue(reply.startswith("[Synced from T3 Code @mac]\n\nbecause"))
        self.assertEqual(state.read_links()["threads"]["mt"]["replies"], [])

        # Multica -> T3: only my own `t3:` comment is sent, and its T3 answer replies under it.
        state.update_links(lambda d: d.__setitem__("member_cursor", "2026-12-07T14:00:00Z"))
        member.poll_multica(CFG)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], ["thread", "send", "mt", "-"])
        self.assertTrue(self.sent[0][1].endswith("fix the bug"))
        self.assertEqual(state.read_links()["member_cursor"], "2026-12-07T15:00:00Z")
        member.poll_multica(CFG)  # same comment again: not resent
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(member.TRIGGER_RE.match("t3 VPS: go").groups(), ("VPS", "go"))
        self.assertEqual(member.TRIGGER_RE.match("t3-mac: go").groups(), ("mac", "go"))
        self.assertEqual(member.TRIGGER_RE.match("t3: go").groups(), (None, "go"))
        self.assertIsNone(member.TRIGGER_RE.match("t3tica is nice"))
        self.assertIsNone(member.TRIGGER_RE.match("t3 fix the bug: later"))  # no device word right before the colon
        self.assertIsNone(member.TRIGGER_RE.match("@t3 go"))
        self.assertEqual(member.last_device([
            {"created_at": "2026-12-07T10:00:00Z", "content": "[Synced from T3 Code @vps]\n\nx"},
            {"created_at": "2026-12-07T11:00:00Z", "content": "[T3_PROMPT @mac] Prompted"},
            {"created_at": "2026-12-07T12:00:00Z", "content": "plain"}]), "mac")
        self.assertEqual(member.last_device([
            {"created_at": "2026-12-07T10:00:00Z", "content": "[Synced from T3 Code @vps]\n\nx"},
            {"created_at": "2026-12-07T11:00:00Z", "content": "[T3_PROMPT @mac] Prompted"}], "2026-12-07T10:30:00Z"), "vps")

        text = json.dumps({"text": self.sent[0][1]})
        self.db(("INSERT INTO orchestration_v2_projection_turn_items VALUES('mt',3,'mu2','user_message','completed','mr2',?)", (text,)),
                ("INSERT INTO orchestration_v2_projection_turn_items VALUES('mt',4,'ma2','assistant_message','completed','mr2','{\"text\":\"fixed\"}')",),
                ("INSERT INTO orchestration_v2_projection_runs VALUES('mr2','mt','completed')",))
        self.calls.clear()
        member.sync_t3_to_multica(CFG)
        [(args, body)] = self.posts()  # no prompt comment for a Multica-originated prompt; the run already ended
        self.assertEqual(args[args.index("--parent") + 1], "c3")
        self.assertIn("fixed", body)


class ServiceTest(unittest.TestCase):
    def test_t3_running_follows_runtime_port(self):
        cfg = config.load()
        self.assertFalse(service.t3_running(cfg))
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        rt = T3_HOME / "userdata" / "server-runtime.json"
        rt.write_text(json.dumps({"host": "0.0.0.0", "port": srv.getsockname()[1]}))
        self.assertTrue(service.t3_running(cfg))
        srv.close()
        self.assertFalse(service.t3_running(cfg))
        rt.unlink()

    def test_unit_files(self):
        self.assertIn('ExecStart="/x/t3tica" run', service.systemd_unit("/x/t3tica", "/bin"))
        self.assertIn("<string>/a&amp;b/t3tica</string>", service.launchd_plist("/a&b/t3tica", "/bin", Path("/l")))


if __name__ == "__main__":
    unittest.main()

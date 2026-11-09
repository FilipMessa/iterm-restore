"""Unit tests that never touch iTerm, ~/.claude, ~/.codex or LaunchAgents."""
import json
import logging
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))

from itermrestore import agents, iterm, procs, restore, service, snapshot  # noqa: E402
from itermrestore.util import Paths, atomic_write_json, load_json  # noqa: E402

FIX = os.path.join(HERE, "fixtures")
logging.getLogger("iterm-restore").addHandler(logging.NullHandler())


def fixture_procs():
    with open(os.path.join(FIX, "ps_ax.txt")) as f:
        return procs.parse_ps_table(f.read())


class TestPs(unittest.TestCase):
    def test_parse_table(self):
        rows = fixture_procs()
        by_pid = {p.pid: p for p in rows}
        self.assertEqual(by_pid[1394].command, "codex")
        self.assertEqual(by_pid[1394].tty, "ttys004")
        self.assertTrue(by_pid[1394].foreground)
        self.assertFalse(by_pid[774].foreground)
        self.assertEqual(by_pid[1394].lstart, "Tue Oct 20 10:48:41 2026")
        self.assertIn("iTermServer", by_pid[15379].command)
        self.assertEqual(by_pid[15379].command.count("Application Support"), 2)

    def test_lstart_epoch(self):
        self.assertEqual(procs.lstart_to_epoch("Tue Oct 20 10:48:41 2026"),
                         time.mktime((2026, 10, 20, 10, 48, 41, 0, 0, -1)))
        self.assertIsNone(procs.lstart_to_epoch("po  9 nov 13:14:17 2026"))

    def test_by_tty(self):
        t = procs.by_tty(fixture_procs())
        self.assertEqual([p.pid for p in t["ttys010"]], [54970, 60092])
        self.assertNotIn("??", t)

    def test_find_iterm(self):
        inst = procs.find_iterm(fixture_procs())
        self.assertEqual(inst["pid"], 15376)
        self.assertEqual(inst["lstart"], "Thu Sep 3 16:09:31 2026")  # whitespace-normalized

    def test_boottime(self):
        self.assertEqual(procs.parse_boottime("{ sec = 1783414369, usec = 73945 } Tue Jul  7 10:52:49 2026"),
                         1783414369.0)

    def test_procargs2(self):
        raw = struct.pack("i", 3) + b"/usr/bin/claude\0\0\0\0claude\0--model\0opus 4\0FOO=bar\0"
        self.assertEqual(procs.parse_procargs2(raw), ["claude", "--model", "opus 4"])

    def test_live_argv_of_self(self):
        argv = procs.proc_argv(os.getpid())
        self.assertTrue(argv and "python" in os.path.basename(argv[0]).lower())


class TestClaudeArgs(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(agents.claude_restore_argv(["claude"], "ID"), ["claude", "--resume", "ID"])

    def test_keeps_flags_drops_session(self):
        argv = ["claude", "--model", "opus", "-c", "--permission-mode", "plan", "--resume",
                "0151ec1e-9ed7-4b10-85d6-4a4b3edd5460", "--session-id", "x", "--fork-session", "--verbose"]
        self.assertEqual(agents.claude_restore_argv(argv, "NEW"),
                         ["claude", "--model", "opus", "--permission-mode", "plan", "--verbose", "--resume", "NEW"])

    def test_resume_with_path_and_variadic(self):
        argv = ["/x/versions/2.1.317", "--session-id", "0151", "--fork-session", "--resume", "/p/a.jsonl",
                "--allowed-tools", "a", "b", "--allowed-tools", "c", "--permission-mode", "auto"]
        self.assertEqual(agents.strip_claude_args(argv[1:]),
                         ["--allowed-tools", "a", "b", "--allowed-tools", "c", "--permission-mode", "auto"])

    def test_equals_forms_and_prompt(self):
        argv = ["claude", "--resume=abc", "--model=sonnet", "-r", "--continue", "fix the bug"]
        self.assertEqual(agents.strip_claude_args(argv[1:]), ["--model=sonnet"])

    def test_bare_resume_flag(self):
        self.assertEqual(agents.strip_claude_args(["-r", "--model", "x"]), ["--model", "x"])

    def test_picker(self):
        self.assertEqual(agents.claude_restore_argv(["claude", "--model", "x"], None),
                         ["claude", "--model", "x", "--resume"])


class TestCodexArgs(unittest.TestCase):
    def test_config_c_is_kept(self):
        p = agents.parse_codex_argv(["codex", "-c", "model=o3", "-m", "gpt-5", "--full-auto"])
        self.assertTrue(p["tui"])
        self.assertEqual(p["options"], ["-c", "model=o3", "-m", "gpt-5", "--full-auto"])

    def test_resume_subcommand(self):
        argv = ["codex", "-p", "work", "resume", "01a1587f-a6aa-7e73-b07a-4c56079d7bb6", "--last"]
        p = agents.parse_codex_argv(argv)
        self.assertEqual(p["subcommand"], "resume")
        self.assertEqual(p["session_arg"], "01a1587f-a6aa-7e73-b07a-4c56079d7bb6")
        self.assertEqual(agents.codex_restore_argv(argv, "NEW"), ["codex", "-p", "work", "resume", "NEW"])

    def test_fork_and_prompt_dropped(self):
        self.assertEqual(agents.codex_restore_argv(["codex", "fork", "abc", "--yolo"], "N"),
                         ["codex", "--yolo", "resume", "N"])
        self.assertEqual(agents.codex_restore_argv(["codex", "-s", "read-only", "explain this"], None),
                         ["codex", "-s", "read-only", "resume"])

    def test_non_tui(self):
        self.assertFalse(agents.parse_codex_argv(
            ["/Applications/ChatGPT.app/x/codex", "-c", "a=b", "app-server", "--x"])["tui"])
        self.assertFalse(agents.parse_codex_argv(["codex", "exec", "do it"])["tui"])
        self.assertIsNone(agents.parse_codex_argv(["claude"]))

    def test_node_wrapper(self):
        p = agents.parse_codex_argv(["node", "/usr/local/lib/node_modules/@openai/codex/bin/codex.js", "-m", "x"])
        self.assertTrue(p["tui"])
        self.assertEqual(p["options"], ["-m", "x"])


class CodexDbMixin:
    def make_dbs(self, d):
        st = sqlite3.connect(os.path.join(d, "state_5.sqlite"))
        st.execute("create table threads (id text primary key, cwd text, created_at integer, updated_at integer, "
                   "source text, originator text, archived integer)")
        st.executemany("insert into threads values (?,?,?,?,?,?,?)", [
            ("T-MAIN", "/p/t", 1000002, 1005000, "cli", "codex-tui", 0),
            ("T-SUB", "/p/t", 1000003, 1006000, '{"subagent":{"other":"guardian"}}', "codex-tui", 0),
            ("T-DESK", "/p/t", 1000001, 1007000, "vscode", "Codex Desktop", 0),
            ("T-ARCH", "/p/t", 1000000, 1008000, "cli", "codex-tui", 1),
            ("T-OLD", "/p/o", 500, 2000000, "cli", "codex-tui", 0),
        ])
        st.commit()
        st.close()
        lg = sqlite3.connect(os.path.join(d, "logs_2.sqlite"))
        lg.execute("create table logs (id integer primary key, ts integer, ts_nanos integer, thread_id text, "
                   "process_uuid text)")
        lg.executemany("insert into logs (ts, ts_nanos, thread_id, process_uuid) values (?,?,?,?)", [
            (2000, 0, "T-LOGGED-OLDPROC", "pid:77:aaaa"),  # older process that reused pid 77
            (1000100, 0, None, "pid:77:bbbb"),
            (1000200, 0, "", "pid:77:bbbb"),
            (1000300, 0, "T-LOGGED", "pid:77:bbbb"),
            (1000400, 0, "T-LOGGED2", "pid:777:cccc"),
        ])
        lg.commit()
        lg.close()


class TestCodexResolver(unittest.TestCase, CodexDbMixin):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.make_dbs(self.d)

    def tearDown(self):
        shutil.rmtree(self.d)

    def proc(self, pid, started):
        lstart = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(started))
        return procs.Proc(pid, "S+", "ttys001", lstart, "codex")

    def test_argv_first(self):
        r = agents.CodexResolver(self.d)
        res = r.resolve(self.proc(77, 1000000), ["codex", "resume", "01a1587f-a6aa-7e73-b07a-4c56079d7bb6"],
                        "/p/t", set())
        self.assertEqual((res["id_source"], res["confidence"]), ("argv", "high"))

    def test_logs_second_and_pid_reuse_guard(self):
        r = agents.CodexResolver(self.d)
        res = r.resolve(self.proc(77, 1000000), ["codex"], "/p/t", set())
        self.assertEqual(res, {"id": "T-LOGGED", "confidence": "high", "id_source": "logs"})
        # pid 7 must not match pid 77/777 rows
        self.assertIsNone(r.from_logs(7, 1000000))

    def test_created_at_third(self):
        r = agents.CodexResolver(self.d)
        res = r.resolve(self.proc(55, 1000000), ["codex"], "/p/t", set())
        self.assertEqual((res["id"], res["confidence"], res["id_source"]), ("T-MAIN", "medium", "created_at"))

    def test_low_confidence_fallback(self):
        r = agents.CodexResolver(self.d)
        res = r.resolve(self.proc(55, 900000), ["codex"], "/p/o", set())
        self.assertEqual((res["id"], res["confidence"]), ("T-OLD", "low"))
        self.assertEqual(r.cache, {})  # low results are not cached

    def test_claimed_and_cache(self):
        r = agents.CodexResolver(self.d)
        p = self.proc(55, 1000000)
        res = r.resolve(p, ["codex"], "/p/t", {"T-MAIN"})
        self.assertNotEqual(res["id"], "T-MAIN")
        r2 = agents.CodexResolver(self.d)
        r2.resolve(p, ["codex"], "/p/t", set())
        key = "55:%s" % p.lstart
        self.assertEqual(r2.cache[key]["id"], "T-MAIN")
        # cached result is reused even if DB disappears
        r3 = agents.CodexResolver("/nonexistent", dict(r2.cache))
        self.assertEqual(r3.resolve(p, ["codex"], "/p/t", set())["id"], "T-MAIN")

    def test_readonly(self):
        db = agents.ro_connect(os.path.join(self.d, "state_5.sqlite"))
        with self.assertRaises(sqlite3.Error):
            db.execute("insert into threads (id) values ('x')")


class TestClaudeSession(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def write(self, pid, **kw):
        data = {"pid": pid, "sessionId": "S%d" % pid, "cwd": "/p", "kind": "interactive"}
        data.update(kw)
        with open(os.path.join(self.d, "%d.json" % pid), "w") as f:
            json.dump(data, f)

    def proc(self, pid, started):
        lstart = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(started))
        return procs.Proc(pid, "S+", "ttys001", lstart, "claude")

    def test_procstart_utc_and_local(self):
        t = 1793777898.0
        p = self.proc(10, t)
        self.write(10, procStart=time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(t)))
        self.assertEqual(agents.read_claude_session(self.d, p)["sessionId"], "S10")
        self.write(10, procStart=time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(t)))
        self.assertIsNotNone(agents.read_claude_session(self.d, p))

    def test_pid_reuse_rejected(self):
        p = self.proc(11, 1793777898.0)
        self.write(11, procStart="Wed Jan  1 00:00:00 2025")
        self.assertIsNone(agents.read_claude_session(self.d, p))

    def test_bg_kind_ignored(self):
        t = 1793777898.0
        p = self.proc(12, t)
        self.write(12, kind="bg", procStart=time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(t)))
        self.assertIsNone(agents.read_claude_session(self.d, p))

    def test_running_ids(self):
        t = 1793777898.0
        p = self.proc(13, t)
        self.write(13, procStart=time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(t)))
        self.write(14, procStart="x")  # dead pid
        self.assertEqual(agents.running_claude_ids(self.d, {13: p}), {"S13"})


def mk_snap(saved_at, pid, lstart, panes_by_tab, started_at=None):
    return {"version": 2, "saved_at": saved_at,
            "iterm": {"pid": pid, "lstart": lstart, "started_at": started_at},
            "windows": [{"bounds": [0, 0, 10, 10], "current_tab": 0,
                         "tabs": [{"title": "", "custom_title": False, "panes": ps} for ps in panes_by_tab]}]}


def claude(i, sid="sess-1", seen=None):
    return {"kind": "claude", "id": i, "cwd": "/p", "argv": ["claude"], "iterm_session_id": sid,
            "seen_at": seen, "confidence": "high"}


def shell(sid="sess-1"):
    return {"kind": "shell", "cwd": "/p", "iterm_session_id": sid}


class TestSnapshotRules(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.paths = Paths(self.d)
        self.cur = {"pid": 100, "lstart": "L1", "started_at": 50}

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_legacy_normalize(self):
        s = snapshot.normalize(load_json(os.path.join(FIX, "legacy_snapshot.json")))
        self.assertEqual(len(s["windows"]), 2)
        self.assertEqual(snapshot.count_agents(s), 3)
        self.assertTrue(s["legacy"])
        self.assertTrue(snapshot.same_instance(s, {"pid": 1, "lstart": "x", "started_at": 1794243000}))
        self.assertFalse(snapshot.same_instance(s, {"pid": 1, "lstart": "x", "started_at": 1794243100}))

    def test_same_instance(self):
        s = mk_snap(60, 100, "L1", [[claude("a")]])
        self.assertTrue(snapshot.same_instance(s, self.cur))
        self.assertFalse(snapshot.same_instance(s, {"pid": 100, "lstart": "L2"}))
        self.assertFalse(snapshot.same_instance(s, None))

    def test_sticky(self):
        old = mk_snap(1000, 100, "L1", [[claude("a", seen=1000)]])
        new = mk_snap(1060, 100, "L1", [[shell()]])
        self.assertEqual(snapshot.apply_sticky(new, old, 1060), 1)
        self.assertEqual(new["windows"][0]["tabs"][0]["panes"][0]["id"], "a")
        new2 = mk_snap(1200, 100, "L1", [[shell()]])
        self.assertEqual(snapshot.apply_sticky(new2, old, 1200), 0)  # > 2 min
        new3 = mk_snap(1060, 100, "L1", [[shell("other-pane")]])
        self.assertEqual(snapshot.apply_sticky(new3, old, 1060), 0)

    def test_guard(self):
        old = mk_snap(1000, 100, "L1", [[claude("a")]])
        empty = mk_snap(1060, 100, "L1", [[shell()]])
        w, g, _ = snapshot.guard_decision(empty, old, True, {}, 1060)
        self.assertFalse(w)
        w, g2, _ = snapshot.guard_decision(empty, old, True, g, 1300)
        self.assertFalse(w)
        self.assertEqual(g2["empty_since"], 1060)
        w, g3, _ = snapshot.guard_decision(empty, old, True, g2, 1060 + snapshot.EMPTY_GRACE)
        self.assertTrue(w)
        self.assertEqual(g3, {})
        self.assertTrue(snapshot.guard_decision(empty, old, False, {}, 1060)[0])  # new instance

    def test_rotation_and_history(self):
        old = mk_snap(1000, 99, "L0", [[claude("a")]])
        atomic_write_json(self.paths.snapshot, old)
        new = mk_snap(2000, 100, "L1", [[shell()]])
        new["boot_time"] = 10
        snapshot.notify = lambda *a: setattr(self, "notified", a)
        status = snapshot.persist(self.paths, new, 2000)
        self.assertIn("rotated", status)
        self.assertIn("notified", status)  # no reboot between: offer a manual restore
        self.assertEqual(load_json(self.paths.previous)["saved_at"], 1000)
        self.assertEqual(load_json(self.paths.snapshot)["saved_at"], 2000)
        # agent-less old snapshot is not rotated
        new2 = mk_snap(3000, 101, "L2", [[shell()]])
        new2["boot_time"] = 10
        self.assertNotIn("rotated", snapshot.persist(self.paths, new2, 3000))
        self.assertEqual(load_json(self.paths.previous)["saved_at"], 1000)

    def test_no_notify_after_reboot_or_restore(self):
        old = mk_snap(1000, 99, "L0", [[claude("a")]])
        atomic_write_json(self.paths.snapshot, old)
        new = mk_snap(2000, 100, "L1", [[shell()]])
        new["boot_time"] = 1500
        snapshot.notify = lambda *a: self.fail("must not notify after reboot")
        self.assertNotIn("notified", snapshot.persist(self.paths, new, 2000))
        atomic_write_json(self.paths.snapshot, old)
        atomic_write_json(self.paths.restored, {"key": snapshot.snapshot_key(old)})
        new["boot_time"] = 10
        self.assertNotIn("notified", snapshot.persist(self.paths, new, 2001))

    def test_persist_holds_empty(self):
        atomic_write_json(self.paths.snapshot, mk_snap(1000, 100, "L1", [[claude("a", seen=1000)]]))
        st = snapshot.persist(self.paths, mk_snap(1300, 100, "L1", [[shell("x")]]), 1300)
        self.assertIn("held", st)
        self.assertEqual(load_json(self.paths.snapshot)["saved_at"], 1000)

    def test_history_ring(self):
        for i in range(15):
            s = mk_snap(i, 1, "L", [[claude("id-%d" % i)]])
            snapshot.history_add(self.paths, s, "snapshot", 1000000 + i)
        names = [n for n in os.listdir(self.paths.history_dir) if n.startswith("snapshot-")]
        self.assertEqual(len(names), snapshot.HISTORY_KEEP)
        # identical content is not added again
        self.assertIsNone(snapshot.history_add(self.paths, mk_snap(99, 1, "L", [[claude("id-14")]]),
                                               "snapshot", 2000000))


class TestRestorePlan(unittest.TestCase):
    def test_shell_line_quoting(self):
        self.assertEqual(restore.shell_line("/p/it's here", ["claude", "--model", "a b", "--resume", "x"]),
                         "cd -- '/p/it'\"'\"'s here' && claude --model 'a b' --resume x")
        self.assertEqual(restore.shell_line(None, None), "")

    def test_dedup_and_running(self):
        snap = mk_snap(1, 1, "L", [[claude("A")], [claude("A")], [claude("B")],
                                   [{"kind": "codex", "id": "C", "cwd": "/c", "confidence": "low", "argv": ["codex"]}],
                                   [{"kind": "codex", "id": "D", "cwd": "/c", "confidence": "medium",
                                     "argv": ["codex", "-c", "x=y"]}],
                                   [shell()]])
        plan = restore.build_plan(snap, {("claude", "B")})
        panes = [t["panes"][0] for t in plan[0]["tabs"]]
        self.assertEqual([p["action"] for p in panes], ["resume", "cd", "skip-running", "picker", "resume", "cd"])
        self.assertEqual(panes[3]["argv"], ["codex", "resume"])
        self.assertEqual(panes[4]["argv"], ["codex", "-c", "x=y", "resume", "D"])
        self.assertTrue(plan[0]["tabs"][2]["skip"])
        self.assertFalse(plan[0]["skip"])

    def test_no_continue_or_last_fallback(self):
        snap = mk_snap(1, 1, "L", [[{"kind": "claude", "id": None, "cwd": "/p", "argv": ["claude", "-c"]}],
                                   [{"kind": "codex", "id": None, "cwd": "/p", "argv": ["codex", "resume", "--last"]}]])
        plan = restore.build_plan(snap, set())
        lines = [t["panes"][0]["line"] for t in plan[0]["tabs"]]
        self.assertEqual(lines, ["cd -- /p && claude --resume", "cd -- /p && codex resume"])
        for l in lines:
            self.assertNotIn("--last", l)
            self.assertNotIn(" -c", l)

    def test_rerun_is_idempotent(self):
        snap = mk_snap(1, 1, "L", [[claude("A"), shell()], [claude("B")]])
        plan = restore.build_plan(snap, {("claude", "A"), ("claude", "B")})
        self.assertTrue(plan[0]["skip"])
        self.assertEqual(restore.plan_counts(plan)["tabs"], 0)

    def test_window_order_back_to_front(self):
        snap = mk_snap(1, 1, "L", [[claude("A")]])
        snap["windows"].append({"bounds": None, "current_tab": None,
                                "tabs": [{"title": "", "panes": [claude("B")]}]})
        plan = restore.build_plan(snap, set())
        self.assertEqual([w["z"] for w in plan], [1, 0])  # front window created last

    def test_current_tab_remap(self):
        snap = mk_snap(1, 1, "L", [[claude("A")], [claude("B")], [claude("C")]])
        snap["windows"][0]["current_tab"] = 2
        plan = restore.build_plan(snap, {("claude", "A")})
        self.assertEqual(plan[0]["current_tab"], 1)

    def test_auto_decision(self):
        s = mk_snap(1000, 1, "L", [[claude("A")]])
        self.assertTrue(restore.auto_decision(s, 2000, None)[0])
        self.assertFalse(restore.auto_decision(s, 500, None)[0])  # no reboot since snapshot
        self.assertFalse(restore.auto_decision(s, 2000, snapshot.snapshot_key(s))[0])  # already restored
        self.assertFalse(restore.auto_decision(mk_snap(1000, 1, "L", [[shell()]]), 2000, None)[0])

    def test_select_source(self):
        d = tempfile.mkdtemp()
        try:
            p = Paths(d)
            atomic_write_json(p.previous, mk_snap(500, 98, "L", [[claude("P")]]))
            atomic_write_json(p.snapshot, mk_snap(1000, 99, "L", [[claude("S")]]))
            self.assertEqual(restore.select_source(p, {"pid": 100, "lstart": "M"})[0], p.snapshot)
            self.assertEqual(restore.select_source(p, {"pid": 99, "lstart": "L"})[0], p.previous)
            self.assertEqual(restore.select_source(p, None)[0], p.snapshot)
        finally:
            shutil.rmtree(d)


class TestAppleScript(unittest.TestCase):
    def test_as_quote(self):
        self.assertEqual(iterm.as_quote('a "b" \\ c\nd'), '"a \\"b\\" \\\\ cd"')

    def test_parse_query(self):
        US, RS = iterm.US, iterm.RS
        text = RS.join(["OK",
                        US.join(["W", "245513", "false", "208,42,930,834", "U2"]),
                        US.join(["T", "1", "MY TITLE"]),
                        US.join(["S", "/dev/ttys001", "claude", "U1", "Default"]),
                        US.join(["T", "2", "-zsh"]),
                        US.join(["S", "/dev/ttys002", "-zsh", "U2", "Default"]),
                        US.join(["S", "/dev/ttys003", "-zsh", "U3", ""]),
                        US.join(["W", "9", "true", "", "X"]), ""])
        w = iterm.parse_query_output(text)
        self.assertEqual(len(w), 2)
        self.assertEqual(w[0]["bounds"], [208, 42, 930, 834])
        self.assertEqual(w[0]["current_tab"], 1)
        self.assertTrue(w[0]["tabs"][0]["custom_title"])
        self.assertFalse(w[0]["tabs"][1]["custom_title"])
        self.assertEqual(len(w[0]["tabs"][1]["sessions"]), 2)
        self.assertTrue(w[1]["hotkey"])
        self.assertIsNone(iterm.parse_query_output("NOT_RUNNING\n"))
        with self.assertRaises(iterm.AppleScriptError):
            iterm.parse_query_output("garbage")

    def test_error_code(self):
        self.assertEqual(iterm.error_code("execution error: Not authorized to send Apple events to iTerm. (-1743)"),
                         -1743)

    def test_scripts_use_write_text(self):
        s = iterm.script_new_window("", None, ["cd -- /p && claude --resume x", "cd -- /q"], None)
        self.assertIn("write text", s)
        self.assertIn("split vertically", s)
        self.assertNotIn(" command ", s)
        self.assertIn('application id "com.googlecode.iterm2"', s)
        self.assertIn("is running", iterm.QUERY_SCRIPT)


class TestTemplates(unittest.TestCase):
    def test_no_hardcoded_home(self):
        root = os.path.dirname(HERE)
        for rel in ("launchd/snapshot.plist.template", "launchd/restore.plist.template", "launchd/menubar.plist.template", "install.sh",
                    "uninstall.sh"):
            with open(os.path.join(root, rel)) as f:
                self.assertNotIn("/Users/filip", f.read(), rel)


class ServiceTests(unittest.TestCase):
    NO_RESTORE = {"title": "No Sessions to Restore", "enabled": False}

    def vm(self, enabled=True, health=None, running=True, snap=None, wake=None, now=10000.0):
        return service.view_model(enabled, health, running, snap, self.NO_RESTORE, wake, now, "/log")

    def snap(self, saved_at=9990.0):
        return {"saved_at": saved_at, "windows": [{"tabs": [{"panes": [{"kind": "claude"}]}]}]}

    def test_parse_disabled(self):
        out = '\t"local.iterm-restore.snapshot" => disabled\n\t"com.other" => enabled\n'
        self.assertTrue(service.is_disabled(out, "local.iterm-restore.snapshot"))
        self.assertFalse(service.is_disabled(out, "com.other"))
        self.assertFalse(service.is_disabled(out, "missing"))
        self.assertTrue(service.is_disabled('"a" => true', "a"))

    def fake_runner(self, loaded=False):
        calls = []

        def runner(cmd):
            calls.append(cmd[1:])
            return (0 if cmd[1] != "print" or loaded else 113), "", ""
        return calls, runner

    def test_turn_off_survives_restart(self):
        calls, runner = self.fake_runner()
        self.assertEqual(service.set_enabled(False, "/agents", runner), [])
        verbs = [c[0] for c in calls]
        self.assertEqual(verbs.count("disable"), 2)
        self.assertEqual(verbs.count("bootout"), 2)

    def test_turn_on_does_not_load_restore_agent(self):
        calls, runner = self.fake_runner()
        self.assertEqual(service.set_enabled(True, "/agents", runner), [])
        self.assertEqual([c[0] for c in calls].count("enable"), 2)
        boots = [c for c in calls if c[0] == "bootstrap"]
        self.assertEqual(len(boots), 1)
        self.assertTrue(boots[0][2].endswith("local.iterm-restore.snapshot.plist"))

    def test_on_state(self):
        v = self.vm(health={"ok_at": 9990.0}, snap=self.snap())
        self.assertEqual((v["state"], v["toggle_title"], v["toggle_command"]), ("on", "Turn Off", "--turn-off"))
        self.assertIn("just now", v["detail"])
        self.assertIn("1 session in 1 window", v["detail"])

    def test_off_wins_over_problems(self):
        v = self.vm(enabled=False, health={"error_code": -1743})
        self.assertEqual((v["state"], v["toggle_title"]), ("off", "Turn On"))
        self.assertIsNone(v["fix"])

    def test_permission_offers_fix(self):
        v = self.vm(health={"error_code": -1743})
        self.assertEqual(v["state"], "attention")
        self.assertIn("Privacy_Automation", v["fix"]["url"])

    def test_stale_only_while_iterm_open_and_awake(self):
        old = {"ok_at": 1000.0}
        self.assertEqual(self.vm(health=old)["headline"], "Saving Has Stopped")
        self.assertEqual(self.vm(health=old, running=False)["state"], "on")
        self.assertEqual(self.vm(health=old, wake=9950.0)["state"], "on")

    def test_failure_without_any_good_run_is_reported(self):
        failing = {"error_code": -1712, "error_since": 1000.0}
        self.assertEqual(self.vm(health=failing)["state"], "attention")
        self.assertEqual(self.vm(health=dict(failing, error_since=9990.0))["state"], "on")

    def test_turn_on_does_not_auto_restore_old_sessions(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        paths = Paths(tmp)
        old = {"version": snapshot.SNAPSHOT_VERSION, "saved_at": 100.0, "iterm": {"pid": 1, "lstart": "x"},
               "windows": [{"tabs": [{"panes": [{"kind": "claude", "id": "a"}]}]}]}
        atomic_write_json(paths.snapshot, old)
        atomic_write_json(paths.health, {"error_code": -1743})
        src = snapshot.normalize(load_json(paths.snapshot))
        self.assertTrue(restore.auto_decision(src, 200.0, snapshot.restored_key(paths))[0])
        service.prepare_turn_on(paths, None, 300.0)
        self.assertFalse(restore.auto_decision(src, 200.0, snapshot.restored_key(paths))[0])
        self.assertEqual(load_json(paths.health), {"ok_at": 300.0})

    def test_ago_is_coarse(self):
        self.assertEqual(service.ago(30), "just now")
        self.assertEqual(service.ago(180), "3 min ago")
        self.assertEqual(service.ago(7200), "2 h ago")

    def test_restore_view(self):
        counts = {"windows": 2, "tabs": 3, "resume": 3, "picker": 1, "cd": 0, "skip-running": 0}
        v = service.restore_view({"saved_at": 1.0}, "/s.json", counts)
        self.assertTrue(v["enabled"])
        self.assertEqual(v["message"], "Restore 4 sessions?")
        self.assertEqual(v["source"], "/s.json")
        self.assertEqual(v["key"], snapshot.snapshot_key({"saved_at": 1.0}))
        none = dict(counts, tabs=0, resume=0, picker=0)
        self.assertFalse(service.restore_view({"saved_at": 1.0}, "/s.json", none)["enabled"])
        self.assertFalse(service.restore_view(None, None, None)["enabled"])


if __name__ == "__main__":
    unittest.main()

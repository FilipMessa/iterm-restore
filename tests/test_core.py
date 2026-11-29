"""Unit tests that never touch iTerm, ~/.claude, ~/.codex or LaunchAgents."""
import io
import json
import logging
import os
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))

from itermrestore import agents, config, iterm, procs, restore, service, snapshot  # noqa: E402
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


def write_config(d, data, raw=False):
    path = os.path.join(d, "config.json")
    with open(path, "w") as f:
        f.write(data if raw else json.dumps(data))
    return path


def cfg(*entries):
    return config.Config([list(e) for e in entries])


def generic(argv, cwd="/p", fg_cwd=None, sid="sess-1"):
    pane = {"kind": "shell", "cwd": cwd, "iterm_session_id": sid, "fg_argv": argv,
            "fg_command": " ".join(argv)}
    if fg_cwd:
        pane["fg_cwd"] = fg_cwd
    return pane


class TestConfig(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_missing_file_is_off(self):
        c = config.load(os.path.join(self.d, "nope.json"))
        self.assertEqual(c.restore_commands, [])
        self.assertFalse(c.matches(["npm", "run", "dev"]))

    def test_malformed_is_off_and_warns(self):
        for raw in ("{not json", "[]", '"x"', '{"restore_commands": "npm"}', '{"restore_commands": {"a": 1}}', ""):
            with self.assertLogs("iterm-restore", level="WARNING"):
                c = config.load(write_config(self.d, raw, raw=True))
            self.assertEqual(c.restore_commands, [], raw)

    def test_valid(self):
        path = write_config(self.d, {"restore_commands": [["npm", "run", "dev"], ["ssh"]]})
        c = config.load(path)
        self.assertEqual(c.restore_commands, [["npm", "run", "dev"], ["ssh"]])

    def test_missing_key_warns(self):
        for data in ({}, {"restore_command": [["ssh"]]}):  # the second is a typo
            with self.assertLogs("iterm-restore", level="WARNING") as cm:
                c = config.load(write_config(self.d, data))
            self.assertEqual(c.restore_commands, [])
            self.assertTrue(any("restore_commands" in r.getMessage() for r in cm.records), data)
        with self.assertLogs("iterm-restore", level="WARNING") as cm:
            config.load(write_config(self.d, {"restore_command": [["ssh"]]}))
        self.assertTrue(any("restore_command'" in r.getMessage() and "unknown key" in r.getMessage()
                            for r in cm.records))
        with self.assertRaises(AssertionError):  # quiet mode (menu bar, snapshot): no warning
            with self.assertLogs("iterm-restore", level="WARNING"):
                config.load(write_config(self.d, {}), warn=False)

    def test_unknown_key_warns_but_keeps_valid_entries(self):
        path = write_config(self.d, {"restore_commands": [["ssh"]], "future_key": 1})
        with self.assertLogs("iterm-restore", level="WARNING") as cm:
            c = config.load(path)
        self.assertEqual(c.restore_commands, [["ssh"]])
        self.assertEqual(len(cm.records), 1)
        self.assertIn("future_key", cm.records[0].getMessage())

    def test_allowed_argv(self):
        c = cfg(["npm", "run", "dev"], ["ssh"])
        self.assertEqual(c.allowed_argv(["ssh", "h"]), ["ssh", "h"])
        self.assertEqual(c.allowed_argv(["npm run dev", "", ""]), ["npm", "run", "dev"])  # renamed title undone
        for bad in (["vim"], ["zsh"], ["-zsh"], [], None, "ssh", ["ssh", 1], [""]):
            self.assertIsNone(c.allowed_argv(bad), bad)
        self.assertIsNone(cfg(["zsh"]).allowed_argv(["zsh"]))  # a shell is never allowed
        self.assertIsNone(cfg().allowed_argv(["ssh"]))

    def test_invalid_entries_dropped_others_kept(self):
        path = write_config(self.d, {"restore_commands": [["ssh"], [], "make watch", [1, 2], [""],
                                                          ["/usr/bin/ssh"], ["make", "watch"]]})
        with self.assertLogs("iterm-restore", level="WARNING") as cm:
            c = config.load(path)
        self.assertEqual(c.restore_commands, [["ssh"], ["make", "watch"]])
        self.assertEqual(len(cm.records), 5)

    def test_warnings_can_be_silenced(self):
        with self.assertRaises(AssertionError):  # assertNoLogs is 3.10+
            with self.assertLogs("iterm-restore", level="WARNING"):
                config.load(write_config(self.d, "{bad", raw=True), warn=False)

    def test_env_override(self):
        old = os.environ.get(config.ENV_VAR)
        try:
            os.environ[config.ENV_VAR] = "/some/where.json"
            self.assertEqual(config.config_path(), "/some/where.json")
            del os.environ[config.ENV_VAR]
            self.assertTrue(config.config_path().endswith("/.config/iterm-restore/config.json"))
        finally:
            if old is not None:
                os.environ[config.ENV_VAR] = old


class TestAllowlistMatching(unittest.TestCase):
    def test_positive(self):
        c = cfg(["npm", "run", "dev"], ["ssh"], ["make", "watch"])
        self.assertTrue(c.matches(["npm", "run", "dev"]))
        self.assertTrue(c.matches(["npm", "run", "dev", "--", "--port", "3000"]))  # extra args are replayed
        self.assertTrue(c.matches(["ssh", "-p", "2222", "host"]))
        self.assertTrue(c.matches(["make", "watch"]))

    def test_basename_of_argv0(self):
        c = cfg(["ssh"])
        self.assertTrue(c.matches(["/usr/bin/ssh", "host"]))
        self.assertFalse(c.matches(["/usr/bin/ssh-agent"]))
        self.assertFalse(c.matches(["/tmp/ssh/evil"]))  # only the last path component counts

    def test_negative(self):
        c = cfg(["npm", "run", "dev"], ["make", "watch"])
        self.assertFalse(c.matches(["npm", "run", "build"]))
        self.assertFalse(c.matches(["npm", "install"]))
        self.assertFalse(c.matches(["yarn", "run", "dev"]))
        self.assertFalse(c.matches(["vim", "x"]))
        self.assertFalse(c.matches([]))
        self.assertFalse(c.matches(None))
        self.assertFalse(c.matches(["", "run", "dev"]))
        self.assertFalse(cfg().matches(["ssh"]))

    def test_prefix_edges(self):
        c = cfg(["npm", "run", "dev"])
        self.assertFalse(c.matches(["npm", "run"]))  # shorter than the entry
        self.assertFalse(c.matches(["npm"]))
        self.assertFalse(c.matches(["npm", "run", "devtools"]))  # tokens are exact, not string prefixes
        self.assertFalse(c.matches(["npm", "run", "dev2"]))
        self.assertFalse(c.matches(["npm", "start", "run", "dev"]))  # prefix, not subsequence
        self.assertFalse(cfg(["ssh"]).matches(["ssh2"]))
        self.assertFalse(cfg(["ss"]).matches(["ssh"]))

    def test_non_string_argv(self):
        self.assertFalse(cfg(["ssh"]).matches(["ssh", 5]))


class TestShellDetection(unittest.TestCase):
    def test_is_shell(self):
        for a in ("zsh", "-zsh", "/bin/bash", "-bash", "fish", "sh"):
            self.assertTrue(procs.is_shell(a), a)
        for a in ("ssh", "mosh", "/usr/bin/ssh", "npm", "vim", "rush"):
            self.assertFalse(procs.is_shell(a), a)

    def test_effective_argv_title_rewrite(self):
        self.assertEqual(procs.effective_argv(["npm run dev", "", ""]), ["npm", "run", "dev"])
        self.assertEqual(procs.effective_argv(["npm", "run", "dev"]), ["npm", "run", "dev"])
        self.assertEqual(procs.effective_argv(["ssh", "host", ""]), ["ssh", "host", ""])
        self.assertEqual(procs.effective_argv(["a b", "c"]), ["a b", "c"])


def P(pid, command, stat="S+", tty="ttys001"):
    return procs.Proc(pid, stat, tty, "Tue Oct 20 10:48:41 2026", command)


class TestSnapshotArgv(unittest.TestCase):
    def describe(self, tty_procs, argvs, cwds, allow=None, lookups=None):
        d = tempfile.mkdtemp()

        def cwd_of(pid):
            if lookups is not None:
                lookups.append(pid)
            return cwds.get(pid)
        try:
            return snapshot.describe_pane({"tty": "/dev/ttys001", "unique_id": "U1", "profile": "Default"},
                                          tty_procs, os.path.join(d, "sessions"), None, set(),
                                          lambda p: argvs[p.pid], cwd_of, 100.0, allow)
        finally:
            shutil.rmtree(d)

    def test_allowlisted_program_records_full_argv_and_cwd(self):
        argv = ["ssh", "-p", "2222", "user@host name"]
        pane = self.describe([P(10, "-zsh", "Ss"), P(20, "ssh -p 2222 user@host name")],
                             {10: ["-zsh"], 20: argv}, {10: "/home", 20: "/work"}, cfg(["ssh"]))
        self.assertEqual(pane["kind"], "shell")
        self.assertEqual(pane["fg_argv"], argv)  # a list, not the truncated string
        self.assertEqual(pane["fg_cwd"], "/work")
        self.assertEqual(pane["cwd"], "/work")
        self.assertEqual(pane["fg_command"], "ssh -p 2222 user@host name")  # kept for compatibility

    def test_not_allowlisted_program_records_no_argv(self):
        pane = self.describe([P(10, "-zsh", "Ss"), P(20, "mysql -pSECRET")],
                             {10: ["-zsh"], 20: ["mysql", "-pSECRET"]}, {20: "/work"}, cfg(["ssh"], ["npm", "run", "dev"]))
        self.assertNotIn("fg_argv", pane)
        self.assertNotIn("fg_cwd", pane)
        self.assertNotIn("SECRET", json.dumps({k: v for k, v in pane.items() if k != "fg_command"}))

    def test_no_config_captures_nothing_and_adds_no_lookups(self):
        for allow in (None, cfg()):
            lookups, argv_calls = [], []
            pane = self.describe([P(10, "-zsh", "Ss"), P(20, "ssh h")], {10: ["-zsh"], 20: ["ssh", "h"]},
                                 {20: "/work"}, allow, lookups)
            self.assertNotIn("fg_argv", pane)
            self.assertNotIn("fg_cwd", pane)
            self.assertEqual(lookups, [20])  # only the one lookup that existed before (the pane cwd)
            self.assertEqual(pane["cwd"], "/work")
            self.assertEqual(pane["fg_command"], "ssh h")

    def test_long_argv_is_not_truncated(self):
        argv = ["make", "watch", "X=" + "a" * 500]
        pane = self.describe([P(20, " ".join(argv))], {20: argv}, {20: "/p"}, cfg(["make", "watch"]))
        self.assertEqual(pane["fg_argv"], argv)
        self.assertEqual(len(pane["fg_command"]), 200)

    def test_foreground_group_uses_first_non_shell_process(self):
        # `npm run dev`: npm renames itself, spawns sh -c and a node child that is the newest process
        tty = [P(10, "-zsh", "Ss"), P(20, "npm run dev"), P(21, "sh -c vite"),
               P(22, "node /p/node_modules/.bin/vite")]
        argvs = {10: ["-zsh"], 20: ["npm run dev", "", ""], 21: ["sh", "-c", "vite"],
                 22: ["node", "/p/node_modules/.bin/vite"]}
        cwds = {20: "/p", 21: "/p", 22: "/p/app"}
        pane = self.describe(tty, argvs, cwds, cfg(["npm", "run", "dev"]))
        self.assertEqual(pane["fg_argv"], ["npm", "run", "dev"])
        self.assertEqual(pane["fg_cwd"], "/p")
        # the node child alone is not what was allowlisted
        self.assertNotIn("fg_argv", self.describe(tty, argvs, cwds, cfg(["vite"])))

    def test_plain_shell_has_no_argv(self):
        pane = self.describe([P(10, "-zsh")], {10: ["-zsh"]}, {10: "/p"}, cfg(["zsh"], ["ssh"]))
        self.assertNotIn("fg_argv", pane)
        self.assertNotIn("fg_command", pane)
        self.assertEqual(pane["cwd"], "/p")

    def test_background_job_is_not_recorded(self):
        pane = self.describe([P(10, "-zsh"), P(20, "vim x", "T")], {10: ["-zsh"], 20: ["vim", "x"]}, {10: "/p"},
                             cfg(["vim"]))
        self.assertNotIn("fg_argv", pane)

    def test_state_files_are_private(self):
        d = tempfile.mkdtemp()
        try:
            paths = Paths(d)
            now = 1000.0
            old = mk_snap(500, 98, "L", [[claude("P")]])
            atomic_write_json(paths.snapshot, old)
            os.chmod(paths.snapshot, 0o644)
            new = mk_snap(now, 99, "L2", [[generic(["ssh", "h"])]])
            new["iterm"] = {"pid": 99, "lstart": "L2", "started_at": 1}
            snapshot.persist(paths, new, now)
            files = [paths.snapshot, paths.previous] + [os.path.join(paths.history_dir, n)
                                                         for n in os.listdir(paths.history_dir)]
            self.assertGreaterEqual(len(files), 4)
            for f in files:
                self.assertEqual(os.stat(f).st_mode & 0o777, 0o600, f)
        finally:
            shutil.rmtree(d)

    def test_sticky_keeps_restartable_program(self):
        old = mk_snap(1000, 100, "L1", [[generic(["ssh", "h"])]])
        old["windows"][0]["tabs"][0]["panes"][0]["seen_at"] = 1000
        new = mk_snap(1060, 100, "L1", [[shell()]])
        allow = cfg(["ssh"])
        self.assertEqual(snapshot.apply_sticky(new, old, 1060, allow=allow), 1)
        self.assertEqual(new["windows"][0]["tabs"][0]["panes"][0]["fg_argv"], ["ssh", "h"])
        other = mk_snap(1060, 100, "L1", [[generic(["vim", "x"])]])  # now runs something else: not overwritten
        self.assertEqual(snapshot.apply_sticky(other, old, 1060, allow=allow), 0)
        late = mk_snap(1300, 100, "L1", [[shell()]])
        self.assertEqual(snapshot.apply_sticky(late, old, 1300, allow=allow), 0)

    def test_sticky_drops_commands_the_config_no_longer_allows(self):
        old = mk_snap(1000, 100, "L1", [[generic(["ssh", "h"])]])
        old["windows"][0]["tabs"][0]["panes"][0]["seen_at"] = 1000
        for allow in (None, cfg(), cfg(["make"])):
            new = mk_snap(1060, 100, "L1", [[shell()]])
            self.assertEqual(snapshot.apply_sticky(new, old, 1060, allow=allow), 0)
            self.assertNotIn("fg_argv", new["windows"][0]["tabs"][0]["panes"][0])

    def test_sticky_agent_replaced_by_command_keeps_the_command(self):
        old = mk_snap(1000, 100, "L1", [[claude("a", seen=1000)]])
        new = mk_snap(1060, 100, "L1", [[generic(["ssh", "h"])]])  # claude ended, user started an allowed program
        self.assertEqual(snapshot.apply_sticky(new, old, 1060, allow=cfg(["ssh"])), 0)
        pane = new["windows"][0]["tabs"][0]["panes"][0]
        self.assertEqual((pane["kind"], pane["fg_argv"]), ("shell", ["ssh", "h"]))
        # a not allowlisted program (no fg_argv) behaves as before: the agent entry is kept
        new2 = mk_snap(1060, 100, "L1", [[shell()]])
        self.assertEqual(snapshot.apply_sticky(new2, old, 1060, allow=cfg(["ssh"])), 1)
        self.assertEqual(new2["windows"][0]["tabs"][0]["panes"][0]["id"], "a")


class TestCommandRestore(unittest.TestCase):
    def test_no_config_is_exactly_today(self):
        snap = mk_snap(1, 1, "L", [[generic(["npm", "run", "dev"])], [claude("A")]])
        for allow in (None, cfg()):
            plan = restore.build_plan(snap, set(), allow)
            panes = [t["panes"][0] for t in plan[0]["tabs"]]
            self.assertEqual([p["action"] for p in panes], ["cd", "resume"])
            self.assertEqual(panes[0]["line"], "cd -- /p")
            self.assertEqual(restore.plan_counts(plan)["command"], 0)

    def test_allowlisted_command_is_planned(self):
        snap = mk_snap(1, 1, "L", [[generic(["npm", "run", "dev"], cwd="/p/sub", fg_cwd="/p")]])
        plan = restore.build_plan(snap, set(), cfg(["npm", "run", "dev"]))
        p = plan[0]["tabs"][0]["panes"][0]
        self.assertEqual((p["action"], p["kind"]), ("command", "command"))
        self.assertEqual(p["line"], "cd -- /p && npm run dev")  # the program's own cwd, not the pane's
        self.assertEqual(restore.plan_counts(plan)["command"], 1)

    def test_not_allowlisted_is_cd_only(self):
        snap = mk_snap(1, 1, "L", [[generic(["npm", "run", "build"])], [generic(["npm", "run", "devtools"])]])
        plan = restore.build_plan(snap, set(), cfg(["npm", "run", "dev"]))
        self.assertEqual([t["panes"][0]["action"] for t in plan[0]["tabs"]], ["cd", "cd"])

    def test_agent_pane_wins(self):
        pane = claude("A")
        pane.update(fg_argv=["ssh", "h"], fg_cwd="/elsewhere")
        codex = {"kind": "codex", "id": "C", "cwd": "/c", "confidence": "high", "argv": ["codex"],
                 "fg_argv": ["ssh", "h"]}
        plan = restore.build_plan(mk_snap(1, 1, "L", [[pane], [codex]]), set(), cfg(["ssh"], ["claude"], ["codex"]))
        panes = [t["panes"][0] for t in plan[0]["tabs"]]
        self.assertEqual([p["action"] for p in panes], ["resume", "resume"])
        self.assertEqual(panes[0]["line"], "cd -- /p && claude --resume A")
        self.assertEqual(panes[1]["line"], "cd -- /c && codex resume C")
        # an allowlisted `claude` command never replaces agent handling for a shell pane either
        dup = mk_snap(1, 1, "L", [[claude("A")], [claude("A")]])
        self.assertEqual([t["panes"][0]["action"] for t in restore.build_plan(dup, set(), cfg(["claude"]))[0]["tabs"]],
                         ["resume", "cd"])

    def test_login_shell_never_restarted(self):
        # the snapshot never records a shell as fg_argv, and an allowlist entry alone must not start one
        snap = mk_snap(1, 1, "L", [[generic(["zsh"])], [generic(["-zsh"])], [generic(["/bin/bash", "-l"])]])
        plan = restore.build_plan(snap, set(), cfg(["zsh"], ["-zsh"], ["bash", "-l"]))
        self.assertEqual([t["panes"][0]["action"] for t in plan[0]["tabs"]], ["cd", "cd", "cd"])

    def test_quoting_every_token(self):
        argv = ["ssh", "-o", "ProxyCommand=nc %h 22; rm -rf ~", "host name", "it's", "$(id)", "`id`", "a\\b", "",
                "*", "x&y"]
        snap = mk_snap(1, 1, "L", [[generic(argv, cwd="/p/it's here; ls")]])
        plan = restore.build_plan(snap, set(), cfg(["ssh"]))
        line = plan[0]["tabs"][0]["panes"][0]["line"]
        parts = shlex.split(line)
        self.assertEqual(parts[:4], ["cd", "--", "/p/it's here; ls", "&&"])
        self.assertEqual(parts[4:], argv)  # the shell reads back exactly the saved tokens
        # and the AppleScript literal that carries the line round-trips as well
        lit = iterm.as_quote(line)
        self.assertEqual(lit[1:-1].replace('\\"', '"').replace("\\\\", "\\"), line)
        script = iterm.script_new_window("", None, [line], None)
        self.assertIn("write text " + lit, script)

    def test_control_characters_are_refused(self):
        for bad in (["ssh", "a\nb"], ["ssh", "a\rb"], ["ssh", "a\x00b"], ["ssh", "a\x1bb"]):
            plan = restore.build_plan(mk_snap(1, 1, "L", [[generic(bad)]]), set(), cfg(["ssh"]))
            p = plan[0]["tabs"][0]["panes"][0]
            self.assertEqual(p["action"], "cd", bad)
            self.assertEqual(p["line"], "cd -- /p")
            self.assertIn("not restarted", p["note"])

    def test_no_cwd_is_refused(self):
        pane = generic(["ssh", "h"], cwd=None)
        p = restore.build_plan(mk_snap(1, 1, "L", [[pane]]), set(), cfg(["ssh"]))[0]["tabs"][0]["panes"][0]
        self.assertEqual(p["action"], "cd")
        self.assertIn("not restarted", p["note"])

    def test_snapshot_is_revalidated_against_current_allowlist(self):
        snap = mk_snap(1, 1, "L", [[generic(["rm", "-rf", "/"])]])
        plan = restore.build_plan(snap, set(), cfg(["ssh"]))
        self.assertEqual(plan[0]["tabs"][0]["panes"][0]["action"], "cd")
        for bad in ("ssh", None, 5, [], [5], [""]):
            pane = generic(["ssh"])
            pane["fg_argv"] = bad
            plan = restore.build_plan(mk_snap(1, 1, "L", [[pane]]), set(), cfg(["ssh"]))
            self.assertNotEqual(plan[0]["tabs"][0]["panes"][0]["action"], "command", bad)

    def test_idempotency_same_argv_and_cwd_is_skipped(self):
        argv = ["npm", "run", "dev"]
        snap = mk_snap(1, 1, "L", [[generic(argv, fg_cwd="/p")]])
        allow = cfg(["npm", "run", "dev"])
        plan = restore.build_plan(snap, {restore.command_key(argv, "/p")}, allow)
        self.assertTrue(plan[0]["skip"])
        self.assertEqual(plan[0]["tabs"][0]["panes"][0]["action"], "skip-running")
        self.assertEqual(restore.plan_counts(plan)["tabs"], 0)
        for other in (restore.command_key(argv, "/elsewhere"), restore.command_key(["npm", "run", "dev", "-x"], "/p"),
                      ("claude", "p")):
            plan = restore.build_plan(snap, {other}, allow)
            self.assertEqual(plan[0]["tabs"][0]["panes"][0]["action"], "command")

    def test_tab_with_running_command_and_new_command_is_not_skipped(self):
        a, b = ["ssh", "a"], ["ssh", "b"]
        snap = mk_snap(1, 1, "L", [[generic(a, fg_cwd="/p"), generic(b, fg_cwd="/p")]])
        plan = restore.build_plan(snap, {restore.command_key(a, "/p")}, cfg(["ssh"]))
        self.assertFalse(plan[0]["skip"])
        self.assertEqual([p["action"] for p in plan[0]["tabs"][0]["panes"]], ["skip-running", "command"])
        self.assertEqual([p["line"] for p in plan[0]["tabs"][0]["panes"]], ["", "cd -- /p && ssh b"])

    def test_identical_panes_in_one_snapshot_both_start(self):
        snap = mk_snap(1, 1, "L", [[generic(["ssh", "h"])], [generic(["ssh", "h"])]])
        plan = restore.build_plan(snap, set(), cfg(["ssh"]))
        self.assertEqual([t["panes"][0]["action"] for t in plan[0]["tabs"]], ["command", "command"])

    def test_running_commands_sees_real_process(self):
        d = os.path.realpath(tempfile.mkdtemp())
        proc = subprocess.Popen(["/bin/sleep", "30"], cwd=d)
        try:
            rows = [P(proc.pid, "/bin/sleep 30"), P(os.getpid(), "python", tty="??")]
            found = restore.running_commands(rows, cfg(["sleep"]))
            self.assertIn(restore.command_key(["/bin/sleep", "30"], d), found)
            self.assertEqual(restore.running_commands(rows, cfg(["tail"])), set())
            self.assertEqual(restore.running_commands([P(proc.pid, "x", tty="??")], cfg(["sleep"])), set())
        finally:
            proc.kill()
            proc.wait()
            shutil.rmtree(d)

    def test_dry_run_output_is_labelled(self):
        snap = mk_snap(1, 1, "L", [[generic(["npm", "run", "dev"], fg_cwd="/p")], [claude("A")], [shell()]])
        plan = restore.build_plan(snap, set(), cfg(["npm", "run", "dev"]))
        out = io.StringIO()
        restore.print_plan(plan, out=out)
        text = out.getvalue()
        line = next(l for l in text.splitlines() if "npm run dev" in l)
        self.assertIn("command", line)
        self.assertIn("ALLOWLISTED COMMAND", line)
        self.assertIn("cd -- /p && npm run dev", line)
        self.assertNotIn("ALLOWLISTED", next(l for l in text.splitlines() if "claude --resume" in l))
        # without an allowlist the same snapshot prints no command at all
        out2 = io.StringIO()
        restore.print_plan(restore.build_plan(snap, set()), out=out2)
        self.assertNotIn("npm", out2.getvalue())

    def test_dry_run_script_shows_the_command(self):
        snap = mk_snap(1, 1, "L", [[generic(["ssh", "h"])]])
        plan = restore.build_plan(snap, set(), cfg(["ssh"]))
        out = io.StringIO()
        restore.print_plan(plan, out=out, show_scripts=True)
        self.assertIn('write text "cd -- /p && ssh h"', out.getvalue())

    def test_legacy_snapshot_still_restores(self):
        snap = snapshot.normalize(load_json(os.path.join(FIX, "legacy_snapshot.json")))
        base = restore.build_plan(snap, set())
        with_cfg = restore.build_plan(snap, set(), cfg(["npm", "run", "dev"], ["ssh"]))
        self.assertEqual(base, with_cfg)
        self.assertEqual(restore.plan_counts(with_cfg)["command"], 0)
        self.assertEqual(restore.plan_counts(with_cfg), restore.plan_counts(base))
        # a v2 snapshot written before fg_argv existed (fg_command only) is cd only
        old = mk_snap(1, 1, "L", [[{"kind": "shell", "cwd": "/p", "fg_command": "npm run dev"}]])
        p = restore.build_plan(old, set(), cfg(["npm", "run", "dev"]))[0]["tabs"][0]["panes"][0]
        self.assertEqual((p["action"], p["line"]), ("cd", "cd -- /p"))

    def test_counts(self):
        s = mk_snap(1, 1, "L", [[claude("A")], [generic(["ssh", "h"])], [shell()], [generic(["vim"])]])
        s["windows"][0]["tabs"][3]["panes"][0].pop("fg_argv")  # not allowlisted at snapshot time: not stored
        self.assertEqual((snapshot.count_agents(s), snapshot.count_commands(s), snapshot.count_stored_restorable(s)),
                         (1, 1, 2))
        self.assertEqual(snapshot.counts_text(s), "1 agents, 1 commands")
        self.assertEqual(snapshot.counts_text(mk_snap(1, 1, "L", [[claude("A")]])), "1 agents")  # unchanged
        # the other spellings used in logs, --list and the Source line
        self.assertEqual(snapshot.counts_text(s, "{n}-{name}", ","), "1-agents,1-commands")
        self.assertEqual(snapshot.counts_text(s, "{name}={n}", " "), "agents=1 commands=1")
        self.assertEqual(snapshot.counts_text(s, "{name}: {n}"), "agents: 1, commands: 1")
        none = mk_snap(1, 1, "L", [[claude("A")]])
        self.assertEqual(snapshot.counts_text(none, "{n}-{name}", ","), "1-agents")
        self.assertEqual(snapshot.counts_text(none, "{name}={n}", " "), "agents=1")
        self.assertEqual(snapshot.counts_text(none, "{name}: {n}"), "agents: 1")
        # an agent pane that also carries fg_argv counts once, as an agent
        both = claude("A")
        both["fg_argv"] = ["ssh"]
        self.assertEqual(snapshot.count_stored_restorable(mk_snap(1, 1, "L", [[both]])), 1)

    def test_signature_distinguishes_commands(self):
        a = mk_snap(1, 1, "L", [[generic(["ssh", "a"])]])
        b = mk_snap(1, 1, "L", [[generic(["ssh", "b"])]])
        self.assertNotEqual(snapshot.signature(a), snapshot.signature(b))
        self.assertEqual(snapshot.signature(mk_snap(1, 1, "L", [[claude("A")]])),
                         json.dumps([[[["claude", "A", "/p"]]]]))  # no config: same signature as before

    def test_auto_decision_command_only(self):
        s = mk_snap(1000, 1, "L", [[generic(["npm", "run", "dev"])]])
        allow = cfg(["npm", "run", "dev"])
        self.assertTrue(restore.auto_decision(s, 2000, None, allow)[0])
        self.assertFalse(restore.auto_decision(s, 500, None, allow)[0])  # no reboot
        self.assertFalse(restore.auto_decision(s, 2000, snapshot.snapshot_key(s), allow)[0])  # already restored

    def test_auto_decision_rechecks_the_config(self):
        s = mk_snap(1000, 1, "L", [[generic(["npm", "run", "dev"])]])
        for allow in (None, cfg(), cfg(["ssh"]), cfg(["npm", "run", "build"])):
            ok, reason = restore.auto_decision(s, 2000, None, allow)
            self.assertFalse(ok)  # entries removed from the config: no auto restore into empty windows
            self.assertIn("no agents", reason)
        self.assertIn("config", restore.auto_decision(s, 2000, None, None)[1])
        # without any commands in the snapshot the reason is the one it always was
        self.assertEqual(restore.auto_decision(mk_snap(1000, 1, "L", [[shell()]]), 2000, None)[1],
                         "snapshot has no agents")
        # a snapshot with an agent still restores, whatever the config says
        mixed = mk_snap(1000, 1, "L", [[generic(["npm", "run", "dev"])], [claude("A")]])
        self.assertTrue(restore.auto_decision(mixed, 2000, None, None)[0])
        self.assertEqual(restore.count_plannable(mixed, None), 1)
        self.assertEqual(restore.count_plannable(mixed, cfg(["npm", "run", "dev"])), 2)
        self.assertEqual(snapshot.count_stored_restorable(mixed), 2)  # stored count ignores the config

    def test_auto_decision_command_already_running_is_not_a_blocker_here(self):
        # idempotency is the plan's job: auto_decision only says "there is something restorable"
        s = mk_snap(1000, 1, "L", [[generic(["ssh", "h"], fg_cwd="/p")]])
        self.assertTrue(restore.auto_decision(s, 2000, None, cfg(["ssh"]))[0])

    def test_plan_summary_and_actions(self):
        c = restore.plan_counts(restore.build_plan(mk_snap(1, 1, "L", [[claude("A")], [shell()], [claude("B")]]),
                                                   {("claude", "B")}))
        self.assertEqual(restore.plan_summary(c), "Total: windows 1, tabs 2, resume 1, picker 0, cd 1, "
                                                  "skipped (running) 1")  # byte-identical to the old line
        self.assertEqual(set(c), {"windows", "tabs"} | {a[0] for a in restore.ACTIONS})
        c["command"] = 2
        self.assertTrue(restore.plan_summary(c).endswith(", allowlisted commands 2"))
        self.assertEqual(restore.START_ACTIONS, ("resume", "picker", "command"))

    def test_menu_counts_commands_as_sessions(self):
        counts = {"windows": 1, "tabs": 1, "resume": 0, "picker": 0, "command": 1, "cd": 0, "skip-running": 0}
        self.assertTrue(service.restore_view({"saved_at": 1.0}, "/s.json", counts)["enabled"])



class TestCommandOnlyPersist(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.paths = Paths(self.d)
        self.orig_notify = snapshot.notify
        self.notified = []
        snapshot.notify = lambda *a: self.notified.append(a)

    def tearDown(self):
        snapshot.notify = self.orig_notify
        shutil.rmtree(self.d)

    def test_rotation(self):
        atomic_write_json(self.paths.snapshot, mk_snap(1000, 99, "L0", [[generic(["ssh", "h"])]]))
        new = mk_snap(2000, 100, "L1", [[shell()]])
        new["boot_time"] = 10
        status = snapshot.persist(self.paths, new, 2000)
        self.assertIn("rotated", status)
        self.assertIn("notified", status)
        self.assertIn("1 commands", self.notified[0][1])
        self.assertEqual(load_json(self.paths.previous)["saved_at"], 1000)
        self.assertEqual(restore.select_source(self.paths, {"pid": 100, "lstart": "L1"})[0], self.paths.previous)

    def test_no_rotation_without_commands_or_agents(self):
        atomic_write_json(self.paths.snapshot, mk_snap(1000, 99, "L0", [[shell()]]))
        new = mk_snap(2000, 100, "L1", [[shell()]])
        self.assertNotIn("rotated", snapshot.persist(self.paths, new, 2000))

    def test_guard_holds_then_confirms_empty(self):
        atomic_write_json(self.paths.snapshot, mk_snap(1000, 100, "L1", [[generic(["ssh", "h"])]]))
        st = snapshot.persist(self.paths, mk_snap(1300, 100, "L1", [[shell("other")]]), 1300)
        self.assertIn("held", st)
        self.assertEqual(load_json(self.paths.snapshot)["saved_at"], 1000)
        st = snapshot.persist(self.paths, mk_snap(1950, 100, "L1", [[shell("other")]]), 1950)  # > 10 min later
        self.assertNotIn("held", st)
        self.assertEqual(load_json(self.paths.snapshot)["saved_at"], 1950)

    def test_guard_pure(self):
        old = mk_snap(1000, 100, "L1", [[generic(["ssh", "h"])]])
        empty = mk_snap(1100, 100, "L1", [[shell()]])
        self.assertFalse(snapshot.guard_decision(empty, old, True, {}, 1100)[0])
        # swapping one command for another is a normal write
        other = mk_snap(1100, 100, "L1", [[generic(["make", "watch"])]])
        self.assertEqual(snapshot.guard_decision(other, old, True, {}, 1100)[2], "normal")

    def test_status_and_history(self):
        s = mk_snap(1000, 100, "L1", [[claude("A")], [generic(["ssh", "h"])]])
        self.assertIn("written:1-agents,1-commands", snapshot.persist(self.paths, s, 1000))
        s2 = mk_snap(1060, 100, "L1", [[claude("A")]])
        self.assertTrue(snapshot.persist(self.paths, s2, 1060).endswith("written:1-agents"))  # unchanged format
        # command-only snapshots that differ only in the program get their own history entries
        for i, prog in enumerate(("a", "b")):
            self.assertIsNotNone(snapshot.history_add(self.paths, mk_snap(i, 1, "L", [[generic(["ssh", prog])]]),
                                                      "snapshot", 5000 + i))

    def test_persist_sticky_follows_the_config(self):
        old = mk_snap(1000, 100, "L1", [[generic(["ssh", "h"])]])
        old["windows"][0]["tabs"][0]["panes"][0]["seen_at"] = 1000
        for allow, kept in ((cfg(["ssh"]), True), (None, False)):
            atomic_write_json(self.paths.snapshot, old)
            status = snapshot.persist(self.paths, mk_snap(1060, 100, "L1", [[shell()]]), 1060, allow)
            self.assertEqual("sticky=1" in status, kept, status)
            if kept:
                self.assertEqual(load_json(self.paths.snapshot)["windows"][0]["tabs"][0]["panes"][0]["fg_argv"],
                                 ["ssh", "h"])
            else:
                self.assertIn("held", status)  # nothing carried over: the guard keeps the old file instead

    def test_no_config_behaviour_unchanged(self):
        # agent-only snapshots take exactly the old paths
        atomic_write_json(self.paths.snapshot, mk_snap(1000, 100, "L1", [[claude("a", seen=1000)]]))
        self.assertIn("held", snapshot.persist(self.paths, mk_snap(1300, 100, "L1", [[shell("x")]]), 1300))
        self.assertEqual(snapshot.counts_text(load_json(self.paths.snapshot)), "1 agents")

    def test_menu_detail_counts_commands(self):
        s = mk_snap(1000, 100, "L1", [[claude("A")], [generic(["ssh", "h"])]])
        def detail(allow):
            return service.view_model(True, {"ok_at": 1000}, True, s, {"enabled": False}, None, 1010, "/log",
                                      restore.count_plannable(s, allow))["detail"]
        self.assertIn("2 sessions", detail(cfg(["ssh"])))
        # the menu agrees with the plan: without the entry the command is not a session
        self.assertIn("1 session ", detail(cfg()) + " ")
        self.assertIn("1 session ", detail(None) + " ")

class TestConfigLoadingSites(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.old_env = os.environ.get(config.ENV_VAR)
        os.environ[config.ENV_VAR] = write_config(self.d, "{broken", raw=True)

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop(config.ENV_VAR, None)
        else:
            os.environ[config.ENV_VAR] = self.old_env
        shutil.rmtree(self.d)

    def test_menu_bar_commands_do_not_load_the_config(self):
        # the menu bar polls --status-json; a broken config must not log a warning every time
        for flag in ("--status-json", "--turn-on", "--turn-off"):
            with mock.patch.object(restore.config_mod, "load") as load, \
                    mock.patch.object(restore, "setup_logging"), \
                    mock.patch("itermrestore.service.main", return_value=0) as svc:
                self.assertEqual(restore.main([flag]), 0)
            load.assert_not_called()
            svc.assert_called_once()

    def test_list_does_not_load_the_config_either(self):
        with mock.patch.object(restore.config_mod, "load") as load, \
                mock.patch.object(restore, "setup_logging"), mock.patch.object(restore, "cmd_list", return_value=0):
            restore.main(["--list"])
        load.assert_not_called()

    def test_service_status_is_quiet_with_a_broken_config(self):
        paths = Paths(self.d)
        atomic_write_json(paths.snapshot, mk_snap(1000, 1, "L", [[generic(["ssh", "h"])]]))
        with mock.patch.object(service.procs, "ps_table", return_value=[]), \
                mock.patch.object(service, "is_enabled", return_value=True), \
                mock.patch.object(service, "wake_time", return_value=None), \
                mock.patch.object(service.procs, "boot_time", return_value=None), \
                mock.patch.object(restore, "running_ids", return_value=set()):
            with self.assertRaises(AssertionError):  # no warning logged
                with self.assertLogs("iterm-restore", level="WARNING"):
                    service.status(paths, 2000.0)

    def status_scan(self, snap, config_data):
        """Run service.status and return the `allow` argument running_ids got (None = no process scan)."""
        paths = Paths(self.d)
        atomic_write_json(paths.snapshot, snap)
        os.environ[config.ENV_VAR] = write_config(self.d, config_data)
        with mock.patch.object(service.procs, "ps_table", return_value=[]), \
                mock.patch.object(service, "is_enabled", return_value=True), \
                mock.patch.object(service, "wake_time", return_value=None), \
                mock.patch.object(service.procs, "boot_time", return_value=None), \
                mock.patch.object(restore, "running_ids", return_value=set()) as running:
            vm = service.status(paths, 2000.0)
        return running.call_args[1]["allow"], vm

    def test_menu_scans_processes_only_when_commands_can_be_restarted(self):
        with_cmd = mk_snap(1000, 1, "L", [[generic(["ssh", "h"])]])
        allow, vm = self.status_scan(with_cmd, {"restore_commands": [["ssh"]]})
        self.assertIsNotNone(allow)
        self.assertTrue(vm["restore"]["enabled"])
        allow, vm = self.status_scan(with_cmd, {"restore_commands": [["make"]]})  # entry gone: nothing to scan for
        self.assertIsNone(allow)
        self.assertFalse(vm["restore"]["enabled"])
        allow, _ = self.status_scan(mk_snap(1000, 1, "L", [[claude("A")]]), {"restore_commands": [["ssh"]]})
        self.assertIsNone(allow)  # agents only: no scan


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

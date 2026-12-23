"""Tests for claude-progress. Run from the project folder:
    python -m unittest discover -s tests -v
They use a throwaway CLAUDE_CONFIG_DIR, never the real ~/.claude."""
import atexit
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.environ.get("CLAUDE_PROGRESS", os.path.join(HERE, "..", "claude_progress.py"))
CFG = tempfile.mkdtemp(prefix="cp-test-")
atexit.register(shutil.rmtree, CFG, True)
os.environ["CLAUDE_CONFIG_DIR"] = CFG
_loader = importlib.machinery.SourceFileLoader("claude_progress", SCRIPT)
_spec = importlib.util.spec_from_loader("claude_progress", _loader)
cp = importlib.util.module_from_spec(_spec)
_loader.exec_module(cp)

SID = "11111111-2222-3333-4444-555555555555"
NOW = float(int(time.time()))  # whole seconds: file times round-trip exactly


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def fields_text(fields):
    return " · ".join("".join(seg for seg, _ in f) for f in fields)


def touch(path, text, mtime):
    with open(path, "w") as f:
        f.write(text)
    os.utime(path, (mtime, mtime))


def dumps(obj):
    return json.dumps(obj, separators=(",", ":"))


def assistant(t, mid, *tool_uses):
    return dumps({"type": "assistant", "isSidechain": False, "message": {
        "model": "claude-test", "id": mid, "type": "message", "role": "assistant",
        "content": [{"type": "tool_use", "id": i, "name": n, "input": inp}
                    for i, n, inp in tool_uses]}, "timestamp": iso(t)})


def result(t, tool_use_id, text, tur=None, is_error=False):
    return dumps({"type": "user", "message": {"role": "user", "content": [
        {"tool_use_id": tool_use_id, "type": "tool_result", "content": text,
         "is_error": is_error}]}, "timestamp": iso(t), "toolUseResult": tur or {}})


def notification(t, task_id, tool_use_id, status):
    return dumps({"type": "user", "message": {"role": "user", "content":
        f"<task-notification>\n<task-id>{task_id}</task-id>\n<tool-use-id>{tool_use_id}"
        f"</tool-use-id>\n<status>{status}</status>\n<summary>Background command "
        f"finished (exit code 0)</summary>\n</task-notification>"}, "timestamp": iso(t)})


def bg_bash(t, tu, task_id, desc, out_path="/tmp/none/tasks/x.output"):
    return [assistant(t, "m" + tu, (tu, "Bash", {"command": "sleep 999", "description": desc,
                                                  "run_in_background": True})),
            result(t + 0.1, tu, f"Command running in background with ID: {task_id}.",
                   {"backgroundTaskId": task_id, "backgroundOutputPath": out_path})]


def task_stop(t, tu, task_id, ok=True):
    lines = [assistant(t, "m" + tu, (tu, "TaskStop", {"task_id": task_id}))]
    if ok:
        lines.append(result(t + 0.1, tu, dumps({"message": f"Successfully stopped task: "
                                                 f"{task_id} (sleep 999)"}),
                            {"message": f"Successfully stopped task: {task_id}",
                             "task_id": task_id, "task_type": "local_bash"}))
    else:
        lines.append(result(t + 0.1, tu, dumps({"message": "Not Found"}), {}))
    return lines


class Base(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(CFG, ignore_errors=True)
        self.proj = os.path.join(CFG, "projects", "-tmp-proj")
        os.makedirs(self.proj)
        self.path = os.path.join(self.proj, SID + ".jsonl")

    def write(self, lines):
        with open(self.path, "w") as f:
            f.write("\n".join(lines) + "\n")

    def transcript(self, lines):
        self.write(lines)
        tr = cp.Transcript(self.path)
        tr.update()
        return tr

    def session(self, lines, show_all=False, proc_started=NOW - 7200, mon=None):
        self.write(lines)
        mon = mon or cp.Monitor()
        p = cp.Proc(os.getpid(), 1, "claude", proc_started, 0.0, 0)
        s = {"sessionId": SID, "pid": p.pid, "cwd": "/tmp/proj", "status": "idle",
             "startedAt": proc_started * 1000}
        return mon._session(s, p, {p.pid: p}, NOW, show_all, set())


class TaskEnds(Base):
    def test_task_stop_marks_task_stopped_at_the_stop_time(self):
        lines = bg_bash(NOW - 300, "tu1", "b1", "Match") + task_stop(NOW - 120, "tu2", "b1")
        t = self.transcript(lines).tools["tu1"]
        self.assertEqual(t["done"], "stopped")
        self.assertAlmostEqual(t["done_at"], NOW - 120 + 0.1, places=2)

    def test_failed_task_stop_changes_nothing(self):
        lines = bg_bash(NOW - 300, "tu1", "b1", "Match") + \
            task_stop(NOW - 120, "tu2", "b1", ok=False)
        self.assertIsNone(self.transcript(lines).tools["tu1"]["done"])

    def test_notification_after_stop_keeps_first_end(self):
        lines = bg_bash(NOW - 300, "tu1", "b1", "Match") + task_stop(NOW - 120, "tu2", "b1") + \
            [notification(NOW - 60, "b1", "tu1", "killed")]
        t = self.transcript(lines).tools["tu1"]
        self.assertEqual(t["done"], "stopped")

    def test_notification_completes_task(self):
        lines = bg_bash(NOW - 300, "tu1", "b1", "Build") + \
            [notification(NOW - 60, "b1", "tu1", "completed")]
        t = self.transcript(lines).tools["tu1"]
        self.assertEqual((t["done"], t["summary"][:10]), ("completed", "Background"))

    def test_stop_of_background_agent(self):
        lines = [assistant(NOW - 300, "ma", ("tuA", "Agent", {"description": "Research",
                                                               "prompt": "go",
                                                               "run_in_background": True})),
                 result(NOW - 299, "tuA", "Async agent launched. agentId: a1",
                        {"status": "async_launched", "agentId": "a1"})]
        lines += task_stop(NOW - 100, "tuS", "a1")
        self.assertEqual(self.transcript(lines).tools["tuA"]["done"], "stopped")

    def test_output_path_is_recorded(self):
        lines = bg_bash(NOW - 300, "tu1", "b1", "Match", out_path="/x/tasks/b1.output")
        self.assertEqual(self.transcript(lines).tools["tu1"]["out_path"], "/x/tasks/b1.output")


class Display(Base):
    def test_recently_stopped_task_shown_with_exact_times(self):
        lines = bg_bash(NOW - 300, "tu1", "b1", "Match") + task_stop(NOW - 120, "tu2", "b1")
        (t,) = self.session(lines)["tasks"]
        self.assertEqual((t["status"], t["approx"]), ("stopped", False))
        mark, _, info = cp.done_task_fields(t, NOW)
        text = fields_text(info)
        self.assertEqual(mark, "■")
        self.assertIn("ran 3m 00s", text)
        self.assertNotIn("~", text)

    def test_old_stopped_task_hidden_unless_all(self):
        lines = bg_bash(NOW - 90000, "tu1", "b1", "Match") + task_stop(NOW - 86000, "tu2", "b1")
        self.assertEqual(self.session(lines)["tasks"], [])
        self.assertEqual(len(self.session(lines, show_all=True)["tasks"]), 1)

    def test_unrecorded_end_estimated_from_output_file(self):
        out = os.path.join(CFG, "b1.output")
        touch(out, "PROGRESS 2/10\n", NOW - 60)
        lines = bg_bash(NOW - 400, "tu1", "b1", "Match", out_path=out)
        (t,) = self.session(lines)["tasks"]
        self.assertEqual((t["status"], t["approx"]), ("ended", True))
        self.assertAlmostEqual(t["ended"], NOW - 60, places=0)
        text = fields_text(cp.done_task_fields(t, NOW)[2])
        self.assertIn("ran ~5m 40s", text)
        self.assertIn("finished ~1m 00s ago", text)

    def test_unrecorded_end_long_ago_is_hidden(self):
        """The original bug: shown forever, with a runtime that kept growing."""
        out = os.path.join(CFG, "b1.output")
        touch(out, "x\n", NOW - 86000)
        lines = bg_bash(NOW - 90000, "tu1", "b1", "Match", out_path=out)
        self.assertEqual(self.session(lines)["tasks"], [])
        (t,) = self.session(lines, show_all=True)["tasks"]
        self.assertAlmostEqual(t["ended"] - t["started"], 4000, delta=1)

    def test_unrecorded_end_without_evidence(self):
        old = bg_bash(NOW - 90000, "tu1", "b1", "Old")
        self.assertEqual(self.session(old)["tasks"], [])
        (t,) = self.session(old, show_all=True)["tasks"]
        self.assertIsNone(t["ended"])
        text = fields_text(cp.done_task_fields(t, NOW)[2])
        self.assertNotIn("ran", text)  # no made-up runtime
        recent = bg_bash(NOW - 30, "tu1", "b1", "New")
        self.assertEqual(len(self.session(recent)["tasks"]), 1)

    def test_last_seen_running_used_as_end(self):
        mon = cp.Monitor()
        mon.seen_running["b1"] = NOW - 20
        (t,) = self.session(bg_bash(NOW - 100, "tu1", "b1", "Job"), mon=mon)["tasks"]
        self.assertAlmostEqual(t["ended"], NOW - 20, places=3)

    def test_agent_from_earlier_process_is_ended(self):
        lines = [assistant(NOW - 9000, "ma", ("tuA", "Agent", {"description": "Old agent",
                                                                "prompt": "go",
                                                                "run_in_background": True})),
                 result(NOW - 8999, "tuA", "Async agent launched. agentId: a1",
                        {"status": "async_launched", "agentId": "a1"})]
        self.assertEqual(self.session(lines, proc_started=NOW - 600)["agents"], [])
        (a,) = self.session(lines, proc_started=NOW - 600, show_all=True)["agents"]
        self.assertEqual(a["status"], "ended")
        # the same agent in the process that started it is still running
        (a,) = self.session(lines, proc_started=NOW - 9500)["agents"]
        self.assertEqual(a["status"], "running")

    def test_every_view_renders_finished_items(self):
        lines = bg_bash(NOW - 300, "tu1", "b1", "Match") + task_stop(NOW - 120, "tu2", "b1")
        s = self.session(lines)
        data = {"sessions": [s], "jobs": [], "usage": None}
        for view in ("mini", "compact", "full"):
            header, body, level = cp.render(data, cp.Style(False), 100, 50, 20, False,
                                            False, view)
            self.assertEqual(level, view)
            self.assertTrue(any("Match" in b for b in body), view)


class Progress(unittest.TestCase):
    def p(self, text):
        return cp.parse_progress(cp.lines_of(text))

    def test_explicit(self):
        r = self.p("noise\nPROGRESS 3/12 game 3\n")
        self.assertEqual((r["done"], r["total"], r["msg"]), (3, 12, "game 3"))

    def test_tqdm(self):
        r = self.p("train:  45%|████▌     | 45/100 [00:10<00:12,  4.5it/s]")
        self.assertEqual((r["frac"], r["done"], r["total"], r["eta_s"]), (0.45, 45, 100, 12))

    def test_counter_and_bracket(self):
        self.assertEqual(self.p("epoch 3/10 loss 0.2")["frac"], 0.3)
        self.assertEqual(self.p("[4/8] compiling")["frac"], 0.5)

    def test_count_only(self):
        r = self.p("trial 64 done")
        self.assertEqual((r["frac"], r["done"]), (None, 64))

    def test_newest_line_wins(self):
        self.assertEqual(self.p("PROGRESS 1/10\nPROGRESS 7/10\n")["done"], 7)

    def test_nothing(self):
        self.assertIsNone(self.p("hello\nworld"))


class Processes(unittest.TestCase):
    def test_scan_finds_this_process_and_its_parent(self):
        procs = cp.scan_procs()
        me = procs[os.getpid()]
        self.assertLess(abs(me.start - cp.psutil.Process().create_time()), 1)
        self.assertGreater(me.rss, 0)
        if me.ppid in procs:
            self.assertIn(me, procs[me.ppid].children)

    def test_proc_name_normalised(self):
        self.assertEqual(cp.proc_name("Claude.EXE"), "claude")
        self.assertEqual(cp.proc_name(None), "")

    def test_session_process_identity(self):
        me = cp.scan_procs()[os.getpid()]
        self.assertTrue(cp.is_session_process(me, {"startedAt": (me.start + 1) * 1000}))
        # a session that began long before this process started: the pid was reused
        self.assertFalse(cp.is_session_process(me, {"startedAt": (me.start - 3600) * 1000}))
        self.assertTrue(cp.is_session_process(me, {"procStart": str(int(me.start * 1000))}))
        self.assertFalse(cp.is_session_process(me, {"procStart": str(int(me.start - 99))}))
        self.assertTrue(cp.is_session_process(me, {"procStart": "not-a-number"}))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux clock ticks")
    def test_linux_procstart_ticks(self):
        with open(f"/proc/{os.getpid()}/stat") as f:
            ticks = f.read().rsplit(")", 1)[1].split()[19]
        me = cp.scan_procs()[os.getpid()]
        self.assertTrue(cp.is_session_process(me, {"procStart": ticks}))
        self.assertFalse(cp.is_session_process(me, {"procStart": str(int(ticks) - 500)}))


class TaskDiscovery(Base):
    """A real child process writing to tasks/<id>.output, as Claude starts them."""

    def setUp(self):
        super().setUp()
        tasks = os.path.join(CFG, "tmp", "tasks")
        os.makedirs(tasks)
        self.out = os.path.join(tasks, "bxyz123.output")
        with open(self.out, "w") as out:
            self.child = subprocess.Popen(
                [sys.executable, "-u", "-c",
                 "import time\nfor i in range(1, 600):\n print(f'PROGRESS {i}/600 step', "
                 "flush=True)\n time.sleep(0.05)"],
                stdout=out, stderr=subprocess.STDOUT)
        for _ in range(100):
            if os.path.getsize(self.out):
                break
            time.sleep(0.02)

    def tearDown(self):
        self.child.kill()
        self.child.wait()

    def discover(self):
        procs = cp.scan_procs()
        me = procs[os.getpid()]
        lines = bg_bash(NOW - 30, "tu1", "bxyz123", "Counting", out_path=self.out)
        self.write(lines)
        s = {"sessionId": SID, "pid": me.pid, "cwd": "/tmp", "status": "idle",
             "startedAt": me.start * 1000}
        mon = cp.Monitor()
        return mon, mon._session(s, me, procs, time.time(), False, set())

    def check(self):
        mon, sess = self.discover()
        (t,) = sess["tasks"]
        self.assertTrue(t["running"])
        self.assertEqual(t["desc"], "Counting")
        self.assertEqual(t["prog"]["total"], 600)
        self.assertEqual(os.path.realpath(t["log"]), os.path.realpath(self.out))
        self.assertIn("bxyz123", mon.seen_running)

    def test_linux_path(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux only")
        self.check()

    @unittest.skipIf(os.name == "nt", "Windows reports no fd numbers for open files")
    def test_macos_path(self):
        """The macOS branch (psutil open_files with fd numbers) also runs on Linux."""
        with mock.patch.object(cp, "IS_LINUX", False), mock.patch.object(cp, "IS_WINDOWS", False):
            self.check()

    def test_windows_path(self):
        """The Windows branch ignores fd numbers and takes only task captures."""
        with mock.patch.object(cp, "IS_LINUX", False), mock.patch.object(cp, "IS_WINDOWS", True):
            self.check()
            other = os.path.join(CFG, "unrelated.log")
            open(other, "w").close()
            self.assertNotIn(other, cp.stdio_files(self.child.pid))

    def test_task_ends_when_process_goes(self):
        mon, _ = self.discover()
        self.child.kill()
        self.child.wait()
        procs = cp.scan_procs()
        me = procs[os.getpid()]
        s = {"sessionId": SID, "pid": me.pid, "cwd": "/tmp", "status": "idle",
             "startedAt": me.start * 1000}
        (t,) = mon._session(s, me, procs, time.time(), False, set())["tasks"]
        self.assertEqual((t["running"], t["status"], t["approx"]), (False, "ended", True))


class CrossPlatform(unittest.TestCase):
    def test_windows_keys(self):
        self.assertEqual(cp.win_keys(["\xe0", "H", "q", "\x00", "P", "\xe0", "Z", " "]),
                         [b"\x1b[A", b"q", b"\x1b[B", b" "])
        self.assertEqual(cp.win_keys(["\xe0"]), [])  # truncated sequence

    def test_unix_keys(self):
        self.assertEqual(cp.split_keys(b"jj\x1b[A\x1b[6~q"),
                         [b"j", b"j", b"\x1b[A", b"\x1b[6~", b"q"])

    def test_task_file_paths(self):
        for path in ("/tmp/claude-1000/-p/sid/tasks/b57awjxeu.output",
                     "C:\\Users\\me\\AppData\\Local\\Temp\\claude\\tasks\\b57awjxeu.output"):
            self.assertEqual(cp.TASK_FILE_RE.search(path).group(1), "b57awjxeu")
        text = ("Command running in background with ID: b1. Output is being written to: "
                "C:\\Users\\me\\Temp\\tasks\\b1.output. You will be notified")
        self.assertEqual(cp.OUT_PATH_RE.search(text).group(1),
                         "C:\\Users\\me\\Temp\\tasks\\b1.output")
        text = "Output is being written to: /tmp/x/tasks/b1.output. You"
        self.assertEqual(cp.OUT_PATH_RE.search(text).group(1), "/tmp/x/tasks/b1.output")

    def test_short_path(self):
        with mock.patch.object(cp, "HOME", "/home/me"):
            self.assertEqual(cp.short_path("/home/me/proj"), "~/proj")
            self.assertEqual(cp.short_path("/home/me"), "~")
            self.assertEqual(cp.short_path("/home/meg/x"), "/home/meg/x")
        with mock.patch.object(cp, "HOME", "C:\\Users\\Me"), \
                mock.patch.object(cp, "IS_WINDOWS", True):
            self.assertEqual(cp.short_path("c:\\users\\me\\proj"), "~\\proj")

    def run_cli(self, *args):
        env = dict(os.environ, CLAUDE_CONFIG_DIR=CFG, NO_COLOR="1")
        env.pop("PYTHONIOENCODING", None)
        env.pop("PYTHONUTF8", None)
        out = subprocess.run([sys.executable, SCRIPT, *args], env=env,
                             capture_output=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr.decode("utf-8", "replace"))
        return out.stdout.decode("utf-8")  # strict: piped output must be UTF-8

    def test_cli_once_and_version(self):
        self.assertIn(cp.__version__, self.run_cli("--version"))
        for view in ("mini", "compact", "full"):
            text = self.run_cli("--once", "-V", view)
            self.assertIn("claude-progress", text)
            self.assertIn("·", text)
            self.assertNotIn("\ufffd", text)
        self.assertIn("╭─", self.run_cli("--once", "-V", "full"))


if __name__ == "__main__":
    unittest.main()

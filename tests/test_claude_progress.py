"""Tests for claude-progress. Run: python3 -m unittest test_claude_progress -v
Uses a throwaway CLAUDE_CONFIG_DIR, never the real ~/.claude."""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timezone

SCRIPT = os.environ.get("CLAUDE_PROGRESS", os.path.expanduser("~/.local/bin/claude-progress"))
CFG = tempfile.mkdtemp(prefix="cp-test-")
os.environ["CLAUDE_CONFIG_DIR"] = CFG
_loader = importlib.machinery.SourceFileLoader("claude_progress", SCRIPT)
_spec = importlib.util.spec_from_loader("claude_progress", _loader)
cp = importlib.util.module_from_spec(_spec)
_loader.exec_module(cp)

SID = "11111111-2222-3333-4444-555555555555"
NOW = time.time()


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
        start_ticks = int((proc_started - cp.BTIME) * cp.TICK)
        p = cp.Proc(os.getpid(), 1, "claude", start_ticks, 0, 0)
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


if __name__ == "__main__":
    unittest.main()

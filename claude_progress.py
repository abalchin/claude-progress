#!/usr/bin/env python3
"""claude-progress: show every Claude Code session on this computer, its
background tasks and agents, with progress bars and wall-clock runtimes.
Runs on Linux, macOS and Windows.

Uses no tokens and makes no network calls. It only reads local files:
  ~/.claude/sessions/*.json        live Claude sessions (pid, cwd, status, name)
  ~/.claude/projects/*/<sid>.jsonl session transcripts, read incrementally
  ~/.claude/jobs/*/state.json      background "jobs", if any are active
  the process table (via psutil)   which sessions are alive, CPU, memory, log files
(~/.claude is $CLAUDE_CONFIG_DIR when that is set.)

Progress comes from the last few KB of each task's output, in this order:
  "PROGRESS 12/40 msg" lines, tqdm bars, "step 3/10"-style counters,
  "[3/10]" brackets, then plain percentages.

Usage limits, context windows and cost come from ~/.claude/progress/statusline/,
written by a status-line hook each time a session redraws its status line
(see the README).

The layout follows the window size: mini (small, e.g. snapped to a corner),
compact (medium) or full (e.g. half the screen or larger); see --view.

Keys in live mode: c change view, u usage panel, v verbose, arrows/j/k/space
scroll, r refresh now, q quit.
"""
import argparse
import glob
import json
import os
import re
import shutil
import signal
import stat
import sys
import time
import unicodedata

try:
    import psutil
except ImportError:  # pragma: no cover
    sys.exit("claude-progress needs the psutil package: python -m pip install psutil\n"
             "(installing claude-progress with pip or pipx brings it in automatically)")

__version__ = "1.0.0"

IS_WINDOWS = os.name == "nt"
IS_LINUX = sys.platform.startswith("linux")
BASE = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
HOME = os.path.expanduser("~")
TAIL_BYTES = 6144
RECENT_DONE_S = 600     # keep finished tasks on screen for 10 minutes
STALL_S = 600           # warn when a task prints nothing for 10 min with idle CPU
RATE_WINDOW_S = 900     # progress rate is measured over the last 15 minutes
SLEEP_GAP_S = 180       # a refresh gap this long means the machine slept: restart rates
MAX_WIDTH = 116

# ================================================================= helpers

def read(path, mode="r"):
    try:
        with open(path, mode) as f:
            return f.read()
    except OSError:
        return None


def new_lines(path, offset, size):
    """Yield (line, offset after it) for each complete line in [offset, size).
    Streams line by line so memory stays small even for huge transcripts."""
    try:
        f = open(path, "rb")
    except OSError:
        return
    with f:
        f.seek(offset)
        while offset < size:
            line = f.readline()
            if not line.endswith(b"\n"):
                return
            offset += len(line)
            yield line[:-1], offset


def read_head(path, n=16384):
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


def tail(path, n=TAIL_BYTES):
    try:
        with open(path, "rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def fmt_dur(s):
    if s is None or s < 0:
        return "?"
    s = int(s)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def fmt_ago(ts, now):
    return "just now" if now - ts < 2 else f"{fmt_dur(now - ts)} ago"


def fmt_clock(ts, now):
    lt, ln = time.localtime(ts), time.localtime(now)
    if lt[:3] == ln[:3]:
        return time.strftime("%H:%M", lt)
    if abs(ts - now) < 6 * 86400:
        return time.strftime("%a %H:%M", lt)
    return time.strftime("%d %b %H:%M", lt)


def fmt_mem(b):
    for unit in ("B", "K", "M", "G", "T"):
        if b < 1024 or unit == "T":
            return f"{b:.0f}{unit}" if unit in ("B", "K") else f"{b:.1f}{unit}"
        b /= 1024


def fmt_tok(n):
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def short_path(p):
    """/home/me/x -> ~/x (C:\\Users\\me\\x -> ~\\x on Windows)."""
    if not p:
        return ""
    home = HOME.rstrip("/\\")
    same = (lambda a, b: a.lower() == b.lower()) if IS_WINDOWS else (lambda a, b: a == b)
    if same(p, home):
        return "~"
    if same(p[:len(home)], home) and p[len(home):len(home) + 1] in ("/", "\\"):
        return "~" + p[len(home):]
    return p


def iso_to_epoch(ts):
    if not ts:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def hms_to_s(text):
    try:
        parts = [int(x) for x in text.split(":")]
    except ValueError:
        return None
    s = 0
    for p in parts:
        s = s * 60 + p
    return s


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b.")
CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean(text):
    text = ANSI_RE.sub("", text or "")
    text = re.sub(r"[\r\n\t]+", " ", text)
    return CTRL_RE.sub("", text)


# ================================================================= processes
#
# All process information comes from psutil, so the same code runs on Linux,
# macOS and Windows.

class Proc:
    __slots__ = ("pid", "ppid", "name", "start", "cpu", "rss", "children")

    def __init__(self, pid, ppid, name, start, cpu, rss):
        self.pid, self.ppid, self.name = pid, ppid, name
        self.start = start   # epoch seconds
        self.cpu = cpu       # user + system CPU seconds so far
        self.rss = rss       # resident memory, bytes
        self.children = []


def proc_name(name):
    """'claude.exe' and 'Claude' -> 'claude' so names compare the same everywhere."""
    name = (name or "").lower()
    return name[:-4] if name.endswith(".exe") else name


def scan_procs():
    """One pass over every process: pid -> Proc, with children linked.
    Processes we may not inspect (other users' on macOS/Windows) still appear,
    with zero CPU and memory, so the process tree stays whole."""
    procs = {}
    attrs = ["ppid", "name", "create_time", "cpu_times", "memory_info"]
    for ps in psutil.process_iter(attrs, ad_value=None):
        i = ps.info
        if i.get("create_time") is None:
            continue
        ct, mi = i.get("cpu_times"), i.get("memory_info")
        procs[ps.pid] = Proc(ps.pid, i.get("ppid") or 0, proc_name(i.get("name")),
                             i["create_time"], (ct.user + ct.system) if ct else 0.0,
                             mi.rss if mi else 0)
    for p in procs.values():
        parent = procs.get(p.ppid)
        if parent and parent is not p:
            parent.children.append(p)
    return procs


def descendants(p):
    out, stack, seen = [], list(p.children), {p.pid}
    while stack:
        c = stack.pop()
        if c.pid in seen:  # Windows can reuse a dead parent's pid: guard against loops
            continue
        seen.add(c.pid)
        out.append(c)
        stack.extend(c.children)
    return out


def cmdline(pid):
    try:
        return " ".join(psutil.Process(pid).cmdline()).strip()
    except (psutil.Error, OSError):
        return ""


def short_cmd(cmd):
    """'/long/path/to/python -u /x/y/script.py --a' -> 'python -u script.py --a'"""
    parts = cmd.split()
    out = [os.path.basename(x) if os.path.isabs(x) and i < 3 else x
           for i, x in enumerate(parts)]
    return " ".join(out)


def proc_cwd(pid):
    try:
        return psutil.Process(pid).cwd()
    except (psutil.Error, OSError):
        return "?"


TASK_FILE_RE = re.compile(r"[\\/]tasks[\\/]([\w-]+)\.output$")


def stdio_files(pid):
    """Regular files a process writes its output to, stdout first.
    Linux and macOS know which open file is stdout (fd 1) and stderr (fd 2).
    Windows does not number open files, so there only a Claude task capture
    (.../tasks/<id>.output) is taken: any other open file could be anything."""
    paths = []
    if IS_LINUX:
        for fd in (1, 2):
            try:
                paths.append(os.readlink(f"/proc/{pid}/fd/{fd}"))
            except OSError:
                pass
    else:
        try:
            files = psutil.Process(pid).open_files()
        except (psutil.Error, OSError):
            return []
        if IS_WINDOWS:
            paths = [f.path for f in files if TASK_FILE_RE.search(f.path)]
        else:
            paths = [f.path for f in sorted(files, key=lambda f: f.fd) if f.fd in (1, 2)]
    out = []
    for path in paths:
        if is_regular(path) and path not in out:
            out.append(path)
    return out


def is_regular(path):
    try:
        return bool(path) and os.path.isabs(path) and stat.S_ISREG(os.stat(path).st_mode)
    except (OSError, ValueError):
        return False


def mtime_of(path):
    try:
        return os.path.getmtime(path) if path else None
    except OSError:
        return None


def linux_clock_ticks():
    try:
        return os.sysconf("SC_CLK_TCK")
    except (AttributeError, ValueError, OSError):
        return 100


def is_session_process(p, s):
    """Is p still the process that wrote session file s, or has its pid been
    reused by something else since?"""
    started = (s.get("startedAt") or 0) / 1000
    if started and p.start > started + 60:
        return False  # this process began after the session did: a reused pid
    raw = str(s.get("procStart") or "")
    if raw.isdigit():
        n = int(raw)
        if n > 1e11:   # epoch milliseconds
            return abs(n / 1000 - p.start) < 2
        if n > 1e9:    # epoch seconds
            return abs(n - p.start) < 2
        if IS_LINUX:   # clock ticks since boot (/proc/<pid>/stat field 22)
            ticks = (p.start - psutil.boot_time()) * linux_clock_ticks()
            return abs(ticks - n) < linux_clock_ticks()  # within a second
    return True


# ================================================================= progress

PROG_EXPLICIT = re.compile(r"PROGRESS\s+(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*(.*)")
PROG_TQDM = re.compile(r"(\d{1,3}(?:\.\d+)?)%\|")
PROG_TQDM_COUNT = re.compile(r"\|\s*(\d+(?:\.\d+)?[kMG]?)/(\d+(?:\.\d+)?[kMG]?)")
PROG_TQDM_ETA = re.compile(r"<\s*(\d+:\d+(?::\d+)?)")
PROG_COUNTER = re.compile(
    r"\b(step|epoch|iter\w*|batch|trial|run|chain|sample|job|task|item|file|"
    r"config|point|stage|round|fold|seed|n)s?\s*[:#=]?\s*(\d+)\s*(?:/|of)\s*(\d+)",
    re.I)
PROG_BRACKET = re.compile(r"\[\s*(\d+)\s*/\s*(\d+)\s*\]")
PROG_PCT = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s?%")
PROG_COUNT_ONLY = re.compile(
    r"\b(step|epoch|iter(?:ation)?|batch|trial|chain|sample|config|round|fold|"
    r"generation|episode)s?\s*[:#=]?\s*(\d+)\b(?!\s*(?:/|of)\s*\d)", re.I)


def lines_of(text):
    return [l.strip() for l in re.split(r"[\r\n]+", ANSI_RE.sub("", text)) if l.strip()]


def _num(text):
    mult = {"k": 1e3, "M": 1e6, "G": 1e9}.get(text[-1:], 1)
    return float(text.rstrip("kMG")) * mult


def parse_progress(lines):
    """Most recent progress in the output: dict(frac, done, total, msg, eta_s) or None."""
    for idx in range(len(lines) - 1, max(-1, len(lines) - 61), -1):
        line = lines[idx]
        m = PROG_EXPLICIT.search(line)
        if m:
            a, b = float(m.group(1)), float(m.group(2))
            if b > 0:
                return dict(frac=min(a / b, 1.0), done=a, total=b,
                            msg=m.group(3).strip(), eta_s=None, line=idx)
        m = PROG_TQDM.search(line)
        if m:
            eta = PROG_TQDM_ETA.search(line)
            c = PROG_TQDM_COUNT.search(line)
            desc = line[:m.start()].strip().rstrip(":").strip()
            return dict(frac=min(float(m.group(1)) / 100, 1.0),
                        done=_num(c.group(1)) if c else None,
                        total=_num(c.group(2)) if c else None,
                        msg=desc, eta_s=hms_to_s(eta.group(1)) if eta else None, line=idx)
        m = PROG_COUNTER.search(line)
        if m:
            a, b = int(m.group(2)), int(m.group(3))
            if 0 < b and a <= b:
                return dict(frac=a / b, done=a, total=b, msg=m.group(1).lower(),
                            eta_s=None, line=idx)
        m = PROG_BRACKET.search(line)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if 0 < b and a <= b:
                return dict(frac=a / b, done=a, total=b, msg="", eta_s=None, line=idx)
        m = PROG_PCT.search(line)
        if m and float(m.group(1)) <= 100:
            return dict(frac=float(m.group(1)) / 100, done=None, total=None, msg="",
                        eta_s=None, line=idx)
    # No total anywhere: fall back to a bare counter such as "trial 64".
    for idx in range(len(lines) - 1, max(-1, len(lines) - 61), -1):
        m = PROG_COUNT_ONLY.search(lines[idx])
        if m:
            return dict(frac=None, done=int(m.group(2)), total=None,
                        msg=m.group(1).lower(), eta_s=None, line=idx)
    return None


def is_progress_line(line):
    return bool(PROG_EXPLICIT.search(line) or PROG_TQDM.search(line))


# ================================================================= transcripts

TOOL_USE_RE = re.compile(rb'"type":"tool_use","id":"([^"]+)","name":"(Bash|Agent|Task)"')
ANY_TOOL_RE = re.compile(rb'"type":"tool_use","id":"[^"]+","name":"([^"]+)"')
TOOL_RESULT_ID_RE = re.compile(rb'"tool_use_id":"([^"]+)"')
STOP_TOOLS = ("TaskStop", "KillShell", "KillBash")  # tools that end a background task
OUT_PATH_RE = re.compile(r"((?:[A-Za-z]:)?[\\/]\S*?[\\/]tasks[\\/][\w-]+\.output)")
NOTIF_RE = re.compile(rb"<task-notification>(.*?)</task-notification>", re.S)
TAG_RES = {k: re.compile(rb"<" + k.encode() + rb">(.*?)</" + k.encode() + rb">", re.S)
           for k in ("task-id", "tool-use-id", "status", "summary")}
MSG_RE = re.compile(rb'"message":\{"model":"([^"]+)","id":"([^"]+)"')
USAGE_FIELDS = {k: re.compile(rb'"' + k.encode() + rb'":(\d+)')
                for k in ("input_tokens", "cache_creation_input_tokens",
                          "cache_read_input_tokens", "output_tokens")}
TS_RE = re.compile(rb'"timestamp":"([^"]+)"')
EFFORT_RE = re.compile(rb'"effort":"(\w+)"')
BRANCH_RE = re.compile(rb'"gitBranch":"([^"]*)"')
MODE_RE = re.compile(rb'"permissionMode":"(\w+)"')
DETAIL_KEYS = ("description", "file_path", "notebook_path", "pattern", "url", "query",
               "skill", "command", "prompt", "path")


def tool_detail(inp):
    if not isinstance(inp, dict):
        return ""
    for k in DETAIL_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return short_path(v) if k in ("file_path", "notebook_path", "path") else v
    return ""


class Usage:
    """Model, context size and output tokens from assistant records (deduped by id)."""

    def __init__(self):
        self.model = None
        self.ctx = 0
        self.out_acc = 0
        self.replies = 0
        self._id = None
        self._out = 0
        self.last_ts = None

    @property
    def out_tokens(self):
        return self.out_acc + self._out

    def feed(self, line):
        m = MSG_RE.search(line)
        if not m:
            return False
        model, mid = m.group(1).decode(), m.group(2)
        if model != "<synthetic>":
            self.model = model
        u = line.find(b'"usage":{')
        if u < 0:
            return True
        seg = line[u:u + 700]
        vals = {}
        for k, r in USAGE_FIELDS.items():
            mm = r.search(seg)
            vals[k] = int(mm.group(1)) if mm else 0
        if mid != self._id:
            self.out_acc += self._out
            self._id = mid
            self.replies += 1
        self._out = vals["output_tokens"]
        ctx = vals["input_tokens"] + vals["cache_creation_input_tokens"] + \
            vals["cache_read_input_tokens"]
        if ctx:
            self.ctx = ctx
        t = TS_RE.search(line)
        if t:
            self.last_ts = iso_to_epoch(t.group(1).decode())
        return True


class Transcript:
    """Incrementally follows one session transcript (only new bytes are read)."""

    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.tools = {}        # tool_use_id -> dict (Bash, Agent, Task calls)
        self.by_task = {}      # background task id / agent id -> tool_use_id
        self.stops = {}        # tool_use_id of a TaskStop call -> task id it targets
        self.usage = Usage()
        self.effort = None
        self.branch = None
        self.mode = None
        self.tool_calls = 0
        self.prompts = 0
        self.last_prompt = None
        self.last_prompt_at = None
        self.last_tool = None   # (name, detail, ts)
        self._last_tool_line = None
        self._last_prompt_line = None

    def update(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.offset:  # rewritten: start over
            self.__init__(self.path)
        if size == self.offset:
            return
        for line, self.offset in new_lines(self.path, self.offset, size):
            self._line(line)
        # Decode only the newest prompt / tool call of this chunk.
        if self._last_prompt_line:
            self._decode_prompt(self._last_prompt_line)
            self._last_prompt_line = None
        if self._last_tool_line:
            self._decode_last_tool(self._last_tool_line)
            self._last_tool_line = None

    def _line(self, line):
        if line.startswith(b'{"type":"api-request-blob"') or b'"isSidechain":true' in line:
            return
        if self.usage.feed(line):
            m = EFFORT_RE.search(line)
            if m:
                self.effort = m.group(1).decode()
            m = BRANCH_RE.search(line)
            if m:
                self.branch = m.group(1).decode()
        if b'"tool_use"' in line:
            names = ANY_TOOL_RE.findall(line)
            if names:
                self.tool_calls += len(names)
                self._last_tool_line = line
                if TOOL_USE_RE.search(line):
                    self._tool_uses(line)
                if any(n.decode() in STOP_TOOLS for n in names):
                    self._stop_uses(line)
        if b'"origin":{"kind":"human"}' in line and b'"type":"user"' in line:
            self.prompts += 1
            self._last_prompt_line = line
            m = MODE_RE.search(line)
            if m:
                self.mode = m.group(1).decode()
        if b'"tool_result"' in line:
            ids = [i.decode() for i in TOOL_RESULT_ID_RE.findall(line)]
            if any(i in self.tools or i in self.stops for i in ids):
                self._tool_results(line)
        if b"<task-notification>" in line:
            m = TS_RE.search(line)
            ts = iso_to_epoch(m.group(1).decode()) if m else None
            for block in NOTIF_RE.findall(line):
                tags = {}
                for k, r in TAG_RES.items():
                    mm = r.search(block)
                    tags[k] = mm.group(1).decode("utf-8", "replace").strip() if mm else None
                tid = tags["tool-use-id"] or self.by_task.get(tags["task-id"])
                t = self.tools.get(tid)
                if t and not t["done"]:
                    t["done"] = tags["status"] or "completed"
                    t["done_at"] = ts or time.time()
                    t["summary"] = tags["summary"]

    def _decode_prompt(self, line):
        try:
            obj = json.loads(line)
        except ValueError:
            return
        content = (obj.get("message") or {}).get("content")
        if isinstance(content, list):
            content = " ".join(c.get("text", "") for c in content
                               if isinstance(c, dict) and c.get("type") == "text")
        text = (content or "").strip()
        m = re.search(r"<command-name>(.*?)</command-name>", text)
        if m:
            args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
            text = m.group(1) + (" " + args.group(1).strip() if args and args.group(1).strip() else "")
        text = re.sub(r"<[^>]+>", " ", text)
        if text.strip():
            self.last_prompt = text.strip()
            self.last_prompt_at = iso_to_epoch(obj.get("timestamp"))

    def _decode_last_tool(self, line):
        try:
            obj = json.loads(line)
        except ValueError:
            return
        last = None
        for c in (obj.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_use":
                last = c
        if last:
            self.last_tool = (last.get("name", "?"), tool_detail(last.get("input")),
                              iso_to_epoch(obj.get("timestamp")))

    def _tool_uses(self, line):
        try:
            obj = json.loads(line)
        except ValueError:
            return
        ts = iso_to_epoch(obj.get("timestamp"))
        for c in (obj.get("message") or {}).get("content") or []:
            if not isinstance(c, dict) or c.get("type") != "tool_use":
                continue
            if c.get("name") not in ("Bash", "Agent", "Task"):
                continue
            inp = c.get("input") or {}
            self.tools[c["id"]] = {
                "id": c["id"], "kind": "agent" if c["name"] != "Bash" else "bash",
                "desc": inp.get("description") or "",
                "command": inp.get("command") or "",
                "prompt": inp.get("prompt") or "",
                "agent_type": inp.get("subagent_type") or "general-purpose",
                "agent_model": inp.get("model"),
                "bg": bool(inp.get("run_in_background")),
                "started": ts, "result": False, "task_id": None, "agent_id": None,
                "done": None, "done_at": None, "summary": None, "out_path": None,
            }

    def _stop_uses(self, line):
        try:
            obj = json.loads(line)
        except ValueError:
            return
        for c in (obj.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_use" and \
                    c.get("name") in STOP_TOOLS:
                inp = c.get("input") or {}
                target = inp.get("task_id") or inp.get("shell_id") or inp.get("bash_id")
                if target:
                    self.stops[c["id"]] = target

    def _stopped(self, c, tur, ts):
        """A TaskStop result: a stopped task gets no <task-notification>, so this is
        the only record that it ended."""
        target = self.stops.pop(c.get("tool_use_id"), None)
        text = json.dumps(c.get("content"))[:500]
        if c.get("is_error") or not (tur.get("task_id") or "uccessfully stopped" in text):
            return  # e.g. "Not Found": the task had already ended
        t = self.tools.get(self.by_task.get(tur.get("task_id") or target))
        if t and not t["done"]:
            t["done"], t["done_at"] = "stopped", ts

    def _tool_results(self, line):
        try:
            obj = json.loads(line)
        except ValueError:
            return
        ts = iso_to_epoch(obj.get("timestamp")) or time.time()
        tur = obj.get("toolUseResult") if isinstance(obj.get("toolUseResult"), dict) else {}
        for c in (obj.get("message") or {}).get("content") or []:
            if not isinstance(c, dict) or c.get("type") != "tool_result":
                continue
            if c.get("tool_use_id") in self.stops:
                self._stopped(c, tur, ts)
                continue
            t = self.tools.get(c.get("tool_use_id"))
            if not t:
                continue
            t["result"] = True
            text = json.dumps(c.get("content"))[:2000]
            task_id = tur.get("backgroundTaskId")
            agent_id = tur.get("agentId")
            if not agent_id:
                m = re.search(r"agentId:\s*([\w-]+)", text)
                agent_id = m.group(1) if m else None
            async_agent = t["kind"] == "agent" and (
                tur.get("status") in ("async_launched", "running") or
                (t["bg"] and "async" in text.lower()))
            if task_id:
                t["task_id"] = task_id
                t["bg"] = True
                m = OUT_PATH_RE.search(text)
                t["out_path"] = tur.get("backgroundOutputPath") or (m.group(1) if m else None)
                self.by_task[task_id] = t["id"]
            elif async_agent:
                t["bg"] = True
                if agent_id:
                    t["agent_id"] = agent_id
                    self.by_task[agent_id] = t["id"]
            elif t["kind"] == "bash":
                del self.tools[t["id"]]  # ordinary foreground command, finished
                continue
            else:
                t["agent_id"] = agent_id
                t["done"] = "failed" if c.get("is_error") else "completed"
                t["done_at"] = ts


class SubagentLog:
    """Follows a subagent transcript: tool calls, last tool, model, tokens."""

    def __init__(self, path):
        self.path, self.offset = path, 0
        self.calls, self.last_tool = 0, None
        self.usage = Usage()

    def update(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size <= self.offset:
            return
        last_tool_line = None
        for line, self.offset in new_lines(self.path, self.offset, size):
            self.usage.feed(line)
            if b'"tool_use"' in line:
                n = len(ANY_TOOL_RE.findall(line))
                if n:
                    self.calls += n
                    last_tool_line = line
        if last_tool_line:
            try:
                obj = json.loads(last_tool_line)
                for c in (obj.get("message") or {}).get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "tool_use":
                        self.last_tool = (c.get("name", "?"), tool_detail(c.get("input")),
                                          iso_to_epoch(obj.get("timestamp")))
            except ValueError:
                pass


# ================================================================= account usage

SNAP_DIR = os.path.join(BASE, "progress", "statusline")
ERROR_LOG = os.path.join(BASE, "progress", "error.log")


def log_error(exc):
    """Append a traceback to ERROR_LOG (kept small); return a one-line summary."""
    import traceback
    try:
        os.makedirs(os.path.dirname(ERROR_LOG), exist_ok=True)
        if os.path.exists(ERROR_LOG) and os.path.getsize(ERROR_LOG) > 256 * 1024:
            os.replace(ERROR_LOG, ERROR_LOG + ".old")
        with open(ERROR_LOG, "a") as f:
            f.write(time.strftime("--- %Y-%m-%d %H:%M:%S\n"))
            f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except OSError:
        pass
    return f"{type(exc).__name__}: {exc}"[:80]
LEDGER_DAYS = 7


class Ledger:
    """Token usage of every transcript (sessions and subagents) over the last
    7 days, read incrementally and de-duplicated by message id."""

    def __init__(self):
        self.offsets = {}   # path -> bytes already read
        self.msgs = {}      # message id -> (ts, input, cache_write, cache_read, output)

    def update(self, now):
        horizon = now - (LEDGER_DAYS + 1) * 86400
        paths = glob.glob(os.path.join(BASE, "projects", "*", "*.jsonl")) + \
            glob.glob(os.path.join(BASE, "projects", "*", "*", "subagents", "*.jsonl"))
        for path in paths:
            try:
                st = os.stat(path)
            except OSError:
                continue
            off = self.offsets.get(path, 0)
            if st.st_mtime < horizon or st.st_size == off:
                continue
            if st.st_size < off:
                off = 0
            for line, off in new_lines(path, off, st.st_size):
                self.offsets[path] = off
                if b'"usage":{' not in line or line.startswith(b'{"type":"api-request-blob"'):
                    continue
                m = MSG_RE.search(line)
                if not m:
                    continue
                t = TS_RE.search(line)
                ts = iso_to_epoch(t.group(1).decode()) if t else None
                if not ts or ts < horizon:
                    continue
                seg = line[line.find(b'"usage":{'):][:700]
                v = []
                for k in ("input_tokens", "cache_creation_input_tokens",
                          "cache_read_input_tokens", "output_tokens"):
                    mm = USAGE_FIELDS[k].search(seg)
                    v.append(int(mm.group(1)) if mm else 0)
                self.msgs[m.group(2)] = (ts, *v)
        for k in [k for k, v in self.msgs.items() if v[0] < horizon]:
            del self.msgs[k]

    def totals(self, since):
        tot = [0, 0, 0, 0, 0]  # input, cache write, cache read, output, messages
        for ts, i, cw, cr, o in self.msgs.values():
            if ts >= since:
                tot[0] += i
                tot[1] += cw
                tot[2] += cr
                tot[3] += o
                tot[4] += 1
        return tot


def load_snapshots():
    """Status-line snapshots written by ~/.claude/statusline.sh: sid -> (mtime, data)."""
    snaps = {}
    for path in glob.glob(os.path.join(SNAP_DIR, "*.json")):
        try:
            mtime = os.path.getmtime(path)
            data = json.loads(read(path) or "")
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            snaps[os.path.basename(path)[:-5]] = (mtime, data)
    return snaps


def midnight(now):
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


# ================================================================= model

class Monitor:
    def __init__(self):
        self.transcripts = {}   # session id -> Transcript
        self.sublogs = {}       # path -> SubagentLog
        self.sub_heads = {}     # path -> first bytes (for prompt matching)
        self.cpu_prev = {}      # pid -> (ticks, wall, start)
        self.hist = {}          # task key -> [(time, frac, done)]
        self.seen_running = {}  # background task id -> last time its process was seen
        self.last_now = None    # time of the previous snapshot (detects sleep/suspend)
        self.ledger = Ledger()
        self.snaps = {}

    def transcript_for(self, sid):
        t = self.transcripts.get(sid)
        if t is None:
            paths = glob.glob(os.path.join(BASE, "projects", "*", f"{sid}.jsonl"))
            if not paths:
                return None
            t = self.transcripts[sid] = Transcript(paths[0])
        t.update()
        return t

    def cpu_pct(self, procs, now):
        """CPU% of a process group since the last refresh (lifetime average first time)."""
        total = 0.0
        for p in procs:
            prev = self.cpu_prev.get(p.pid)
            if prev and prev[2] == p.start:
                dt = now - prev[1]
                if dt > 0:
                    total += max(0.0, p.cpu - prev[0]) / dt * 100
            else:
                life = now - p.start
                if life > 0:
                    total += p.cpu / life * 100
            self.cpu_prev[p.pid] = (p.cpu, now, p.start)
        return total

    def subagent_for(self, transcript, sid, tool):
        sub_dir = os.path.join(os.path.dirname(transcript.path), sid, "subagents")
        if tool["agent_id"]:
            for cand in (os.path.join(sub_dir, f"agent-{tool['agent_id']}.jsonl"),
                         os.path.join(os.path.dirname(transcript.path),
                                      f"agent-{tool['agent_id']}.jsonl")):
                if os.path.exists(cand):
                    return self._sublog(cand)
        if not tool["prompt"] or not os.path.isdir(sub_dir):
            return None
        needle = json.dumps(tool["prompt"][:80])[1:-1].encode()
        for path in glob.glob(os.path.join(sub_dir, "*.jsonl")):
            head = self.sub_heads.get(path)
            if head is None:
                head = self.sub_heads[path] = read_head(path)
            if needle in head:
                return self._sublog(path)
        return None

    def _sublog(self, path):
        s = self.sublogs.get(path)
        if s is None:
            s = self.sublogs[path] = SubagentLog(path)
        s.update()
        return s

    def snapshot(self, show_all):
        now = time.time()
        if self.last_now is not None and not 0 <= now - self.last_now < SLEEP_GAP_S:
            # woke from sleep (or the clock jumped): old samples would skew rates
            self.hist.clear()
            self.cpu_prev.clear()
        self.last_now = now
        procs = scan_procs()
        self.snaps = load_snapshots()
        sessions, seen_pids, seen_keys = [], set(), set()
        for path in glob.glob(os.path.join(BASE, "sessions", "*.json")):
            try:
                s = json.loads(read(path) or "")
            except ValueError:
                continue
            p = procs.get(s.get("pid"))
            if not p or not is_session_process(p, s):
                continue  # session process is gone
            seen_pids.add(p.pid)
            sessions.append(self._session(s, p, procs, now, show_all, seen_keys))
        # Claude processes that never registered a session file (e.g. claude -p)
        for p in procs.values():
            if p.name == "claude" and p.pid not in seen_pids:
                parent = procs.get(p.ppid)
                if parent and parent.name == "claude":
                    continue
                cwd = proc_cwd(p.pid)
                s = {"pid": p.pid, "cwd": cwd, "name": short_cmd(cmdline(p.pid))[:60],
                     "status": "unregistered", "startedAt": p.start * 1000}
                sessions.append(self._session(s, p, procs, now, show_all, seen_keys))

        def order(x):
            active = any(t["running"] for t in x["tasks"]) or \
                any(a["status"] == "running" for a in x["agents"])
            rank = 0 if active else {"busy": 1, "shell": 1}.get(x["status"], 2)
            return (rank, x["started"] or 0)
        sessions.sort(key=order)
        for pid in list(self.cpu_prev):
            if pid not in procs:
                del self.cpu_prev[pid]
        for key in list(self.hist):
            if key not in seen_keys:
                del self.hist[key]
        for key, seen in list(self.seen_running.items()):
            if now - seen > RECENT_DONE_S:
                del self.seen_running[key]
        return {"sessions": sessions, "jobs": self._jobs(now, show_all),
                "usage": self._usage(sessions, now)}

    def _usage(self, sessions, now):
        self.ledger.update(now)
        newest = None
        for sid, (mtime, d) in self.snaps.items():
            if d.get("rate_limits") and (newest is None or mtime > newest[0]):
                newest = (mtime, d)
        cost = api_ms = added = removed = 0
        for s in sessions:
            c = (s.get("snap") or {}).get("cost") or {}
            cost += c.get("total_cost_usd") or 0
            api_ms += c.get("total_api_duration_ms") or 0
            added += c.get("total_lines_added") or 0
            removed += c.get("total_lines_removed") or 0
        return {
            "limits": newest[1]["rate_limits"] if newest else None,
            "limits_at": newest[0] if newest else None,
            "limits_from": (newest[1].get("session_name") or "") if newest else "",
            "tok_5h": self.ledger.totals(now - 5 * 3600),
            "tok_today": self.ledger.totals(midnight(now)),
            "tok_week": self.ledger.totals(now - LEDGER_DAYS * 86400),
            "cost": cost, "api_s": api_ms / 1000, "lines": (added, removed),
            "n_sessions": len(sessions),
        }

    def _session(self, s, p, procs, now, show_all, seen_keys):
        sid = s.get("sessionId")
        tr = self.transcript_for(sid) if sid else None
        tools = tr.tools if tr else {}
        out = {
            "sid": sid, "snap": self.snaps.get(sid, (0, {}))[1],
            "pid": s["pid"], "name": s.get("name") or "", "cwd": s.get("cwd") or "",
            "status": s.get("status") or "?", "kind": s.get("kind") or "",
            "version": s.get("version") or "",
            "started": (s.get("startedAt") or 0) / 1000 or p.start,
            "status_since": (s.get("statusUpdatedAt") or 0) / 1000 or None,
            "tasks": [], "agents": [],
            "cpu": self.cpu_pct([p], now), "rss": p.rss,
            "model": tr.usage.model if tr else None,
            "effort": tr.effort if tr else None,
            "branch": tr.branch if tr else None,
            "mode": tr.mode if tr else None,
            "ctx": tr.usage.ctx if tr else 0,
            "out_tokens": tr.usage.out_tokens if tr else 0,
            "replies": tr.usage.replies if tr else 0,
            "tool_calls": tr.tool_calls if tr else 0,
            "prompts": tr.prompts if tr else 0,
            "last_prompt": tr.last_prompt if tr else None,
            "last_prompt_at": tr.last_prompt_at if tr else None,
            "last_tool": tr.last_tool if tr else None,
            "last_reply_at": tr.usage.last_ts if tr else None,
        }
        # Shell wrappers Claude spawned for Bash tool calls: a background one writes
        # to tasks/<id>.output, a foreground one runs from a shell snapshot.
        wrappers = {}
        for c in p.children:
            task_files = [f for f in stdio_files(c.pid) if TASK_FILE_RE.search(f)]
            if task_files:
                task_id = TASK_FILE_RE.search(task_files[0]).group(1)
                wrappers[task_id] = (c, task_files[0])
                self.seen_running[task_id] = now
            elif "shell-snapshots" in cmdline(c.pid):
                wrappers[f"fg:{c.pid}"] = (c, None)

        by_task = tr.by_task if tr else {}
        used = set()
        for key, (w, out_file) in wrappers.items():
            tool = tools.get(by_task.get(key))
            if tool is None:  # foreground command: match the newest unanswered Bash call
                pending = [t for t in tools.values()
                           if t["kind"] == "bash" and not t["result"] and t["id"] not in used]
                tool = pending[-1] if pending else None
            if tool:
                used.add(tool["id"])
            seen_keys.add(key)
            out["tasks"].append(self._task(key, w, out_file, tool, now,
                                           bg=bool(tool and tool["bg"])))

        # Background bash tasks known from the transcript whose process is gone
        for t in tools.values():
            if t["kind"] != "bash" or t["id"] in used or not t["task_id"]:
                continue
            status, ended, approx = t["done"], t["done_at"], False
            if not status:
                # Ended with no record (crash, killed outside Claude, session
                # restarted...): estimate when from what is left behind.
                status, approx = "ended", True
                ended = self._end_estimate(t["started"], [
                    self.seen_running.get(t["task_id"]), mtime_of(t["out_path"])])
            if not show_all and now - (ended or t["started"] or 0) > RECENT_DONE_S:
                continue
            out["tasks"].append({
                "key": t["task_id"], "desc": t["desc"], "command": t["command"],
                "running": False, "status": status, "bg": True, "approx": approx,
                "started": t["started"], "ended": ended, "summary": t["summary"],
            })

        proc_start = p.start
        for t in tools.values():
            if t["kind"] != "agent":
                continue
            status, ended, approx = t["done"], t["done_at"], False
            if t["done"] and not show_all and now - (ended or 0) > RECENT_DONE_S:
                continue
            sub = self.subagent_for(tr, sid, t) if not t["done"] or show_all else None
            if not status and t["started"] and t["started"] < proc_start - 1:
                # Agents run inside the Claude process: one started before this
                # process did belongs to an earlier run of the session and is gone.
                status, approx = "ended", True
                ended = self._end_estimate(t["started"], [sub and mtime_of(sub.path)])
                if not show_all and now - (ended or t["started"]) > RECENT_DONE_S:
                    continue
            prompt = clean(t["prompt"]).strip()
            out["agents"].append({
                "desc": t["desc"], "type": t["agent_type"], "bg": t["bg"],
                "status": status or "running", "started": t["started"], "approx": approx,
                "ended": ended, "summary": t["summary"], "prompt": prompt,
                "model": (sub.usage.model if sub and sub.usage.model else t["agent_model"]),
                "calls": sub.calls if sub else None,
                "out_tokens": sub.usage.out_tokens if sub else None,
                "last_tool": sub.last_tool if sub else None,
                "last_active": os.path.getmtime(sub.path) if sub else None,
            })
        return out

    @staticmethod
    def _end_estimate(started, evidence):
        """Latest time something was still happening (never before the start)."""
        times = [x for x in evidence if x]
        return max(times + [started or 0]) if times else None

    def _task(self, key, wrapper, out_file, tool, now, bg):
        group = [wrapper] + descendants(wrapper)
        work = [x for x in group if x is not wrapper] or [wrapper]
        busiest = max(work, key=lambda x: (x.cpu, -x.pid))
        logs = []
        if out_file and is_regular(out_file):
            logs.append(out_file)
        for x in work:
            for f in stdio_files(x.pid):
                if f not in logs:
                    logs.append(f)
        mtimes = {}
        for f in logs:
            try:
                st = os.stat(f)
                mtimes[f] = (st.st_mtime, st.st_size)
            except OSError:
                mtimes[f] = (0, 0)
        logs.sort(key=lambda f: mtimes[f][0], reverse=True)
        prog, recent = None, []
        for f in logs:
            lines = lines_of(tail(f))
            if lines and not recent:
                recent = [l for l in lines if not is_progress_line(l)][-5:] or lines[-1:]
            if prog is None:
                prog = parse_progress(lines)
            if prog is not None and recent:
                break

        start = wrapper.start
        elapsed = now - start
        rate, eta_s = None, None
        if prog:
            h = self.hist.setdefault(key, [])
            sample = (now, prog["frac"], prog["done"])
            if h:
                last = h[-1]
                kind_changed = (last[1] is None) != (sample[1] is None) or \
                    (last[2] is None) != (sample[2] is None)
                went_back = (sample[1] is not None and last[1] is not None
                             and sample[1] < last[1]) or \
                    (sample[2] is not None and last[2] is not None and sample[2] < last[2])
                if kind_changed or went_back:  # new phase or new format: start over
                    h.clear()
            if not h or (h[-1][1], h[-1][2]) != (sample[1], sample[2]):
                h.append(sample)
            while len(h) > 2 and now - h[1][0] > RATE_WINDOW_S:
                h.pop(0)
            frac = prog["frac"]
            if frac is None:  # counter without a total: rate only
                if len(h) >= 2 and h[0][2] is not None and h[-1][2] is not None \
                        and h[-1][2] > h[0][2] and now > h[0][0]:
                    rate = ((h[-1][2] - h[0][2]) / (now - h[0][0]), "items")
            elif len(h) >= 2 and h[0][1] is not None and h[-1][1] is not None \
                    and h[-1][1] > h[0][1]:
                t0, f0, d0 = h[0]
                dt = now - t0
                per_s = (frac - f0) / dt if dt > 0 else 0
                if prog["done"] is not None and d0 is not None and dt > 0:
                    rate = ((prog["done"] - d0) / dt, "items")
                else:
                    rate = (per_s * 100, "%")
                if per_s > 0:
                    eta_s = (1 - frac) / per_s
            if prog["eta_s"] is not None:
                eta_s = prog["eta_s"]
            elif eta_s is None and frac is not None and 0.01 < frac < 1:
                eta_s = elapsed * (1 - frac) / frac
            if rate is None and prog["done"] and elapsed > 0:
                rate = (prog["done"] / elapsed, "items")
        log = logs[0] if logs else None
        return {
            "key": key, "desc": (tool or {}).get("desc", ""),
            "command": (tool or {}).get("command", ""),
            "bg": bg, "running": True, "status": "running",
            "started": start, "elapsed": elapsed, "ended": None, "summary": None,
            "prog": prog, "rate": rate, "eta_s": eta_s, "recent": recent,
            "cpu": self.cpu_pct(group, now), "rss": sum(x.rss for x in group),
            "nprocs": len(work), "proc": cmdline(busiest.pid),
            "log": log, "log_size": mtimes[log][1] if log else 0,
            "log_mtime": mtimes[log][0] if log else None,
        }

    def _jobs(self, now, show_all):
        jobs = []
        for path in glob.glob(os.path.join(BASE, "jobs", "*", "state.json")):
            try:
                mtime = os.path.getmtime(path)
                st = json.loads(read(path) or "")
            except (OSError, ValueError):
                continue
            state = st.get("state") or "?"
            if not show_all and (state in ("done", "finished", "completed", "failed")
                                 or now - mtime > 86400):
                continue
            jobs.append({"id": os.path.basename(os.path.dirname(path)), "state": state,
                         "detail": st.get("detail") or "", "needs": st.get("needs"),
                         "tokens": st.get("tokens"), "updated": mtime,
                         "intent": (st.get("intent") or "").strip()})
        return jobs


# ================================================================= render

class Style:
    def __init__(self, on):
        self.on = on

    def __call__(self, text, code):
        return f"\x1b[{code}m{text}\x1b[0m" if self.on and code else text


def cwidth(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def swidth(text):
    return sum(cwidth(c) for c in text)


class Line:
    """A line made of (text, style) segments, clipped to a visible width."""

    def __init__(self, *segs):
        self.segs = []
        for s in segs:
            if isinstance(s, tuple):
                self.add(*s)
            else:
                self.add(s)

    def add(self, text, code=None):
        if text:
            self.segs.append((clean(text), code))
        return self

    def width(self):
        return sum(swidth(t) for t, _ in self.segs)

    def render(self, width, st):
        """-> (styled text, visible width) clipped to width with an ellipsis."""
        out, used, total = [], 0, self.width()
        limit = width if total <= width else width - 1
        for text, code in self.segs:
            if used >= limit:
                break
            room = limit - used
            if swidth(text) > room:
                cut, w = [], 0
                for ch in text:
                    cw = cwidth(ch)
                    if w + cw > room:
                        break
                    cut.append(ch)
                    w += cw
                text = "".join(cut)
            out.append(st(text, code))
            used += swidth(text)
        if total > width:
            out.append(st("…", "2"))
            used += 1
        return "".join(out), used


SEP = object()
DIM, BOLD = "2", "1"
C_GREEN, C_YELLOW, C_CYAN, C_MAGENTA, C_RED, C_BLUE = "32", "33", "36", "35", "31", "34"
LABEL_W = 10


def card(title, chip, body, color, width, st):
    """Rounded box: ╭─ title ──── chip ─╮ / │ body │ / ╰────╯"""
    out = []
    chip_txt, chip_w = chip.render(max(10, width // 2), st)
    title_txt, title_w = title.render(max(4, width - 9 - chip_w), st)
    fill = max(1, width - 8 - title_w - chip_w)
    out.append(st("╭─ ", color) + title_txt + " " + st("─" * fill, color) + " " +
               chip_txt + st(" ─╮", color))
    inner = width - 4
    for item in body:
        if item is SEP:
            out.append(st("├" + "─" * (width - 2) + "┤", color))
            continue
        txt, w = item.render(inner, st)
        out.append(st("│ ", color) + txt + " " * (inner - w) + st(" │", color))
    out.append(st("╰" + "─" * (width - 2) + "╯", color))
    return out


def rows(label, fields, inner, indent=0, lw=LABEL_W, cont=None):
    """A labelled row whose fields wrap onto extra lines instead of being cut.
    fields: list of segment lists [(text, style), ...]; empty ones are skipped.
    cont: indent of continuation lines (default: aligned under the first field)."""
    fields = [f for f in fields if f]
    if not fields:
        return []
    pad = indent + lw if cont is None else cont
    out, cur, used, avail = [], None, 0, max(10, inner - indent - lw)
    for f in fields:
        fw = sum(swidth(clean(t)) for t, _ in f)
        if cur is None:
            cur = Line((" " * indent, None), (label.ljust(lw), DIM))
        elif used + 3 + fw > avail:
            out.append(cur)
            cur, used, avail = Line((" " * pad, None)), 0, max(10, inner - pad)
        if used:
            cur.add(" · ", DIM)
            used += 3
        for t, c in f:
            cur.add(t, c)
        used += fw
    out.append(cur)
    return out


def wrap(label, text, inner, indent=0, lw=LABEL_W, max_lines=3, code=None, lead=None):
    """Word-wrapped prose under a label, at most max_lines lines."""
    import textwrap
    avail = max(10, inner - indent - lw)
    lead_w = swidth(clean(lead[0])) + 1 if lead else 0
    parts = textwrap.wrap(clean(text), avail, initial_indent=" " * lead_w) or [""]
    if len(parts) > max_lines:
        parts = parts[:max_lines]
        parts[-1] = parts[-1][: avail - 1].rstrip() + "…"
    out = []
    for i, p in enumerate(parts):
        ln = Line((" " * indent, None), ((label if i == 0 else "").ljust(lw), DIM))
        if i == 0 and lead:
            ln.add(lead[0] + " ", lead[1])
            p = p[lead_w:]
        out.append(ln.add(p, code))
    return out


EIGHTHS = " ▏▎▍▌▋▊▉"


def bar_segs(frac, width, color):
    if frac is None:
        return [("╌" * width, DIM)]
    full = max(0.0, min(1.0, frac)) * width
    n = int(full)
    part = EIGHTHS[int((full - n) * 8)] if n < width else ""
    part = part if part.strip() else ""
    rest = width - n - (1 if part else 0)
    return [("█" * n + part, color), ("░" * rest, DIM)]


def level_color(pct):
    return C_RED if pct >= 90 else C_YELLOW if pct >= 70 else C_GREEN


STATUS = {
    "busy": ("● working", C_GREEN), "idle": ("◌ idle · waiting for you", C_YELLOW),
    "shell": ("▶ running a command", C_CYAN), "unregistered": ("● running", C_CYAN),
}


def model_name(m):
    return (m or "").replace("claude-", "")


# ----------------------------------------------------------------- views
#
# mini     small windows (e.g. snapped to a corner): sessions, their tasks,
#          progress and CPU/memory only, no boxes.
# compact  medium windows: boxed cards with the key rows only.
# full     large windows (e.g. half the screen): everything.

VIEWS = ("auto", "mini", "compact", "full")
MINI_MAX_COLS, MINI_MAX_ROWS = 70, 30        # below either -> mini
COMPACT_MAX_COLS, COMPACT_MAX_ROWS = 90, 45  # below either -> compact


def auto_view(cols, lines, live):
    if not live:  # printing once: height does not matter
        return "full" if cols >= COMPACT_MAX_COLS else "compact" if cols >= MINI_MAX_COLS \
            else "mini"
    if cols < MINI_MAX_COLS or lines < MINI_MAX_ROWS:
        return "mini"
    if cols < COMPACT_MAX_COLS or lines < COMPACT_MAX_ROWS:
        return "compact"
    return "full"


# ----------------------------------------------------------------- usage panel

WINDOW_LEN = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}
WINDOW_NAME = {"five_hour": "5-hour", "seven_day": "weekly"}


def limit_infos(u, now):
    """Usage-limit windows with reset time and pace, from the newest snapshot."""
    out = []
    at = u["limits_at"]
    for key, val in (u["limits"] or {}).items():
        if not isinstance(val, dict) or val.get("used_percentage") is None:
            continue
        info = {"name": WINDOW_NAME.get(key, key.replace("_", " ")),
                "used": float(val["used_percentage"]), "reset": val.get("resets_at"),
                "elapsed": None, "projected": None, "hit": None}
        if info["reset"] and info["reset"] < now:
            info["stale"] = True
            out.append(info)
            continue
        length = next((v for k, v in WINDOW_LEN.items() if key.startswith(k)), None)
        if info["reset"] and length:
            elapsed = length - (info["reset"] - at)
            if 0 < elapsed < length:
                info["elapsed"] = elapsed / length
                if info["used"] > 0:
                    info["projected"] = info["used"] / info["elapsed"]
                    if info["projected"] >= 100:
                        info["hit"] = at + (100 - info["used"]) / (info["used"] / elapsed)
        out.append(info)
    return out


def pace_field(info, now):
    if info["hit"]:
        return [("limit hit at ~", C_RED), (fmt_clock(info["hit"], now), C_RED)]
    if info["projected"] is not None:
        return [("pace ", DIM), (f"~{info['projected']:.0f}% by reset",
                                 level_color(info["projected"]))]
    return None


def usage_card(u, st, width, now, interval, live, level):
    inner = width - 4
    body = []
    infos = limit_infos(u, now)
    for info in infos:
        if info.get("stale"):
            body += rows(info["name"], [[("window reset at ", DIM),
                                         (fmt_clock(info["reset"], now), None),
                                         (": waiting for a newer reading", DIM)]], inner)
            continue
        used = info["used"]
        reset_f = [("resets ", DIM), (fmt_clock(info["reset"], now), BOLD),
                   (f" (in {fmt_dur(info['reset'] - now)})", DIM)] if info["reset"] else None
        if level == "compact":
            body += rows(info["name"], [bar_segs(used / 100, 16, level_color(used)) +
                                        [(f" {used:.0f}%", BOLD)], reset_f,
                                        pace_field(info, now)], inner)
            continue
        body.append(Line((info["name"].ljust(LABEL_W), DIM),
                         *bar_segs(used / 100, 24, level_color(used)),
                         (f" {used:5.1f}% used", BOLD)))
        extra = [reset_f]
        if info["elapsed"] is not None:
            extra.append([(f"{info['elapsed'] * 100:.0f}% of window elapsed", DIM)])
        extra.append(pace_field(info, now))
        body += rows("", extra, inner)
    if not infos:
        body += wrap("limits", "No usage-limit reading yet. Limits appear once the status-line "
                     "hook is set up (see the README) and a session redraws its status line; "
                     "Claude only reports them on Pro and Max plans.", inner, code=DIM,
                     max_lines=1 if level == "compact" else 3)

    if level == "compact":
        today, week = u["tok_today"], u["tok_week"]
        body += rows("tokens", [
            [("today ", DIM), (fmt_tok(today[3]), C_CYAN), (" out", DIM)],
            [(fmt_tok(today[1] + today[2]), None), (" cache", DIM)],
            [(f"{LEDGER_DAYS}d ", DIM), (fmt_tok(week[3]), C_CYAN), (" out", DIM)],
            [("cost ", DIM), (f"${u['cost']:.2f}", None)]], inner)
    else:
        body.append(SEP)
        cols = (("last 5h", u["tok_5h"]), ("today", u["tok_today"]),
                (f"{LEDGER_DAYS} days", u["tok_week"]))
        cw = 11
        head = Line(("tokens".ljust(LABEL_W + 12), DIM))
        for name, _ in cols:
            head.add(name.rjust(cw), BOLD)
        body.append(head)
        for i, nm in enumerate(("input", "cache write", "cache read", "output", "replies")):
            ln = Line((" " * LABEL_W + nm.ljust(12), DIM))
            for _, tot in cols:
                ln.add((fmt_tok(tot[i]) if i < 4 else str(tot[i])).rjust(cw),
                       C_CYAN if i == 3 else None)
            body.append(ln)
        body.append(SEP)
        live_f = [[("cost ", DIM), (f"${u['cost']:.2f}", BOLD), (" API-equivalent", DIM)]]
        if u["lines"] != (0, 0):
            live_f.append([("lines ", DIM), (f"+{u['lines'][0]}", C_GREEN),
                           (f" -{u['lines'][1]}", C_RED)])
        live_f.append([("api time ", DIM), (fmt_dur(u["api_s"]), None)])
        body += rows("live", live_f, inner)
        ref = [[("monitor every ", DIM), (f"{interval:g}s", None)]]
        if live:
            ref.append([("next ", DIM), (time.strftime("%H:%M:%S",
                                                       time.localtime(now + interval)), None)])
        if u["limits_at"]:
            ref.append([("limits read ", DIM), (fmt_ago(u["limits_at"], now), None),
                        (f" from {u['limits_from']}" if u["limits_from"] else "", DIM)])
        body += rows("refresh", ref, inner)
    title = Line(("◆ ", C_MAGENTA), ("Claude usage", BOLD))
    chip = Line((f"{u['n_sessions']} live session(s)", DIM))
    return card(title, chip, body, C_MAGENTA, width, st)


# ----------------------------------------------------------------- sessions

def session_card(s, st, width, now, verbose, level):
    label, color = STATUS.get(s["status"], (s["status"], "37"))
    has_work = any(t["running"] for t in s["tasks"]) or \
        any(a["status"] == "running" for a in s["agents"])
    border = color if (has_work or s["status"] != "idle") else DIM
    since = fmt_dur(now - s["status_since"]) if s["status_since"] else ""
    title = Line(("● ", color), (s["name"] or short_path(s["cwd"]) or "claude", BOLD))
    chip = Line((label, color), (f" {since}" if since else "", DIM))
    inner = width - 4
    snap = s.get("snap") or {}
    cwin = snap.get("context_window") or {}
    ctx_pct = cwin.get("used_percentage")
    model = (snap.get("model") or {}).get("display_name") or model_name(s["model"])
    effort = (snap.get("effort") or {}).get("level") or s["effort"]
    body = []

    if level == "compact":
        where = [[(short_path(s["cwd"]) or "?", C_BLUE)]]
        if s["branch"]:
            where.append([("⎇ ", DIM), (s["branch"], None)])
        if model:
            where.append([(model, BOLD), (f" {effort}" if effort else "", DIM)])
        where.append([("pid ", DIM), (str(s["pid"]), None)])
        body += rows("where", where, inner)
        stat_f = [[(fmt_dur(now - s["started"]), BOLD), (" up", DIM)]]
        if ctx_pct is not None:
            stat_f.append([("ctx ", DIM), (f"{ctx_pct:.0f}%", level_color(ctx_pct))])
        elif s["ctx"]:
            stat_f.append([("ctx ", DIM), (fmt_tok(s["ctx"]), None)])
        stat_f += [[("cpu ", DIM), (f"{s['cpu']:.0f}%", None)],
                   [("mem ", DIM), (fmt_mem(s["rss"]), None)]]
        body += rows("status", stat_f, inner)
        if s["last_prompt"]:
            body += wrap("prompt", s["last_prompt"], inner, max_lines=1)
        if s["last_tool"] and s["status"] in ("busy", "shell"):
            name, detail, ts = s["last_tool"]
            body += wrap("now", detail, inner, max_lines=1, lead=(name, BOLD))
        if not has_work and not [t for t in s["tasks"]] and not s["agents"]:
            return card(title, chip, body, border, width, st)
    else:
        body += full_session_rows(s, snap, inner, now, verbose, model, effort, label, since)

    items = [task_lines(t, inner, now, verbose, level) for t in s["tasks"]]
    items += [agent_lines(a, inner, now, verbose, level) for a in s["agents"]]
    body.append(SEP)
    if items:
        for i, it in enumerate(items):
            if i and level == "full":
                body.append(Line())
            body.extend(it)
    else:
        body.append(Line(("no background work", DIM)))
    return card(title, chip, body, border, width, st)


def full_session_rows(s, snap, inner, now, verbose, model, effort, label, since):
    body = []
    where = [[(short_path(s["cwd"]) or "?", C_BLUE)]]
    if s["branch"]:
        where.append([("⎇ ", DIM), (s["branch"], None)])
    where.append([("pid ", DIM), (str(s["pid"]), None)])
    if s["version"]:
        where.append([(f"v{s['version']}", DIM)])
    body += rows("where", where, inner)

    mf = [[(model or "?", BOLD)]]
    if effort:
        mf.append([("effort ", DIM), (effort, None)])
    if s["mode"]:
        mf.append([("mode ", DIM), (s["mode"], None)])
    if (snap.get("thinking") or {}).get("enabled"):
        mf.append([("thinking on", None)])
    if snap.get("fast_mode"):
        mf.append([("fast mode", C_YELLOW)])
    body += rows("model", mf, inner)

    cwin = snap.get("context_window") or {}
    size, pct = cwin.get("context_window_size"), cwin.get("used_percentage")
    cur = cwin.get("current_usage") or {}
    ctx_tokens = sum(cur.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                                "cache_read_input_tokens")) or s["ctx"]
    if pct is not None:
        body.append(Line(("context".ljust(LABEL_W), DIM),
                         *bar_segs(pct / 100, 20, level_color(pct)), (f" {pct:.0f}%", BOLD)))
        cf = [[(fmt_tok(ctx_tokens), None), (" tokens in context", DIM)]]
        if size:
            cf.append([("window ", DIM), (fmt_tok(size), None)])
        body += rows("", cf, inner)
    elif ctx_tokens:
        body += rows("context", [[(fmt_tok(ctx_tokens), None), (" tokens", DIM)]], inner)

    cache = snap.get("prompt_cache") or {}
    if cache:
        warm = cache.get("warm")
        cf = [[("warm" if warm else "cold", C_GREEN if warm else C_YELLOW)]]
        exp = cache.get("expires_at")
        if warm and exp:
            cf.append([("expires ", DIM), (fmt_clock(exp, now), None),
                       (f" (in {fmt_dur(exp - now)})" if exp > now else " (expired)", DIM)])
        if cache.get("ttl"):
            cf.append([("ttl ", DIM), (str(cache["ttl"]), None)])
        if cache.get("hit_ratio") is not None:
            cf.append([("hit rate ", DIM), (f"{cache['hit_ratio'] * 100:.0f}%", None)])
        body += rows("cache", cf, inner)

    runtime = [[(fmt_dur(now - s["started"]), BOLD)],
               [("since ", DIM), (fmt_clock(s["started"], now), None)]]
    if since:
        runtime.append([(f"{label.split(' ', 1)[1]} for ", DIM), (since, None)])
    body += rows("runtime", runtime, inner)

    cost = snap.get("cost") or {}
    act = [[("prompts ", DIM), (str(s["prompts"]), None)],
           [("tool calls ", DIM), (str(s["tool_calls"]), None)]]
    if s["out_tokens"]:
        act.append([("output ", DIM), (fmt_tok(s["out_tokens"]), None), (" tok", DIM)])
    if cost.get("total_cost_usd") is not None:
        act.append([("cost ", DIM), (f"${cost['total_cost_usd']:.2f}", None)])
    if cost.get("total_lines_added") or cost.get("total_lines_removed"):
        act.append([("lines ", DIM), (f"+{cost.get('total_lines_added') or 0}", C_GREEN),
                    (f" -{cost.get('total_lines_removed') or 0}", C_RED)])
    body += rows("activity", act, inner)
    body += rows("system", [[("cpu ", DIM), (f"{s['cpu']:.0f}%", None)],
                            [("mem ", DIM), (fmt_mem(s["rss"]), None)]], inner)

    if s["last_prompt"]:
        ago = fmt_ago(s["last_prompt_at"], now) if s["last_prompt_at"] else ""
        body += wrap("prompt", s["last_prompt"], inner, max_lines=4 if verbose else 2,
                     lead=(f"({ago})", DIM) if ago else None)
    if s["last_tool"]:
        name, detail, ts = s["last_tool"]
        busy = s["status"] in ("busy", "shell")
        text = detail + (f"  ({fmt_ago(ts, now)})" if ts else "")
        body += wrap("now" if busy else "last tool", text, inner, max_lines=2,
                     lead=(name, BOLD))
    return body


END_STATES = {
    # status -> (mark, color, wording)
    "completed": ("✓", C_GREEN, "completed"),
    "failed": ("✗", C_RED, "failed"),
    "killed": ("✗", C_RED, "killed"),
    "stopped": ("■", C_YELLOW, "stopped"),
    "ended": ("■", C_YELLOW, "ended, no exit status recorded"),
}


def end_state(status):
    return END_STATES.get(status, ("■", C_YELLOW, status))


def ended_fields(x, now):
    """'ran 3m' and 'finished 5m ago' for a finished task or agent; '~' marks
    times estimated from leftovers because nothing recorded the end."""
    approx = "~" if x.get("approx") else ""
    out = []
    if x["started"] and x["ended"]:
        out.append([("ran ", DIM), (approx + fmt_dur(x["ended"] - x["started"]), None)])
    if x["ended"]:
        out.append([("finished ", DIM), (approx + fmt_ago(x["ended"], now), None)])
    return out


def done_task_fields(t, now):
    mark, color, word = end_state(t["status"])
    info = [[(word, color)]] + ended_fields(t, now)
    m = re.search(r"exit code (\d+)", t.get("summary") or "")
    if m:
        info.append([("exit ", DIM), (m.group(1), None)])
    return mark, color, info


def progress_fields(t, bw):
    """[bar + percent], [count], [message] for a running task."""
    prog = t["prog"]
    frac = prog["frac"] if prog else None
    first = bar_segs(frac, bw, C_GREEN if frac and frac >= 1 else C_CYAN)
    more = []
    if prog and frac is None:
        first.append((f" {prog['done']:g} {prog['msg']}s so far", BOLD))
        more.append([("no total printed", DIM)])
    elif prog:
        first.append((f" {frac * 100:5.1f}%", BOLD))
        if prog["done"] is not None and prog["total"]:
            more.append([(f"{prog['done']:g}", BOLD), (f" of {prog['total']:g}", None)])
        if prog["msg"]:
            more.append([(prog["msg"], None)])
    else:
        first.append((" no progress reported", DIM))
    return first, more


def time_fields(t, now, with_start=True):
    frac = t["prog"]["frac"] if t["prog"] else None
    tf = [[(fmt_dur(t["elapsed"]), BOLD), (" elapsed", DIM)]]
    if with_start:
        tf.append([("started ", DIM), (fmt_clock(t["started"], now), None)])
    if t["eta_s"] is not None and frac is not None and frac < 1:
        tf.append([("eta ", DIM), (fmt_dur(t["eta_s"]), BOLD),
                   (f" (≈{fmt_clock(now + t['eta_s'], now)})", DIM)])
    if t["rate"]:
        val, unit = t["rate"]
        if unit == "items":
            r = f"{val * 3600:.1f}/h" if val * 60 < 1 else f"{val * 60:.1f}/min"
            tf.append([("rate ", DIM), (r, None)])
        elif val > 0:
            tf.append([("rate ", DIM), (f"{val * 60:.2f}%/min", None)])
    return tf


def task_title(t):
    return t["desc"] or short_cmd(t["command"]) or short_cmd(t.get("proc", "")) or t["key"]


def task_lines(t, inner, now, verbose, level):
    title = task_title(t)
    if not t["running"]:
        mark, color, info = done_task_fields(t, now)
        if level == "compact":
            return rows("", [[(f"{mark} ", color), (title, None)]] + info[1:], inner, lw=0)
        return wrap("", title, inner, lw=0, max_lines=2, lead=(mark, color)) + \
            rows("", info, inner, indent=2, lw=0)

    I = 2
    if level == "compact":
        out = wrap("", title, inner, lw=0, max_lines=1, code=BOLD, lead=("▶", C_CYAN))
        first, more = progress_fields(t, max(10, min(20, inner - I - LABEL_W - 26)))
        out += rows("progress", [first] + more, inner, indent=I)
        out += rows("time", time_fields(t, now, with_start=False), inner, indent=I)
        out += rows("system", [[("cpu ", DIM), (f"{t['cpu']:.0f}%", None)],
                               [("mem ", DIM), (fmt_mem(t["rss"]), None)]], inner, indent=I)
        if t["recent"]:
            out.append(Line((" " * I, None), ("output".ljust(LABEL_W), DIM), ("│ ", DIM),
                            (t["recent"][-1], None)))
        return out

    kind = "background" if t["bg"] else "foreground"
    out = wrap("", title, inner, lw=0, max_lines=2, code=BOLD, lead=("▶", C_CYAN))
    out += rows("task", [[(kind, None)]] + ([[("id ", DIM), (t["key"], None)]] if t["bg"] else []),
                inner, indent=I)
    first, more = progress_fields(t, max(12, min(30, inner - I - LABEL_W - 30)))
    out.append(Line((" " * I, None), ("progress".ljust(LABEL_W), DIM), *first))
    out += rows("", more, inner, indent=I)
    out += rows("time", time_fields(t, now), inner, indent=I)
    out += wrap("process", short_cmd(t["proc"]), inner, indent=I, max_lines=2)
    pf = [[("cpu ", DIM), (f"{t['cpu']:.0f}%", C_GREEN if t["cpu"] >= 50 else None)],
          [("mem ", DIM), (fmt_mem(t["rss"]), None)]]
    if t["nprocs"] > 1:
        pf.append([(f"{t['nprocs']} processes", DIM)])
    out += rows("", pf, inner, indent=I)
    if t["log"]:
        m = TASK_FILE_RE.search(t["log"])
        shown = f"Claude task capture {m.group(1)}.output" if m else short_path(t["log"])
        lf = [[(shown, None)], [(fmt_mem(t["log_size"]), DIM)]]
        if t["log_mtime"]:
            lf.append([("updated ", DIM), (fmt_ago(t["log_mtime"], now), None)])
        out += rows("log", lf, inner, indent=I)
    if stalled(t, now):
        out += wrap("", f"⚠ no new output for {fmt_dur(now - t['log_mtime'])} and the CPU "
                    "is idle: it may be stuck or waiting for input", inner, indent=I,
                    code=C_YELLOW, max_lines=2)
    if verbose and t["command"]:
        out += wrap("command", t["command"], inner, indent=I, max_lines=4, code=DIM)
    shown = t["recent"][-(5 if verbose else 2):]
    if shown:
        for i, r in enumerate(shown):
            out += wrap("output" if i == 0 else "", r, inner, indent=I, max_lines=2,
                        lead=("│", DIM))
    elif not t["prog"]:
        out += rows("output", [[("nothing yet (for Python, run with -u or flush=True)", DIM)]],
                    inner, indent=I)
    return out


def stalled(t, now):
    return bool(t.get("log_mtime")) and now - t["log_mtime"] > STALL_S and t["cpu"] < 2


def agent_lines(a, inner, now, verbose, level):
    kind = f"{a['type']} agent" + (", background" if a["bg"] else "")
    if a["status"] != "running":
        mark, color, word = end_state(a["status"])
        info = [[(kind + " " + word, DIM)]] + ended_fields(a, now)
        lead = (mark, color)
        if level == "compact":
            return rows("", [[(lead[0] + " ", lead[1]), (a["desc"] or "agent", None)]] + info[1:],
                        inner, lw=0)
        return wrap("", a["desc"] or "agent", inner, lw=0, max_lines=2, lead=lead) + \
            rows("", info, inner, indent=2, lw=0)
    I = 2
    out = wrap("", a["desc"] or "agent", inner, lw=0, max_lines=1 if level == "compact" else 2,
               code=BOLD, lead=("◇", C_MAGENTA))
    tf = [[(fmt_dur(now - a["started"]) if a["started"] else "?", BOLD), (" elapsed", DIM)]]
    act = []
    if a["calls"] is not None:
        act.append([("tool calls ", DIM), (str(a["calls"]), None)])
    if a["out_tokens"]:
        act.append([("output ", DIM), (fmt_tok(a["out_tokens"]), None), (" tok", DIM)])
    if level == "compact":
        out += rows("time", tf + act, inner, indent=I)
        if a["last_tool"]:
            name, detail, ts = a["last_tool"]
            out += wrap("now", detail, inner, indent=I, max_lines=1, lead=(name, BOLD))
        return out
    af = [[(kind, None)]]
    if a["model"]:
        af.append([("model ", DIM), (model_name(a["model"]), None)])
    out += rows("agent", af, inner, indent=I)
    if a["started"]:
        tf.append([("started ", DIM), (fmt_clock(a["started"], now), None)])
    out += rows("time", tf, inner, indent=I)
    if a["last_active"]:
        act.append([("last active ", DIM), (fmt_ago(a["last_active"], now), None)])
    out += rows("activity", act, inner, indent=I)
    if a["last_tool"]:
        name, detail, ts = a["last_tool"]
        out += wrap("now", detail + (f"  ({fmt_ago(ts, now)})" if ts else ""), inner,
                    indent=I, max_lines=2, lead=(name, BOLD))
    if a["prompt"]:
        out += wrap("prompt", a["prompt"], inner, indent=I, max_lines=4 if verbose else 2,
                    code=DIM)
    return out


def jobs_card(jobs, st, width, now, level):
    inner = width - 4
    body = []
    for i, j in enumerate(jobs):
        if i and level == "full":
            body.append(Line())
        color = {"working": C_GREEN, "blocked": C_YELLOW}.get(j["state"], "37")
        body += wrap("", j["detail"] or j["intent"], inner, lw=0,
                     max_lines=1 if level == "compact" else 2, code=BOLD,
                     lead=(f"◆ {j['state']}", color))
        meta = [[("job ", DIM), (j["id"], None)],
                [("updated ", DIM), (fmt_ago(j["updated"], now), None)]]
        if j["tokens"]:
            meta.append([("tokens ", DIM), (f"{j['tokens']:,}", None)])
        body += rows("", meta, inner, indent=2, lw=0)
        if level == "full" and j["intent"] and j["intent"] != j["detail"]:
            body += wrap("intent", j["intent"], inner, indent=2, max_lines=2, code=DIM)
        if j["needs"] and j["state"] == "blocked":
            body += wrap("needs you", j["needs"], inner, indent=2,
                         max_lines=1 if level == "compact" else 2, code=C_YELLOW)
    return card(Line(("Background jobs", BOLD)), Line((f"{len(jobs)}", DIM)), body,
                DIM, width, st)


# ----------------------------------------------------------------- mini view

MINI_STATUS = {"busy": ("working", C_GREEN), "idle": ("idle", C_YELLOW),
               "shell": ("cmd", C_CYAN), "unregistered": ("running", C_CYAN)}


def render_mini(data, st, width, now):
    """No boxes: each session on one line, then its tasks and agents."""
    lines = []
    for s in data["sessions"]:
        word, color = MINI_STATUS.get(s["status"], (s["status"], "37"))
        since = fmt_dur(now - s["status_since"]) if s["status_since"] else ""
        if lines:
            lines.append(Line())
        lines += rows("", [[("● ", color), (s["name"] or short_path(s["cwd"]) or "claude", BOLD)],
                           [(word, color), (f" {since}" if since else "", DIM)],
                           [("cpu ", DIM), (f"{s['cpu']:.0f}%", None)],
                           [(fmt_mem(s["rss"]), None)]], width, lw=0, cont=2)
        bw = max(8, min(20, width - 30))
        for t in s["tasks"]:
            title = task_title(t)
            if not t["running"]:
                mark, color, info = done_task_fields(t, now)
                ago = ("~" if t.get("approx") else "") + fmt_ago(t["ended"], now) \
                    if t["ended"] else ""
                lines.append(Line(("  " + mark + " ", color), (title, DIM),
                                  (f" · {ago}" if ago else "", DIM)))
                continue
            lines.append(Line(("  ▶ ", C_CYAN), (title, BOLD)))
            first, _ = progress_fields(t, bw)
            fields = [first, [(fmt_dur(t["elapsed"]), None)]]
            frac = t["prog"]["frac"] if t["prog"] else None
            if t["eta_s"] is not None and frac is not None and frac < 1:
                fields.append([("eta ", DIM), (fmt_dur(t["eta_s"]), None)])
            fields += [[("cpu ", DIM), (f"{t['cpu']:.0f}%", C_GREEN if t["cpu"] >= 50 else None)],
                       [(fmt_mem(t["rss"]), None)]]
            if stalled(t, now):
                fields.append([("⚠ stalled?", C_YELLOW)])
            lines += rows("", fields, width, indent=4, lw=0)
        for a in s["agents"]:
            if a["status"] != "running":
                mark, color, _ = end_state(a["status"])
                lines.append(Line((f"  {mark} ", color), (a["desc"] or "agent", DIM)))
                continue
            lines.append(Line(("  ◇ ", C_MAGENTA), (a["desc"] or "agent", BOLD)))
            fields = [[(a["type"], DIM)],
                      [(fmt_dur(now - a["started"]) if a["started"] else "?", None)]]
            if a["calls"] is not None:
                fields.append([(f"{a['calls']} calls", None)])
            if a["last_tool"]:
                fields.append([("now ", DIM), (a["last_tool"][0], None)])
            lines += rows("", fields, width, indent=4, lw=0)
    for j in data["jobs"]:
        if lines:
            lines.append(Line())
        color = {"working": C_GREEN, "blocked": C_YELLOW}.get(j["state"], "37")
        lines.append(Line((f"◆ {j['state']} ", color), (j["detail"] or j["intent"], None)))
    if not lines:
        lines.append(Line(("No Claude sessions are running on this machine.", DIM)))
    return [ln.render(width, st)[0] for ln in lines]


# ----------------------------------------------------------------- page

def render(data, st, cols, lines_avail, interval, live, verbose, view):
    """-> (header lines that stay put, body lines that scroll, chosen view)."""
    sessions, jobs, usage = data["sessions"], data["jobs"], data["usage"]
    now = time.time()
    level = view if view != "auto" else auto_view(cols, lines_avail, live)
    n_tasks = sum(1 for s in sessions for t in s["tasks"] if t["running"])
    n_agents = sum(1 for s in sessions for a in s["agents"] if a["status"] == "running")
    n_busy = sum(1 for s in sessions if s["status"] in ("busy", "shell"))
    view_txt = f"{level} (auto)" if view == "auto" else level

    if level == "mini":
        width = max(20, cols)
        head = Line(("claude-progress ", BOLD), (time.strftime("%H:%M"), None),
                    (f" · {len(sessions)} sess · {n_busy} working · {n_tasks} cmd · "
                     f"{n_agents} agent", DIM))
        header = [head.render(width, st)[0], st("─" * width, DIM)]
        return header, render_mini(data, st, width, now), level

    width = max(64, min(cols, MAX_WIDTH))
    n_bg = sum(1 for s in sessions for t in s["tasks"] if t["running"] and t["bg"])
    head = rows("", [[(" claude-progress ", "1;7")],
                     [(str(len(sessions)), BOLD), (" sessions", DIM)],
                     [(str(n_busy), C_GREEN if n_busy else BOLD), (" working", DIM)],
                     [(str(n_tasks), C_CYAN if n_tasks else BOLD), (f" commands ({n_bg} bg)", DIM)],
                     [(str(n_agents), C_MAGENTA if n_agents else BOLD), (" agents", DIM)],
                     [(time.strftime("%H:%M:%S"), None)]], width, lw=0)
    header = [h.render(width, st)[0] for h in head]
    if live:
        keys = rows("", [[("view ", DIM), (view_txt, None)],
                         [("c", BOLD), (" change view", DIM)], [("u", BOLD), (" usage", DIM)],
                         [("v", BOLD), (" verbose", DIM)], [("↑↓", BOLD), (" scroll", DIM)],
                         [("r", BOLD), (" refresh", DIM)], [("q", BOLD), (" quit", DIM)]],
                    width, lw=0)
        header += [k.render(width, st)[0] for k in keys]
    body = []
    if usage is not None:
        body += usage_card(usage, st, width, now, interval, live, level)
    if not sessions and not jobs:
        body.append(st("  No Claude sessions are running on this machine.", DIM))
    for s in sessions:
        body += session_card(s, st, width, now, verbose, level)
    if jobs:
        body += jobs_card(jobs, st, width, now, level)
    return header, body, level


# ================================================================= main

KEYS_DOWN = (b"j", b"\x1b[B", b"\x1bOB")
KEYS_UP = (b"k", b"\x1b[A", b"\x1bOA")
KEYS_PGDN = (b" ", b"\x1b[6~", b"f")
KEYS_PGUP = (b"\x1b[5~", b"b")


def split_keys(buf):
    """b"jj\x1b[A" -> [b"j", b"j", b"\x1b[A"]"""
    keys, i = [], 0
    while i < len(buf):
        if buf[i:i + 1] == b"\x1b" and i + 1 < len(buf) and buf[i + 1:i + 2] in (b"[", b"O"):
            j = i + 2
            while j < len(buf) and not (0x40 <= buf[j] <= 0x7e):
                j += 1
            keys.append(buf[i:j + 1])
            i = j + 1
        else:
            keys.append(buf[i:i + 1])
            i += 1
    return keys


class UnixTerminal:
    """Raw-ish keyboard input with select(); a pipe wakes the loop on resize."""

    def __init__(self):
        import termios
        self.termios = termios
        self.fd = sys.stdin.fileno() if sys.stdin.isatty() else None
        self.old = termios.tcgetattr(self.fd) if self.fd is not None else None
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_w, False)

    def __enter__(self):
        import tty
        signal.signal(signal.SIGWINCH, self._on_winch)
        if self.fd is not None:
            tty.setcbreak(self.fd)
        return self

    def _on_winch(self, *_):
        try:
            os.write(self.wake_w, b"w")
        except OSError:
            pass

    def wait(self, timeout):
        """-> (keys, resized) after at most timeout seconds."""
        import select
        watch = [self.wake_r] + ([self.fd] if self.fd is not None else [])
        try:
            ready, _, _ = select.select(watch, [], [], max(0.0, timeout))
        except InterruptedError:
            return [], False
        if self.wake_r in ready:
            os.read(self.wake_r, 64)
            return [], True
        if self.fd is not None and self.fd in ready:
            return split_keys(os.read(self.fd, 64)), False
        return [], False

    def __exit__(self, *_):
        if self.old is not None:
            self.termios.tcsetattr(self.fd, self.termios.TCSADRAIN, self.old)
        os.close(self.wake_r)
        os.close(self.wake_w)


# Windows console scan codes after a 0x00/0xE0 prefix -> the ANSI keys used above
WIN_KEYS = {"H": b"\x1b[A", "P": b"\x1b[B", "I": b"\x1b[5~", "Q": b"\x1b[6~",
            "G": b"\x1b[H", "O": b"\x1b[F"}


def win_keys(chars):
    """['\\xe0', 'H', 'q'] (from msvcrt.getwch) -> [b'\\x1b[A', b'q']"""
    keys, it = [], iter(chars)
    for ch in it:
        if ch in ("\x00", "\xe0"):
            code = WIN_KEYS.get(next(it, ""))
            if code:
                keys.append(code)
        else:
            keys.append(ch.encode("utf-8", "replace"))
    return keys


class WindowsTerminal:
    """Keyboard via msvcrt; Windows has no resize signal, so poll the size."""

    def __init__(self):
        import msvcrt
        self.msvcrt = msvcrt

    def __enter__(self):
        return self

    def wait(self, timeout):
        end = time.monotonic() + max(0.0, timeout)
        size = shutil.get_terminal_size()
        while True:
            if self.msvcrt.kbhit():
                chars = []
                while self.msvcrt.kbhit():
                    chars.append(self.msvcrt.getwch())
                return win_keys(chars), False
            if shutil.get_terminal_size() != size:
                return [], True
            left = end - time.monotonic()
            if left <= 0:
                return [], False
            time.sleep(min(0.05, left))

    def __exit__(self, *_):
        pass


def enable_windows_ansi():
    """Turn on ANSI escape handling in the Windows console (Windows 10 and
    later). Windows Terminal has it on already. False if the console refuses."""
    if not IS_WINDOWS:
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except (AttributeError, OSError):
        return False


def main():
    ap = argparse.ArgumentParser(description="Show Claude Code sessions, background "
                                 "tasks and agents on this machine. Uses no tokens.")
    ap.add_argument("-n", "--interval", type=float, default=20,
                    help="seconds between refreshes (default 20)")
    ap.add_argument("-1", "--once", action="store_true", help="print once and exit")
    ap.add_argument("-a", "--all", action="store_true",
                    help="also show finished tasks, agents and stale jobs")
    ap.add_argument("-V", "--view", choices=VIEWS, default="auto",
                    help="layout: auto (by window size, default), mini, compact or full")
    ap.add_argument("-c", "--compact", action="store_const", const="compact", dest="view",
                    help="same as --view compact")
    ap.add_argument("-m", "--mini", action="store_const", const="mini", dest="view",
                    help="same as --view mini")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="more output lines and the full command (full view)")
    ap.add_argument("-U", "--no-usage", action="store_true",
                    help="hide the Claude usage panel at the top")
    ap.add_argument("--no-color", action="store_true",
                    help="no colours (also when the NO_COLOR variable is set)")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args()
    if args.interval <= 0:
        ap.error("--interval must be more than 0")

    # Output to a pipe or file is UTF-8 everywhere. Otherwise Windows uses its old
    # ANSI code page there, which garbles '·' and loses the box drawing. A console
    # keeps its own encoding, and nothing it cannot show may crash the output.
    try:
        if sys.stdout.isatty():
            sys.stdout.reconfigure(errors="replace")
        else:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass
    tty_out = sys.stdout.isatty()
    ansi = tty_out and enable_windows_ansi()
    live = not args.once and ansi
    st = Style(ansi and not args.no_color and not os.environ.get("NO_COLOR"))
    mon = Monitor()

    if not live:
        data = mon.snapshot(args.all)
        if args.no_usage:
            data["usage"] = None
        size = shutil.get_terminal_size((MAX_WIDTH, 40))
        header, body, _ = render(data, st, size.columns, size.lines, args.interval, False,
                                 args.verbose, args.view)
        print("\n".join(header + [""] + body))
        return

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    verbose, show_usage, view = args.verbose, not args.no_usage, args.view
    scroll = 0
    term = WindowsTerminal() if IS_WINDOWS else UnixTerminal()
    try:
        with term:
            sys.stdout.write("\x1b[?1049h\x1b[?25l")  # alternate screen, hide cursor
            data, good, error = None, None, None
            while True:
                if data is None:
                    deadline = time.monotonic() + args.interval
                    try:
                        data = good = mon.snapshot(args.all)
                        error = None
                    except Exception as e:  # never let one bad refresh kill the monitor
                        error = log_error(e)
                        data = good or {"sessions": [], "jobs": [], "usage": None}
                size = shutil.get_terminal_size((MAX_WIDTH, 40))
                shown = dict(data, usage=data["usage"] if show_usage else None)
                try:
                    header, body, level = render(shown, st, size.columns, size.lines,
                                                 args.interval, True, verbose, view)
                except Exception as e:
                    error = log_error(e)
                    header, body, level = [], [], "mini"
                if error:
                    header = [st(f"⚠ refresh failed ({error}); retrying every "
                                 f"{args.interval:g}s · details: {ERROR_LOG}"[: size.columns],
                                 C_YELLOW)] + header
                if level != "mini":
                    header = header + [""]
                room = max(1, size.lines - len(header))
                if len(body) > room:  # scroll; last line is a footer
                    room = max(1, room - 1)
                    scroll = max(0, min(scroll, len(body) - room))
                    view_lines = body[scroll:scroll + room]
                    below = len(body) - scroll - room
                    tip = f" ↑ {scroll} above" if scroll else ""
                    tip += f" ↓ {below} below" if below else ""
                    footer = st(f"{tip} · ↑↓/j k scroll, space page"[: size.columns], DIM)
                    screen = header + view_lines + [footer]
                else:
                    scroll = 0
                    screen = header + body
                sys.stdout.write("\x1b[H\x1b[2J" + "\n".join(screen))
                sys.stdout.flush()
                page = max(1, room - 2)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        data = None
                        break
                    keys, resized = term.wait(left)
                    if resized:  # redraw cached data at the new size
                        break
                    act = None
                    for key in keys:
                        if key in (b"q", b"Q", b"\x03"):
                            return
                        if key in (b"r", b"R"):
                            act = "refresh"
                        elif key in (b"v", b"V"):
                            verbose = not verbose
                        elif key in (b"u", b"U"):
                            show_usage = not show_usage
                        elif key in (b"c", b"C"):
                            view = VIEWS[(VIEWS.index(view) + 1) % len(VIEWS)]
                            scroll = 0
                        elif key in KEYS_DOWN:
                            scroll += 1
                        elif key in KEYS_UP:
                            scroll = max(0, scroll - 1)
                        elif key in KEYS_PGDN:
                            scroll += page
                        elif key in KEYS_PGUP:
                            scroll = max(0, scroll - page)
                        elif key in (b"g", b"\x1b[H", b"\x1bOH"):
                            scroll = 0
                        elif key in (b"G", b"\x1b[F", b"\x1bOF"):
                            scroll = 10 ** 9
                        else:
                            continue
                        act = act or "redraw"
                    if act == "refresh":
                        data = None
                    if act:
                        break
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()


if __name__ == "__main__":
    main()

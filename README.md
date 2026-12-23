# claude-progress

A terminal monitor for [Claude Code](https://claude.com/claude-code). It shows
every Claude Code session running on your computer, with its background commands
and agents, progress bars, time elapsed, estimated finish times, CPU and memory,
and your plan's usage limits.

It costs no tokens and makes no network calls. Everything it shows comes from
files Claude Code already keeps on your computer and from the process table.

Runs on Linux, macOS and Windows, with Python 3.10 or newer.

## Install

With [pipx](https://pipx.pypa.io/), which keeps it in its own environment, from
a copy of this repository:

```sh
pipx install ./claude-progress
```

`pip install ./claude-progress` works too. The only dependency is
[psutil](https://github.com/giampaolo/psutil). With psutil already installed you
can also run the single file directly: `python claude_progress.py`.

## Use

```sh
claude-progress          # live view, refreshes every 20 seconds
claude-progress --once   # print once and exit
```

Leave it running in a spare terminal or a corner of the screen. The layout
follows the window size:

| View | When | Shows |
|---|---|---|
| mini | narrower than 70 columns or shorter than 30 rows | one line per session, task and agent |
| compact | narrower than 90 columns or shorter than 45 rows | boxed cards with the main rows |
| full | anything larger | everything, including token and cache details |

### Keys

| Key | Action |
|---|---|
| `c` | change view (auto, mini, compact, full) |
| `u` | show or hide the usage panel |
| `v` | verbose: more output lines and the full command |
| `↑` `↓` `j` `k` | scroll a line |
| `space` `PgUp` `PgDn` | scroll a page |
| `g` `G` `Home` `End` | jump to the top or bottom |
| `r` | refresh now |
| `q` | quit |

### Options

| Option | Effect |
|---|---|
| `-n`, `--interval SECONDS` | time between refreshes (default 20) |
| `-1`, `--once` | print once and exit |
| `-a`, `--all` | also show finished tasks, agents and old jobs |
| `-V`, `--view auto\|mini\|compact\|full` | fix the layout |
| `-m`, `--mini` / `-c`, `--compact` | shorthands for `--view` |
| `-v`, `--verbose` | more output lines and the full command |
| `-U`, `--no-usage` | hide the usage panel |
| `--no-color` | no colours (the `NO_COLOR` variable does the same) |
| `--version` | print the version |

If you keep Claude's files somewhere other than `~/.claude`, set
`CLAUDE_CONFIG_DIR` as you do for Claude Code.

## Progress bars for your own scripts

claude-progress reads the last few kilobytes of each background command's
output. It recognises, newest line first:

1. `PROGRESS 12/40 any message` lines (the most reliable)
2. [tqdm](https://github.com/tqdm/tqdm) bars, including their ETA
3. counters such as `epoch 3/10`, `step 120 of 500` or `trial 7/20`
4. `[3/10]`
5. a plain percentage such as `45%`

A counter with no total, such as `trial 64`, gives a rate but no bar.

Print progress every few seconds or every few percent, not on every iteration,
and flush it so it reaches the file straight away (`python -u` or
`print(..., flush=True)`).

To have Claude write scripts like this, you can add something like the
following to your `CLAUDE.md`:

```markdown
For commands expected to take over ~2 minutes, run them in the background with a
clear description, and have them print `PROGRESS <done>/<total> <short msg>`
about every 10 seconds, flushed.
```

## The usage panel

Plan limits (the 5-hour and weekly windows), context use and cost come from
Claude Code's status line. claude-progress reads a copy of the status-line data
that a small hook saves to `~/.claude/progress/statusline/<session id>.json`
each time a session redraws its status line.

If you already have a status-line script, add these lines near the top, after
it reads its input into `$input` (bash):

```bash
SESSION_ID=$(echo "$input" | jq -r '.session_id // ""')
if [ -n "$SESSION_ID" ]; then
    SNAP_DIR="$HOME/.claude/progress/statusline"
    mkdir -p "$SNAP_DIR"
    printf '%s' "$input" > "$SNAP_DIR/.$SESSION_ID.tmp" &&
        mv -f "$SNAP_DIR/.$SESSION_ID.tmp" "$SNAP_DIR/$SESSION_ID.json"
fi
```

Without the hook everything else still works, and the panel still shows your
token use from the session transcripts. Claude only reports plan limits on Pro
and Max plans.

## How it works

- **Sessions** come from `~/.claude/sessions/*.json`. A session counts as live
  only if its process is still running and has not been replaced by another
  process with the same id.
- **Tasks and agents** come from each session's transcript in
  `~/.claude/projects/`, read a little at a time as it grows. A background
  command's process is found by the `tasks/<id>.output` file it writes to.
- **Finished work** stays on screen for 10 minutes. A task stopped with
  Claude's TaskStop tool shows as *stopped*. If a task ends with no record at all
  (a crash, a kill from outside Claude, a session restart), it shows as
  *ended* and its times carry a `~`: they are estimated from when its process
  was last seen and when it last wrote output.
- A task that prints nothing for 10 minutes while using no CPU gets a warning
  that it may be stuck or waiting for input.

claude-progress reads files that Claude Code writes for its own use. Their
format is not documented and can change between Claude Code versions. If a
refresh fails, the monitor keeps running, shows a warning, and writes the
details to `~/.claude/progress/error.log`.

### Platform notes

- **Linux** has the most detail: any log file a background command writes to,
  not only Claude's own capture of it.
- **macOS** works the same way through psutil. For processes owned by other
  users, CPU and memory may read as zero.
- **Windows** cannot tell which open file is a process's standard output, so
  only Claude's own task capture files are read for progress. Use Windows
  Terminal or Windows 10 or later for colours and box drawing. Keys work the
  same. The status-line hook above is a bash script, so on Windows it needs
  Git Bash, which Claude Code on Windows normally uses, or an equivalent in your own status-line
  command.

## Development

```sh
python -m pip install psutil
python -m unittest discover -s tests -v
python claude_progress.py --once
```

The tests build fake transcripts in a temporary folder and never touch your
real `~/.claude`. Some start a short-lived child process to check that a
running task is found on each platform's code path.

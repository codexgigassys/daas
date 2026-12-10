#!/usr/bin/env python3
"""
Watch /root/syslog/stacktraces.log for new python stacktraces and make sure each
distinct crash has a Jira issue in the DAAS project.

Meant to run from cron every 5 minutes:

    */5 * * * * /usr/bin/python3 /root/daas/utils/stacktrace_watcher.py >> /var/log/stacktrace_watcher.log 2>&1

How it works:
  1. Reads only the bytes appended to the log since the last run (offset kept in a
     state file; detects rotation/truncation).
  2. Splits the new text into crashes and computes a signature for each one
     (exception type + code frames, no timestamps/pids/messages).
  3. For each signature not seen before, runs `claude -p` which searches Jira for an
     existing issue and creates one only if there is none. It never fixes anything.

The first run only records the current end of the file (no tickets for history);
use --from-start to process the whole file instead.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

STACKTRACES_LOG = os.environ.get("STACKTRACES_LOG", "/root/syslog/stacktraces.log")
MESSAGES_LOG = os.environ.get("MESSAGES_LOG", "/root/syslog/messages")
STATE_DIR = os.environ.get(
    "STACKTRACE_WATCHER_STATE_DIR", "/var/lib/daas-stacktrace-watcher"
)
ENVRC = os.environ.get("STACKTRACE_WATCHER_ENVRC", "/root/daas/.envrc")
REPO_DIR = os.environ.get("DAAS_REPO_DIR", "/root/daas")
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "/root/.local/bin/claude")
CLAUDE_TIMEOUT = 15 * 60
MAX_CRASHES_PER_RUN = int(os.environ.get("MAX_CRASHES_PER_RUN", 5))
MAX_SAMPLE_LINES = 120

# "2026-11-27T19:43:47+00:00 172.18.0.1 apk-worker[1127]: <message>"
LINE_RE = re.compile(
    r"^(?P<ts>\S+) (?P<host>\S+) (?P<proc>[^\s:]+?)(?:\[(?P<pid>\d+)\])?: ?(?P<msg>.*)$"
)
FRAME_RE = re.compile(r'^\s*File "(?P<file>[^"]+)", line \d+, in (?P<func>\S+)')
EXCEPTION_RE = re.compile(r"^(?P<exc>[A-Za-z_][\w.]*)(?::\s|$)")
RAISE_RE = re.compile(r"^\s*raise (?P<exc>[A-Za-z_][\w.]*)")
SIGNATURE_FRAMES = 4
TRACEBACK_MAX_SECONDS = 30
LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "WARN", "ERROR", "CRITICAL", "Traceback"}

JIRA_CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jira_cli.py")
ALLOWED_TOOLS = [
    "Read",
    "Grep",
    "Glob",
    "Bash(grep:*)",
    "Bash(head:*)",
    "Bash(tail:*)",
    "Bash(wc:*)",
    f"Bash(python3 {JIRA_CLI}:*)",
]
DISALLOWED_TOOLS = ["Edit", "Write", "NotebookEdit"]


def log(msg):
    print(
        f'{datetime.now(timezone.utc).isoformat(timespec="seconds")} {msg}', flush=True
    )


def load_envrc(path):
    """cron does not load direnv, so read `export KEY=VALUE` lines ourselves."""
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            m = re.match(r"^\s*(?:export\s+)?([A-Za-z_]\w*)=(.*)$", line.strip())
            if m:
                value = m.group(2).strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                os.environ.setdefault(m.group(1), value)


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def read_new_text(state, from_start):
    st = os.stat(STACKTRACES_LOG)
    offset = 0
    if state and not from_start:
        offset = state.get("offset", 0)
        if state.get("inode") != st.st_ino or st.st_size < offset:
            log("stacktraces log was rotated/truncated, reading it from the start")
            offset = 0
    with open(STACKTRACES_LOG, "rb") as f:
        f.seek(offset)
        data = f.read()
    # Only consume complete lines; a partially written line is read next run.
    end = data.rfind(b"\n") + 1
    return data[:end].decode("utf-8", errors="replace"), offset + end, st.st_ino


def extract_crashes(text):
    """
    Return {signature: crash} for the crashes in `text`.

    stacktraces.log is `grep -C 2 'File "'` of syslog, so:
      - it contains unrelated lines from other processes, and lines of different
        processes can interleave -> lines are grouped by process[pid];
      - python >= 3.11 tracebacks (with ~~~^^^ markers / multiline statements) get
        split across several `--` blocks and the final exception line is often
        missing -> `--` is ignored, a traceback starts at "Traceback (most recent
        call last):" and ends at its exception line, the next Traceback, or after a
        time gap. If the exception line is missing, the `raise X(` of the innermost
        frame is used as a hint.
    """
    tracebacks = []
    current = {}  # (proc, pid) -> traceback being built
    last_line = (
        {}
    )  # (proc, pid) -> last non-traceback line (usually the ERROR log line)

    def close(key):
        tb = current.pop(key, None)
        if tb and tb["frames"]:
            tracebacks.append(tb)

    for raw in text.splitlines():
        m = LINE_RE.match(raw)
        if not m:
            continue
        key, msg = (m["proc"], m["pid"]), m["msg"]
        tb = current.get(key)
        if tb and _seconds_between(tb["start"], m["ts"]) > TRACEBACK_MAX_SECONDS:
            close(key)
            tb = None

        if msg.startswith("Traceback (most recent call last)"):
            close(key)
            sample = [last_line[key]] if key in last_line else []
            current[key] = {
                "proc": m["proc"],
                "start": m["ts"],
                "end": m["ts"],
                "frames": [],
                "exc": None,
                "raise_hint": None,
                "after_frame": False,
                "sample": sample + [raw],
            }
            continue
        if tb is None:
            last_line[key] = raw
            continue

        tb["sample"].append(raw)
        tb["end"] = m["ts"]
        frame = FRAME_RE.match(msg)
        if frame:
            f = f'{frame["file"]}:{frame["func"]}'
            if not tb["frames"] or tb["frames"][-1] != f:  # collapse recursion
                tb["frames"].append(f)
            tb["after_frame"] = True
            continue
        if msg.startswith((" ", "\t")):
            if tb["after_frame"]:  # first code line of the frame
                r = RAISE_RE.match(msg)
                tb["raise_hint"] = r["exc"] if r else None
                tb["after_frame"] = False
            continue
        e = EXCEPTION_RE.match(msg)
        if e and e["exc"] not in LOG_LEVELS and tb["frames"]:
            tb["exc"] = e["exc"]
            close(key)
    for key in list(current):
        close(key)

    crashes = {}
    for tb in tracebacks:
        exc = tb["exc"] or tb["raise_hint"] or "UnknownException"
        # Innermost frames identify the crash; the outer ones differ between the
        # app's own log and rq's re-logging of the same exception.
        signature_src = exc + "\n" + "\n".join(tb["frames"][-SIGNATURE_FRAMES:])
        sig = hashlib.sha1(signature_src.encode()).hexdigest()[:12]
        crash = crashes.setdefault(
            sig,
            {
                "signature": sig,
                "process": tb["proc"],
                "exception": (
                    exc
                    if tb["exc"]
                    else f"{exc} (exception line not in stacktraces.log)"
                ),
                "frames": tb["frames"],
                "first_seen": tb["start"],
                "occurrences": 0,
                "sample": tb["sample"][:MAX_SAMPLE_LINES],
            },
        )
        crash["occurrences"] += 1
        crash["last_seen"] = tb["end"]
    return crashes


def _seconds_between(ts1, ts2):
    try:
        return abs(
            (datetime.fromisoformat(ts2) - datetime.fromisoformat(ts1)).total_seconds()
        )
    except ValueError:
        return 0


def build_prompt(crash):
    sample = "\n".join(crash["sample"])
    return f"""You are a crash triage bot running unattended on the DAAS production server.
A new python stacktrace appeared in the logs. Your ONLY job is to make sure there is a
Jira issue for this crash in project DAAS. Do NOT try to fix the bug, do NOT edit any
file, do NOT run anything other than read-only commands. Another agent (not in
production) will do the fixing.

## About the logs
- {STACKTRACES_LOG} is just `grep -C 2 'File "'` of the whole {MESSAGES_LOG} (syslog of
  all the containers). So it only has the stacktrace lines plus 2 lines of context, and
  can contain unrelated lines from other processes.
- If you need more context about the crash (what the process was doing before, the job
  id, the sample being processed, etc.), look at {MESSAGES_LOG}. WARNING: it is huge
  (~15 GB). Never read it whole or with the Read tool; use targeted greps with fixed
  strings and limits, e.g.
  `grep -n -F -m 50 '{crash['first_seen']} ' {MESSAGES_LOG}` or
  `grep -F '{crash['first_seen'][:16]}' {MESSAGES_LOG} | grep -F '{crash['process']}' | head -100`.
- The DAAS source code is in {REPO_DIR} (read-only for you) if you want to point at the
  relevant code in the ticket.

## The crash
- Signature id (computed by the watcher script): {crash['signature']}
- Process: {crash['process']}
- Exception type: {crash['exception']}
- Seen {crash['occurrences']} time(s) in this batch, between {crash['first_seen']} and {crash['last_seen']}
- Frames (file:function, outermost first):
{chr(10).join('    ' + f for f in crash['frames'])}

Sample from {STACKTRACES_LOG}:
```
{sample}
```

## Jira access
Use ONLY this helper (it already has the credentials; do not use curl or env vars):
- `python3 {JIRA_CLI} search '<JQL>' [max_results]` -> key | type | status | summary + description excerpt
- `python3 {JIRA_CLI} get DAAS-123` -> full issue
- `python3 {JIRA_CLI} create '<summary>' <<'EOF'` + description + `EOF` -> creates a `bug`
  in DAAS (label stacktrace-watcher) and prints its key. Description uses Jira wiki markup.

## Steps
1. Search DAAS for an existing issue about this same crash, in ANY status (open, done,
   canceled, ...). First search for the signature id (`text ~ "{crash['signature']}"`),
   then search by exception message, exception type and the function/file names, and
   read the candidates. It is the same crash if it is the same exception raised from the
   same code path, even if the message details (file names, ids, numbers) differ.
2. If an issue already exists: do nothing else (no comments, no edits).
3. If none exists: create ONE issue of type `bug` with:
   - summary: short, specific, e.g. "<ExceptionType> in <function> (<file>): <short message>"
   - description: the stacktrace (in a {{noformat}} block), process name, first/last seen,
     number of occurrences, any relevant context you found in {MESSAGES_LOG}, and a line
     `stacktrace-signature: {crash['signature']}` at the end. Do not propose a fix beyond a
     one-line hint of where the problem probably is.
4. Finish your answer with exactly one last line, in one of these forms:
   RESULT: EXISTING DAAS-123
   RESULT: CREATED DAAS-123
   RESULT: ERROR <short reason>
"""


def run_claude(crash, dry_run):
    cmd = [
        CLAUDE_BIN,
        "-p",
        build_prompt(crash),
        "--allowedTools",
        *ALLOWED_TOOLS,
        "--disallowedTools",
        *DISALLOWED_TOOLS,
    ]
    if dry_run:
        log(
            f'[dry-run] would run claude for {crash["signature"]} '
            f'({crash["exception"]} in {crash["frames"][-1]}, x{crash["occurrences"]})'
        )
        return None
    try:
        proc = subprocess.run(
            cmd,
            cwd=REPO_DIR,
            capture_output=True,
            text=True,
            timeout=CLAUDE_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        log(f'claude timed out for {crash["signature"]}')
        return None
    output = proc.stdout.strip()
    m = re.search(r"^RESULT: (EXISTING|CREATED) ([A-Z]+-\d+)\s*$", output, flags=re.M)
    if proc.returncode != 0 or not m:
        log(
            f'claude failed for {crash["signature"]} (exit {proc.returncode}): '
            f"{output[-1000:]} {proc.stderr.strip()[-1000:]}"
        )
        return None
    log(
        f'{crash["signature"]}: {m.group(1)} {m.group(2)} '
        f'({crash["exception"]} in {crash["frames"][-1]})'
    )
    return {
        "result": m.group(1),
        "issue": m.group(2),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--from-start",
        action="store_true",
        help="process the whole log, not only new lines",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="parse and report, do not call claude or save state",
    )
    args = parser.parse_args()

    os.makedirs(STATE_DIR, exist_ok=True)
    state_path = os.path.join(STATE_DIR, "state.json")

    lock = open(os.path.join(STATE_DIR, "lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another run is still in progress, exiting")
        return 0

    state = load_state(state_path)
    if state is None and not args.from_start:
        st = os.stat(STACKTRACES_LOG)
        log(
            f"first run: starting to watch from byte {st.st_size} (use --from-start to process history)"
        )
        if not args.dry_run:
            save_state(
                state_path, {"offset": st.st_size, "inode": st.st_ino, "handled": {}}
            )
        return 0
    state = state or {"handled": {}}

    text, new_offset, inode = read_new_text(state, args.from_start)
    if not text:
        return 0

    crashes = extract_crashes(text)
    pending = [c for sig, c in crashes.items() if sig not in state["handled"]]
    log(
        f"{len(text.splitlines())} new lines, {len(crashes)} distinct crashes, {len(pending)} not seen before"
    )

    all_ok = True
    for crash in pending[:MAX_CRASHES_PER_RUN]:
        result = run_claude(crash, args.dry_run)
        if result:
            state["handled"][crash["signature"]] = result
            save_state(state_path, state)
        else:
            all_ok = False

    if len(pending) > MAX_CRASHES_PER_RUN:
        log(f"{len(pending) - MAX_CRASHES_PER_RUN} crashes left for the next run")
        all_ok = False

    # Advance only when every crash is handled, so failures are retried next run
    # (already handled signatures are skipped, so retrying is cheap).
    if all_ok and not args.dry_run:
        state["offset"], state["inode"] = new_offset, inode
        save_state(state_path, state)
    return 0


if __name__ == "__main__":
    load_envrc(ENVRC)
    sys.exit(main())

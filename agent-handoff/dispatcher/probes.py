"""Log, git and process probes (no LLM), ported from heartbeat_agent7.py.

Probes never raise: a missing file or command gives an empty answer, so a broken
probe cannot stop the heartbeat that keeps a task's lease alive.
"""
import os
import re
import subprocess
import time
from datetime import datetime

LOG_SCAN_BYTES = 1024 * 1024  # how far back to look for a model call


def run(args, timeout=10):
    """stdout of a command, stripped; '' if it cannot run or times out."""
    try:
        return subprocess.run(args, capture_output=True, text=True, errors="replace",
                              timeout=timeout).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def tail_lines(path, count, start=0, max_bytes=LOG_SCAN_BYTES):
    """Last `count` lines of a file, ignoring everything before offset `start`."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(start, size - max_bytes, 0))
            data = f.read()
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()[-count:]


def file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def log_time(line):
    """Epoch seconds of a hermes agent.log line (local time), or None."""
    try:
        return datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


def last_model_call_age_s(log_path, now=None):
    """Seconds since the last model call in hermes' agent.log, or None."""
    for line in reversed(tail_lines(log_path, 4000)):
        if re.search(r"API call #\d+", line):
            at = log_time(line)
            if at is not None:
                return max(0, int((time.time() if now is None else now) - at))
    return None


def process_running(pattern):
    return bool(run(["pgrep", "-f", pattern]))


def gradle_running():
    return process_running("GradleWrapperMain")


def emulator_up():
    return process_running("qemu-system")


def git_status(workdir):
    """(branch, number of changed files), or (None, None) outside a git repo."""
    if not workdir or not run(["git", "-C", workdir, "rev-parse", "--git-dir"]):
        return None, None
    # --no-optional-locks: don't take index.lock while the worker uses the repo.
    git = ["git", "--no-optional-locks", "-C", workdir]
    branch = run(git + ["branch", "--show-current"])
    return branch, len(run(git + ["status", "--porcelain"]).splitlines())


def process_tree(root):
    """Live pids in session `root`, plus `root` and all their descendants.

    The session catches orphans and commands such as `timeout`, which move to a
    process group of their own; parent links catch children that call setsid.
    """
    procs = {}  # pid -> (parent pid, session id)
    try:
        names = os.listdir("/proc")
    except OSError:
        return set()
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                stat = f.read()
        except OSError:
            continue
        # Fields after the "(command)": state ppid pgrp session ...
        fields = stat[stat.rindex(b")") + 2:].split()
        if fields[0] not in (b"Z", b"X"):
            procs[int(name)] = (int(fields[1]), int(fields[3]))
    tree = {pid for pid, (_, sid) in procs.items() if pid == root or sid == root}
    while True:
        more = {pid for pid, (ppid, _) in procs.items() if ppid in tree} - tree
        if not more:
            return tree - {os.getpid()}
        tree |= more

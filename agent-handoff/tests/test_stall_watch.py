"""Tests for agent-handoff/watch/stall_watch.py: which tasks count as stalled, and repeats."""

import json
import os
import subprocess
import sys
from pathlib import Path

from conftest import SCHEMA

WATCH = str(Path(__file__).resolve().parent.parent / "watch" / "stall_watch.py")


def run(tmp_path, dry=False):
    env = os.environ.copy()
    env.update(AGENT_TASK_SCHEMA=SCHEMA, STALL_WATCH_STATE=str(tmp_path / "state.json"),
               STALL_WATCH_CHAT_TABLE=f'"{SCHEMA}".chat_messages', STALL_WATCH_TO="test_receiver")
    if dry:
        env["STALL_WATCH_DRY_RUN"] = "1"
    return subprocess.run([sys.executable, WATCH], env=env, capture_output=True, text=True, timeout=60, check=True).stdout


def task(db, assignee, status="queued", hours=0, **cols):
    row = db.execute(
        "INSERT INTO agent_tasks (created_by, assignee, title, brief, status, created_at, updated_at)"
        " VALUES ('t', %s, %s, 'b', %s, now() - make_interval(hours => %s), now()) RETURNING id",
        (assignee, f"{assignee} {status} {hours}h", status, hours)).fetchone()
    for k, v in cols.items():
        db.execute(f"UPDATE agent_tasks SET {k} = %s WHERE id = %s", (v, row["id"]))
    return row["id"]


def event(db, tid, kind, hours):
    db.execute("INSERT INTO agent_task_events (task_id, actor, kind, at) VALUES (%s, 't', %s, now() - make_interval(hours => %s))",
               (tid, kind, hours))


def ids(out):
    return {int(w[1:]) for line in out.splitlines() if line.startswith("- #") for w in line.split()[:2] if w.startswith("#")}


def test_stalled_cases(db, tmp_path):
    db.execute("CREATE TABLE IF NOT EXISTS chat_messages (identifier bigserial primary key, sender text, receiver text, message text, read_status boolean)")
    db.execute("TRUNCATE chat_messages")  # test_inbox shares the schema and may leave rows
    # running 5 h with a fresh heartbeat: stalled; running 1 h: fine; running 1 h, heartbeat 40 min old: stalled
    long_run = task(db, "agent7", "running", 5, heartbeat_at="now()")
    event(db, long_run, "claimed", 5)
    short_run = task(db, "agent007", "running", 1)
    db.execute("UPDATE agent_tasks SET heartbeat_at = now() WHERE id = %s", (short_run,))
    event(db, short_run, "claimed", 1)
    dead_hb = task(db, "agent9", "running", 1)
    db.execute("UPDATE agent_tasks SET heartbeat_at = now() - interval '40 minutes' WHERE id = %s", (dead_hb,))
    event(db, dead_hb, "claimed", 1)
    # queued 4 h for idle agent8: stalled; queued 4 h for agent007 that is busy: fine
    idle_q = task(db, "agent8", "queued", 4)
    event(db, idle_q, "created", 4)
    busy_q = task(db, "agent007", "queued", 4)
    event(db, busy_q, "created", 4)
    # agent07-main: started 4 h ago with nothing since: stalled; never started: backlog, fine; jacob: fine
    started = task(db, "agent07-main", "queued", 6)
    db.execute("UPDATE agent_tasks SET started_at = now() - interval '4 hours' WHERE id = %s", (started,))
    event(db, started, "started", 4)
    backlog = task(db, "agent07-main", "queued", 30)
    event(db, backlog, "created", 30)
    human = task(db, "jacob", "queued", 30)
    event(db, human, "created", 30)
    # on hold for deps that all finished 4 h ago: stalled; dep still open: fine
    dep_done = task(db, "agent7", "done", 5)
    db.execute("UPDATE agent_tasks SET updated_at = now() - interval '4 hours' WHERE id = %s", (dep_done,))
    dep_open = task(db, "agent7", "queued", 0)
    stuck_hold = task(db, "agent7", "hold", 5, hold_reason="deps")
    ok_hold = task(db, "agent7", "hold", 5, hold_reason="deps")
    db.execute("INSERT INTO agent_task_deps VALUES (%s, %s), (%s, %s)", (stuck_hold, dep_done, ok_hold, dep_open))

    out = run(tmp_path, dry=True)
    assert ids(out) == {long_run, dead_hb, idle_q, started, stuck_hold}, out

    # A real run sends one message and remembers the tasks; the next run stays silent.
    first = run(tmp_path)
    assert first.startswith("sent message"), first
    msgs = db.execute("SELECT receiver, message FROM chat_messages").fetchall()
    assert len(msgs) == 1 and msgs[0]["receiver"] == "test_receiver"
    assert run(tmp_path) == ""
    assert db.execute("SELECT count(*) AS n FROM chat_messages").fetchone()["n"] == 1
    # A task that recovers is forgotten, so a later stall is reported again.
    db.execute("UPDATE agent_tasks SET status = 'done' WHERE id = %s", (idle_q,))
    run(tmp_path)
    assert str(idle_q) not in json.load(open(tmp_path / "state.json"))


def test_stall_watch_ignores_comment_events(db, tmp_path):
    """A task with only comment events (and an older real event) is still stalled."""
    db.execute("CREATE TABLE IF NOT EXISTS chat_messages (identifier bigserial primary key, sender text, receiver text, message text, read_status boolean)")
    db.execute("TRUNCATE chat_messages")
    # Task running for 5 h, claimed 5 h ago, then only comments since
    tid = task(db, "agent7", "running", 5, heartbeat_at="now()")
    event(db, tid, "claimed", 5)
    # Recent comment events (should be ignored for stall detection)
    event(db, tid, "commented", 1)
    event(db, tid, "comment_edited", 1)
    out = run(tmp_path, dry=True)
    assert tid in ids(out), out

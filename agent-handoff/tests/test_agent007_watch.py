"""Tests for agent-handoff/watch/agent007_watch.py: when agent7 asks agent07 to power agent007 off."""

import os
import subprocess
import sys
from pathlib import Path

from conftest import SCHEMA
from test_inbox import TABLE as INBOX_TABLE

WATCH = str(Path(__file__).resolve().parent.parent / "watch" / "agent007_watch.py")


def run(tmp_path, up="1"):
    env = os.environ.copy()
    env.update(AGENT_TASK_SCHEMA=SCHEMA, AGENT007_WATCH_STATE=str(tmp_path / "state.json"),
               AGENT007_WATCH_CHAT_TABLE=f'"{SCHEMA}".chat_messages', AGENT007_WATCH_TO="test_receiver",
               AGENT007_WATCH_UP=up)
    return subprocess.run([sys.executable, WATCH], env=env, capture_output=True, text=True, timeout=60,
                          check=True).stdout


def task(db, status, event_min):
    tid = db.execute("INSERT INTO agent_tasks (created_by, assignee, title, brief, status)"
                     " VALUES ('t', 'agent007', 'x', 'b', %s) RETURNING id", (status,)).fetchone()["id"]
    db.execute("INSERT INTO agent_task_events (task_id, actor, kind, at)"
               " VALUES (%s, 't', 'done', now() - make_interval(mins => %s))", (tid, event_min))
    return tid


def messages(db):
    return db.execute("SELECT receiver, message FROM chat_messages ORDER BY identifier").fetchall()


def setup(db):
    db.execute(INBOX_TABLE)  # same shape as test_inbox, which shares the schema
    db.execute("TRUNCATE chat_messages")


def test_idle_sends_once(db, tmp_path):
    setup(db)
    task(db, "done", 90)
    assert run(tmp_path).startswith("sent message")
    msgs = messages(db)
    assert len(msgs) == 1 and msgs[0]["receiver"] == "test_receiver"
    assert "90 min ago" in msgs[0]["message"] and "poweroff" in msgs[0]["message"]
    assert run(tmp_path) == ""  # within REPEAT_HOURS: silent
    assert len(messages(db)) == 1


def test_busy_or_recent_or_down_is_silent(db, tmp_path):
    setup(db)
    task(db, "done", 30)  # recent activity
    assert run(tmp_path) == ""
    db.execute("TRUNCATE agent_task_events, agent_tasks CASCADE")
    task(db, "queued", 300)  # queued work
    assert run(tmp_path) == ""
    db.execute("TRUNCATE agent_task_events, agent_tasks CASCADE")
    task(db, "done", 300)
    assert run(tmp_path, up="0") == ""  # powered off
    assert messages(db) == []


def test_state_resets_after_power_off(db, tmp_path):
    setup(db)
    task(db, "done", 300)
    assert run(tmp_path).startswith("sent")
    run(tmp_path, up="0")
    assert run(tmp_path).startswith("sent")
    assert len(messages(db)) == 2

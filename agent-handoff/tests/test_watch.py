"""Tests for agent-handoff/watch/agent_task_watch.py (T5).

Runs the watcher via subprocess with AGENT_TASK_SCHEMA set to the conftest
test schema (agent_tasks_test_<pid>).
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest
from psycopg.rows import dict_row

from conftest import DSN, SCHEMA

WATCHER = str(
    Path(__file__).resolve().parent.parent / "watch" / "agent_task_watch.py"
)

CREATOR = "agent07"


def _watch_env(schema, state_path):
    """Return env dict for the watcher subprocess."""
    env = os.environ.copy()
    env["AGENT_TASK_SCHEMA"] = schema
    env["AGENT_TASK_WATCH_STATE"] = state_path
    env.pop("AGENT_TASK_ME", None)
    return env


def run_watcher(schema, state_path):
    """Run the watcher and return CompletedProcess."""
    env = _watch_env(schema, state_path)
    import subprocess
    return subprocess.run(
        [sys.executable, WATCHER],
        capture_output=True, text=True, env=env,
    )


@pytest.fixture
def state_file(tmp_path):
    """A temporary state file path."""
    return str(tmp_path / "watch_state.json")


def enqueue(db, title="t", brief="b", priority=0, max_attempts=2):
    """Helper: enqueue a task created_by=agent07 and return the id."""
    return db.execute(
        "SELECT task_enqueue(%s, %s, %s, %s, NULL, NULL, %s, %s) AS id",
        (CREATOR, "test_agent_watch", title, brief, priority, max_attempts),
    ).fetchone()["id"]


# ── done event ───────────────────────────────────────────────────────

def test_done_event_prints_url(db, agent, state_file):
    """A done event with result_url prints the URL once."""
    task_id = enqueue(db, title="done test", brief="will be done")
    db.execute("SELECT task_claim(%s, 'claimer')", ("test_agent_watch",))
    db.execute(
        "SELECT task_finish(%s, %s, 'done', 'all good', 'https://example.invalid/pr/1', NULL)",
        (task_id, "claimer"),
    )

    r = run_watcher(SCHEMA, state_file)
    assert r.returncode == 0
    assert str(task_id) in r.stdout
    assert "https://example.invalid/pr/1" in r.stdout

    # Second run: should print nothing (all seen)
    r2 = run_watcher(SCHEMA, state_file)
    assert r2.returncode == 0
    assert r2.stdout.strip() == ""


# ── second run prints nothing ────────────────────────────────────────

def test_second_run_no_output(db, agent, state_file):
    """After marking events seen, a second run produces no output."""
    task_id = enqueue(db, title="silent test", brief="nothing special")

    r = run_watcher(SCHEMA, state_file)
    assert r.returncode == 0

    r2 = run_watcher(SCHEMA, state_file)
    assert r2.returncode == 0
    assert r2.stdout.strip() == ""


# ── stale heartbeat alert ────────────────────────────────────────────

def test_stale_heartbeat_prints_once(db, agent, state_file):
    """A running task with heartbeat_at > 15 min ago prints the silent line once."""
    task_id = enqueue(db, title="stale test", brief="will be stale")
    db.execute(
        "UPDATE agent_tasks SET status = 'running', claimed_by = 'host-silent:1', "
        "heartbeat_at = now() - interval '20 minutes'"
    )

    r = run_watcher(SCHEMA, state_file)
    assert r.returncode == 0
    assert "host-silent" in r.stdout
    assert str(task_id) in r.stdout
    assert "silent" in r.stdout

    # Second run: should print nothing (already alerted)
    r2 = run_watcher(SCHEMA, state_file)
    assert r2.returncode == 0
    assert r2.stdout.strip() == ""


# ── multiple alert types ─────────────────────────────────────────────

def test_blocked_and_failed_events(db, agent, state_file):
    """blocked and failed events print alert lines."""
    task_id = enqueue(db, title="blocked test", brief="will be blocked")
    db.execute("SELECT task_claim(%s, 'claimer')", ("test_agent_watch",))
    db.execute(
        "SELECT task_finish(%s, %s, 'blocked', 'needs review', NULL, NULL)",
        (task_id, "claimer"),
    )

    r = run_watcher(SCHEMA, state_file)
    assert r.returncode == 0
    assert str(task_id) in r.stdout
    assert "blocked" in r.stdout.lower()


# ── idle 15+ min alert (persists across runs) ────────────────────────

def test_idle_alert_after_15_min_once(db, agent, state_file):
    """idle heartbeat_state -> no alert at first, alert once after 15 min, cleared on working."""
    task_id = enqueue(db, title="idle test", brief="goes idle")
    db.execute("SELECT task_claim(%s, 'idler:1')", ("test_agent_watch",))
    db.execute("SELECT task_start(%s, 'idler:1')", (task_id,))
    db.execute("""SELECT task_heartbeat(%s, 'idler:1', '{"state":"idle"}'::jsonb)""", (task_id,))
    assert run_watcher(SCHEMA, state_file).stdout.strip() == ""      # just went idle
    st = json.load(open(state_file))
    st["idle_since"][str(task_id)] -= 20 * 60                          # pretend 20 min passed
    json.dump(st, open(state_file, "w"))
    r = run_watcher(SCHEMA, state_file)
    assert f"Task #{task_id} idle for 20 min" in r.stdout
    assert run_watcher(SCHEMA, state_file).stdout.strip() == ""      # alert only once
    db.execute("""SELECT task_heartbeat(%s, 'idler:1', '{"state":"working"}'::jsonb)""", (task_id,))
    assert run_watcher(SCHEMA, state_file).stdout.strip() == ""
    assert str(task_id) not in json.load(open(state_file))["idle_since"]


def test_db_unreachable_alerts_after_two_runs_then_recovers(state_file):
    """One failed run is silent, the second alerts once, a third stays quiet, success prints recovery."""
    import subprocess
    bad = dict(os.environ, AGENT_TASK_WATCH_STATE=state_file, AGENT_TASK_SCHEMA=SCHEMA,
               PG_DSN="host=127.0.0.1 port=1 dbname=x user=x connect_timeout=2")
    run = lambda env: subprocess.run([sys.executable, WATCHER], capture_output=True, text=True, env=env)
    assert run(bad).stdout.strip() == ""
    second = run(bad).stdout
    assert "can't reach agent_db for 2 runs" in second
    assert run(bad).stdout.strip() == ""
    good = dict(os.environ, AGENT_TASK_WATCH_STATE=state_file, AGENT_TASK_SCHEMA=SCHEMA)
    assert "reachable again" in run(good).stdout
    assert run(good).stdout.strip() == ""


def test_events_by_jacob_raise_no_alert(db, agent, state_file):
    """A change Jacob made himself (Task Desk, actor jacob) is consumed silently; an agent's is reported."""
    mine = enqueue(db, title="cancelled by jacob", brief="b")
    db.execute("INSERT INTO agent_task_events (task_id, actor, kind, detail) VALUES (%s, 'jacob', 'cancelled', 'by hand')",
               (mine,))
    other = enqueue(db, title="cancelled by an agent", brief="b")
    db.execute("INSERT INTO agent_task_events (task_id, actor, kind, detail) VALUES (%s, 'agent7', 'cancelled', 'no longer needed')",
               (other,))

    r = run_watcher(SCHEMA, state_file)
    assert r.returncode == 0, r.stderr
    assert f"Task #{other} cancelled" in r.stdout
    assert f"#{mine}" not in r.stdout
    assert run_watcher(SCHEMA, state_file).stdout.strip() == ""

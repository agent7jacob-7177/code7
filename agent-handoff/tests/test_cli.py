"""Tests for agent-handoff/cli/agent-task (T2).

Runs the CLI via subprocess with AGENT_TASK_SCHEMA set to the conftest
test schema (agent_tasks_test_<pid>).
"""

import os
import subprocess
import sys

import psycopg
from psycopg.rows import dict_row
from psycopg import sql

CLI = str(
    os.path.realpath(os.path.join(__file__, "..", "..", "cli", "agent-task"))
)

CREATOR = "test_creator_cli"


def _cli_env(schema):
    """Return env dict for the CLI subprocess."""
    env = os.environ.copy()
    env["AGENT_TASK_SCHEMA"] = schema
    env["AGENT_TASK_ME"] = CREATOR
    env["USER"] = "test_user"
    return env


def cli(*args, **kw):
    """Run agent-task and return CompletedProcess."""
    schema = kw.pop("schema", None)
    env = kw.pop("env", None)
    if env is None:
        env = _cli_env(schema) if schema else None
    return subprocess.run(
        [sys.executable, CLI] + list(args),
        capture_output=True, text=True, env=env,
    )


def enqueue(db, agent, title="t", brief="b", priority=0, max_attempts=2):
    """Helper: enqueue via SQL and return the id."""
    return db.execute(
        "SELECT task_enqueue(%s, %s, %s, %s, NULL, NULL, %s, %s) AS id",
        (CREATOR, agent, title, brief, priority, max_attempts),
    ).fetchone()["id"]


# ── add → list → show ────────────────────────────────────────────────

def test_add_list_show(db, connect, agent, schema):
    """Enqueue a task via SQL, verify list/show see it."""
    task_id = enqueue(db, agent, title="hello world", brief="brief text")

    # list (default: non-terminal)
    r = cli("list", schema=schema)
    assert r.returncode == 0
    assert str(task_id) in r.stdout
    assert "hello world" in r.stdout

    # show
    r = cli("show", str(task_id), schema=schema)
    assert r.returncode == 0
    assert "hello world" in r.stdout
    assert "brief text" in r.stdout
    assert "created" in r.stdout

    # list --all also shows done tasks (need claimed status for task_finish)
    db.execute("SELECT task_claim(%s, 'claimer')", (agent,))
    db.execute(
        "SELECT task_finish(%s, %s, 'done', 'result', NULL, NULL)",
        (task_id, "test"),
    )
    r = cli("list", schema=schema)
    assert str(task_id) not in r.stdout  # done filtered out
    r = cli("list", "--all", schema=schema)
    assert str(task_id) in r.stdout


# ── cancel ───────────────────────────────────────────────────────────

def test_cancel(db, connect, agent, schema):
    """Cancel a queued task and verify state."""
    task_id = enqueue(db, agent, title="to cancel", brief="cancel me")

    r = cli("cancel", str(task_id), schema=schema)
    assert r.returncode == 0
    assert "cancelled" in r.stdout.lower()

    row = db.execute(
        "SELECT status FROM agent_tasks WHERE id = %s", (task_id,)
    ).fetchone()
    assert row["status"] == "cancelled"

    # show the cancelled task
    r = cli("show", str(task_id), schema=schema)
    assert "cancelled" in r.stdout


# ── retry from blocked ───────────────────────────────────────────────

def test_retry_from_blocked(db, connect, agent, schema):
    """Finish → blocked, then retry via CLI, verify queued."""
    task_id = enqueue(db, agent, title="block me", brief="will be blocked")

    # Claim then finish as blocked (task_finish only works on claimed/running)
    db.execute("SELECT task_claim(%s, 'claimer')", (agent,))
    db.execute(
        "SELECT task_finish(%s, %s, 'blocked', 'needs review', NULL, NULL)",
        (task_id, "test"),
    )
    row = db.execute(
        "SELECT status FROM agent_tasks WHERE id = %s", (task_id,)
    ).fetchone()
    assert row["status"] == "blocked"

    # Retry via CLI
    r = cli("retry", str(task_id), "--note", "please fix", schema=schema)
    assert r.returncode == 0
    assert "retried" in r.stdout.lower()

    row = db.execute(
        "SELECT status FROM agent_tasks WHERE id = %s", (task_id,)
    ).fetchone()
    assert row["status"] == "queued"

    # Verify retry note is in brief
    row = db.execute(
        "SELECT brief FROM agent_tasks WHERE id = %s", (task_id,)
    ).fetchone()
    assert "Retry note from test_user" in row["brief"]
    assert "please fix" in row["brief"]


# ── events --unseen ──────────────────────────────────────────────────

def test_events_unseen(db, connect, agent, schema):
    """Unseen events are printed once, then marked seen."""
    task_id = enqueue(db, agent, title="event test", brief="check")

    # First call: should print the created event
    r1 = cli("events", "--unseen", schema=schema)
    assert r1.returncode == 0
    assert "created" in r1.stdout.lower() or "event" in r1.stdout.lower()
    assert "marked seen" in r1.stdout.lower()

    # Second call: should print nothing (all seen)
    r2 = cli("events", "--unseen", schema=schema)
    assert r2.returncode == 0
    assert "(no unseen events)" in r2.stdout


def test_events_unseen_no_events(db, schema):
    """No tasks created by CREATOR → no unseen events."""
    r = cli("events", "--unseen", schema=schema)
    assert r.returncode == 0
    assert "(no unseen events)" in r.stdout


def test_add_records_me_as_creator(db, agent, schema, tmp_path):
    """`agent-task add` stores created_by=$AGENT_TASK_ME, not the assignee."""
    brief = tmp_path / "b.md"
    brief.write_text("do the thing")
    r = cli("add", "--to", agent, "--title", "via cli", "--brief-file", str(brief), schema=schema)
    assert r.returncode == 0, r.stderr
    task_id = int(r.stdout.strip())
    row = db.execute("SELECT created_by, assignee, brief FROM agent_tasks WHERE id = %s",
                     (task_id,)).fetchone()
    assert row["created_by"] == CREATOR  # = $AGENT_TASK_ME from _cli_env
    assert row["assignee"] == agent
    assert row["brief"] == "do the thing"


def test_events_by_actor_and_since_reads_without_marking_seen(db, connect, agent, schema):
    """--actor/--since list matching events across all tasks and leave seen_by_creator alone."""
    task_id = enqueue(db, agent, title="edited by hand", brief="check")
    db.execute("INSERT INTO agent_task_events (task_id, actor, kind, detail) VALUES (%s, 'jacob', 'held', 'manual')",
               (task_id,))
    db.execute("INSERT INTO agent_task_events (task_id, actor, kind, detail, at) "
               "VALUES (%s, 'jacob', 'edited', 'old edit', now() - interval '3 days')", (task_id,))

    r = cli("events", "--actor", "jacob", "--since", "2h", schema=schema)
    assert r.returncode == 0, r.stderr
    assert f"#{task_id} edited by hand" in r.stdout and "jacob held: manual" in r.stdout
    assert "old edit" not in r.stdout and "created" not in r.stdout
    assert "(1 event(s))" in r.stdout

    assert "(2 event(s))" in cli("events", "--actor", "jacob", schema=schema).stdout
    assert "(0 event(s))" in cli("events", "--actor", "nobody", "--since", "2026-01-01", schema=schema).stdout
    unseen = db.execute("SELECT count(*) AS n FROM agent_task_events WHERE task_id = %s AND NOT seen_by_creator",
                        (task_id,)).fetchone()["n"]
    assert unseen == 3

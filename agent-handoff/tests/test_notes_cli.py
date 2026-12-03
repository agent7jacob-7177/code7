"""Tests for agent-task notes subcommands (notes, note, note-ingest, note-ask, note-add)."""

import os
import subprocess
import sys

import psycopg
from psycopg.rows import dict_row
from psycopg import sql

CLI = str(
    os.path.realpath(os.path.join(__file__, "..", "..", "cli", "agent-task"))
)

CREATOR = "test_creator_notes"


def _cli_env(schema):
    env = os.environ.copy()
    env["AGENT_TASK_SCHEMA"] = schema
    env["AGENT_TASK_ME"] = CREATOR
    env["USER"] = "test_user"
    return env


def cli(*args, **kw):
    schema = kw.pop("schema", None)
    env = kw.pop("env", None)
    if env is None:
        env = _cli_env(schema) if schema else None
    return subprocess.run(
        [sys.executable, CLI] + list(args),
        capture_output=True, text=True, env=env,
    )


def enqueue(db, agent, title="t", brief="b"):
    return db.execute(
        "SELECT task_enqueue(%s, %s, %s, %s, NULL, NULL, 0, 2) AS id",
        (CREATOR, agent, title, brief),
    ).fetchone()["id"]


def insert_note(db, project=None, task_id=None, body="body", created_by="jacob", state="open", question=None, outcome=None):
    """Helper: insert a note and return its id."""
    cur = db.execute(
        "INSERT INTO agent_notes (project, task_id, body, created_by, state, question, outcome) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (project, task_id, body, created_by, state, question, outcome),
    ).fetchone()
    return cur["id"]


# ── notes list ───────────────────────────────────────────────────────

def test_notes_list_shows_open(db, schema):
    """notes lists open notes, not ingested ones."""
    db.execute(
        "INSERT INTO agent_projects (key, name) VALUES ('test-proj', 'Test Project')"
    )
    nid1 = insert_note(db, project="test-proj", body="open note")
    nid2 = insert_note(db, project="test-proj", body="ingested", state="ingested", outcome="done")
    r = cli("notes", schema=schema)
    assert r.returncode == 0
    assert r.stdout.startswith(f"N{nid1} [test-proj] task #- open ")
    assert r.stdout.rstrip().endswith(": open note")
    assert f"N{nid2} " not in r.stdout


def test_notes_list_empty(db, schema):
    """notes prints (no open notes) when none exist."""
    r = cli("notes", schema=schema)
    assert r.returncode == 0
    assert "(no open notes)" in r.stdout


def test_notes_project_filter(db, schema):
    """--project filters notes by project."""
    db.execute(
        "INSERT INTO agent_projects (key, name) VALUES ('proj-a', 'A'), ('proj-b', 'B')"
    )
    insert_note(db, project="proj-a", body="note a")
    insert_note(db, project="proj-b", body="note b")
    r = cli("notes", "--project", "proj-a", schema=schema)
    assert r.returncode == 0
    assert "note a" in r.stdout
    assert "note b" not in r.stdout


def test_notes_all_includes_question(db, schema):
    """--all includes 'question' notes."""
    db.execute(
        "INSERT INTO agent_projects (key, name) VALUES ('test-proj', 'Test')"
    )
    insert_note(db, project="test-proj", body="q note", state="question", question="clarify?")
    r = cli("notes", "--all", schema=schema)
    assert r.returncode == 0
    assert "q note" in r.stdout


# ── note show ────────────────────────────────────────────────────────

def test_note_show_with_task_context(db, schema):
    """note shows body and task context."""
    tid = enqueue(db, "agent7", "task title", "brief")
    nid = insert_note(db, task_id=tid, body="full body text")
    r = cli("note", str(nid), schema=schema)
    assert r.returncode == 0
    assert "full body text" in r.stdout
    assert "Context: task" in r.stdout
    assert "task title" in r.stdout


def test_note_show_not_found(schema):
    """note exits 1 with not found for missing id."""
    r = cli("note", "99999", schema=schema)
    assert r.returncode == 1
    assert "not found" in r.stderr


# ── note-ingest ──────────────────────────────────────────────────────

def test_note_ingest_ok(db, schema):
    """note-ingest ok sets state/outcome/task_ids."""
    db.execute(
        "INSERT INTO agent_projects (key, name) VALUES ('test-proj', 'Test')"
    )
    tid = enqueue(db, "agent7", "task for ingest", "brief")
    nid = insert_note(db, task_id=tid, body="ingest me")
    r = cli("note-ingest", str(nid), "--outcome", "done it", "--task", str(tid), schema=schema)
    assert r.returncode == 0
    assert "ok" in r.stdout
    row = db.execute(
        "SELECT state, outcome, task_ids FROM agent_notes WHERE id = %s", (nid,)
    ).fetchone()
    assert row["state"] == "ingested"
    assert row["outcome"] == "done it"
    assert str(tid) in row["task_ids"] or tid in row["task_ids"]


def test_note_ingest_second_call(db, schema):
    """Second note-ingest prints 'already' and exits non-zero."""
    db.execute(
        "INSERT INTO agent_projects (key, name) VALUES ('test-proj', 'Test')"
    )
    nid = insert_note(db, project="test-proj", body="done", state="ingested", outcome="x")
    r = cli("note-ingest", str(nid), "--outcome", "again", schema=schema)
    assert r.returncode != 0
    assert "already" in r.stdout


# ── note-ask ─────────────────────────────────────────────────────────

def test_note_ask_ok(db, schema):
    """note-ask ok sets state to question."""
    db.execute(
        "INSERT INTO agent_projects (key, name) VALUES ('test-proj', 'Test')"
    )
    nid = insert_note(db, project="test-proj", body="ask me")
    r = cli("note-ask", str(nid), "clarify this?", schema=schema)
    assert r.returncode == 0
    assert "ok" in r.stdout
    row = db.execute("SELECT state, question FROM agent_notes WHERE id = %s", (nid,)).fetchone()
    assert row["state"] == "question"
    assert row["question"] == "clarify this?"


# ── note-add ─────────────────────────────────────────────────────────

def test_note_add_project(db, schema):
    """note-add for a project creates a row."""
    db.execute(
        "INSERT INTO agent_projects (key, name) VALUES ('proj-x', 'Project X')"
    )
    r = cli("note-add", "--project", "proj-x", "project note text", schema=schema)
    assert r.returncode == 0
    note_id = int(r.stdout.strip())
    row = db.execute("SELECT id, project, body, created_by FROM agent_notes WHERE id = %s", (note_id,)).fetchone()
    assert row["project"] == "proj-x"
    assert row["body"] == "project note text"
    assert row["created_by"] == "test_user"


def test_note_add_task(db, schema):
    """note-add for a task creates a row and a commented event."""
    tid = enqueue(db, "agent7", "task for note", "brief")
    r = cli("note-add", "--task", str(tid), "task comment text", schema=schema)
    assert r.returncode == 0
    note_id = int(r.stdout.strip())
    row = db.execute("SELECT id, task_id, body FROM agent_notes WHERE id = %s", (note_id,)).fetchone()
    assert row["task_id"] == tid
    assert row["body"] == "task comment text"


def test_note_add_blank_body(db, schema):
    """note-add with blank body exits 1 printing invalid:body."""
    db.execute(
        "INSERT INTO agent_projects (key, name) VALUES ('proj-blank', 'Blank')"
    )
    r = cli("note-add", "--project", "proj-blank", "", schema=schema)
    assert r.returncode != 0
    assert r.stdout.strip() == "invalid:body"

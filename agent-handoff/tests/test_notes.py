"""Tests for sql/008_notes.sql (project description, notes and comments)."""
import datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

AUTHOR = "test_author"
READER = "test_reader"


def call(db, query, *params):
    return db.execute(f"SELECT {query} AS v", params).fetchone()["v"]


def project(db, key="proj"):
    db.execute("INSERT INTO agent_projects (key, name) VALUES (%s, %s)", (key, key.title()))
    return key


def plan(db, agent, project=None):
    return call(db, "task_plan(%s, %s, 't', 'b', p_project => %s)", "test_creator", agent, project)


def project_row(db, key="proj"):
    return db.execute("SELECT * FROM agent_projects WHERE key = %s", (key,)).fetchone()


def note(db, note_id):
    return db.execute("SELECT * FROM agent_notes WHERE id = %s", (note_id,)).fetchone()


def project_events(db):
    return db.execute("SELECT * FROM agent_project_events ORDER BY id").fetchall()


def last_event(db):
    ev = project_events(db)[-1]
    return ev["project"], ev["actor"], ev["kind"], ev["detail"]


def comment_events(db, task_id):
    return [(e["actor"], e["kind"], e["detail"]) for e in db.execute(
        "SELECT * FROM agent_task_events WHERE task_id = %s AND kind LIKE 'comment%%' ORDER BY id",
        (task_id,))]


def add(db, body="the note", project="proj", task_id=None, actor=AUTHOR):
    return call(db, "note_add(%s, %s, %s, %s)", actor, body, project, task_id)


def edit(db, note_id, body, actor=AUTHOR):
    return call(db, "note_edit(%s, %s, %s)", note_id, actor, body)


def delete(db, note_id, actor=AUTHOR):
    return call(db, "note_delete(%s, %s)", note_id, actor)


def ingest(db, note_id, outcome="made a task", task_ids=()):
    return call(db, "note_ingest(%s, %s, %s, %s::bigint[])", note_id, READER, outcome, list(task_ids))


def question(db, note_id, text="which one?"):
    return call(db, "note_question(%s, %s, %s)", note_id, READER, text)


def restore(db, note_id):
    return call(db, "note_restore(%s, %s)", note_id, AUTHOR)


def project_edit(db, changes, key="proj", expected=None):
    return call(db, "project_edit(%s, %s, %s, %s)", key, AUTHOR, Jsonb(changes), expected)


# project_edit

def test_project_edit_name_and_description_one_event(db):
    project(db)
    assert project_edit(db, {"description": "first text"}) == "ok"
    before = project_row(db)
    assert project_edit(db, {"name": "Renamed", "description": "second text"}) == "ok"
    row = project_row(db)
    assert (row["name"], row["description"]) == ("Renamed", "second text")
    assert row["updated_at"] > before["updated_at"]
    assert len(project_events(db)) == 2
    assert last_event(db) == (
        "proj", AUTHOR, "edited", "name: Proj -> Renamed\ndescription: changed\nfirst text")


def test_project_edit_null_clears_repo_and_description(db):
    project(db)
    assert project_edit(db, {"repo": "o/r", "description": "d", "status": "paused"}) == "ok"
    assert project_edit(db, {"repo": None, "description": None}) == "ok"
    row = project_row(db)
    assert (row["repo"], row["description"], row["status"]) == (None, "", "paused")
    assert last_event(db)[3] == "repo: o/r -> null\ndescription: changed\nd"


def test_project_edit_no_op_writes_no_event(db):
    project(db)
    before = project_row(db)
    assert project_edit(db, {"name": "Proj", "description": "", "repo": None}) == "ok"
    assert project_row(db) == before
    assert project_events(db) == []


def test_project_edit_refusals_change_nothing(db):
    project(db)
    before = project_row(db)
    wrong = before["updated_at"] - datetime.timedelta(seconds=1)
    assert project_edit(db, {"name": "x"}, expected=wrong) == "stale"
    assert project_edit(db, {"name": "  "}) == "invalid:name"
    assert project_edit(db, {"name": "x", "status": "gone"}) == "invalid:status"
    assert project_edit(db, {"key": "x"}) == "invalid:key"
    assert project_edit(db, {"name": "x"}, key="nope") == "not_found"
    assert project_row(db) == before
    assert project_events(db) == []
    assert project_edit(db, {"name": "x"}, expected=before["updated_at"]) == "ok"


# note_add

def test_add_project_note(db):
    project(db)
    body = "x" * 250
    nid = add(db, body)
    row = note(db, nid)
    assert (row["project"], row["task_id"], row["body"], row["created_by"], row["state"]) == (
        "proj", None, body, AUTHOR, "open")
    assert row["task_ids"] == []
    assert last_event(db) == ("proj", AUTHOR, "note_added", "x" * 200)


@pytest.mark.parametrize("key", ["proj", None])
def test_add_task_comment_copies_project(db, agent, key):
    if key:
        project(db, key)
    tid = plan(db, agent, project=key)
    nid = add(db, "a comment", project=None, task_id=tid)
    row = note(db, nid)
    assert (row["project"], row["task_id"]) == (key, tid)
    assert comment_events(db, tid) == [(AUTHOR, "commented", "a comment")]
    assert project_events(db) == []


@pytest.mark.parametrize("body, target, task_id, message", [
    ("  ", "proj", None, "invalid:body"),
    (None, "proj", None, "invalid:body"),
    ("b", None, None, "invalid:target"),
    ("b", "proj", 1, "invalid:target"),
    ("b", "nope", None, "invalid:project"),
    ("b", None, 999_999_999, "invalid:task"),
])
def test_add_invalid(db, body, target, task_id, message):
    project(db)
    with pytest.raises(psycopg.errors.CheckViolation) as exc:
        add(db, body, project=target, task_id=task_id)
    assert exc.value.diag.message_primary == message
    assert db.execute("SELECT count(*) AS n FROM agent_notes").fetchone()["n"] == 0
    assert project_events(db) == []


# note_edit

def test_edit_by_author(db):
    project(db)
    nid = add(db)
    before = note(db, nid)
    assert edit(db, nid, "new body") == "ok"
    row = note(db, nid)
    assert (row["body"], row["state"]) == ("new body", "open")
    assert row["updated_at"] > before["updated_at"]
    assert last_event(db) == ("proj", AUTHOR, "note_edited", "new body")


def test_edit_refusals(db):
    project(db)
    nid = add(db)
    before = note(db, nid)
    assert edit(db, nid, "other", actor=READER) == "not_author"
    assert edit(db, nid, " ") == "invalid:body"
    assert edit(db, 999_999_999, "other") == "not_found"
    assert note(db, nid) == before
    assert ingest(db, nid) == "ok"
    ingested = note(db, nid)
    assert edit(db, nid, "other") == "not_open"
    assert note(db, nid) == ingested
    assert [e["kind"] for e in project_events(db)] == ["note_added", "note_ingested"]


def test_edit_question_note_reopens_and_keeps_question(db):
    project(db)
    nid = add(db)
    assert question(db, nid) == "ok"
    assert edit(db, nid, "the answer") == "ok"
    row = note(db, nid)
    assert (row["state"], row["question"], row["body"]) == ("open", "which one?", "the answer")
    assert last_event(db) == ("proj", AUTHOR, "note_edited", "the answer")


# note_delete

def test_delete_keeps_body_in_event(db):
    project(db)
    nid = add(db, "to be removed")
    assert delete(db, nid, actor=READER) == "not_author"
    assert note(db, nid) is not None
    assert delete(db, nid) == "ok"
    assert note(db, nid) is None
    assert last_event(db) == ("proj", AUTHOR, "note_deleted", "to be removed")
    assert delete(db, nid) == "not_found"
    assert len(project_events(db)) == 2


def test_delete_ingested_is_not_open(db):
    project(db)
    nid = add(db)
    assert ingest(db, nid) == "ok"
    assert delete(db, nid) == "not_open"
    assert note(db, nid)["state"] == "ingested"
    assert last_event(db)[2] == "note_ingested"


# note_ingest, note_question, note_restore

def test_ingest_then_already(db):
    project(db)
    nid = add(db)
    assert ingest(db, nid, " ") == "invalid:outcome"
    assert ingest(db, nid, "made two tasks", [4, 5]) == "ok"
    row = note(db, nid)
    assert (row["state"], row["outcome"], row["task_ids"], row["ingested_by"]) == (
        "ingested", "made two tasks", [4, 5], READER)
    assert row["ingested_at"] is not None
    assert last_event(db) == ("proj", READER, "note_ingested", "made two tasks")
    assert ingest(db, nid, "again") == "already"
    assert question(db, nid) == "already"
    assert note(db, nid) == row
    assert len(project_events(db)) == 2


def test_question_then_already_then_ingest(db):
    project(db)
    nid = add(db)
    assert question(db, nid, "") == "invalid:question"
    assert question(db, nid) == "ok"
    row = note(db, nid)
    assert (row["state"], row["question"]) == ("question", "which one?")
    assert last_event(db) == ("proj", READER, "note_question", "which one?")
    assert question(db, nid, "again?") == "already"
    assert note(db, nid) == row
    assert len(project_events(db)) == 2
    assert call(db, "note_ingest(%s, %s, %s)", nid, READER, "done") == "ok"
    assert (note(db, nid)["state"], note(db, nid)["task_ids"]) == ("ingested", [])


def test_restore(db):
    project(db)
    nid = add(db)
    assert restore(db, nid) == "not_ingested"
    assert ingest(db, nid, "outcome", [7]) == "ok"
    before = note(db, nid)
    assert restore(db, nid) == "ok"
    row = note(db, nid)
    assert (row["state"], row["outcome"], row["task_ids"]) == ("open", "outcome", [7])
    assert row["updated_at"] > before["updated_at"]
    assert last_event(db) == ("proj", AUTHOR, "note_restored", "the note")
    assert restore(db, nid) == "not_ingested"
    assert restore(db, 999_999_999) == "not_found"
    assert len(project_events(db)) == 3


def test_task_comment_event_kinds(db, agent):
    tid = plan(db, agent)
    nid = add(db, "c1", project=None, task_id=tid)
    assert question(db, nid, "q?") == "ok"
    assert edit(db, nid, "c2") == "ok"
    assert ingest(db, nid, "out") == "ok"
    assert restore(db, nid) == "ok"
    assert delete(db, nid) == "ok"
    assert note(db, nid) is None
    assert comment_events(db, tid) == [
        (AUTHOR, "commented", "c1"),
        (READER, "comment_question", "q?"),
        (AUTHOR, "comment_edited", "c2"),
        (READER, "comment_ingested", "out"),
        (AUTHOR, "comment_restored", "c2"),
        (AUTHOR, "comment_deleted", "c2"),
    ]
    assert project_events(db) == []


def test_notify_inside_transaction(db):
    project(db)
    with db.transaction():
        nid = add(db)
        assert edit(db, nid, "again") == "ok"
    assert note(db, nid)["body"] == "again"
    assert [e["kind"] for e in project_events(db)] == ["note_added", "note_edited"]


def test_deleting_task_cascades_comments(db, agent):
    project(db)
    tid = plan(db, agent, project="proj")
    nid = add(db, project=None, task_id=tid)
    keep = add(db)
    # agent_task_events does not cascade, so its rows have to go first.
    db.execute("DELETE FROM agent_task_events WHERE task_id = %s", (tid,))
    db.execute("DELETE FROM agent_tasks WHERE id = %s", (tid,))
    assert note(db, nid) is None
    assert note(db, keep) is not None


def test_sql_file_can_be_applied_twice(db):
    from conftest import SQL_DIR
    project(db)
    nid = add(db)
    db.execute((SQL_DIR / "008_notes.sql").read_text())
    assert note(db, nid)["body"] == "the note"
    assert last_event(db)[2] == "note_added"

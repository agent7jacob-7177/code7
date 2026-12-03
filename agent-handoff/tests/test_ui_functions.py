"""Tests for sql/007_ui_functions.sql (functions used by the Task Desk UI)."""
import datetime

from psycopg.types.json import Jsonb

CREATOR = "test_creator"
ACTOR = "test_ui"


def plan(db, agent, title="t", brief="the brief", project=None, phase=None, labels=None,
         depends_on=None, hold=False, priority=0):
    return db.execute(
        "SELECT task_plan(%s, %s, %s, %s, p_project => %s, p_phase => %s, p_labels => %s, "
        "p_depends_on => %s, p_hold => %s, p_priority => %s) AS id",
        (CREATOR, agent, title, brief, project, phase, labels or [], depends_on or [], hold, priority),
    ).fetchone()["id"]


def project(db, key="proj"):
    db.execute("INSERT INTO agent_projects (key, name) VALUES (%s, %s)", (key, key.title()))
    return key


def task(db, task_id):
    return db.execute("SELECT * FROM agent_tasks WHERE id = %s", (task_id,)).fetchone()


def events(db, task_id, kind=None):
    rows = db.execute(
        "SELECT * FROM agent_task_events WHERE task_id = %s ORDER BY id", (task_id,)
    ).fetchall()
    return [e for e in rows if kind is None or e["kind"] == kind]


def call(db, query, *params):
    return db.execute(f"SELECT {query} AS v", params).fetchone()["v"]


def edit(db, task_id, changes, expected=None):
    return call(db, "task_edit(%s, %s, %s, %s)", task_id, ACTOR, Jsonb(changes), expected)


def close(db, task_id):
    assert call(db, "task_close(%s, %s, %s, NULL)", task_id, ACTOR, "finished") is True


# task_edit

def test_edit_changes_title_and_priority_with_one_event(db, agent):
    tid = plan(db, agent, title="old title", priority=1)
    before = task(db, tid)
    assert edit(db, tid, {"title": "new title", "priority": 5}) == "ok"
    row = task(db, tid)
    assert row["title"] == "new title"
    assert row["priority"] == 5
    assert row["updated_at"] > before["updated_at"]
    edited = events(db, tid, "edited")
    assert len(edited) == 1
    assert edited[0]["actor"] == ACTOR
    assert "title: old title -> new title" in edited[0]["detail"]
    assert "priority: 1 -> 5" in edited[0]["detail"]


def test_edit_without_real_change_writes_no_event(db, agent):
    tid = plan(db, agent, title="same", priority=2)
    before = task(db, tid)
    assert edit(db, tid, {"title": "same", "priority": 2, "phase": None}) == "ok"
    assert events(db, tid, "edited") == []
    assert task(db, tid)["updated_at"] == before["updated_at"]


def test_edit_stale_timestamp_changes_nothing(db, agent):
    tid = plan(db, agent, title="keep")
    before = task(db, tid)
    wrong = before["updated_at"] - datetime.timedelta(seconds=1)
    assert edit(db, tid, {"title": "changed"}, wrong) == "stale"
    assert task(db, tid) == before
    assert events(db, tid, "edited") == []
    # The right timestamp is accepted.
    assert edit(db, tid, {"title": "changed"}, before["updated_at"]) == "ok"
    assert task(db, tid)["title"] == "changed"


def test_edit_running_row_is_locked(db, agent):
    tid = plan(db, agent, title="busy")
    db.execute("UPDATE agent_tasks SET status = 'running' WHERE id = %s", (tid,))
    assert edit(db, tid, {"title": "changed"}) == "locked"
    assert task(db, tid)["title"] == "busy"
    assert events(db, tid, "edited") == []


def test_edit_invalid_project_and_empty_title(db, agent):
    project(db, "real")
    tid = plan(db, agent, title="keep", project="real")
    before = task(db, tid)
    # The valid title is not applied either: nothing changes unless all keys are valid.
    assert edit(db, tid, {"title": "other", "project": "nope"}) == "invalid:project"
    assert edit(db, tid, {"title": "  ", "priority": 9}) == "invalid:title"
    assert edit(db, tid, {"colour": "red"}) == "invalid:colour"
    assert task(db, tid) == before
    assert events(db, tid, "edited") == []


def test_edit_brief_keeps_old_text_in_event(db, agent):
    tid = plan(db, agent, brief="original brief text")
    assert edit(db, tid, {"brief": "rewritten brief"}) == "ok"
    assert task(db, tid)["brief"] == "rewritten brief"
    (ev,) = events(db, tid, "edited")
    assert ev["detail"].startswith("brief: changed")
    assert "original brief text" in ev["detail"]
    assert "rewritten brief" not in ev["detail"]


def test_edit_sets_labels_and_clears_phase(db, agent):
    tid = plan(db, agent, phase="p1", labels=["old"])
    assert edit(db, tid, {"labels": ["ui", "sql"], "phase": None}) == "ok"
    row = task(db, tid)
    assert row["labels"] == ["ui", "sql"]
    assert row["phase"] is None
    (ev,) = events(db, tid, "edited")
    assert "labels: {old} -> {ui,sql}" in ev["detail"]
    assert "phase: p1 -> null" in ev["detail"]


# task_reopen

def test_reopen_done_row_is_queued(db, agent):
    tid = plan(db, agent)
    close(db, tid)
    assert call(db, "task_reopen(%s, %s)", tid, ACTOR) is True
    row = task(db, tid)
    assert row["status"] == "queued"
    assert row["hold_reason"] is None
    assert row["result"] == "finished"
    (ev,) = events(db, tid, "reopened")
    assert ev["actor"] == ACTOR


def test_reopen_with_hold_is_manual_hold(db, agent):
    tid = plan(db, agent)
    call(db, "task_cancel(%s, %s)", tid, ACTOR)
    assert call(db, "task_reopen(%s, %s, true)", tid, ACTOR) is True
    row = task(db, tid)
    assert (row["status"], row["hold_reason"]) == ("hold", "manual")
    (ev,) = events(db, tid, "reopened")
    assert "manual" in ev["detail"]


def test_reopen_with_open_dependency_holds_on_deps(db, agent):
    dep = plan(db, agent, title="dep")
    tid = plan(db, agent, title="waiter", depends_on=[dep], hold=True)
    close(db, tid)
    assert call(db, "task_reopen(%s, %s)", tid, ACTOR) is True
    row = task(db, tid)
    assert (row["status"], row["hold_reason"]) == ("hold", "deps")
    (ev,) = events(db, tid, "reopened")
    assert "deps" in ev["detail"]


def test_reopen_queued_row_returns_false(db, agent):
    tid = plan(db, agent)
    before = task(db, tid)
    assert call(db, "task_reopen(%s, %s)", tid, ACTOR) is False
    assert task(db, tid) == before
    assert events(db, tid, "reopened") == []


# task_work_stop

def test_work_stop_clears_started_at(db, agent):
    tid = plan(db, agent)
    assert call(db, "task_work_start(%s, %s, %s)", tid, ACTOR, "someone") is True
    assert task(db, tid)["started_at"] is not None
    assert call(db, "task_work_stop(%s, %s)", tid, ACTOR) is True
    row = task(db, tid)
    assert row["started_at"] is None
    assert row["worker"] is None
    assert row["status"] == "queued"
    assert len(events(db, tid, "stopped")) == 1
    # Not started any more: a second stop is refused and logs nothing.
    assert call(db, "task_work_stop(%s, %s)", tid, ACTOR) is False
    assert len(events(db, tid, "stopped")) == 1


# task_dep_add

def dep_add(db, tid, dep):
    return call(db, "task_dep_add(%s, %s, %s)", tid, ACTOR, dep)


def deps(db, tid):
    return [r["depends_on"] for r in db.execute(
        "SELECT depends_on FROM agent_task_deps WHERE task_id = %s ORDER BY 1", (tid,))]


def test_dep_add_holds_queued_row(db, agent):
    dep = plan(db, agent, title="dep")
    tid = plan(db, agent, title="waiter")
    assert dep_add(db, tid, dep) == "ok"
    row = task(db, tid)
    assert (row["status"], row["hold_reason"]) == ("hold", "deps")
    assert deps(db, tid) == [dep]
    (ev,) = events(db, tid, "dep_added")
    assert f"#{dep}" in ev["detail"]


def test_dep_add_refusals(db, agent):
    a = plan(db, agent, title="A")
    b = plan(db, agent, title="B")
    assert dep_add(db, a, a) == "self"
    assert dep_add(db, a, 999_999_999) == "not_found"
    assert dep_add(db, 999_999_999, a) == "not_found"
    assert dep_add(db, a, b) == "ok"          # A waits on B
    assert dep_add(db, a, b) == "exists"
    assert dep_add(db, b, a) == "cycle"       # B waiting on A would loop
    assert deps(db, a) == [b]
    assert deps(db, b) == []
    assert len(events(db, a, "dep_added")) == 1
    assert events(db, b, "dep_added") == []
    assert task(db, b)["status"] == "queued"


def test_dep_add_detects_longer_cycle(db, agent):
    a, b, c = (plan(db, agent, title=n) for n in "ABC")
    assert dep_add(db, a, b) == "ok"
    assert dep_add(db, b, c) == "ok"
    assert dep_add(db, c, a) == "cycle"
    assert deps(db, c) == []


# task_dep_remove

def test_dep_remove_last_open_dependency_queues_row(db, agent):
    d1 = plan(db, agent, title="d1")
    d2 = plan(db, agent, title="d2")
    tid = plan(db, agent, title="waiter", depends_on=[d1, d2])
    assert call(db, "task_dep_remove(%s, %s, %s)", tid, ACTOR, d1) is True
    assert task(db, tid)["status"] == "hold"           # d2 still open
    assert call(db, "task_dep_remove(%s, %s, %s)", tid, ACTOR, d2) is True
    row = task(db, tid)
    assert (row["status"], row["hold_reason"]) == ("queued", None)
    assert deps(db, tid) == []
    removed = events(db, tid, "dep_removed")
    assert len(removed) == 2
    assert f"#{d2}" in removed[1]["detail"] and "queued" in removed[1]["detail"]
    assert call(db, "task_dep_remove(%s, %s, %s)", tid, ACTOR, d2) is False


def test_dep_remove_keeps_manual_hold(db, agent):
    dep = plan(db, agent, title="dep")
    tid = plan(db, agent, title="held", depends_on=[dep], hold=True)
    assert task(db, tid)["hold_reason"] == "manual"
    assert call(db, "task_dep_remove(%s, %s, %s)", tid, ACTOR, dep) is True
    row = task(db, tid)
    assert (row["status"], row["hold_reason"]) == ("hold", "manual")
    (ev,) = events(db, tid, "dep_removed")
    assert ev["detail"] == f"#{dep}"

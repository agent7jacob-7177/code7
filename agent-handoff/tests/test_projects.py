"""Tests for sql/004_projects.sql and sql/005_project_functions.sql, and the CLI on top."""
from test_cli import cli

CREATOR = "test_creator"
CLAIMER = "host:1"


def plan(db, agent, title="t", **kw):
    args = {"p_created_by": CREATOR, "p_assignee": agent, "p_title": title}
    args.update({f"p_{k}": v for k, v in kw.items()})
    named = ", ".join(f"{k} => %({k})s" for k in args)
    return db.execute(f"SELECT task_plan({named}) AS id", args).fetchone()["id"]


def task(db, task_id):
    return db.execute("SELECT * FROM agent_tasks WHERE id = %s", (task_id,)).fetchone()


def kinds(db, task_id):
    return [e["kind"] for e in db.execute(
        "SELECT kind FROM agent_task_events WHERE task_id = %s ORDER BY id", (task_id,))]


def call(db, query, *params):
    return db.execute(f"SELECT {query} AS v", params).fetchone()["v"]


def claim(db, agent):
    return db.execute("SELECT * FROM task_claim(%s, %s)", (agent, CLAIMER)).fetchone()


def finish(db, task_id, status="done"):
    return call(db, "task_finish(%s, %s, %s, 'r', NULL, NULL)", task_id, CLAIMER, status)


def test_plan_without_deps_is_queued(db, agent):
    db.execute("INSERT INTO agent_projects (key, name) VALUES ('p', 'P')")
    tid = plan(db, agent, project="p", phase="1", labels=["a", "b"], size="S")
    t = task(db, tid)
    assert (t["status"], t["hold_reason"], t["project"], t["phase"]) == ("queued", None, "p", "1")
    assert t["labels"] == ["a", "b"] and t["kind"] == "task"
    assert kinds(db, tid) == ["created"]


def test_unknown_project_is_rejected(db, agent):
    import psycopg
    import pytest
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        plan(db, agent, project="nope")


def test_dependency_holds_then_releases_on_finish(db, agent):
    a = plan(db, agent, "a")
    b = plan(db, agent, "b", depends_on=[a])
    assert (task(db, b)["status"], task(db, b)["hold_reason"]) == ("hold", "deps")
    assert claim(db, agent)["id"] == a          # b is not claimable while held
    assert finish(db, a)
    t = task(db, b)
    assert (t["status"], t["hold_reason"]) == ("queued", None)
    assert kinds(db, b) == ["created", "held", "released"]
    assert claim(db, agent)["id"] == b


def test_two_dependencies_release_only_when_both_done(db, agent):
    a, b = plan(db, agent, "a"), plan(db, agent, "b")
    c = plan(db, agent, "c", depends_on=[a, b])
    assert call(db, "task_close(%s, 'me', 'ok', NULL)", a)
    assert task(db, c)["status"] == "hold"
    assert call(db, "task_close(%s, 'me', 'ok', NULL)", b)
    assert task(db, c)["status"] == "queued"


def test_blocked_or_cancelled_dependency_does_not_release(db, agent):
    a = plan(db, agent, "a")
    b = plan(db, agent, "b", depends_on=[a])
    claim(db, agent)
    assert finish(db, a, "blocked")
    assert task(db, b)["status"] == "hold"
    assert call(db, "task_close(%s, 'me', 'salvaged', NULL)", a)   # blocked -> done by hand
    assert task(db, b)["status"] == "queued"


def test_dependency_already_done_does_not_hold(db, agent):
    a = plan(db, agent, "a")
    assert call(db, "task_close(%s, 'me', NULL, NULL)", a)
    assert task(db, plan(db, agent, "b", depends_on=[a]))["status"] == "queued"


def test_manual_hold_is_not_released_by_dependencies(db, agent):
    a = plan(db, agent, "a")
    b = plan(db, agent, "b", depends_on=[a], hold=True)
    assert task(db, b)["hold_reason"] == "manual"
    assert call(db, "task_close(%s, 'me', NULL, NULL)", a)
    assert task(db, b)["status"] == "hold"
    assert call(db, "task_release(%s, 'me')", b)
    assert task(db, b)["status"] == "queued"


def test_release_with_open_dependency_needs_force(db, agent):
    a = plan(db, agent, "a")
    b = plan(db, agent, "b", depends_on=[a], hold=True)
    assert call(db, "task_release(%s, 'me')", b) is False
    t = task(db, b)
    assert (t["status"], t["hold_reason"]) == ("hold", "deps")   # now waits on a
    assert call(db, "task_release(%s, 'me', true)", b)
    assert task(db, b)["status"] == "queued"


def test_hold_and_release_queued_task(db, agent):
    a = plan(db, agent, "a")
    assert call(db, "task_hold(%s, 'me')", a)
    assert claim(db, agent)["id"] is None
    assert call(db, "task_release(%s, 'me')", a)
    assert claim(db, agent)["id"] == a
    assert call(db, "task_hold(%s, 'me')", a) is False            # claimed: cannot hold


def test_claim_skips_non_task_kinds(db, agent):
    for kind in ("epic", "admin", "gate"):
        plan(db, agent, kind, kind=kind)
    assert claim(db, agent)["id"] is None
    t = plan(db, agent, "real")
    assert claim(db, agent)["id"] == t


def test_close_guards(db, agent):
    a = plan(db, agent, "a")
    claim(db, agent)
    assert call(db, "task_close(%s, 'me', NULL, NULL)", a) is False   # claimed: dispatcher owns it
    assert finish(db, a)
    assert call(db, "task_close(%s, 'me', NULL, NULL)", a) is False   # already done
    g = plan(db, "gate", "gate", kind="gate")
    assert call(db, "task_close(%s, 'script', 'condition met', 'http://x')", g)
    t = task(db, g)
    assert (t["status"], t["result"], t["result_url"]) == ("done", "condition met", "http://x")


def test_cancel_held_task(db, agent):
    a = plan(db, agent, "a", hold=True)
    assert call(db, "task_cancel(%s, 'me')", a)
    assert task(db, a)["status"] == "cancelled"


def test_old_enqueue_still_works(db, agent):
    tid = db.execute("SELECT task_enqueue(%s, %s, 't', 'b', NULL, NULL, 0, 2) AS id",
                     (CREATOR, agent)).fetchone()["id"]
    t = task(db, tid)
    assert (t["status"], t["kind"], t["project"], t["labels"]) == ("queued", "task", None, [])
    assert claim(db, agent)["id"] == tid


def test_board_and_progress_views(db, agent):
    db.execute("INSERT INTO agent_projects (key, name) VALUES ('p', 'P')")
    e = plan(db, agent, "epic", project="p", phase="1", kind="epic", hold=True)
    a = plan(db, agent, "a", project="p", phase="1", parent_id=e)
    b = plan(db, agent, "b", project="p", phase="1", parent_id=e, depends_on=[a])
    row = db.execute("SELECT * FROM agent_task_board WHERE id = %s", (b,)).fetchone()
    assert row["waiting_on"] == [a] and "brief" not in row
    assert call(db, "task_close(%s, 'me', NULL, NULL)", a)
    assert db.execute("SELECT waiting_on FROM agent_task_board WHERE id = %s", (b,)).fetchone()["waiting_on"] == []
    p = db.execute("SELECT * FROM agent_project_progress WHERE project = 'p'").fetchone()
    assert (p["total"], p["done"], p["ready"], p["on_hold"]) == (2, 1, 1, 0)   # epic not counted


def test_cli_project_flow(db, agent, schema):
    assert cli("project", "add", "demo", "--name", "Demo project", schema=schema).returncode == 0
    r = cli("add", "--to", agent, "--title", "first", "--project", "demo", "--phase", "1",
            "--label", "content", schema=schema)
    assert r.returncode == 0
    first = int(r.stdout.strip())
    r = cli("add", "--to", "jacob", "--title", "review it", "--project", "demo", "--phase", "1",
            "--kind", "admin", "--depends-on", str(first), schema=schema)
    second = int(r.stdout.strip())
    assert task(db, second)["status"] == "hold"

    r = cli("board", "--project", "demo", schema=schema)
    assert "demo / 1 (0/2 done)" in r.stdout and f"hold:#{first}" in r.stdout

    r = cli("release", str(second), schema=schema)
    assert r.returncode == 1 and "not released" in r.stdout
    assert cli("close", str(first), "--result", "done by hand", schema=schema).returncode == 0
    assert task(db, second)["status"] == "queued"
    assert cli("hold", str(second), schema=schema).returncode == 0
    assert cli("release", str(second), schema=schema).returncode == 0
    r = cli("project", "list", schema=schema)
    assert "demo" in r.stdout and "1/2 done" in r.stdout
    assert cli("add", "--to", agent, "--title", "plain", schema=schema).returncode == 0   # old path

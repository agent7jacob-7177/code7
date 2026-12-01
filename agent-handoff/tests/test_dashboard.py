"""Tests for sql/006_dashboard.sql and the CLI commands on top of it."""
from decimal import Decimal

from test_cli import cli
from test_projects import call, claim, finish, kinds, plan, task


def dash(db, task_id):
    return db.execute("SELECT * FROM agent_task_dash WHERE id = %s", (task_id,)).fetchone()


def test_state_follows_the_task(db, agent):
    a = plan(db, agent, "a")
    b = plan(db, agent, "b", depends_on=[a])
    held = plan(db, agent, "held", hold=True)
    mine = plan(db, "jacob", "decide", kind="admin")
    gate = plan(db, "gate", "gate", kind="gate")
    assert dash(db, a)["state"] == "todo"
    assert dash(db, b)["state"] == "waiting" and dash(db, b)["waiting_on"] == [a]
    assert dash(db, held)["state"] == "waiting"
    assert dash(db, mine)["state"] == "needs jacob"
    assert dash(db, gate)["state"] == "waiting"

    assert claim(db, agent)["id"] == a
    row = dash(db, a)
    assert row["state"] == "in progress" and row["worker"] == f"local agent on {agent}"
    assert row["started_at"] is not None
    assert finish(db, a, "blocked")
    assert dash(db, a)["state"] == "problem"
    assert call(db, "task_close(%s, 'me', 'ok', NULL)", a)
    assert dash(db, a)["state"] == "done"
    assert call(db, "task_cancel(%s, 'me')", held)
    assert dash(db, held)["state"] == "cancelled"


def test_work_start_marks_in_progress_without_claiming(db, agent):
    a = plan(db, agent, "a")
    assert call(db, "task_work_start(%s, 'me', 'Claude Code Opus')", a)
    row = dash(db, a)
    assert (row["state"], row["status"], row["worker"]) == ("in progress", "queued", "Claude Code Opus")
    assert kinds(db, a) == ["created", "started"]
    first = task(db, a)["started_at"]
    assert call(db, "task_work_start(%s, 'me', NULL)", a)          # again: keeps the first start and worker
    assert task(db, a)["started_at"] == first and task(db, a)["worker"] == "Claude Code Opus"
    progress = db.execute(
        "SELECT in_progress, ready FROM agent_project_progress WHERE project IS NOT DISTINCT FROM %s",
        (task(db, a)["project"],)).fetchone()
    assert progress is None or (progress["in_progress"], progress["ready"]) == (1, 0)


def test_work_start_refuses_tasks_that_are_not_queued(db, agent):
    held = plan(db, agent, "held", hold=True)
    assert not call(db, "task_work_start(%s, 'me', NULL)", held)
    assert not call(db, "task_work_start(%s, 'me', NULL)", 10**9)


def test_cost_keeps_the_finish_time(db, agent):
    a = plan(db, agent, "a")
    assert call(db, "task_close(%s, 'me', 'ok', NULL)", a)
    finished = task(db, a)["updated_at"]
    assert call(db, "task_cost(%s, 'me', 2.789, 'Claude Code Opus')", a)
    row = dash(db, a)
    assert row["cost_usd"] == Decimal("2.79") and row["worker"] == "Claude Code Opus"
    assert row["updated_at"] == finished
    assert call(db, "task_cost(%s, 'me', NULL, 'someone else')", a)   # worker only: cost stays
    assert dash(db, a)["cost_usd"] == Decimal("2.79")
    assert not call(db, "task_cost(%s, 'me', 1, NULL)", 10**9)


def test_activity_lists_events_with_their_task(db, agent):
    a = plan(db, agent, "the title")
    call(db, "task_close(%s, 'me', 'all good', NULL)", a)
    rows = db.execute("SELECT kind, title, detail FROM agent_task_activity WHERE task_id = %s ORDER BY id", (a,)).fetchall()
    assert [r["kind"] for r in rows] == ["created", "done"]
    assert rows[-1]["title"] == "the title" and rows[-1]["detail"] == "all good"


def test_cli_start_cost_and_close(db, agent, schema):
    a = plan(db, agent, "a")
    assert cli("start", str(a), "--worker", "Claude Code Opus", schema=schema).stdout.strip() == "started"
    assert dash(db, a)["state"] == "in progress"
    out = cli("close", str(a), "--result", "merged", "--cost", "1.68", schema=schema)
    assert out.stdout.strip() == "closed", out.stderr
    row = dash(db, a)
    assert (row["state"], row["cost_usd"], row["worker"]) == ("done", Decimal("1.68"), "Claude Code Opus")
    assert cli("cost", str(a), "3.5", "--worker", "local Qwen on agent7", schema=schema).stdout.strip() == "recorded"
    row = dash(db, a)
    assert (row["cost_usd"], row["worker"]) == (Decimal("3.50"), "local Qwen on agent7")
    assert cli("start", str(a), schema=schema).returncode == 1          # done: cannot start

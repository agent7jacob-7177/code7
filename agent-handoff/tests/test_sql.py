"""Tests for sql/001_tasks.sql and sql/002_functions.sql."""
from psycopg import sql
from psycopg.types.json import Jsonb

CREATOR = "test_creator"
CLAIMER = "host:1"


def enqueue(db, agent, title="t", priority=0, max_attempts=2):
    return db.execute(
        "SELECT task_enqueue(%s, %s, %s, %s, NULL, NULL, %s, %s) AS id",
        (CREATOR, agent, title, "the brief", priority, max_attempts),
    ).fetchone()["id"]


def claim(db, agent, claimer=CLAIMER):
    return db.execute("SELECT * FROM task_claim(%s, %s)", (agent, claimer)).fetchone()


def task(db, task_id):
    return db.execute("SELECT * FROM agent_tasks WHERE id = %s", (task_id,)).fetchone()


def events(db, task_id):
    return db.execute(
        "SELECT * FROM agent_task_events WHERE task_id = %s ORDER BY id", (task_id,)
    ).fetchall()


def call(db, query, *params):
    """Run a single-value function call and return the value."""
    return db.execute(f"SELECT {query} AS v", params).fetchone()["v"]


def heartbeat(db, task_id, claimer=CLAIMER, progress=None):
    return call(db, "task_heartbeat(%s, %s, %s)", task_id, claimer,
                Jsonb(progress or {"state": "working"}))


def expire(db, task_id):
    db.execute(
        "UPDATE agent_tasks SET lease_until = now() - interval '1 second' WHERE id = %s",
        (task_id,),
    )


def listener(connect, channel):
    conn = connect()
    conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(channel)))
    return conn


def received(conn, channel, task_id, timeout=5.0):
    """True if a NOTIFY on channel carrying task_id arrives within timeout."""
    for note in conn.notifies(timeout=timeout):
        if note.channel == channel and note.payload == str(task_id):
            return True
    return False


# 1
def test_claim_returns_task_and_concurrent_claim_skips_locked(db, connect, agent):
    task_id = enqueue(db, agent)
    assert [e["kind"] for e in events(db, task_id)] == ["created"]
    first, second = connect(), connect()

    # first's transaction stays open, so its row lock is held while second claims.
    with first.transaction():
        got = claim(first, agent, "host:1")
        assert got["id"] == task_id
        assert got["attempt"] == 1
        assert got["status"] == "claimed"
        assert got["claimed_by"] == "host:1"
        assert got["lease_until"] is not None
        assert claim(second, agent, "host:2")["id"] is None

    assert claim(second, agent, "host:2")["id"] is None
    assert [e["kind"] for e in events(db, task_id)] == ["created", "claimed"]


# 2
def test_claim_order_is_priority_then_fifo(db, agent):
    low_a = enqueue(db, agent, "low a", priority=0)
    high_a = enqueue(db, agent, "high a", priority=5)
    low_b = enqueue(db, agent, "low b", priority=0)
    high_b = enqueue(db, agent, "high b", priority=5)
    enqueue(db, agent + "_other", "not mine", priority=99)

    order = [claim(db, agent)["id"] for _ in range(4)]

    assert order == [high_a, high_b, low_a, low_b]
    assert claim(db, agent)["id"] is None


# 3
def test_heartbeat_extends_lease_only_for_claimer(db, agent):
    task_id = enqueue(db, agent)
    claim(db, agent)
    assert call(db, "task_start(%s, %s)", task_id, "host:other") is False
    assert call(db, "task_start(%s, %s)", task_id, CLAIMER) is True
    db.execute(
        "UPDATE agent_tasks SET lease_until = now() + interval '5 seconds' WHERE id = %s",
        (task_id,),
    )
    before = task(db, task_id)

    assert heartbeat(db, task_id, progress={"state": "working", "n": 1}) is True

    after = task(db, task_id)
    assert after["status"] == "running"
    assert (after["lease_until"] - before["lease_until"]).total_seconds() > 500
    assert after["heartbeat_at"] is not None
    assert after["updated_at"] > before["updated_at"]
    assert after["progress"] == {"state": "working", "n": 1}

    assert heartbeat(db, task_id, "host:other", {"state": "idle"}) is False
    assert task(db, task_id) == after

    # Events are written only when progress->>'state' changes.
    heartbeat(db, task_id, progress={"state": "working", "n": 2})
    heartbeat(db, task_id, progress={"state": "idle", "n": 3})
    states = [e["detail"] for e in events(db, task_id) if e["kind"] == "heartbeat_state"]
    assert states == ["working", "idle"]


# 4
def test_reap_requeues_expired_task_and_notifies_assignee(db, connect, agent):
    task_id = enqueue(db, agent, max_attempts=2)
    claim(db, agent)
    assert call(db, "task_reap()") == 0  # a live lease is left alone
    expire(db, task_id)
    channel = f"agent_tasks_{agent}"
    ears = listener(connect, channel)

    assert call(db, "task_reap()") == 1

    assert received(ears, channel, task_id)
    row = task(db, task_id)
    assert row["status"] == "queued"
    assert row["attempt"] == 1
    assert row["claimed_by"] is None
    assert row["lease_until"] is None
    last = events(db, task_id)[-1]
    assert last["kind"] == "requeued"
    assert last["detail"].startswith("previous attempt crashed: lease expired")
    assert heartbeat(db, task_id) is False
    assert call(db, "task_reap()") == 0
    assert claim(db, agent)["attempt"] == 2


# 5
def test_reap_fails_expired_task_at_max_attempts(db, connect, agent):
    task_id = enqueue(db, agent, max_attempts=1)
    claim(db, agent)
    call(db, "task_start(%s, %s)", task_id, CLAIMER)
    expire(db, task_id)
    ears = listener(connect, "agent_task_events")

    assert call(db, "task_reap()") == 1

    assert received(ears, "agent_task_events", task_id)
    row = task(db, task_id)
    assert row["status"] == "failed"
    assert "lease expired" in row["error"]
    assert row["lease_until"] is None
    assert events(db, task_id)[-1]["kind"] == "failed"
    assert claim(db, agent)["id"] is None
    assert call(db, "task_reap()") == 0


# 6
def test_task_crashed_requeues_then_fails_at_max(db, connect, agent):
    task_id = enqueue(db, agent, max_attempts=2)
    claim(db, agent)
    call(db, "task_start(%s, %s)", task_id, CLAIMER)
    channel = f"agent_tasks_{agent}"
    ears = listener(connect, channel)

    # Only the current claimer may report a crash.
    assert call(db, "task_crashed(%s, %s, %s)", task_id, "host:other", "x") is False
    assert task(db, task_id)["status"] == "running"

    assert call(db, "task_crashed(%s, %s, %s)", task_id, CLAIMER, "exit 3") is True
    assert received(ears, channel, task_id)
    assert task(db, task_id)["status"] == "queued"
    last = events(db, task_id)[-1]
    assert last["kind"] == "requeued"
    assert last["detail"] == "previous attempt crashed: exit 3"

    assert claim(db, agent)["attempt"] == 2
    assert call(db, "task_crashed(%s, %s, %s)", task_id, CLAIMER, "exit 4") is True
    row = task(db, task_id)
    assert row["status"] == "failed"
    assert row["error"] == "exit 4"
    last = events(db, task_id)[-1]
    assert (last["kind"], last["detail"]) == ("failed", "exit 4")
    assert call(db, "task_crashed(%s, %s, %s)", task_id, CLAIMER, "again") is False


# 7
def test_finish_done_and_blocked_write_event_and_notify(db, connect, agent):
    ears = listener(connect, "agent_task_events")
    for status, result, url, error in (
        ("done", "all good", "https://example.invalid/pr/1", None),
        ("blocked", None, None, "need a decision"),
    ):
        task_id = enqueue(db, agent, title=status)
        claim(db, agent)
        call(db, "task_start(%s, %s)", task_id, CLAIMER)

        assert call(db, "task_finish(%s, %s, %s, %s, %s, %s)",
                    task_id, agent, status, result, url, error) is True

        assert received(ears, "agent_task_events", task_id)
        row = task(db, task_id)
        assert row["status"] == status
        assert (row["result"], row["result_url"], row["error"]) == (result, url, error)
        assert row["lease_until"] is None
        last = events(db, task_id)[-1]
        assert (last["kind"], last["actor"]) == (status, agent)
        assert last["detail"] == (result or error)
        assert last["seen_by_creator"] is False

        # A finished task cannot be finished again.
        assert call(db, "task_finish(%s, %s, 'failed', NULL, NULL, 'late')",
                    task_id, agent) is False
        assert task(db, task_id)["status"] == status


# 7b: invalid status is rejected
def test_finish_rejects_other_statuses(db, agent):
    task_id = enqueue(db, agent)
    claim(db, agent)
    try:
        call(db, "task_finish(%s, %s, 'queued', NULL, NULL, NULL)", task_id, agent)
    except Exception as exc:
        assert "invalid finish status" in str(exc)
    else:
        raise AssertionError("task_finish accepted status 'queued'")
    assert task(db, task_id)["status"] == "claimed"


# 8
def test_retry_from_blocked_and_cancel_from_running(db, connect, agent):
    task_id = enqueue(db, agent)
    claim(db, agent)
    call(db, "task_finish(%s, %s, 'blocked', NULL, NULL, 'which way?')", task_id, agent)
    channel = f"agent_tasks_{agent}"
    ears = listener(connect, channel)

    assert call(db, "task_retry(%s, %s, %s)", task_id, CREATOR, "go left") is True

    assert received(ears, channel, task_id)
    row = task(db, task_id)
    assert row["status"] == "queued"
    assert row["brief"].startswith("the brief")
    assert "go left" in row["brief"]
    assert row["max_attempts"] == row["attempt"] + 1 == 2
    assert (row["error"], row["claimed_by"]) == (None, None)
    assert events(db, task_id)[-1]["kind"] == "retried"
    assert call(db, "task_retry(%s, %s, 'x')", task_id, CREATOR) is False

    claim(db, agent)
    call(db, "task_start(%s, %s)", task_id, CLAIMER)
    assert call(db, "task_cancel(%s, %s)", task_id, CREATOR) is True
    assert task(db, task_id)["status"] == "cancelled"
    assert events(db, task_id)[-1]["kind"] == "cancelled"
    assert heartbeat(db, task_id) is False
    assert call(db, "task_finish(%s, %s, 'done', 'late', NULL, NULL)", task_id, agent) is False
    assert call(db, "task_cancel(%s, %s)", task_id, CREATOR) is False
    assert task(db, task_id)["status"] == "cancelled"

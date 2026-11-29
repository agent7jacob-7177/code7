"""Tests for sql/003_chat_notify.sql and dispatcher/inbox.py (fake INBOX_CMDs, no model)."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from conftest import DSN, SCHEMA, SQL_DIR

INBOX = Path(__file__).resolve().parent.parent / "dispatcher" / "inbox.py"

# Same shape as public.chat_messages, minus columns the code never touches.
TABLE = """
CREATE TABLE IF NOT EXISTS chat_messages (
  identifier serial PRIMARY KEY,
  sender varchar, receiver varchar, message text,
  read_status boolean DEFAULT false,
  task_state varchar DEFAULT 'PENDING',
  message_timestamp timestamp DEFAULT CURRENT_TIMESTAMP)
"""

# Marks the batch read and records it, like a well-behaved model run.
MARK = ('echo "$INBOX_IDS" >> {runs}; psql "$PG_DSN" -X -w -q -v ON_ERROR_STOP=1 -c '
        '"UPDATE chat_messages SET read_status = true '
        "WHERE identifier = ANY(string_to_array('$INBOX_IDS', ',')::int[])\"")


def wait_for(condition, timeout, what):
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.05)


@pytest.fixture
def chat(connect):
    conn = connect()
    conn.execute(TABLE)
    conn.execute((SQL_DIR / "003_chat_notify.sql").read_text())
    conn.execute("TRUNCATE chat_messages RESTART IDENTITY")
    return conn


def send(conn, sender, receiver, message="hello", **cols):
    names = ["sender", "receiver", "message", *cols]
    query = sql.SQL("INSERT INTO chat_messages ({}) VALUES ({}) RETURNING identifier").format(
        sql.SQL(", ").join(map(sql.Identifier, names)),
        sql.SQL(", ").join([sql.Placeholder()] * len(names)))
    return conn.execute(query, (sender, receiver, message, *cols.values())).fetchone()["identifier"]


def unread(conn):
    return [r["identifier"] for r in conn.execute(
        "SELECT identifier FROM chat_messages WHERE NOT read_status ORDER BY 1")]


def runs(path):
    return [line.split(",") for line in path.read_text().split()] if path.exists() else []


@pytest.fixture
def start(agent, tmp_path):
    started = []

    def factory(cmd, **extra):
        err = tmp_path / f"inbox{len(started)}.err"
        env = dict(os.environ, AGENT=agent, INBOX_CMD=cmd, INBOX_DIR=str(tmp_path / "inbox"),
                   PG_DSN=make_conninfo(DSN, options=f"-c search_path={SCHEMA}"),
                   INBOX_DEBOUNCE_S="1")
        env.update(extra)
        with open(err, "wb") as out:
            proc = subprocess.Popen([sys.executable, str(INBOX)], env=env, stdout=out, stderr=out)
        started.append((proc, err))

        def ready():
            assert proc.poll() is None, err.read_text()
            return "listening on" in err.read_text()
        wait_for(ready, 20, "the inbox to listen")
        return proc, err

    yield factory
    for proc, err in started:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        print(err.read_text())


# -- trigger

def test_trigger_notifies_receiver_channel(chat, connect, agent):
    listener = connect()
    listener.execute(sql.SQL("LISTEN {}").format(sql.Identifier(f"chat_messages_{agent}")))
    wanted = send(chat, "peer", agent)
    send(chat, "peer", agent, read_status=True)
    send(chat, "peer", agent, task_state="heartbeat")
    send(chat, agent, agent)
    send(chat, "peer", "somebody_else")
    got = [n.payload for n in listener.notifies(timeout=2)]
    assert got == [str(wanted)]


def test_trigger_sql_is_rerunnable(chat):
    chat.execute((SQL_DIR / "003_chat_notify.sql").read_text())
    count = chat.execute("SELECT count(*) AS n FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
                         " JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s"
                         " AND t.tgname = 'chat_messages_notify'", (SCHEMA,)).fetchone()["n"]
    assert count == 1


# -- listener

def test_push_burst_is_one_run_and_fast(chat, agent, tmp_path, start):
    log = tmp_path / "runs"
    start(MARK.format(runs=log))
    time.sleep(1.5)  # let the empty start-up catch-up pass
    t0 = time.monotonic()
    ids = [send(chat, "peer", agent, f"m{i}") for i in range(3)]
    wait_for(lambda: not unread(chat), 15, "the burst to be read")
    elapsed = time.monotonic() - t0
    assert runs(log) == [[str(i) for i in ids]]
    assert elapsed < 6, elapsed  # debounce 1 s + worker, vs ~5 min for the cron


def test_catch_up_on_start_and_floor(chat, agent, tmp_path, start):
    old = send(chat, "peer", agent, "backlog")
    new = send(chat, "peer", agent, "missed while down")
    log = tmp_path / "runs"
    start(MARK.format(runs=log), INBOX_MIN_ID=str(old))
    wait_for(lambda: unread(chat) == [old], 15, "the catch-up run")
    assert runs(log) == [[str(new)]]


def test_batch_size_splits_runs(chat, agent, tmp_path, start):
    ids = [send(chat, "peer", agent, f"m{i}") for i in range(7)]
    log = tmp_path / "runs"
    start(MARK.format(runs=log), INBOX_MAX_BATCH="5")
    wait_for(lambda: not unread(chat), 20, "all read")
    assert runs(log) == [[str(i) for i in ids[:5]], [str(i) for i in ids[5:]]]


def test_message_left_unread_is_given_up_after_max_tries(chat, agent, tmp_path, start):
    log = tmp_path / "runs"
    _, err = start(f'echo "$INBOX_IDS" >> {log}', INBOX_MAX_TRIES="2")
    mid = send(chat, "peer", agent)
    wait_for(lambda: "skipping it until restart" in err.read_text(), 20, "give-up")
    send(chat, "peer2", agent, "unrelated")  # wakes it again, must not retry mid
    wait_for(lambda: len(runs(log)) >= 4, 15, "the second message's two runs")
    time.sleep(2)
    assert runs(log) == [[str(mid)], [str(mid)], [str(mid + 1)], [str(mid + 1)]]


def test_sender_rate_limit_defers_extra_messages(chat, agent, tmp_path, start):
    log = tmp_path / "runs"
    _, err = start(MARK.format(runs=log), INBOX_SENDER_LIMIT="2", INBOX_SENDER_WINDOW_S="3600")
    a = [send(chat, "chatty", agent, f"m{i}") for i in range(3)]
    b = send(chat, "quiet", agent)
    wait_for(lambda: unread(chat) == [a[2]], 15, "all but the third chatty message")
    time.sleep(2)
    assert unread(chat) == [a[2]]
    assert sorted(sum(runs(log), [])) == sorted(map(str, [a[0], a[1], b]))
    assert "rate limit" in err.read_text()


def test_worker_timeout_is_killed(chat, agent, tmp_path, start):
    pidf = tmp_path / "pid"
    _, err = start(f"echo $$ > {pidf}; exec sleep 300", INBOX_MAX_RUNTIME_S="2",
                   INBOX_MAX_TRIES="1")
    send(chat, "peer", agent)
    wait_for(lambda: "timeout" in err.read_text(), 15, "the timeout")
    pid = int(wait_for(lambda: pidf.exists() and pidf.read_text().strip(), 5, "pid"))
    wait_for(lambda: not Path(f"/proc/{pid}").exists() or
             Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z",
             15, "the worker to die")


def test_reconnects_and_catches_up(chat, connect, agent, tmp_path, start):
    log = tmp_path / "runs"
    app = f"inbox_test_{os.getpid()}"
    proc, err = start(MARK.format(runs=log), PG_DSN=make_conninfo(
        DSN, options=f"-c search_path={SCHEMA}", application_name=app))
    admin = connect()
    admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                  "WHERE application_name = %s", (app,))
    mid = send(chat, "peer", agent)  # likely sent while it is disconnected
    wait_for(lambda: not unread(chat), 30, "the message after reconnect")
    assert [str(mid)] in runs(log)
    assert proc.poll() is None

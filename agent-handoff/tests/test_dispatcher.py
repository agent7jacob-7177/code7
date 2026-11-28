"""Tests for dispatcher/: the daemon runs in a subprocess with fake RUN_CMDs."""
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from psycopg.conninfo import make_conninfo

from conftest import DSN, SCHEMA
from test_sql import call, enqueue, events, task

DISPATCHER_DIR = Path(__file__).resolve().parent.parent / "dispatcher"
sys.path.insert(0, str(DISPATCHER_DIR))
import probes  # noqa: E402

HEARTBEAT_S = 2
APP_NAME = f"dispatcher_test_{os.getpid()}"
FINISH = ('psql "$PG_DSN" -X -w -v ON_ERROR_STOP=1 -c "SELECT task_finish('
          "$AGENT_TASK_ID, '$AGENT', 'done', 'all good', 'https://example.invalid/pr/1', NULL)\"")


def wait_for(condition, timeout, what):
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.05)


def wait_status(db, task_id, status, timeout=30):
    def check():
        row = task(db, task_id)
        return row if row["status"] == status else None
    return wait_for(check, timeout, f"task {task_id} to be {status}")


def pids_in(path, count):
    def check():
        words = path.read_text().split() if path.exists() else []
        return [int(w) for w in words] if len(words) == count else None
    return wait_for(check, 20, f"{count} pids in {path}")


def alive(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] not in ("Z", "X")


@pytest.fixture
def start(db, agent, tmp_path):
    """Start a dispatcher with a fake RUN_CMD; wait until it is listening."""
    started = []

    def factory(run_cmd, **extra):
        err = tmp_path / f"dispatcher{len(started)}.err"
        env = dict(os.environ, AGENT=agent, RUN_CMD=run_cmd,
                   PG_DSN=make_conninfo(DSN, options=f"-c search_path={SCHEMA}",
                                        application_name=APP_NAME),
                   TASK_DIR=str(tmp_path / "tasks"), LOG_PATH=str(tmp_path / "agent.log"),
                   HEARTBEAT_S=str(HEARTBEAT_S), MAX_RUNTIME_S="600")
        env.update(extra)
        with open(err, "wb") as out:
            proc = subprocess.Popen([sys.executable, str(DISPATCHER_DIR / "dispatcher.py")],
                                    env=env, stdout=out, stderr=out)
        started.append((proc, err))

        def ready():
            assert proc.poll() is None, err.read_text()
            return "listening on" in err.read_text()
        wait_for(ready, 20, "the dispatcher to listen")
        return proc

    yield factory
    for proc, err in started:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        print(err.read_text())  # shown by pytest when a test fails


@pytest.fixture
def pidfile(tmp_path):
    """A file for worker pids; anything still alive is killed after the test."""
    path = tmp_path / "pids"
    yield path
    for word in path.read_text().split() if path.exists() else []:
        if alive(int(word)):
            os.kill(int(word), signal.SIGKILL)


def test_success_writes_brief_and_log_and_finishes(db, agent, tmp_path, start):
    start(f"echo brief={{brief}} workdir={{workdir}}; pwd; sleep 3; {FINISH}")
    workdir = tmp_path / "work dir"  # the space checks placeholder quoting
    workdir.mkdir()
    task_id = call(db, "task_enqueue(%s, %s, 'title', 'the brief', %s)",
                   "test_creator", agent, str(workdir))

    row = wait_status(db, task_id, "done")

    assert (row["result"], row["attempt"]) == ("all good", 1)
    brief = tmp_path / "tasks" / f"{task_id}.md"
    text = brief.read_text()
    assert text.startswith("the brief\n")
    assert "mcp__postgres__execute_sql" in text
    assert (f"SELECT task_finish({task_id}, '{agent}', 'done', '<summary>', "
            "'<pr url>', NULL)") in text
    assert f"SELECT task_finish({task_id}, '{agent}', 'blocked', NULL, NULL, '<reason>')" in text
    assert "psql -X -w -h " in text
    assert "password" not in text.lower()
    log_file = brief.with_suffix(".log")
    wait_for(lambda: "(1 row)" in log_file.read_text(), 10, "worker output")
    output = log_file.read_text()
    assert f"brief={brief} workdir={workdir}" in output
    assert f"\n{workdir}\n" in output
    assert [e["kind"] for e in events(db, task_id) if e["kind"] != "heartbeat_state"] == [
        "created", "claimed", "running", "done"]


def test_psql_fallback_in_brief_footer_works(db, agent, start):
    # Run the footer's own psql line, filled in as a worker would.
    start("grep -E '^ +(PGOPTIONS=.* )?psql ' {brief} "
          "| sed -e 's/<summary>/via footer/' -e 's/<pr url>/none/' | bash")
    task_id = enqueue(db, agent)

    row = wait_status(db, task_id, "done")

    assert (row["result"], row["result_url"]) == ("via footer", "none")


def test_crash_is_requeued_then_failed_on_attempt_2(db, agent, start):
    start("echo boom; exit 3")
    task_id = enqueue(db, agent, max_attempts=2)

    row = wait_status(db, task_id, "failed")

    assert row["attempt"] == 2
    assert row["error"].startswith("worker exited 3; tail: ")
    assert row["error"].endswith("boom")
    assert row["error"].count("boom") == 1  # only this attempt's output
    history = events(db, task_id)
    assert [e["kind"] for e in history if e["kind"] != "heartbeat_state"] == [
        "created", "claimed", "running", "requeued", "claimed", "running", "failed"]
    requeued = next(e for e in history if e["kind"] == "requeued")
    assert requeued["detail"].startswith("previous attempt crashed: worker exited 3")


def test_exit_0_without_task_finish_is_a_crash(db, agent, start):
    start("true")
    task_id = enqueue(db, agent, max_attempts=1)

    assert wait_status(db, task_id, "failed")["error"].startswith("worker exited 0")


def test_missing_workdir_is_a_crash(db, agent, tmp_path, start):
    start("true")
    task_id = call(db, "task_enqueue(%s, %s, 't', 'b', %s)",
                   "test_creator", agent, str(tmp_path / "missing"))

    row = wait_status(db, task_id, "failed")

    assert row["error"].startswith("could not start worker")


def test_cancel_kills_the_worker(db, agent, start, pidfile):
    # A plain child, plus one under `timeout`, which leaves the process group.
    start(f"sleep 999 & echo $! >> {pidfile}; timeout 999 sleep 999 & echo $! >> {pidfile}; "
          f"echo $$ >> {pidfile}; wait")
    task_id = enqueue(db, agent)
    pids = pids_in(pidfile, 3)
    wait_status(db, task_id, "running")

    assert call(db, "task_cancel(%s, %s)", task_id, "test_creator") is True

    wait_for(lambda: not any(map(alive, pids)), 70, "the worker to be killed")
    assert task(db, task_id)["status"] == "cancelled"
    # The dispatcher is free for the next task.
    second = enqueue(db, agent)
    wait_status(db, second, "running", timeout=15)
    call(db, "task_cancel(%s, %s)", second, "test_creator")


def test_worker_ignoring_sigterm_is_sigkilled(db, agent, start, pidfile):
    start(f"trap '' TERM; echo $$ >> {pidfile}; exec sleep 999")
    task_id = enqueue(db, agent)
    (pid,) = pids_in(pidfile, 1)
    wait_status(db, task_id, "running")

    call(db, "task_cancel(%s, %s)", task_id, "test_creator")

    wait_for(lambda: not alive(pid), 30, "SIGKILL")


def test_max_runtime_stops_the_worker(db, agent, start):
    # MAX_RUNTIME_S is enforced even if RUN_CMD does not use `timeout`.
    start("sleep 999", MAX_RUNTIME_S="2")
    task_id = enqueue(db, agent, max_attempts=1)

    row = wait_status(db, task_id, "failed")

    assert row["error"].startswith("exceeded MAX_RUNTIME_S=2")


def test_notify_wakes_the_dispatcher_within_2s(db, agent, start, pidfile):
    start(f"echo $$ >> {pidfile}; {FINISH}")
    time.sleep(3)  # idle: the next poll is a minute away

    began = time.monotonic()
    task_id = enqueue(db, agent)
    pids_in(pidfile, 1)
    latency = time.monotonic() - began

    assert latency < 2, f"worker started after {latency:.2f}s"
    wait_status(db, task_id, "done")


def test_sigterm_requeues_the_running_task(db, agent, start, pidfile):
    dispatcher = start(f"echo $$ >> {pidfile}; exec sleep 999")
    task_id = enqueue(db, agent)
    (pid,) = pids_in(pidfile, 1)
    wait_status(db, task_id, "running")

    dispatcher.send_signal(signal.SIGTERM)

    assert dispatcher.wait(timeout=20) == 0
    assert not alive(pid)
    row = task(db, task_id)
    assert (row["status"], row["attempt"], row["claimed_by"]) == ("queued", 1, None)
    last = events(db, task_id)[-1]
    assert last["kind"] == "requeued"
    assert last["detail"].startswith("previous attempt crashed: dispatcher stopped")


def test_heartbeat_reports_progress_and_extends_lease(db, agent, tmp_path, start):
    recent = (datetime.now() - timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
    (tmp_path / "agent.log").write_text(f"{recent},000 INFO x: API call #3: model=m in=1000\n")
    start("sleep 999")
    task_id = enqueue(db, agent)

    row = wait_for(lambda: (r := task(db, task_id))["heartbeat_at"] and r, 20, "a heartbeat")

    progress = row["progress"]
    assert set(progress) == {"state", "last_model_call_age_s", "gradle", "emulator",
                             "branch", "dirty"}
    assert progress["state"] == "working"
    assert 30 <= progress["last_model_call_age_s"] < 120
    first = row["heartbeat_at"]
    wait_for(lambda: task(db, task_id)["heartbeat_at"] > first, 10, "the next heartbeat")
    call(db, "task_cancel(%s, %s)", task_id, "test_creator")


def test_lost_db_connection_reconnects_and_keeps_the_worker(db, agent, start, pidfile):
    start(f"echo $$ >> {pidfile}; exec sleep 999")
    task_id = enqueue(db, agent)
    (pid,) = pids_in(pidfile, 1)
    wait_status(db, task_id, "running")

    dropped = db.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                         "WHERE application_name = %s", (APP_NAME,)).fetchall()
    assert len(dropped) == 1
    since = db.execute("SELECT clock_timestamp() AS at").fetchone()["at"]

    wait_for(lambda: (at := task(db, task_id)["heartbeat_at"]) and at > since, 30,
             "a heartbeat after reconnecting")
    assert alive(pid)
    assert (task(db, task_id)["status"], task(db, task_id)["attempt"]) == ("running", 1)
    call(db, "task_cancel(%s, %s)", task_id, "test_creator")
    wait_for(lambda: not alive(pid), 30, "the worker to be killed")


def test_worker_may_finish_up_after_task_finish(db, agent, tmp_path, start):
    marker = tmp_path / "finished_up"
    start(f"{FINISH}; sleep {HEARTBEAT_S * 3}; touch {marker}")
    task_id = enqueue(db, agent)

    wait_for(marker.exists, 30, "the worker to exit by itself")

    assert task(db, task_id)["status"] == "done"


def test_last_model_call_age(tmp_path):
    log = tmp_path / "agent.log"
    assert probes.last_model_call_age_s(log) is None
    log.write_text("2026-01-01 10:00:00,000 INFO a: API call #1: model=m\n"
                   "2026-01-01 10:01:00,000 INFO a: API call #2: model=m\n"
                   "2026-01-01 10:05:00,000 INFO a: something else\n"
                   "API call #9 on a line without a timestamp\n")
    now = datetime(2026, 1, 1, 10, 6).timestamp()
    assert probes.last_model_call_age_s(log, now=now) == 300


def test_tail_lines_starts_at_offset(tmp_path):
    path = tmp_path / "w.log"
    path.write_bytes(b"old\nnew 1\n\xff new 2\n")
    assert probes.tail_lines(path, 5, start=4) == ["new 1", "� new 2"]
    assert probes.tail_lines(path, 1) == ["� new 2"]
    assert probes.tail_lines(tmp_path / "missing", 5) == []


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_git_status(tmp_path):
    assert probes.git_status(str(tmp_path)) == (None, None)
    subprocess.run(["git", "init", "-q", "-b", "topic", str(tmp_path)], check=True)
    (tmp_path / "a").write_text("a")
    assert probes.git_status(str(tmp_path)) == ("topic", 1)

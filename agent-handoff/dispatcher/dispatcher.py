#!/usr/bin/env python3
"""Per-host task dispatcher: runs one queued agent_tasks row at a time.

Configured from the environment (see README.md). It LISTENs on
agent_tasks_<AGENT>, claims a task, runs RUN_CMD on its brief, keeps the lease
alive while the worker lives, and reports a worker that exits without calling
task_finish as crashed, so the task is re-queued or failed.
"""
import logging
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def inline_service(dsn):
    """Expand ``service=NAME`` from ~/.pg_service.conf into explicit parameters.

    psycopg only fails over across hosts it can see itself: with a host list
    hidden inside a libpq service file it keeps retrying the first host. Since
    agent_db is a Patroni cluster, inline the service before connecting.
    """
    import configparser
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    params = conninfo_to_dict(dsn)
    name = params.pop("service", None)
    if not name:
        return dsn
    parser = configparser.ConfigParser(interpolation=None)
    parser.read([os.environ.get("PGSERVICEFILE", os.path.expanduser("~/.pg_service.conf"))])
    if not parser.has_section(name):
        return dsn
    merged = dict(parser[name])
    merged.update(params)
    return make_conninfo("", **merged)

import probes

POLL_S = 60            # reap and look for work this often without a NOTIFY
HEARTBEAT_S = 60       # HEARTBEAT_S in the environment overrides it (tests)
ACTIVE_S = 10 * 60     # "working": log growth or a model call this recent
KILL_GRACE_S = 8       # SIGTERM to SIGKILL
FINISH_GRACE_S = 120   # time to exit after the worker reports done or blocked
TICK_S = 0.5           # how quickly a worker exit or SIGTERM is noticed
RECONNECT_S = 5

log = logging.getLogger("dispatcher")


@dataclass
class Config:
    agent: str
    dsn: str
    run_cmd: str
    max_runtime_s: int
    task_dir: Path
    log_path: Path
    heartbeat_s: float

    @classmethod
    def from_env(cls, env):
        missing = [k for k in ("AGENT", "PG_DSN", "RUN_CMD") if not env.get(k)]
        if missing:
            raise SystemExit("missing environment variables: " + ", ".join(missing))
        return cls(
            agent=env["AGENT"],
            dsn=env["PG_DSN"],
            run_cmd=env["RUN_CMD"],
            max_runtime_s=int(env.get("MAX_RUNTIME_S") or 10800),
            task_dir=Path(env.get("TASK_DIR") or "~/.hermes/tasks").expanduser(),
            log_path=Path(env.get("LOG_PATH") or "~/.hermes/logs/agent.log").expanduser(),
            heartbeat_s=float(env.get("HEARTBEAT_S") or HEARTBEAT_S),
        )


@dataclass
class Worker:
    task_id: int
    proc: subprocess.Popen
    workdir: str
    log_file: Path
    log_start: int               # where this attempt's output begins
    log_size: int
    started: float
    next_heartbeat: float
    grew_at: float = None
    finish_deadline: float = None
    stop_reason: str = None      # set when the dispatcher stops the worker


def psql_command(info, task_id, agent):
    """Shell form of task_finish, for workers without the postgres MCP tool."""
    params = info.get_parameters()
    env = ""
    if params.get("options"):
        env = f"PGOPTIONS={shlex.quote(params['options'])} "
    port = f" -p {info.port}" if info.port != 5432 else ""
    return (f"{env}psql -X -w -h {shlex.quote(info.host)}{port} -U {shlex.quote(info.user)} "
            f"-d {shlex.quote(info.dbname)} -c \"SELECT task_finish({task_id}, "
            f"'{agent}', 'done', '<summary>', '<pr url>', NULL)\"")


def footer(info, task_id, agent):
    done = f"SELECT task_finish({task_id}, '{agent}', 'done', '<summary>', '<pr url>', NULL)"
    blocked = f"SELECT task_finish({task_id}, '{agent}', 'blocked', NULL, NULL, '<reason>')"
    return f"""

---
## Task {task_id}: how to finish

This is task {task_id}, assigned to {agent}. Before you exit you MUST record the
outcome. A task left unfinished counts as a crash and may be run again.

When the work is complete, run this with the `mcp__postgres__execute_sql` tool:

    {done}

If you cannot continue without a decision or help, run this instead, giving the
reason:

    {blocked}

If you do not have `mcp__postgres__execute_sql`, use psql in the terminal:

    {psql_command(info, task_id, agent)}

For a blocked task, replace the SELECT with the 'blocked' one above. Use NULL
(without quotes) if there is no PR url. Inside the SQL strings, write ' as '';
with psql also leave out the characters " $ ` and \\.
"""


class Dispatcher:
    def __init__(self, config):
        self.config = config
        self.claimer = f"{socket.gethostname()}:{os.getpid()}"
        self.channel = f"agent_tasks_{config.agent}"
        self.conn = None
        self.worker = None
        self.stopping = False
        self.wake = True          # look for work now
        self.next_poll = 0.0

    # -- database

    def connect(self):
        self.conn = psycopg.connect(inline_service(self.config.dsn), autocommit=True,
                                    row_factory=dict_row, connect_timeout=10)
        self.conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(self.channel)))
        self.wake = True          # notifications may have been missed
        log.info("listening on %s as %s", self.channel, self.claimer)

    def disconnect(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def call(self, function, *args):
        """Call a task_* function that returns a single value."""
        query = sql.SQL("SELECT {}({}) AS v").format(
            sql.Identifier(function),
            sql.SQL(", ").join([sql.Placeholder()] * len(args)))
        return self.conn.execute(query, args).fetchone()["v"]

    def status(self, task_id):
        row = self.conn.execute(
            "SELECT status FROM agent_tasks WHERE id = %s", (task_id,)).fetchone()
        return row["status"] if row else None

    # -- worker

    def launch(self):
        task = self.conn.execute("SELECT * FROM task_claim(%s, %s)",
                                 (self.config.agent, self.claimer)).fetchone()
        if task["id"] is None:
            return
        task_id = task["id"]
        log.info("claimed task %s (attempt %s)", task_id, task["attempt"])
        try:
            self.start_worker(task)
        except (OSError, ValueError) as exc:
            log.error("task %s: could not start worker: %s", task_id, exc)
            self.call("task_crashed", task_id, self.claimer, f"could not start worker: {exc}")
            self.wake = True

    def start_worker(self, task):
        config, task_id = self.config, task["id"]
        config.task_dir.mkdir(parents=True, exist_ok=True)
        brief_file = (config.task_dir / f"{task_id}.md").resolve()
        log_file = brief_file.with_suffix(".log")
        brief_file.write_text(
            task["brief"].rstrip() + footer(self.conn.info, task_id, config.agent),
            encoding="utf-8")
        workdir = os.path.expanduser(task["workdir"] or "~")
        # Not str.format: shell commands use braces of their own.
        command = (config.run_cmd
                   .replace("{brief}", shlex.quote(str(brief_file)))
                   .replace("{workdir}", shlex.quote(workdir)))
        env = dict(os.environ, MAX_RUNTIME_S=str(config.max_runtime_s),
                   AGENT_TASK_ID=str(task_id))
        with open(log_file, "ab") as out:
            out.write(f"=== task {task_id} attempt {task['attempt']} "
                      f"{time.strftime('%Y-%m-%d %H:%M:%S')} ===\n".encode())
            out.flush()
            log_start = out.tell()
            if not self.call("task_start", task_id, self.claimer):
                log.info("task %s is no longer ours; not starting it", task_id)
                self.wake = True
                return
            proc = subprocess.Popen(
                ["bash", "-c", command], cwd=workdir, env=env,
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                start_new_session=True)
        now = time.monotonic()
        self.worker = Worker(task_id, proc, workdir, log_file, log_start, log_start,
                             started=now, next_heartbeat=now + config.heartbeat_s)
        log.info("task %s: worker pid %s, log %s", task_id, proc.pid, log_file)

    def kill_worker(self):
        """SIGTERM the worker and everything it started, then SIGKILL stragglers."""
        proc = self.worker.proc
        seen = probes.process_tree(proc.pid)
        signal_all(seen, signal.SIGTERM)
        deadline = time.monotonic() + KILL_GRACE_S
        while time.monotonic() < deadline:
            proc.poll()
            # `seen` keeps track of children that lose their parent link.
            alive = probes.process_tree(proc.pid) | {p for p in seen if is_alive(p)}
            if not alive:
                break
            seen |= alive
            time.sleep(0.1)
        else:
            signal_all(alive, signal.SIGKILL)
        proc.wait()

    def progress(self):
        worker, now = self.worker, time.monotonic()
        size = probes.file_size(worker.log_file)
        if size > worker.log_size:
            worker.log_size, worker.grew_at = size, now
        age = probes.last_model_call_age_s(self.config.log_path)
        gradle = probes.gradle_running()  # a long, quiet ./gradlew build is still work
        working = ((worker.grew_at is not None and now - worker.grew_at < ACTIVE_S)
                   or (age is not None and age < ACTIVE_S) or gradle)
        branch, dirty = probes.git_status(worker.workdir)
        return {"state": "working" if working else "idle", "last_model_call_age_s": age,
                "gradle": gradle, "emulator": probes.emulator_up(),
                "branch": branch, "dirty": dirty}

    def heartbeat(self):
        worker = self.worker
        if self.call("task_heartbeat", worker.task_id, self.claimer, Jsonb(self.progress())):
            return
        status = self.status(worker.task_id)
        if status in ("done", "blocked"):
            # The worker reported its outcome: let it exit by itself.
            if worker.finish_deadline is None:
                worker.finish_deadline = time.monotonic() + FINISH_GRACE_S
            elif time.monotonic() >= worker.finish_deadline:
                log.warning("task %s is %s but the worker is still alive; stopping it",
                            worker.task_id, status)
                worker.stop_reason = f"still running after {status}"
                self.kill_worker()
        else:
            log.warning("task %s is no longer ours (status %s); stopping the worker",
                        worker.task_id, status)
            worker.stop_reason = f"lost the task (status {status})"
            self.kill_worker()

    def supervise(self):
        worker, now = self.worker, time.monotonic()
        if worker.proc.poll() is None:
            if now - worker.started >= self.config.max_runtime_s:
                worker.stop_reason = f"exceeded MAX_RUNTIME_S={self.config.max_runtime_s}"
                log.warning("task %s %s", worker.task_id, worker.stop_reason)
                self.kill_worker()
            elif now >= worker.next_heartbeat:
                worker.next_heartbeat = now + self.config.heartbeat_s
                self.heartbeat()
        if worker.proc.poll() is not None:
            self.reap_worker()

    def reap_worker(self):
        """Record the end of a worker that has exited.

        If the database is unreachable this raises and self.worker is kept, so
        it is tried again after reconnecting.
        """
        worker = self.worker
        if self.status(worker.task_id) not in ("done", "blocked"):
            self.kill_worker()  # leftovers must not overlap the next attempt
        tail = "\n".join(probes.tail_lines(worker.log_file, 5, start=worker.log_start))
        reason = worker.stop_reason or f"worker exited {worker.proc.returncode}"
        reason = f"{reason}; tail: {tail[-2000:]}".replace("\x00", "")
        # A no-op (false) if the task was finished or cancelled.
        if self.call("task_crashed", worker.task_id, self.claimer, reason):
            log.warning("task %s crashed: %s", worker.task_id, reason)
        log.info("task %s: worker exited %s, status %s", worker.task_id,
                 worker.proc.returncode, self.status(worker.task_id))
        self.worker = None
        self.wake = True

    # -- main loop

    def stop(self, signum, _frame):
        # Only set a flag: the main loop does the work outside the handler.
        self.stopping = True

    def step(self):
        if self.worker:
            self.supervise()
        now = time.monotonic()
        if self.wake or now >= self.next_poll:
            self.wake = False
            self.next_poll = now + POLL_S
            # After the heartbeat above, so we don't reap our own live task.
            self.call("task_reap")
            if not self.worker and not self.stopping:
                self.launch()
        if not self.wake and not self.stopping:
            for _ in self.conn.notifies(timeout=TICK_S, stop_after=1):
                self.wake = True

    def shutdown(self):
        """Stop the worker and re-queue its task (fails it on the last attempt)."""
        if not self.worker:
            return
        worker = self.worker
        if worker.proc.poll() is None:
            worker.stop_reason = "dispatcher stopped"
        self.kill_worker()
        try:
            if self.conn is None or self.conn.broken:
                self.disconnect()
                self.connect()
            self.reap_worker()
        except psycopg.Error as exc:
            log.error("task %s: not recorded, its lease will expire: %s", worker.task_id, exc)

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        self.connect()  # fail loudly on a bad configuration
        try:
            while not self.stopping:
                try:
                    if self.conn is None:
                        self.connect()
                    self.step()
                except psycopg.OperationalError as exc:
                    # The worker keeps running; its lease covers short outages.
                    log.error("database error, reconnecting: %s", exc)
                    self.disconnect()
                    retry_at = time.monotonic() + RECONNECT_S
                    while not self.stopping and time.monotonic() < retry_at:
                        time.sleep(TICK_S)
        finally:
            try:
                self.shutdown()
            finally:
                self.disconnect()
        log.info("stopped")


def signal_all(pids, signum):
    for pid in pids:
        try:
            os.kill(pid, signum)
        except (ProcessLookupError, PermissionError):
            pass


def is_alive(pid):
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read()
    except OSError:
        return False
    return stat[stat.rindex(b")") + 2:][:1] not in (b"Z", b"X")


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")
    Dispatcher(Config.from_env(os.environ)).run()


if __name__ == "__main__":
    main()

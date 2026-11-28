# agent-handoff

Postgres task queue for handing work between agents. Design and task list:
[docs/PLAN.md](docs/PLAN.md).

- `sql/001_tasks.sql`: `agent_tasks` and the `agent_task_events` audit log.
- `sql/002_functions.sql`: `task_enqueue`, `task_claim`, `task_start`,
  `task_heartbeat`, `task_finish`, `task_crashed`, `task_reap`, `task_retry`,
  `task_cancel`.

## Applying the SQL

The files name no schema: the target comes from `search_path`. Both are safe to
re-run (`CREATE TABLE IF NOT EXISTS` does not alter an existing table). Each
function keeps the `search_path` it was created with, so keep it to the single
target schema.

```sh
PGOPTIONS="-c search_path=$SCHEMA" psql -X -w -v ON_ERROR_STOP=1 -1 \
  -h 10.131.1.219 -U agent07 -d agent_db \
  -f sql/001_tasks.sql -f sql/002_functions.sql
```

Passwords come from `~/.pgpass`; never put them in files or commands.

## Behaviour notes

- `task_claim` returns a row of NULLs when nothing is queued; check `id`.
- The other boolean functions return `false`, changing nothing, if the task's
  state or claimer does not allow the call.
- `blocked` and `failed` tasks can be retried but not cancelled.
- `NOTIFY agent_tasks_<assignee>` is sent on enqueue, re-queue and retry.
  `NOTIFY agent_task_events` is sent when a task becomes done, blocked or failed,
  including failure after a crash or expired lease. The payload is the task id.
  Channels are database-wide, not per schema.

## Tests

```sh
cd agent-handoff && /usr/bin/python3 -m pytest -q
```

Needs psycopg 3, pytest and access to `agent_db`. Tests run in a temporary
`agent_tasks_test_<pid>` schema that is dropped afterwards, and use test-only
agent names so real listeners on assignee channels are not woken. They do send
on the shared `agent_task_events` channel. `PG_TEST_DSN` overrides the
connection string.

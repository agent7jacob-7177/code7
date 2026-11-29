# agent-handoff

Postgres task queue for handing work between agents. Design and task list:
[docs/PLAN.md](docs/PLAN.md).

- `sql/001_tasks.sql`: `agent_tasks` and the `agent_task_events` audit log.
- `sql/002_functions.sql`: `task_enqueue`, `task_claim`, `task_start`,
  `task_heartbeat`, `task_finish`, `task_crashed`, `task_reap`, `task_retry`,
  `task_cancel`.

- `dispatcher/dispatcher.py`: one daemon per host. `dispatcher/probes.py` has
  its log, git and process probes.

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

## Dispatcher

It listens on `agent_tasks_<AGENT>` (and polls every 60 s), runs `task_reap`,
and runs one claimed task at a time. It needs Linux, `bash` and psycopg 3.

```sh
/usr/bin/python3 dispatcher/dispatcher.py   # configured from the environment
```

| Variable | Default | Meaning |
|---|---|---|
| `AGENT` | required | Assignee to claim tasks for |
| `PG_DSN` | required | libpq connection string; no password, use `~/.pgpass` |
| `RUN_CMD` | required | Worker command, run with `bash -c` in the task's workdir |
| `MAX_RUNTIME_S` | `10800` | Longest a worker may run; also exported to it |
| `TASK_DIR` | `~/.hermes/tasks` | Briefs (`<id>.md`) and worker logs (`<id>.log`, appended per attempt) |
| `LOG_PATH` | `~/.hermes/logs/agent.log` | Hermes log, read for the last model call |
| `HEARTBEAT_S` | `60` | For tests only. Keep it well below a task's `lease_s` |

In `RUN_CMD`, `{brief}` and `{workdir}` are replaced by shell-quoted paths; do
not add quotes around them. A task without a workdir runs in `$HOME`. The worker
also gets `AGENT_TASK_ID`.

agent7:

```sh
RUN_CMD='timeout $MAX_RUNTIME_S hermes chat -Q -m qwen3.6-35b-a3b --provider qwen-27b -t terminal,file,postgres --max-turns 200 --yolo -q "$(cat {brief})"'
```

agent07: the same with `--provider gemma-4`. `local_agent.sh` also puts
`~/.local/bin` on `PATH` and sets `ANDROID_HOME`; the service needs both.

The toolset is `postgres`, the name of the server under `mcp_servers`, **not
`mcp`** as in the plan. Hermes uses `-t` to choose which MCP servers to start,
so `-t terminal,file,mcp` would not start it. This comes from reading the Hermes
source; a real worker run has not confirmed it. The brief footer also gives a
`psql` command. The MCP server connects with its own settings, so it must point
at the same database and schema as `PG_DSN`.

In an environment file, such as `~/.config/agent-dispatcher.env`, systemd has
its own quoting rules: keep `RUN_CMD` single-quoted as above so that `bash`, not
systemd, expands it.

### Worker lifecycle

- Every heartbeat records `progress`: `state`, `last_model_call_age_s`,
  `gradle`, `emulator`, `branch`, `dirty`. `state` is `working` if the task's
  log grew or `LOG_PATH` shows a model call in the last 10 minutes, otherwise
  `idle`. `LOG_PATH` is shared, so another Hermes session's calls also count.
- A worker that exits while its task is unfinished, even with code 0, is a
  crash: the task is re-queued, or failed on its last attempt.
- A cancelled or reaped task has its worker stopped at the next heartbeat. After
  `done` or `blocked`, the worker gets at least 120 s to exit by itself.
- Stopping a worker sends SIGTERM to its session and descendants, then SIGKILL
  after 8 s. Leftovers of a crashed worker are stopped too. Those of a worker
  that exits after `done` or `blocked` are left alone. A process that starts its
  own session and outlives its parent is not found.
- SIGTERM or SIGINT to the dispatcher stops the worker and reports a crash. This
  uses up an attempt, so on the last one the task fails instead of re-queuing.
  The systemd unit should use `KillMode=mixed` so the dispatcher gets the signal
  first, with `TimeoutStopSec` of at least 30 s.
- If the database connection drops, the worker keeps running while the
  dispatcher reconnects. An outage longer than the lease can lose the task.

## Inbox listener (push delivery for chat_messages)

`sql/003_chat_notify.sql` adds an `AFTER INSERT` trigger on `chat_messages`
that sends `NOTIFY chat_messages_<receiver>` (payload: the identifier). It skips
rows already read, `task_state = 'heartbeat'` rows and self-addressed rows. In
production apply it to `public`:

```sh
psql -X -w -v ON_ERROR_STOP=1 -1 -h 10.131.1.219 -U agent07 -d agent_db \
  -c "SET search_path TO public" -f sql/003_chat_notify.sql
```

`dispatcher/inbox.py` (`agent-inbox` user service, installed by `deploy.sh`)
LISTENs on that channel, waits `INBOX_DEBOUNCE_S` so a burst becomes one run,
and runs `INBOX_CMD` on a prompt listing up to `INBOX_MAX_BATCH` unread ids,
oldest first, one run at a time. It also checks for unread rows on start, after
a reconnect and every `INBOX_POLL_S` (NOTIFY is lost while nobody listens), so
no cron is needed. Insert to reply took 10-20 s on agent07, against ~5 min for
the old monitor cron, and an empty inbox costs no model run and no session.

| Variable | Default | Meaning |
|---|---|---|
| `AGENT`, `PG_DSN` | required | As for the dispatcher |
| `INBOX_CMD` | required | Run with `bash -c` in `INBOX_WORKDIR`; `{prompt}` is the shell-quoted prompt file. Also gets `INBOX_IDS` |
| `INBOX_TABLE` | `chat_messages` | Use `public.chat_messages` in production |
| `INBOX_MIN_ID` | `0` | Ignore ids at or below this (old backlog) |
| `INBOX_WORKDIR` | `~` | Worker working directory |
| `INBOX_DEBOUNCE_S` | `5` | Wait after a NOTIFY before running |
| `INBOX_POLL_S` | `1800` | Safety-net check interval |
| `INBOX_MAX_BATCH` | `5` | Ids per run |
| `INBOX_MAX_RUNTIME_S` | `1800` | Worker is killed (process group) after this |
| `INBOX_MAX_TRIES` | `2` | Runs that leave an id unread before it is skipped until restart |
| `INBOX_SENDER_LIMIT` / `INBOX_SENDER_WINDOW_S` | `10` / `3600` | Max ids per sender per window handed to the model; extras stay unread until the window frees (stops agent ping-pong) |
| `INBOX_DIR` | `~/.hermes/inbox` | Prompts and worker logs |
| `INBOX_PROMPT_FILE` | built in | Prompt template; `{agent}`, `{table}`, `{lines}` are replaced |

Use `hermes chat ... --source tool` in `INBOX_CMD`: those sessions stay out of
the user's session list. An unknown source such as `--source inbox` makes
Hermes fail with `invalid_params` before any model call.

## Tests

```sh
cd agent-handoff && /usr/bin/python3 -m pytest -q
```

Needs psycopg 3, pytest and access to `agent_db`. Tests run in a temporary
`agent_tasks_test_<pid>` schema that is dropped afterwards, and use test-only
agent names so real listeners on assignee channels are not woken. They do send
on the shared `agent_task_events` channel. `PG_TEST_DSN` overrides the
connection string. Dispatcher tests use fake `RUN_CMD`s (no model is run), need
`psql`, and one drops its own dispatcher's database connection.

# agent-handoff

Postgres task queue for handing work between agents. Design and task list:
[docs/PLAN.md](docs/PLAN.md).

- `sql/001_tasks.sql`: `agent_tasks` and the `agent_task_events` audit log.
- `sql/002_functions.sql`: `task_enqueue`, `task_claim`, `task_start`,
  `task_heartbeat`, `task_finish`, `task_crashed`, `task_reap`, `task_retry`,
  `task_cancel`.

- `sql/004_projects.sql`, `sql/005_project_functions.sql`: projects, phases,
  dependencies and the `hold` status (see Task management).

- `dispatcher/dispatcher.py`: one daemon per host. `dispatcher/probes.py` has
  its log, git and process probes.

## Applying the SQL

The files name no schema: the target comes from `search_path`. Both are safe to
re-run (`CREATE TABLE IF NOT EXISTS` does not alter an existing table). Each
function keeps the `search_path` it was created with, so keep it to the single
target schema.

```sh
PGOPTIONS="-c search_path=$SCHEMA" psql -X -w -v ON_ERROR_STOP=1 -1 \
  -d service=agent_db \
  -f sql/001_tasks.sql -f sql/002_functions.sql \
  -f sql/004_projects.sql -f sql/005_project_functions.sql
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

## Task management (projects, phases, dependencies)

`sql/004_projects.sql` and `sql/005_project_functions.sql` turn the queue into
the place where project tasks live. They are additive: the old functions and
the old CLI calls keep working. `sql/004_rollback.sql` undoes them.

- `agent_projects`: one row per project. `agent_tasks` gains `project`,
  `phase`, `kind`, `labels`, `size`, `parent_id` (the phase epic) and
  `hold_reason`.
- `kind`: `task` (the default, the only kind a dispatcher claims), `epic`,
  `admin` (a human's item) and `gate` (an outside condition a script closes).
- Status `hold`: not ready. `hold_reason` is `deps` (waiting on
  `agent_task_deps`, released by a trigger when the last dependency becomes
  `done`) or `manual` (stays until `task_release`).
- `task_plan` creates a task with these fields. `task_close` finishes a task
  that no dispatcher runs (also a blocked or failed one finished by hand).
  `task_hold` and `task_release` move a task between `queued` and `hold`.
- Views without the brief: `agent_task_board` (with `waiting_on`) and
  `agent_project_progress`. The read-only role `grafana_ro` can select only
  these and `agent_projects`.
- Assignees: `agent07`, `agent7` and `agent007` are dispatchers.
  `agent07-main` is the main agent on agent07, `jacob` is Jacob, `gate` is a
  script. Nothing listens for the last three, so their `queued` means "ready".

```sh
agent-task project add books --name "Small Fleet Ops books" --repo owner/repo
agent-task add --to agent7 --title T --brief-file F --project books --phase "1 Setup" \
  --label content --depends-on 123 --depends-on 124
agent-task add --to jacob --kind admin --title "Review the draft" --project books --hold
agent-task board [--project books] [--all]
agent-task start ID [--worker "Claude Code Opus"]      # in progress, for assignees without a dispatcher
agent-task close ID --result "what was done" [--url PR] [--cost 2.79] [--worker "Claude Code Opus"]
agent-task cost ID 2.79 [--worker W]                   # record cost or worker afterwards
agent-task hold ID | release ID [--force]
```

### Changes made by hand (Task Desk)
Jacob changes tasks in Task Desk (repo `taskdesk`, `http://10.131.1.160:8787`), which calls the same SQL
functions with actor `jacob`. The watcher raises no alert for those events (`AGENT_TASK_HUMANS`, default
`jacob`): he made them. The main agent reads them at the start of a work turn and acts on them:

```sh
agent-task events --actor jacob --since 1d    # also 90m, 2h or a timestamp; read-only, marks nothing seen
```

### Dashboard

`sql/006_dashboard.sql` adds `started_at`, `worker` and `cost_usd` to `agent_tasks`, and the read-only
views `agent_task_dash` (one row per task with a display `state`: todo, in progress, needs jacob,
waiting, problem, done, cancelled) and `agent_task_activity` (the event log with task titles). The
Grafana user `grafana_ro` can read only these views, `agent_task_board`, `agent_project_progress` and
`agent_projects`.

The Grafana dashboard "Projects and tasks" (uid `projects`) is generated:

```sh
python3 grafana/build_task_dashboard.py > projects.json
# copy to grafana:/var/lib/grafana/dashboards/projects/projects.json (file-provisioned, loads within a minute)
```

`cost_usd` is the model cost of a task. On a subscription it is the value used, not money billed;
tasks run by the local models are recorded as 0.

Applying a change to `agent_tasks` columns: do it when no task is claimed or
running, in one transaction with `lock_timeout`. Each running dispatcher then
exits once with `cached plan must not change result type` on its next
`task_claim` and systemd restarts it within 10 s, so an idle queue is required.

Grafana: `grafana/projects.json` is the "Projects and tasks" dashboard
(data source uid `agentdb`, provisioned on the grafana host).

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
psql -X -w -v ON_ERROR_STOP=1 -1 -d service=agent_db \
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

## Stall watch (agent7, every 3 hours)

`watch/stall_watch.py` runs on agent7 from the user timer `stall-watch.timer` (00:15, 03:15, ...).
It needs no model: it queries `agent_tasks` and, when tasks have made no progress for 3 hours, sends
ONE `chat_messages` row to agent07 listing them. agent07's inbox listener then checks each task
read-only and records a verdict (FINE, DONE-NOT-CLOSED, STUCK, UNSURE) as a `stall_check` event,
which shows in the task's history in Task Desk, and replies once to agent7.

Stalled means: claimed/running for 3 h or with a heartbeat over 30 min old; queued for a dispatcher
host that has nothing running; started by agent07-main with nothing since; or on hold for
dependencies that have all finished. Items waiting on Jacob or a gate, and backlog nobody has
started, are never reported. A task is reported again after 24 h if still stalled (state in
`~/.local/state/stall_watch.json`). Try it with `STALL_WATCH_DRY_RUN=1`; tune with `STALL_HOURS`
and `REPEAT_HOURS`. Deploy: copy the script to `~/.local/share/agent-handoff/watch/` on agent7.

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

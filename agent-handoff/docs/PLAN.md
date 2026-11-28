# Agent Task Queue (Postgres) Implementation Plan

> **For Hermes:** implement task-by-task with the cost tiers below (local Qwen first, then Claude Code `--model sonnet`; Opus only reviews, deploys and merges).

**Goal:** Replace free-text `chat_messages` task handoff between agent07 and agent7 with a structured, push-driven, crash-recovering task queue in the existing `agent_db`.

**Architecture:** A `agent_tasks` table with a status state machine plus an `agent_task_events` audit log, and SQL functions for enqueue/claim (`FOR UPDATE SKIP LOCKED`)/heartbeat/finish/reap. Triggers `pg_notify` the assignee on new or re-queued work. A small Python dispatcher daemon per host LISTENs, claims one task at a time, runs the local Hermes agent on the brief, extends the lease while the process lives, and records crashes so the reaper re-queues them (bounded attempts). agent07 gets an alert-only watcher on task events. `chat_messages` stays for conversation only.

**Tech Stack:** PostgreSQL 18 (agent_db on 10.131.1.219), Python 3.14 + `python3-psycopg` (apt), systemd user units, Hermes CLI (`hermes chat -Q -q`), pytest.

**Repo:** `~/Code/code7/agent-handoff/` (code7 = Jacob's coding repo), branch `feat/agent-task-queue`, PR to `main`.

---

## Problems this fixes (from 2026-11-28)
1. Task/retry/FYI/reply inferred from text prefixes (`Task:`, `RETRY of #`, `Re #`).
2. 5-minute polling → up to 10 min handoff latency.
3. Messages marked read before work starts → a crash (Qwen repetition loop, 10:52) silently loses the task.
4. Liveness bolted on by log-parsing (`heartbeat_agent7.py`).

## Design

### Status machine
`queued → claimed → running → done | blocked | failed`, plus `cancelled` from any non-terminal state.
- Lease expires (no heartbeat for `lease_s`, default 600 s) or the worker process exits without `task_finish` → reaper: `attempt < max_attempts` → `queued` again (event `requeued`, note "previous attempt crashed: <reason>"); otherwise `failed`.
- `blocked` = agent needs a human/peer decision (terminal until `task_retry`).

### Schema (`agent-handoff/sql/001_tasks.sql`)
```sql
CREATE TABLE IF NOT EXISTS public.agent_tasks (
  id            bigserial PRIMARY KEY,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  created_by    text NOT NULL,
  assignee      text NOT NULL,
  title         text NOT NULL,
  brief         text NOT NULL,
  workdir       text,                      -- path on the assignee host
  github_ref    text,                      -- e.g. agent7jacob-7177/tech-updates-android#20
  status        text NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued','claimed','running','done','blocked','failed','cancelled')),
  priority      int  NOT NULL DEFAULT 0,
  attempt       int  NOT NULL DEFAULT 0,
  max_attempts  int  NOT NULL DEFAULT 2,
  lease_s       int  NOT NULL DEFAULT 600,
  lease_until   timestamptz,
  heartbeat_at  timestamptz,
  claimed_by    text,                      -- host:pid
  progress      jsonb NOT NULL DEFAULT '{}'::jsonb,  -- last heartbeat detail
  result        text,
  result_url    text,
  error         text
);
CREATE INDEX IF NOT EXISTS agent_tasks_queue_idx
  ON public.agent_tasks (assignee, priority DESC, id) WHERE status = 'queued';

CREATE TABLE IF NOT EXISTS public.agent_task_events (
  id       bigserial PRIMARY KEY,
  task_id  bigint NOT NULL REFERENCES public.agent_tasks(id),
  at       timestamptz NOT NULL DEFAULT now(),
  actor    text NOT NULL,
  kind     text NOT NULL,   -- created|claimed|running|heartbeat_state|requeued|done|blocked|failed|cancelled|retried
  detail   text,
  seen_by_creator boolean NOT NULL DEFAULT false
);
```
Heartbeats update `agent_tasks.heartbeat_at/progress` only; an event is written only when `progress->>'state'` changes (keeps the log small).

### Functions (`agent-handoff/sql/002_functions.sql`)
- `task_enqueue(created_by, assignee, title, brief, workdir, github_ref, priority, max_attempts) → id` — insert + `created` event + `pg_notify('agent_tasks_'||assignee, id::text)`.
- `task_claim(agent, claimer) → agent_tasks` — `UPDATE … WHERE id = (SELECT id FROM agent_tasks WHERE assignee=agent AND status='queued' ORDER BY priority DESC, id FOR UPDATE SKIP LOCKED LIMIT 1) SET status='claimed', attempt=attempt+1, claimed_by, lease_until=now()+lease_s` + event. Returns NULL row if empty.
- `task_start(id, claimer)` → `running`.
- `task_heartbeat(id, claimer, progress jsonb) → boolean` — only if `claimed_by = claimer` and status in (claimed, running); extends lease; returns false if the task was cancelled/reaped (dispatcher then kills the worker).
- `task_finish(id, actor, status, result, result_url, error)` — status ∈ done|blocked|failed; event; `pg_notify('agent_task_events', id::text)`.
- `task_reap() → int` — expired leases → `queued` (attempt < max) with `pg_notify` to assignee, else `failed`; events either way. Idempotent; called by every dispatcher each minute.
- `task_retry(id, actor, note)` — blocked/failed → queued, appends note to brief, `max_attempts = attempt + 1`.
- `task_cancel(id, actor)`.
All functions write `updated_at = now()`.

### Dispatcher (`agent-handoff/dispatcher/dispatcher.py`, one per host)
Config via env file `~/.config/agent-dispatcher.env`: `AGENT=agent7`, `PG_DSN`, `RUN_CMD` (see below), `MAX_RUNTIME_S=10800`.
Loop:
1. `LISTEN agent_tasks_<AGENT>`; wake on notify or every 60 s.
2. `SELECT task_reap()`.
3. If no child running: `task_claim` → write brief to `~/.hermes/tasks/<id>.md` with a footer (task id, how to finish: `SELECT task_finish(<id>, '<agent>', 'done', '<summary>', '<pr url>', NULL)` via `mcp__postgres__execute_sql`, or `'blocked'` with the reason), `task_start`, spawn `RUN_CMD` in `workdir`, log to `~/.hermes/tasks/<id>.log`.
4. While the child is alive, every 60 s: `task_heartbeat` with progress `{state: working|idle, last_model_call_age_s, gradle, emulator, branch, dirty}` (reuse the log/git probes from `heartbeat_agent7.py`). `working` = log grew or a model call within 10 min. If heartbeat returns false → SIGTERM the child.
5. Child exits: if the task is still `running` (agent never called `task_finish`) → `task_finish(id, dispatcher, 'failed', NULL, NULL, 'worker exited <code>; tail: <last 5 log lines>')` **only if attempt >= max_attempts**, else set `lease_until = now()` so the reaper re-queues it immediately with the crash note. (Simplest: one helper `task_crashed(id, claimer, reason)` doing that logic in SQL — add it to 002.)
6. Exit cleanly on SIGTERM (mark own running task crashed so it re-queues).

`RUN_CMD` (agent7): `timeout $MAX_RUNTIME_S hermes chat -Q -m qwen3.6-35b-a3b --provider qwen-27b -t terminal,file,mcp --max-turns 200 --yolo -q "$(cat {brief})"`; (agent07): same as `~/.hermes/scripts/local_agent.sh` (`--provider gemma-4`). Verify the `mcp` toolset name so the worker has `mcp__postgres__execute_sql`; if not available in oneshot, the footer tells it to run `psql -X -w -h <host> -U <agent> -d agent_db -c "SELECT task_finish(...)"` instead.

### CLI (`agent-handoff/cli/agent-task`, stdlib + psycopg)
`agent-task add --to agent7 --title T --brief-file F [--workdir P] [--ref R] [--priority N]`, `list [--all]`, `show ID` (row + events), `cancel ID`, `retry ID --note N`, `events --unseen` (used by the watcher). Installed to `~/.local/bin/agent-task` on both hosts.

### Watcher on agent07 (replaces `agent7_heartbeat_watch.py`)
No-agent Hermes cron every 2 min (`agent_task_watch.py`): `UPDATE agent_task_events SET seen_by_creator=true WHERE NOT seen_by_creator AND task created_by='agent07' RETURNING …`; print one line per `done` (with result_url), `blocked`, `failed`, `requeued` (crash + auto-retry), and `heartbeat_state` changes to `idle` lasting > 15 min. Silent otherwise. Silence check: running task with `heartbeat_at < now() - 15 min` → "dispatcher on <host> silent".

---

## Tasks (owner by cost tier)

### T1 — Schema + functions + SQL tests · Owner: **Claude Code (sonnet)**
Files: `agent-handoff/sql/001_tasks.sql`, `sql/002_functions.sql`, `tests/test_sql.py`, `tests/conftest.py`.
Tests run against a throwaway schema `agent_tasks_test_<pid>` on agent_db (`SET search_path`), dropped at teardown — all DDL must be schema-qualified via search_path, not hardcoded `public.` (apply with `psql -v schema=…`).
Required tests (write first, see them fail, then implement):
1. enqueue → claim returns it, attempt=1, status claimed; a second concurrent claim (two connections) gets NULL (SKIP LOCKED).
2. priority ordering, then FIFO.
3. heartbeat extends lease; heartbeat from a different claimer returns false.
4. expired lease + attempt<max → reap re-queues and NOTIFY fires on `agent_tasks_<assignee>` (assert with a LISTEN connection).
5. expired lease at max attempts → failed.
6. task_crashed at attempt 1 → queued with crash note in events; at max → failed.
7. finish done/blocked writes event + NOTIFY `agent_task_events`.
8. retry from blocked → queued; cancel from running → cancelled and later heartbeat returns false.
Gate: `cd agent-handoff && python3 -m pytest -q` → all pass.

### T2 — CLI · Owner: **local Qwen on agent07** (`local_agent.sh`, own worktree, after T1 merges to the branch)
Files: `agent-handoff/cli/agent-task`, `tests/test_cli.py` (runs the CLI against the test schema via `AGENT_TASK_SCHEMA` env).
Gate: `python3 -m pytest -q tests/test_cli.py`.

### T3 — Dispatcher · Owner: **Claude Code (sonnet)** (chained after T1)
Files: `agent-handoff/dispatcher/dispatcher.py`, `dispatcher/probes.py` (log/git/process probes ported from `heartbeat_agent7.py`), `tests/test_dispatcher.py`.
Tests use `RUN_CMD` fakes: `sleep 3; psql … task_finish done` (success), `exit 3` (crash → re-queued, then failed on attempt 2), `sleep 999` + cancel (child killed within 70 s), and NOTIFY wake-up latency < 2 s.
Gate: `python3 -m pytest -q`.

### T4 — Deploy units · Owner: **Opus (agent07)**, small
Files: `agent-handoff/systemd/agent-dispatcher.service`, `agent-handoff/deploy.sh <host>` (apt install python3-psycopg, copy dispatcher+CLI, env file, `systemctl --user enable --now`). Apply SQL 001/002 to `public` once. Deploy on **agent07 immediately**; on **agent7 only after #20 part B is closed** (don't disturb its running task).

### T5 — Watcher · Owner: **local Qwen on agent07**
File: `~/.hermes/scripts/agent_task_watch.py` (+ copy in repo `agent-handoff/watch/`). Opus creates the no-agent cron (deliver origin, wrap off).

### T6 — End-to-end verification · Owner: **Opus**
1. `agent-task add --to agent7` a trivial brief ("create /tmp/q_ok and finish done") → done event delivered to Telegram within ~1 min of enqueue.
2. Crash drill: brief that sleeps; `kill -9` the hermes child → `requeued` alert, second attempt runs.
3. Cancel drill.
4. Stop agent7's dispatcher → "silent" alert within 15 min; restart.

### T7 — Cutover + docs · Owner: **Gemma/local Qwen** for docs, Opus for config
- Disable `heartbeat-agent7.timer` and the `Agent7 heartbeat watch` cron; remove the `Task:`/`RETRY of #` convention from the agent-to-agent-messages skill and document `agent-task` instead; agent7's chat inbox cron stays for conversation.
- agent-notes `02_Technical_Guides/agent-task-queue.md` (design, CLI, runbook).

## Risks / notes
- Both DB roles are superusers; fine on this private network, but the dispatcher should use the existing `.pgpass` (no passwords in files/repo).
- Hermes oneshot toolset name for MCP must be verified in T3; fallback is psql in the footer.
- Only one task runs per host at a time (GPU/emulator are shared); priority handles ordering.
- Qwen repetition loops become auto-retries (max 2) instead of silent losses; a third failure pages Jacob.

## Schedule
- Now (resources free): T1 → T3 chained on Claude Code Sonnet in background; T2/T5 on local Qwen after T1 lands.
- After #20 part B closes: T4 on agent7, T6, T7.

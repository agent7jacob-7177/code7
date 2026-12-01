-- Task management on top of the agent task queue: projects, phases, kinds,
-- dependencies and a 'hold' status. Additive and safe to re-run; apply after
-- 001_tasks.sql and 002_functions.sql. Names are unqualified (see 001).
--
-- Takes a brief ACCESS EXCLUSIVE lock on agent_tasks: apply when no task is
-- claimed or running, with a lock_timeout set by the caller.

CREATE TABLE IF NOT EXISTS agent_projects (
  key         text PRIMARY KEY,            -- short slug, e.g. books
  name        text NOT NULL,
  repo        text,                        -- owner/repo of the main repository
  status      text NOT NULL DEFAULT 'active'
              CHECK (status IN ('active','paused','done')),
  created_at  timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE agent_tasks
  ADD COLUMN IF NOT EXISTS project     text REFERENCES agent_projects(key),
  ADD COLUMN IF NOT EXISTS phase       text,
  -- task: runnable by a dispatcher. epic: groups a phase. admin: a human's item.
  -- gate: an external condition closed by a script. Only 'task' is ever claimed.
  ADD COLUMN IF NOT EXISTS kind        text NOT NULL DEFAULT 'task',
  ADD COLUMN IF NOT EXISTS labels      text[] NOT NULL DEFAULT '{}',
  ADD COLUMN IF NOT EXISTS size        text,
  ADD COLUMN IF NOT EXISTS parent_id   bigint REFERENCES agent_tasks(id),
  -- Why a task is in 'hold': deps (released automatically) or manual.
  ADD COLUMN IF NOT EXISTS hold_reason text;

ALTER TABLE agent_tasks DROP CONSTRAINT IF EXISTS agent_tasks_kind_check;
ALTER TABLE agent_tasks ADD CONSTRAINT agent_tasks_kind_check
  CHECK (kind IN ('task','epic','admin','gate'));

ALTER TABLE agent_tasks DROP CONSTRAINT IF EXISTS agent_tasks_hold_reason_check;
ALTER TABLE agent_tasks ADD CONSTRAINT agent_tasks_hold_reason_check
  CHECK (hold_reason IS NULL OR hold_reason IN ('deps','manual'));

-- 'hold' = not ready: waiting on dependencies or held by hand. Dispatchers
-- only claim 'queued', so a held task is never started.
ALTER TABLE agent_tasks DROP CONSTRAINT IF EXISTS agent_tasks_status_check;
ALTER TABLE agent_tasks ADD CONSTRAINT agent_tasks_status_check
  CHECK (status IN ('queued','claimed','running','done','blocked','failed','cancelled','hold'));

CREATE TABLE IF NOT EXISTS agent_task_deps (
  task_id     bigint NOT NULL REFERENCES agent_tasks(id) ON DELETE CASCADE,
  depends_on  bigint NOT NULL REFERENCES agent_tasks(id),
  PRIMARY KEY (task_id, depends_on),
  CHECK (task_id <> depends_on)
);

CREATE INDEX IF NOT EXISTS agent_task_deps_on_idx ON agent_task_deps (depends_on);
CREATE INDEX IF NOT EXISTS agent_tasks_project_idx ON agent_tasks (project, phase);

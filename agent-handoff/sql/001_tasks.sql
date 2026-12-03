-- Agent task queue: tables. Safe to re-run.
-- Names are deliberately unqualified: objects go into the first schema on
-- search_path, so set it before applying (see README.md).

CREATE TABLE IF NOT EXISTS agent_tasks (
  id            bigserial PRIMARY KEY,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  created_by    text NOT NULL,
  assignee      text NOT NULL,
  title         text NOT NULL,
  brief         text NOT NULL,
  workdir       text,                      -- path on the assignee host
  github_ref    text,                      -- e.g. owner/repo#20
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
  ON agent_tasks (assignee, priority DESC, id) WHERE status = 'queued';

CREATE TABLE IF NOT EXISTS agent_task_events (
  id       bigserial PRIMARY KEY,
  task_id  bigint NOT NULL REFERENCES agent_tasks(id),
  at       timestamptz NOT NULL DEFAULT now(),
  actor    text NOT NULL,
  kind     text NOT NULL,   -- created|claimed|running|heartbeat_state|requeued|done|blocked|failed|cancelled|retried
  detail   text,
  seen_by_creator boolean NOT NULL DEFAULT false
);

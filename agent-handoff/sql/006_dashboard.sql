-- 006: what the Grafana task dashboard needs.
--   * who is working on a task that no dispatcher runs, and since when
--   * what a finished task cost
--   * read-only views for the dashboard user (it has no access to the tables)
-- Additive and re-runnable.

ALTER TABLE agent_tasks
  ADD COLUMN IF NOT EXISTS started_at timestamptz,
  ADD COLUMN IF NOT EXISTS worker     text,
  ADD COLUMN IF NOT EXISTS cost_usd   numeric(10,2) CHECK (cost_usd IS NULL OR cost_usd >= 0);

COMMENT ON COLUMN agent_tasks.started_at IS 'Set by task_work_start: work began on a task no dispatcher runs.';
COMMENT ON COLUMN agent_tasks.worker     IS 'Who or what does or did the work, e.g. "Claude Code Opus", "local Qwen on agent7".';
COMMENT ON COLUMN agent_tasks.cost_usd   IS 'Model cost of the task in USD. With a subscription this is the value used, not money billed.';

-- Marks a queued task as being worked on. The status stays ''queued'' (leases and the reaper
-- are for dispatcher runs), so use it only for assignees without a dispatcher.
CREATE OR REPLACE FUNCTION task_work_start(p_id bigint, p_actor text, p_worker text DEFAULT NULL)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  UPDATE agent_tasks
     SET started_at = coalesce(started_at, now()),
         worker = coalesce(p_worker, worker, p_actor),
         updated_at = now()
   WHERE id = p_id AND status = 'queued';
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, 'started', coalesce(p_worker, p_actor));
  RETURN true;
END $$;

-- Records cost and/or worker on any task. Does not touch updated_at, which is the finish time
-- of a done task.
CREATE OR REPLACE FUNCTION task_cost(p_id bigint, p_actor text, p_cost numeric, p_worker text DEFAULT NULL)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  UPDATE agent_tasks
     SET cost_usd = coalesce(p_cost, cost_usd), worker = coalesce(p_worker, worker)
   WHERE id = p_id;
  RETURN FOUND;
END $$;

-- Started tasks count as in progress, not ready.
CREATE OR REPLACE VIEW agent_project_progress AS
SELECT t.project, t.phase,
       count(*)                                              AS total,
       count(*) FILTER (WHERE t.status = 'done')             AS done,
       count(*) FILTER (WHERE t.status IN ('claimed','running')
                           OR (t.status = 'queued' AND t.started_at IS NOT NULL)) AS in_progress,
       count(*) FILTER (WHERE t.status = 'queued' AND t.started_at IS NULL) AS ready,
       count(*) FILTER (WHERE t.status = 'hold')             AS on_hold,
       count(*) FILTER (WHERE t.status IN ('blocked','failed')) AS problem
  FROM agent_tasks t
 WHERE t.project IS NOT NULL AND t.kind IN ('task','admin') AND t.status <> 'cancelled'
 GROUP BY t.project, t.phase;

-- One row per task for the dashboard, without the brief.
-- state: done | cancelled | problem | in progress | needs jacob | todo | waiting
CREATE OR REPLACE VIEW agent_task_dash AS
SELECT t.id,
       coalesce(t.project, '(none)')                AS project,
       coalesce(p.name, t.project, '(no project)')  AS project_name,
       t.phase, t.kind, t.assignee, t.status,
       CASE
         WHEN t.status = 'done'                 THEN 'done'
         WHEN t.status = 'cancelled'            THEN 'cancelled'
         WHEN t.status IN ('failed','blocked')  THEN 'problem'
         WHEN t.status IN ('claimed','running')
              OR (t.status = 'queued' AND t.started_at IS NOT NULL) THEN 'in progress'
         WHEN t.status = 'queued' AND t.assignee = 'jacob' THEN 'needs jacob'
         WHEN t.status = 'queued' AND t.kind = 'gate'      THEN 'waiting'
         WHEN t.status = 'queued'               THEN 'todo'
         ELSE 'waiting'
       END                                          AS state,
       t.hold_reason, t.title, t.github_ref, t.result, t.result_url, t.error,
       coalesce(t.worker,
                CASE WHEN t.claimed_by IS NOT NULL THEN 'local agent on ' || t.assignee END,
                t.assignee)                         AS worker,
       t.cost_usd, t.attempt, t.max_attempts,
       coalesce(t.started_at,
                (SELECT max(e.at) FROM agent_task_events e
                  WHERE e.task_id = t.id AND e.kind = 'claimed')) AS started_at,
       t.heartbeat_at,
       t.progress ->> 'state'                       AS progress_state,
       t.priority, t.created_at, t.updated_at,
       (SELECT coalesce(array_agg(d.depends_on ORDER BY d.depends_on), '{}')
          FROM agent_task_deps d JOIN agent_tasks dt ON dt.id = d.depends_on
         WHERE d.task_id = t.id AND dt.status <> 'done') AS waiting_on
  FROM agent_tasks t
  LEFT JOIN agent_projects p ON p.key = t.project;

-- The event log with the task it belongs to.
CREATE OR REPLACE VIEW agent_task_activity AS
SELECT e.id, e.at, e.actor, e.kind, e.detail,
       t.id AS task_id, t.title, coalesce(t.project, '(none)') AS project
  FROM agent_task_events e
  JOIN agent_tasks t ON t.id = e.task_id;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'grafana_ro') THEN
    GRANT SELECT ON agent_task_dash, agent_task_activity, agent_project_progress TO grafana_ro;
  END IF;
END $$;

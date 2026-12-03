-- Rollback of 004_projects.sql and 005_project_functions.sql.
-- Refuses to run while any task is on hold (the old status CHECK has no 'hold').
-- After this, re-apply 002_functions.sql to restore the old task_claim/task_cancel.

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM agent_tasks WHERE status = 'hold') THEN
    RAISE EXCEPTION 'tasks are on hold: release, close or cancel them before rolling back';
  END IF;
END $$;

DROP TRIGGER IF EXISTS agent_tasks_release_dependents ON agent_tasks;
DROP VIEW IF EXISTS agent_project_progress;
DROP VIEW IF EXISTS agent_task_board;
DROP FUNCTION IF EXISTS task_release_dependents();
DROP FUNCTION IF EXISTS task_close(bigint, text, text, text);
DROP FUNCTION IF EXISTS task_release(bigint, text, boolean);
DROP FUNCTION IF EXISTS task_hold(bigint, text);
DROP FUNCTION IF EXISTS task_plan(text, text, text, text, text, text, text, text[], text, bigint, bigint[], boolean, text, text, int, int);
DROP TABLE IF EXISTS agent_task_deps;

ALTER TABLE agent_tasks DROP CONSTRAINT IF EXISTS agent_tasks_status_check;
ALTER TABLE agent_tasks ADD CONSTRAINT agent_tasks_status_check
  CHECK (status IN ('queued','claimed','running','done','blocked','failed','cancelled'));
ALTER TABLE agent_tasks
  DROP COLUMN IF EXISTS hold_reason,
  DROP COLUMN IF EXISTS parent_id,
  DROP COLUMN IF EXISTS size,
  DROP COLUMN IF EXISTS labels,
  DROP COLUMN IF EXISTS kind,
  DROP COLUMN IF EXISTS phase,
  DROP COLUMN IF EXISTS project;
DROP TABLE IF EXISTS agent_projects;

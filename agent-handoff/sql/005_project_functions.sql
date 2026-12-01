-- Task management functions, trigger and views. Safe to re-run; apply after
-- 004_projects.sql. Same conventions as 002_functions.sql: unqualified names,
-- "SET search_path FROM CURRENT", boolean functions return false when the task
-- is not in a state that allows the operation.

-- Replaces the 002 version with one added condition: only kind = 'task' is
-- claimable, so a dispatcher can never pick up an epic, admin item or gate.
CREATE OR REPLACE FUNCTION task_claim(p_agent text, p_claimer text)
RETURNS agent_tasks LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  t agent_tasks;
BEGIN
  IF coalesce(p_claimer, '') = '' THEN
    RAISE EXCEPTION 'task_claim: claimer must be non-empty (a NULL claimer could never be reaped)';
  END IF;
  UPDATE agent_tasks
     SET status = 'claimed', attempt = attempt + 1, claimed_by = p_claimer,
         lease_until = now() + make_interval(secs => lease_s), updated_at = now()
   WHERE id = (SELECT id FROM agent_tasks
                WHERE assignee = p_agent AND status = 'queued' AND kind = 'task'
                ORDER BY priority DESC, id
                FOR UPDATE SKIP LOCKED
                LIMIT 1)
  RETURNING * INTO t;
  IF FOUND THEN
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (t.id, p_claimer, 'claimed', 'attempt ' || t.attempt);
  END IF;
  RETURN t;
END $$;

-- Create a task with project fields and dependencies. It starts in 'hold'
-- when p_hold is set (hold_reason manual) or a dependency is not done yet
-- (hold_reason deps), otherwise 'queued'.
CREATE OR REPLACE FUNCTION task_plan(
  p_created_by text, p_assignee text, p_title text, p_brief text DEFAULT '',
  p_project text DEFAULT NULL, p_phase text DEFAULT NULL, p_kind text DEFAULT 'task',
  p_labels text[] DEFAULT '{}', p_size text DEFAULT NULL, p_parent_id bigint DEFAULT NULL,
  p_depends_on bigint[] DEFAULT '{}', p_hold boolean DEFAULT false,
  p_workdir text DEFAULT NULL, p_github_ref text DEFAULT NULL,
  p_priority int DEFAULT 0, p_max_attempts int DEFAULT 2
) RETURNS bigint LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  v_id bigint;
  v_deps bigint[] := coalesce(p_depends_on, '{}');
  v_unmet boolean;
  v_status text := 'queued';
  v_reason text;
BEGIN
  SELECT EXISTS (SELECT 1 FROM agent_tasks WHERE id = ANY(v_deps) AND status <> 'done')
    INTO v_unmet;
  IF coalesce(p_hold, false) THEN
    v_status := 'hold'; v_reason := 'manual';
  ELSIF v_unmet THEN
    v_status := 'hold'; v_reason := 'deps';
  END IF;
  INSERT INTO agent_tasks
    (created_by, assignee, title, brief, workdir, github_ref, priority, max_attempts,
     project, phase, kind, labels, size, parent_id, status, hold_reason, updated_at)
  VALUES
    (p_created_by, p_assignee, p_title, coalesce(p_brief, ''), p_workdir, p_github_ref,
     coalesce(p_priority, 0), coalesce(p_max_attempts, 2),
     p_project, p_phase, coalesce(p_kind, 'task'), coalesce(p_labels, '{}'), p_size,
     p_parent_id, v_status, v_reason, now())
  RETURNING id INTO v_id;
  INSERT INTO agent_task_deps (task_id, depends_on)
  SELECT DISTINCT v_id, d FROM unnest(v_deps) AS d;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (v_id, p_created_by, 'created', p_title);
  IF v_status = 'hold' THEN
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (v_id, p_created_by, 'held', v_reason);
  ELSE
    PERFORM pg_notify('agent_tasks_' || p_assignee, v_id::text);
  END IF;
  RETURN v_id;
END $$;

-- queued -> hold (manual). A held task is not released by its dependencies.
CREATE OR REPLACE FUNCTION task_hold(p_id bigint, p_actor text)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  UPDATE agent_tasks
     SET status = 'hold', hold_reason = 'manual', updated_at = now()
   WHERE id = p_id AND status IN ('queued','hold');
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, 'held', 'manual');
  RETURN true;
END $$;

-- hold -> queued. Returns true only when the task became queued. With open
-- dependencies and no p_force, the task stays on hold but its hold_reason
-- becomes 'deps', so it is released automatically when they finish.
CREATE OR REPLACE FUNCTION task_release(p_id bigint, p_actor text, p_force boolean DEFAULT false)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  v_assignee text;
  v_unmet boolean;
BEGIN
  SELECT assignee INTO v_assignee FROM agent_tasks
   WHERE id = p_id AND status = 'hold' FOR UPDATE;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  SELECT EXISTS (SELECT 1 FROM agent_task_deps d JOIN agent_tasks dt ON dt.id = d.depends_on
                  WHERE d.task_id = p_id AND dt.status <> 'done')
    INTO v_unmet;
  IF v_unmet AND NOT coalesce(p_force, false) THEN
    UPDATE agent_tasks SET hold_reason = 'deps', updated_at = now() WHERE id = p_id;
    RETURN false;
  END IF;
  UPDATE agent_tasks
     SET status = 'queued', hold_reason = NULL, updated_at = now()
   WHERE id = p_id;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, 'released', CASE WHEN v_unmet THEN 'forced' ELSE 'manual' END);
  PERFORM pg_notify('agent_tasks_' || v_assignee, p_id::text);
  RETURN true;
END $$;

-- Finish a task that no dispatcher is running: a human's item, the main
-- agent's item, a gate, or a blocked/failed task finished by hand.
CREATE OR REPLACE FUNCTION task_close(
  p_id bigint, p_actor text, p_result text DEFAULT NULL, p_result_url text DEFAULT NULL
) RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  UPDATE agent_tasks
     SET status = 'done', hold_reason = NULL,
         result = coalesce(p_result, result), result_url = coalesce(p_result_url, result_url),
         lease_until = NULL, updated_at = now()
   WHERE id = p_id AND status IN ('queued','hold','blocked','failed');
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, 'done', p_result);
  PERFORM pg_notify('agent_task_events', p_id::text);
  RETURN true;
END $$;

-- Replaces the 002 version: a held task can be cancelled too.
CREATE OR REPLACE FUNCTION task_cancel(p_id bigint, p_actor text)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  UPDATE agent_tasks
     SET status = 'cancelled', hold_reason = NULL, lease_until = NULL, updated_at = now()
   WHERE id = p_id AND status IN ('queued','claimed','running','hold');
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind)
  VALUES (p_id, p_actor, 'cancelled');
  RETURN true;
END $$;

-- When a task becomes done, queue every dependent that was waiting on
-- dependencies and now has none open. Manually held tasks stay held.
CREATE OR REPLACE FUNCTION task_release_dependents()
RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  d record;
BEGIN
  FOR d IN
    SELECT t.id, t.assignee
      FROM agent_tasks t
      JOIN agent_task_deps x ON x.task_id = t.id
     WHERE x.depends_on = NEW.id AND t.status = 'hold' AND t.hold_reason = 'deps'
       AND NOT EXISTS (SELECT 1 FROM agent_task_deps y
                         JOIN agent_tasks dt ON dt.id = y.depends_on
                        WHERE y.task_id = t.id AND dt.status <> 'done')
     ORDER BY t.id
       FOR UPDATE OF t
  LOOP
    UPDATE agent_tasks
       SET status = 'queued', hold_reason = NULL, updated_at = now()
     WHERE id = d.id;
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (d.id, 'deps', 'released', 'dependency #' || NEW.id || ' done');
    PERFORM pg_notify('agent_tasks_' || d.assignee, d.id::text);
  END LOOP;
  RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS agent_tasks_release_dependents ON agent_tasks;
CREATE TRIGGER agent_tasks_release_dependents
  AFTER UPDATE OF status ON agent_tasks
  FOR EACH ROW
  WHEN (NEW.status = 'done' AND OLD.status IS DISTINCT FROM NEW.status)
  EXECUTE FUNCTION task_release_dependents();

-- One row per task, without the brief, plus the open dependencies it waits on.
CREATE OR REPLACE VIEW agent_task_board AS
SELECT t.id, t.project, t.phase, t.kind, t.assignee, t.status, t.hold_reason,
       t.title, t.labels, t.size, t.parent_id, t.github_ref, t.result_url,
       t.priority, t.created_at, t.updated_at,
       (SELECT coalesce(array_agg(d.depends_on ORDER BY d.depends_on), '{}')
          FROM agent_task_deps d JOIN agent_tasks dt ON dt.id = d.depends_on
         WHERE d.task_id = t.id AND dt.status <> 'done') AS waiting_on
  FROM agent_tasks t;

-- Counts per project and phase. Epics, gates and cancelled tasks are left out.
CREATE OR REPLACE VIEW agent_project_progress AS
SELECT t.project, t.phase,
       count(*)                                              AS total,
       count(*) FILTER (WHERE t.status = 'done')             AS done,
       count(*) FILTER (WHERE t.status IN ('claimed','running')) AS in_progress,
       count(*) FILTER (WHERE t.status = 'queued')           AS ready,
       count(*) FILTER (WHERE t.status = 'hold')             AS on_hold,
       count(*) FILTER (WHERE t.status IN ('blocked','failed')) AS problem
  FROM agent_tasks t
 WHERE t.project IS NOT NULL AND t.kind IN ('task','admin') AND t.status <> 'cancelled'
 GROUP BY t.project, t.phase;

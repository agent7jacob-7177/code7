-- Agent task queue: functions. Safe to re-run; apply after 001_tasks.sql.
-- Names are unqualified. "SET search_path FROM CURRENT" pins each function to
-- the search_path in effect when it was created, so it always uses the tables
-- installed alongside it, whatever the caller's search_path is.
--
-- Functions returning boolean return false, changing nothing, when the task is
-- not in a state (or not owned by a claimer) that allows the operation.

CREATE OR REPLACE FUNCTION task_enqueue(
  p_created_by text, p_assignee text, p_title text, p_brief text,
  p_workdir text DEFAULT NULL, p_github_ref text DEFAULT NULL,
  p_priority int DEFAULT 0, p_max_attempts int DEFAULT 2
) RETURNS bigint LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  v_id bigint;
BEGIN
  INSERT INTO agent_tasks
    (created_by, assignee, title, brief, workdir, github_ref, priority, max_attempts, updated_at)
  VALUES
    (p_created_by, p_assignee, p_title, p_brief, p_workdir, p_github_ref,
     coalesce(p_priority, 0), coalesce(p_max_attempts, 2), now())
  RETURNING id INTO v_id;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (v_id, p_created_by, 'created', p_title);
  PERFORM pg_notify('agent_tasks_' || p_assignee, v_id::text);
  RETURN v_id;
END $$;

-- When nothing is queued, returns a row whose columns are all NULL.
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
                WHERE assignee = p_agent AND status = 'queued'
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

CREATE OR REPLACE FUNCTION task_start(p_id bigint, p_claimer text)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  UPDATE agent_tasks
     SET status = 'running', lease_until = now() + make_interval(secs => lease_s),
         updated_at = now()
   WHERE id = p_id AND claimed_by = p_claimer AND status = 'claimed';
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind)
  VALUES (p_id, p_claimer, 'running');
  RETURN true;
END $$;

-- false means the task was cancelled, reaped or finished: stop the worker.
CREATE OR REPLACE FUNCTION task_heartbeat(p_id bigint, p_claimer text, p_progress jsonb)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  v_old_state text;
  v_new_state text;
BEGIN
  SELECT progress->>'state' INTO v_old_state FROM agent_tasks
   WHERE id = p_id AND claimed_by = p_claimer AND status IN ('claimed','running')
     FOR UPDATE;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  UPDATE agent_tasks
     SET heartbeat_at = now(), progress = coalesce(p_progress, progress),
         lease_until = now() + make_interval(secs => lease_s), updated_at = now()
   WHERE id = p_id
  RETURNING progress->>'state' INTO v_new_state;
  IF v_new_state IS DISTINCT FROM v_old_state THEN
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (p_id, p_claimer, 'heartbeat_state', v_new_state);
  END IF;
  RETURN true;
END $$;

-- The event detail is the result, or the error when there is no result.
CREATE OR REPLACE FUNCTION task_finish(
  p_id bigint, p_actor text, p_status text,
  p_result text DEFAULT NULL, p_result_url text DEFAULT NULL, p_error text DEFAULT NULL
) RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  IF p_status IS NULL OR p_status NOT IN ('done','blocked','failed') THEN
    RAISE EXCEPTION 'invalid finish status: %', p_status;
  END IF;
  UPDATE agent_tasks
     SET status = p_status, result = p_result, result_url = p_result_url,
         error = p_error, lease_until = NULL, updated_at = now()
   WHERE id = p_id AND status IN ('claimed','running');
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, p_status, coalesce(p_result, p_error));
  PERFORM pg_notify('agent_task_events', p_id::text);
  RETURN true;
END $$;

-- Re-queue the task if it has attempts left, otherwise fail it.
CREATE OR REPLACE FUNCTION task_crashed(p_id bigint, p_claimer text, p_reason text)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  t agent_tasks;
  v_reason text := coalesce(p_reason, 'unknown reason');
  v_note text;
BEGIN
  SELECT * INTO t FROM agent_tasks
   WHERE id = p_id AND claimed_by = p_claimer AND status IN ('claimed','running')
     FOR UPDATE;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  IF t.attempt < t.max_attempts THEN
    v_note := 'previous attempt crashed: ' || v_reason;
    UPDATE agent_tasks
       SET status = 'queued', claimed_by = NULL, lease_until = NULL,
           heartbeat_at = NULL, progress = '{}'::jsonb, updated_at = now()
     WHERE id = p_id;
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (p_id, p_claimer, 'requeued', v_note);
    PERFORM pg_notify('agent_tasks_' || t.assignee, p_id::text);
  ELSE
    PERFORM task_finish(p_id, p_claimer, 'failed', NULL, NULL, v_reason);
  END IF;
  RETURN true;
END $$;

-- Returns the number of expired tasks handled. Safe to call concurrently:
-- rows another transaction has locked are skipped until the next call.
CREATE OR REPLACE FUNCTION task_reap()
RETURNS int LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  t record;
  v_count int := 0;
BEGIN
  FOR t IN
    SELECT id, claimed_by FROM agent_tasks
     WHERE status IN ('claimed','running') AND lease_until < now()
     ORDER BY id
       FOR UPDATE SKIP LOCKED
  LOOP
    IF task_crashed(t.id, t.claimed_by,
                    'lease expired (claimed by ' || t.claimed_by || ')') THEN
      v_count := v_count + 1;
    END IF;
  END LOOP;
  RETURN v_count;
END $$;

CREATE OR REPLACE FUNCTION task_retry(p_id bigint, p_actor text, p_note text)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  v_assignee text;
BEGIN
  UPDATE agent_tasks
     SET status = 'queued',
         brief = brief || coalesce(E'\n\nRetry note from ' || p_actor || ': ' || nullif(p_note, ''), ''),
         max_attempts = attempt + 1, claimed_by = NULL, lease_until = NULL,
         heartbeat_at = NULL, progress = '{}'::jsonb,
         result = NULL, result_url = NULL, error = NULL, updated_at = now()
   WHERE id = p_id AND status IN ('blocked','failed')
  RETURNING assignee INTO v_assignee;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, 'retried', p_note);
  PERFORM pg_notify('agent_tasks_' || v_assignee, p_id::text);
  RETURN true;
END $$;

-- Only queued, claimed and running tasks can be cancelled; blocked and failed
-- ones are terminal until task_retry.
CREATE OR REPLACE FUNCTION task_cancel(p_id bigint, p_actor text)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  UPDATE agent_tasks
     SET status = 'cancelled', lease_until = NULL, updated_at = now()
   WHERE id = p_id AND status IN ('queued','claimed','running');
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind)
  VALUES (p_id, p_actor, 'cancelled');
  RETURN true;
END $$;

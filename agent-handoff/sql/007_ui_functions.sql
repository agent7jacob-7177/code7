-- 007: functions the Task Desk web UI needs to edit rows of the task queue.
-- Functions only: no tables, columns, roles or grants (those live in
-- 007_role_taskdesk.sql, applied by hand). Safe to re-run; apply after 006.
-- Same conventions as 005: unqualified names, "SET search_path FROM CURRENT",
-- the row is locked with SELECT ... FOR UPDATE, one event per change, and a
-- NOTIFY on agent_tasks_<assignee> whenever a row becomes queued.
-- A row is locked for the UI while status is claimed or running.

-- Edit fields of a task. p_changes is a JSON object; allowed keys:
--   title, brief, project, phase, kind, assignee, priority, labels, size,
--   parent_id, github_ref, workdir, result, result_url
-- JSON null clears a nullable field (labels: null means no labels). Returns
-- ok | not_found | stale | locked | invalid:<key>. Every key is validated
-- before anything changes. Unchanged fields are not logged; with no real
-- change it returns ok and writes no event.
CREATE OR REPLACE FUNCTION task_edit(
  p_id bigint, p_actor text, p_changes jsonb, p_expected_updated_at timestamptz DEFAULT NULL
) RETURNS text LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  c jsonb := coalesce(p_changes, '{}'::jsonb);
  o agent_tasks;   -- row as it was
  n agent_tasks;   -- row as it will be
  k text;
  v jsonb;
  typ text;
  lines text[] := '{}';
  brief_changed boolean := false;
BEGIN
  IF jsonb_typeof(c) <> 'object' THEN
    RETURN 'invalid:changes';
  END IF;

  SELECT * INTO o FROM agent_tasks WHERE id = p_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'not_found';
  END IF;
  IF p_expected_updated_at IS NOT NULL AND p_expected_updated_at IS DISTINCT FROM o.updated_at THEN
    RETURN 'stale';
  END IF;
  IF o.status IN ('claimed','running') THEN
    RETURN 'locked';
  END IF;

  -- Validate every key and build the new row; nothing is written yet.
  n := o;
  FOR k IN SELECT jsonb_object_keys(c) ORDER BY 1 LOOP
    v := c -> k;
    typ := jsonb_typeof(v);
    CASE k
      WHEN 'title' THEN
        IF typ <> 'string' OR btrim(v #>> '{}') = '' THEN RETURN 'invalid:title'; END IF;
        n.title := v #>> '{}';
      WHEN 'brief' THEN
        IF typ = 'null' THEN n.brief := '';
        ELSIF typ = 'string' THEN n.brief := v #>> '{}';
        ELSE RETURN 'invalid:brief';
        END IF;
      WHEN 'project' THEN
        IF typ = 'null' THEN n.project := NULL;
        ELSIF typ = 'string' AND EXISTS (SELECT 1 FROM agent_projects WHERE key = v #>> '{}') THEN
          n.project := v #>> '{}';
        ELSE RETURN 'invalid:project';
        END IF;
      WHEN 'kind' THEN
        IF typ <> 'string' OR (v #>> '{}') NOT IN ('task','epic','admin','gate') THEN
          RETURN 'invalid:kind';
        END IF;
        n.kind := v #>> '{}';
      WHEN 'assignee' THEN
        IF typ <> 'string' OR btrim(v #>> '{}') = '' THEN RETURN 'invalid:assignee'; END IF;
        n.assignee := v #>> '{}';
      WHEN 'priority' THEN
        IF typ <> 'number' OR (v #>> '{}') !~ '^-?[0-9]{1,9}$' THEN RETURN 'invalid:priority'; END IF;
        n.priority := (v #>> '{}')::int;
      WHEN 'labels' THEN
        IF typ = 'null' THEN n.labels := '{}';
        ELSIF typ = 'array'
              AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(v) e WHERE jsonb_typeof(e) <> 'string') THEN
          n.labels := ARRAY(SELECT jsonb_array_elements_text(v));
        ELSE RETURN 'invalid:labels';
        END IF;
      WHEN 'parent_id' THEN
        IF typ = 'null' THEN n.parent_id := NULL;
        ELSIF typ = 'number' AND (v #>> '{}') ~ '^[0-9]{1,18}$'
              AND (v #>> '{}')::bigint <> p_id
              AND EXISTS (SELECT 1 FROM agent_tasks WHERE id = (v #>> '{}')::bigint) THEN
          n.parent_id := (v #>> '{}')::bigint;
        ELSE RETURN 'invalid:parent_id';
        END IF;
      WHEN 'phase', 'size', 'github_ref', 'workdir', 'result', 'result_url' THEN
        IF typ NOT IN ('string','null') THEN RETURN 'invalid:' || k; END IF;
        CASE k
          WHEN 'phase'      THEN n.phase      := v #>> '{}';
          WHEN 'size'       THEN n.size       := v #>> '{}';
          WHEN 'github_ref' THEN n.github_ref := v #>> '{}';
          WHEN 'workdir'    THEN n.workdir    := v #>> '{}';
          WHEN 'result'     THEN n.result     := v #>> '{}';
          WHEN 'result_url' THEN n.result_url := v #>> '{}';
        END CASE;
      ELSE
        RETURN 'invalid:' || k;
    END CASE;
  END LOOP;

  -- Describe what really changed, in a fixed order; the brief goes last.
  IF n.title IS DISTINCT FROM o.title THEN
    lines := lines || ('title: ' || o.title || ' -> ' || n.title); END IF;
  IF n.project IS DISTINCT FROM o.project THEN
    lines := lines || ('project: ' || coalesce(o.project, 'null') || ' -> ' || coalesce(n.project, 'null')); END IF;
  IF n.phase IS DISTINCT FROM o.phase THEN
    lines := lines || ('phase: ' || coalesce(o.phase, 'null') || ' -> ' || coalesce(n.phase, 'null')); END IF;
  IF n.kind IS DISTINCT FROM o.kind THEN
    lines := lines || ('kind: ' || o.kind || ' -> ' || n.kind); END IF;
  IF n.assignee IS DISTINCT FROM o.assignee THEN
    lines := lines || ('assignee: ' || o.assignee || ' -> ' || n.assignee); END IF;
  IF n.priority IS DISTINCT FROM o.priority THEN
    lines := lines || ('priority: ' || o.priority || ' -> ' || n.priority); END IF;
  IF n.labels IS DISTINCT FROM o.labels THEN
    lines := lines || ('labels: ' || o.labels::text || ' -> ' || n.labels::text); END IF;
  IF n.size IS DISTINCT FROM o.size THEN
    lines := lines || ('size: ' || coalesce(o.size, 'null') || ' -> ' || coalesce(n.size, 'null')); END IF;
  IF n.parent_id IS DISTINCT FROM o.parent_id THEN
    lines := lines || ('parent_id: ' || coalesce(o.parent_id::text, 'null') || ' -> ' || coalesce(n.parent_id::text, 'null')); END IF;
  IF n.github_ref IS DISTINCT FROM o.github_ref THEN
    lines := lines || ('github_ref: ' || coalesce(o.github_ref, 'null') || ' -> ' || coalesce(n.github_ref, 'null')); END IF;
  IF n.workdir IS DISTINCT FROM o.workdir THEN
    lines := lines || ('workdir: ' || coalesce(o.workdir, 'null') || ' -> ' || coalesce(n.workdir, 'null')); END IF;
  IF n.result IS DISTINCT FROM o.result THEN
    lines := lines || ('result: ' || coalesce(o.result, 'null') || ' -> ' || coalesce(n.result, 'null')); END IF;
  IF n.result_url IS DISTINCT FROM o.result_url THEN
    lines := lines || ('result_url: ' || coalesce(o.result_url, 'null') || ' -> ' || coalesce(n.result_url, 'null')); END IF;
  brief_changed := n.brief IS DISTINCT FROM o.brief;

  IF cardinality(lines) = 0 AND NOT brief_changed THEN
    RETURN 'ok';
  END IF;
  IF brief_changed THEN
    lines := lines || ('brief: changed' || E'\n' || o.brief);
  END IF;

  UPDATE agent_tasks
     SET title = n.title, brief = n.brief, project = n.project, phase = n.phase,
         kind = n.kind, assignee = n.assignee, priority = n.priority, labels = n.labels,
         size = n.size, parent_id = n.parent_id, github_ref = n.github_ref,
         workdir = n.workdir, result = n.result, result_url = n.result_url,
         updated_at = now()
   WHERE id = p_id;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, 'edited', array_to_string(lines, E'\n'));
  -- A queued row handed to another assignee is new work for that assignee.
  IF o.status = 'queued' AND n.assignee IS DISTINCT FROM o.assignee THEN
    PERFORM pg_notify('agent_tasks_' || n.assignee, p_id::text);
  END IF;
  RETURN 'ok';
END $$;

-- done/cancelled -> queued, or hold (manual) with p_hold, or hold (deps) when
-- a dependency is not done. Clears started_at, claimed_by and lease_until and
-- keeps result. Tasks released when this one finished stay released.
CREATE OR REPLACE FUNCTION task_reopen(p_id bigint, p_actor text, p_hold boolean DEFAULT false)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  v_assignee text;
  v_unmet boolean;
  v_status text := 'queued';
  v_reason text;
BEGIN
  SELECT assignee INTO v_assignee FROM agent_tasks
   WHERE id = p_id AND status IN ('done','cancelled') FOR UPDATE;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  SELECT EXISTS (SELECT 1 FROM agent_task_deps d JOIN agent_tasks dt ON dt.id = d.depends_on
                  WHERE d.task_id = p_id AND dt.status <> 'done')
    INTO v_unmet;
  IF coalesce(p_hold, false) THEN
    v_status := 'hold'; v_reason := 'manual';
  ELSIF v_unmet THEN
    v_status := 'hold'; v_reason := 'deps';
  END IF;
  UPDATE agent_tasks
     SET status = v_status, hold_reason = v_reason,
         started_at = NULL, claimed_by = NULL, lease_until = NULL, updated_at = now()
   WHERE id = p_id;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, 'reopened', v_status || coalesce(' (' || v_reason || ')', ''));
  IF v_status = 'queued' THEN
    PERFORM pg_notify('agent_tasks_' || v_assignee, p_id::text);
  END IF;
  RETURN true;
END $$;

-- Undo task_work_start: a queued task that was marked in progress goes back
-- to plain queued. Clears started_at and worker.
CREATE OR REPLACE FUNCTION task_work_stop(p_id bigint, p_actor text)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  PERFORM 1 FROM agent_tasks
   WHERE id = p_id AND status = 'queued' AND started_at IS NOT NULL FOR UPDATE;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  UPDATE agent_tasks
     SET started_at = NULL, worker = NULL, updated_at = now()
   WHERE id = p_id;
  INSERT INTO agent_task_events (task_id, actor, kind)
  VALUES (p_id, p_actor, 'stopped');
  RETURN true;
END $$;

-- Make p_id wait on p_depends_on. Returns ok | not_found | self | exists |
-- cycle | locked. A queued, not started row with a dependency that is not
-- done moves to hold (deps).
CREATE OR REPLACE FUNCTION task_dep_add(p_id bigint, p_actor text, p_depends_on bigint)
RETURNS text LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  t agent_tasks;
  v_dep_status text;
  v_hold boolean := false;
BEGIN
  IF p_id = p_depends_on THEN
    RETURN 'self';
  END IF;
  -- Serialise edge additions so two concurrent calls cannot close a loop
  -- that neither of them sees on its own.
  PERFORM pg_advisory_xact_lock(hashtext('agent_task_deps'));
  SELECT * INTO t FROM agent_tasks WHERE id = p_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'not_found';
  END IF;
  SELECT status INTO v_dep_status FROM agent_tasks WHERE id = p_depends_on;
  IF NOT FOUND THEN
    RETURN 'not_found';
  END IF;
  IF t.status IN ('claimed','running') THEN
    RETURN 'locked';
  END IF;
  IF EXISTS (SELECT 1 FROM agent_task_deps WHERE task_id = p_id AND depends_on = p_depends_on) THEN
    RETURN 'exists';
  END IF;
  -- A loop forms when p_id is already reachable from p_depends_on.
  IF EXISTS (
    WITH RECURSIVE reach(id) AS (
      SELECT depends_on FROM agent_task_deps WHERE task_id = p_depends_on
      UNION
      SELECT d.depends_on FROM agent_task_deps d JOIN reach r ON d.task_id = r.id
    )
    SELECT 1 FROM reach WHERE id = p_id
  ) THEN
    RETURN 'cycle';
  END IF;

  INSERT INTO agent_task_deps (task_id, depends_on) VALUES (p_id, p_depends_on);
  IF v_dep_status <> 'done' AND t.status = 'queued' AND t.started_at IS NULL THEN
    v_hold := true;
    UPDATE agent_tasks SET status = 'hold', hold_reason = 'deps', updated_at = now() WHERE id = p_id;
  ELSE
    UPDATE agent_tasks SET updated_at = now() WHERE id = p_id;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, 'dep_added',
          '#' || p_depends_on || CASE WHEN v_hold THEN '; hold (deps)' ELSE '' END);
  RETURN 'ok';
END $$;

-- Remove the edge p_id -> p_depends_on. Returns false when there was none.
-- A row on hold (deps) with no open dependency left becomes queued; a row
-- held by hand stays on hold.
CREATE OR REPLACE FUNCTION task_dep_remove(p_id bigint, p_actor text, p_depends_on bigint)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  t agent_tasks;
  v_release boolean := false;
BEGIN
  SELECT * INTO t FROM agent_tasks WHERE id = p_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  DELETE FROM agent_task_deps WHERE task_id = p_id AND depends_on = p_depends_on;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  IF t.status = 'hold' AND t.hold_reason = 'deps'
     AND NOT EXISTS (SELECT 1 FROM agent_task_deps d JOIN agent_tasks dt ON dt.id = d.depends_on
                      WHERE d.task_id = p_id AND dt.status <> 'done') THEN
    v_release := true;
    UPDATE agent_tasks SET status = 'queued', hold_reason = NULL, updated_at = now() WHERE id = p_id;
  ELSE
    UPDATE agent_tasks SET updated_at = now() WHERE id = p_id;
  END IF;
  INSERT INTO agent_task_events (task_id, actor, kind, detail)
  VALUES (p_id, p_actor, 'dep_removed',
          '#' || p_depends_on || CASE WHEN v_release THEN '; queued' ELSE '' END);
  IF v_release THEN
    PERFORM pg_notify('agent_tasks_' || t.assignee, p_id::text);
  END IF;
  RETURN true;
END $$;

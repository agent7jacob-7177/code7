-- 008: project description, project events and notes/comments (Task Desk phase 6).
-- Additive and safe to re-run; apply after 007_ui_functions.sql. No roles or
-- grants (those live in 008_role_notes.sql, applied by hand).
-- Same conventions as 005-007: unqualified names, "SET search_path FROM CURRENT",
-- the row being changed is locked with SELECT ... FOR UPDATE, one event per
-- change. A note with task_id set is a task comment and logs to
-- agent_task_events; otherwise it is a project note and logs to
-- agent_project_events. New or reopened text is announced on NOTIFY agent_notes.

ALTER TABLE agent_projects
  ADD COLUMN IF NOT EXISTS description text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS updated_at  timestamptz NOT NULL DEFAULT now();

CREATE TABLE IF NOT EXISTS agent_project_events (
  id       bigserial PRIMARY KEY,
  project  text NOT NULL REFERENCES agent_projects(key),
  at       timestamptz NOT NULL DEFAULT now(),
  actor    text NOT NULL,
  kind     text NOT NULL,  -- edited|note_added|note_edited|note_deleted|note_ingested|note_question|note_restored
  detail   text NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS agent_notes (
  id          bigserial PRIMARY KEY,
  project     text REFERENCES agent_projects(key),   -- project notes; copied from the task for comments
  task_id     bigint REFERENCES agent_tasks(id) ON DELETE CASCADE,
  body        text NOT NULL CHECK (btrim(body) <> ''),
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),    -- the quiet period counts from here
  state       text NOT NULL DEFAULT 'open' CHECK (state IN ('open','question','ingested')),
  question    text,                                  -- asked when state = 'question'
  outcome     text,                                  -- what was done, set by note_ingest
  task_ids    bigint[] NOT NULL DEFAULT '{}',        -- tasks created or changed by the ingestion
  ingested_at timestamptz,
  ingested_by text,
  CHECK (project IS NOT NULL OR task_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS agent_notes_project_idx ON agent_notes (project, state);
CREATE INDEX IF NOT EXISTS agent_notes_task_idx ON agent_notes (task_id, state);

-- Edit a project. Allowed keys: name, description, repo, status. JSON null
-- clears repo and empties description. Returns ok | not_found | stale |
-- invalid:<key>. Every key is validated before anything changes; with no real
-- change it returns ok and writes no event.
CREATE OR REPLACE FUNCTION project_edit(
  p_key text, p_actor text, p_changes jsonb, p_expected_updated_at timestamptz DEFAULT NULL
) RETURNS text LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  c jsonb := coalesce(p_changes, '{}'::jsonb);
  o agent_projects;   -- row as it was
  n agent_projects;   -- row as it will be
  k text;
  v jsonb;
  typ text;
  lines text[] := '{}';
BEGIN
  IF jsonb_typeof(c) <> 'object' THEN
    RETURN 'invalid:changes';
  END IF;

  SELECT * INTO o FROM agent_projects WHERE key = p_key FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'not_found';
  END IF;
  IF p_expected_updated_at IS NOT NULL AND p_expected_updated_at IS DISTINCT FROM o.updated_at THEN
    RETURN 'stale';
  END IF;

  n := o;
  FOR k IN SELECT jsonb_object_keys(c) ORDER BY 1 LOOP
    v := c -> k;
    typ := jsonb_typeof(v);
    CASE k
      WHEN 'name' THEN
        IF typ <> 'string' OR btrim(v #>> '{}') = '' THEN RETURN 'invalid:name'; END IF;
        n.name := v #>> '{}';
      WHEN 'description' THEN
        IF typ NOT IN ('string','null') THEN RETURN 'invalid:description'; END IF;
        n.description := coalesce(v #>> '{}', '');
      WHEN 'repo' THEN
        IF typ NOT IN ('string','null') THEN RETURN 'invalid:repo'; END IF;
        n.repo := v #>> '{}';
      WHEN 'status' THEN
        IF typ <> 'string' OR (v #>> '{}') NOT IN ('active','paused','done') THEN
          RETURN 'invalid:status';
        END IF;
        n.status := v #>> '{}';
      ELSE
        RETURN 'invalid:' || k;
    END CASE;
  END LOOP;

  IF n.name IS DISTINCT FROM o.name THEN
    lines := lines || ('name: ' || o.name || ' -> ' || n.name); END IF;
  IF n.repo IS DISTINCT FROM o.repo THEN
    lines := lines || ('repo: ' || coalesce(o.repo, 'null') || ' -> ' || coalesce(n.repo, 'null')); END IF;
  IF n.status IS DISTINCT FROM o.status THEN
    lines := lines || ('status: ' || o.status || ' -> ' || n.status); END IF;
  -- The description goes last: its old text may span several lines.
  IF n.description IS DISTINCT FROM o.description THEN
    lines := lines || ('description: changed' || E'\n' || o.description); END IF;

  IF cardinality(lines) = 0 THEN
    RETURN 'ok';
  END IF;

  UPDATE agent_projects
     SET name = n.name, description = n.description, repo = n.repo, status = n.status,
         updated_at = now()
   WHERE key = p_key;
  INSERT INTO agent_project_events (project, actor, kind, detail)
  VALUES (p_key, p_actor, 'edited', array_to_string(lines, E'\n'));
  RETURN 'ok';
END $$;

-- Add a project note (p_project) or a task comment (p_task_id), not both.
-- Raises check_violation: invalid:body | invalid:target | invalid:project |
-- invalid:task. Returns the new id.
CREATE OR REPLACE FUNCTION note_add(
  p_actor text, p_body text, p_project text DEFAULT NULL, p_task_id bigint DEFAULT NULL
) RETURNS bigint LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  v_project text := p_project;
  v_id bigint;
BEGIN
  IF btrim(coalesce(p_body, '')) = '' THEN
    RAISE EXCEPTION 'invalid:body' USING ERRCODE = 'check_violation';
  END IF;
  IF (p_project IS NULL) = (p_task_id IS NULL) THEN
    RAISE EXCEPTION 'invalid:target' USING ERRCODE = 'check_violation';
  END IF;
  IF p_task_id IS NOT NULL THEN
    SELECT project INTO v_project FROM agent_tasks WHERE id = p_task_id;
    IF NOT FOUND THEN
      RAISE EXCEPTION 'invalid:task' USING ERRCODE = 'check_violation';
    END IF;
  ELSIF NOT EXISTS (SELECT 1 FROM agent_projects WHERE key = p_project) THEN
    RAISE EXCEPTION 'invalid:project' USING ERRCODE = 'check_violation';
  END IF;

  INSERT INTO agent_notes (project, task_id, body, created_by)
  VALUES (v_project, p_task_id, p_body, p_actor)
  RETURNING id INTO v_id;
  IF p_task_id IS NOT NULL THEN
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (p_task_id, p_actor, 'commented', left(p_body, 200));
  ELSE
    INSERT INTO agent_project_events (project, actor, kind, detail)
    VALUES (v_project, p_actor, 'note_added', left(p_body, 200));
  END IF;
  PERFORM pg_notify('agent_notes', v_id::text);
  RETURN v_id;
END $$;

-- The author rewrites a note that is not ingested yet. Editing a 'question'
-- note is the answer: it goes back to 'open' and keeps the question.
-- Returns ok | not_found | not_author | not_open | invalid:body.
CREATE OR REPLACE FUNCTION note_edit(p_id bigint, p_actor text, p_body text)
RETURNS text LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  o agent_notes;
BEGIN
  SELECT * INTO o FROM agent_notes WHERE id = p_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'not_found';
  END IF;
  IF o.created_by IS DISTINCT FROM p_actor THEN
    RETURN 'not_author';
  END IF;
  IF o.state NOT IN ('open','question') THEN
    RETURN 'not_open';
  END IF;
  IF btrim(coalesce(p_body, '')) = '' THEN
    RETURN 'invalid:body';
  END IF;
  UPDATE agent_notes SET body = p_body, state = 'open', updated_at = now() WHERE id = p_id;
  IF o.task_id IS NOT NULL THEN
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (o.task_id, p_actor, 'comment_edited', left(p_body, 200));
  ELSE
    INSERT INTO agent_project_events (project, actor, kind, detail)
    VALUES (o.project, p_actor, 'note_edited', left(p_body, 200));
  END IF;
  PERFORM pg_notify('agent_notes', p_id::text);
  RETURN 'ok';
END $$;

-- The author removes a note that is not ingested; the event keeps the body.
-- Returns ok | not_found | not_author | not_open.
CREATE OR REPLACE FUNCTION note_delete(p_id bigint, p_actor text)
RETURNS text LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  o agent_notes;
BEGIN
  SELECT * INTO o FROM agent_notes WHERE id = p_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'not_found';
  END IF;
  IF o.created_by IS DISTINCT FROM p_actor THEN
    RETURN 'not_author';
  END IF;
  IF o.state NOT IN ('open','question') THEN
    RETURN 'not_open';
  END IF;
  DELETE FROM agent_notes WHERE id = p_id;
  IF o.task_id IS NOT NULL THEN
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (o.task_id, p_actor, 'comment_deleted', left(o.body, 200));
  ELSE
    INSERT INTO agent_project_events (project, actor, kind, detail)
    VALUES (o.project, p_actor, 'note_deleted', left(o.body, 200));
  END IF;
  RETURN 'ok';
END $$;

-- Mark an open or question note as dealt with.
-- Returns ok | not_found | already | invalid:outcome.
CREATE OR REPLACE FUNCTION note_ingest(
  p_id bigint, p_actor text, p_outcome text, p_task_ids bigint[] DEFAULT '{}'
)
RETURNS text LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  o agent_notes;
BEGIN
  SELECT * INTO o FROM agent_notes WHERE id = p_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'not_found';
  END IF;
  IF o.state = 'ingested' THEN
    RETURN 'already';
  END IF;
  IF btrim(coalesce(p_outcome, '')) = '' THEN
    RETURN 'invalid:outcome';
  END IF;
  UPDATE agent_notes
     SET state = 'ingested', outcome = p_outcome, task_ids = coalesce(p_task_ids, '{}'),
         ingested_at = now(), ingested_by = p_actor
   WHERE id = p_id;
  IF o.task_id IS NOT NULL THEN
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (o.task_id, p_actor, 'comment_ingested', left(p_outcome, 200));
  ELSE
    INSERT INTO agent_project_events (project, actor, kind, detail)
    VALUES (o.project, p_actor, 'note_ingested', left(p_outcome, 200));
  END IF;
  RETURN 'ok';
END $$;

-- Ask the author about an open note. Returns ok | not_found | already (the
-- note is not open) | invalid:question.
CREATE OR REPLACE FUNCTION note_question(p_id bigint, p_actor text, p_question text)
RETURNS text LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  o agent_notes;
BEGIN
  SELECT * INTO o FROM agent_notes WHERE id = p_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'not_found';
  END IF;
  IF o.state <> 'open' THEN
    RETURN 'already';
  END IF;
  IF btrim(coalesce(p_question, '')) = '' THEN
    RETURN 'invalid:question';
  END IF;
  UPDATE agent_notes SET state = 'question', question = p_question WHERE id = p_id;
  IF o.task_id IS NOT NULL THEN
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (o.task_id, p_actor, 'comment_question', left(p_question, 200));
  ELSE
    INSERT INTO agent_project_events (project, actor, kind, detail)
    VALUES (o.project, p_actor, 'note_question', left(p_question, 200));
  END IF;
  RETURN 'ok';
END $$;

-- ingested -> open. Keeps outcome and task_ids, so the next reader sees what
-- was done last time. Returns ok | not_found | not_ingested.
CREATE OR REPLACE FUNCTION note_restore(p_id bigint, p_actor text)
RETURNS text LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  o agent_notes;
BEGIN
  SELECT * INTO o FROM agent_notes WHERE id = p_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'not_found';
  END IF;
  IF o.state <> 'ingested' THEN
    RETURN 'not_ingested';
  END IF;
  UPDATE agent_notes SET state = 'open', updated_at = now() WHERE id = p_id;
  IF o.task_id IS NOT NULL THEN
    INSERT INTO agent_task_events (task_id, actor, kind, detail)
    VALUES (o.task_id, p_actor, 'comment_restored', left(o.body, 200));
  ELSE
    INSERT INTO agent_project_events (project, actor, kind, detail)
    VALUES (o.project, p_actor, 'note_restored', left(o.body, 200));
  END IF;
  PERFORM pg_notify('agent_notes', p_id::text);
  RETURN 'ok';
END $$;

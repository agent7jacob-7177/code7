-- Applied by hand by the main agent; sets no password.
-- Task Desk web UI access to notes and project events: read the two tables and
-- change them only through the functions below (SECURITY DEFINER; they already
-- pin their search_path). Not loaded by the tests. Apply after 007_role_taskdesk.sql
-- (creates taskdesk_app) and 008_notes.sql, and again whenever 008_notes.sql is
-- re-applied (CREATE OR REPLACE resets SECURITY DEFINER; grants survive).

GRANT SELECT ON agent_notes, agent_project_events TO taskdesk_app;

ALTER FUNCTION project_edit(p_key text, p_actor text, p_changes jsonb, p_expected_updated_at timestamp with time zone) SECURITY DEFINER;
ALTER FUNCTION note_add(p_actor text, p_body text, p_project text, p_task_id bigint) SECURITY DEFINER;
ALTER FUNCTION note_edit(p_id bigint, p_actor text, p_body text) SECURITY DEFINER;
ALTER FUNCTION note_delete(p_id bigint, p_actor text) SECURITY DEFINER;
ALTER FUNCTION note_ingest(p_id bigint, p_actor text, p_outcome text, p_task_ids bigint[]) SECURITY DEFINER;
ALTER FUNCTION note_question(p_id bigint, p_actor text, p_question text) SECURITY DEFINER;
ALTER FUNCTION note_restore(p_id bigint, p_actor text) SECURITY DEFINER;

REVOKE EXECUTE ON FUNCTION
  project_edit(p_key text, p_actor text, p_changes jsonb, p_expected_updated_at timestamp with time zone),
  note_add(p_actor text, p_body text, p_project text, p_task_id bigint),
  note_edit(p_id bigint, p_actor text, p_body text),
  note_delete(p_id bigint, p_actor text),
  note_ingest(p_id bigint, p_actor text, p_outcome text, p_task_ids bigint[]),
  note_question(p_id bigint, p_actor text, p_question text),
  note_restore(p_id bigint, p_actor text)
  FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
  project_edit(p_key text, p_actor text, p_changes jsonb, p_expected_updated_at timestamp with time zone),
  note_add(p_actor text, p_body text, p_project text, p_task_id bigint),
  note_edit(p_id bigint, p_actor text, p_body text),
  note_delete(p_id bigint, p_actor text),
  note_ingest(p_id bigint, p_actor text, p_outcome text, p_task_ids bigint[]),
  note_question(p_id bigint, p_actor text, p_question text),
  note_restore(p_id bigint, p_actor text)
  TO agents, taskdesk_app;

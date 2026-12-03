-- Undo 008_notes.sql. Deletes all notes, project events and project descriptions.
DROP FUNCTION IF EXISTS project_edit(text, text, jsonb, timestamptz);
DROP FUNCTION IF EXISTS note_add(text, text, text, bigint);
DROP FUNCTION IF EXISTS note_edit(bigint, text, text);
DROP FUNCTION IF EXISTS note_delete(bigint, text);
DROP FUNCTION IF EXISTS note_ingest(bigint, text, text, bigint[]);
DROP FUNCTION IF EXISTS note_question(bigint, text, text);
DROP FUNCTION IF EXISTS note_restore(bigint, text);
DROP TABLE IF EXISTS agent_notes;
DROP TABLE IF EXISTS agent_project_events;
ALTER TABLE agent_projects
  DROP COLUMN IF EXISTS description,
  DROP COLUMN IF EXISTS updated_at;

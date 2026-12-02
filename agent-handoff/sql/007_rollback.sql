-- Undo 007_ui_functions.sql: drop the five Task Desk functions.
DROP FUNCTION IF EXISTS task_edit(bigint, text, jsonb, timestamptz);
DROP FUNCTION IF EXISTS task_reopen(bigint, text, boolean);
DROP FUNCTION IF EXISTS task_work_stop(bigint, text);
DROP FUNCTION IF EXISTS task_dep_add(bigint, text, bigint);
DROP FUNCTION IF EXISTS task_dep_remove(bigint, text, bigint);

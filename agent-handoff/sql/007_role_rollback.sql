-- Undo 007_role_taskdesk.sql. Run before 007_rollback.sql.
ALTER FUNCTION task_plan(p_created_by text, p_assignee text, p_title text, p_brief text, p_project text, p_phase text, p_kind text, p_labels text[], p_size text, p_parent_id bigint, p_depends_on bigint[], p_hold boolean, p_workdir text, p_github_ref text, p_priority integer, p_max_attempts integer) SECURITY INVOKER;
ALTER FUNCTION task_work_start(p_id bigint, p_actor text, p_worker text) SECURITY INVOKER;
ALTER FUNCTION task_hold(p_id bigint, p_actor text) SECURITY INVOKER;
ALTER FUNCTION task_release(p_id bigint, p_actor text, p_force boolean) SECURITY INVOKER;
ALTER FUNCTION task_close(p_id bigint, p_actor text, p_result text, p_result_url text) SECURITY INVOKER;
ALTER FUNCTION task_cancel(p_id bigint, p_actor text) SECURITY INVOKER;
ALTER FUNCTION task_retry(p_id bigint, p_actor text, p_note text) SECURITY INVOKER;
ALTER FUNCTION task_cost(p_id bigint, p_actor text, p_cost numeric, p_worker text) SECURITY INVOKER;
ALTER FUNCTION task_edit(p_id bigint, p_actor text, p_changes jsonb, p_expected_updated_at timestamp with time zone) SECURITY INVOKER;
ALTER FUNCTION task_reopen(p_id bigint, p_actor text, p_hold boolean) SECURITY INVOKER;
ALTER FUNCTION task_work_stop(p_id bigint, p_actor text) SECURITY INVOKER;
ALTER FUNCTION task_dep_add(p_id bigint, p_actor text, p_depends_on bigint) SECURITY INVOKER;
ALTER FUNCTION task_dep_remove(p_id bigint, p_actor text, p_depends_on bigint) SECURITY INVOKER;
GRANT EXECUTE ON FUNCTION
  task_plan(p_created_by text, p_assignee text, p_title text, p_brief text, p_project text, p_phase text, p_kind text, p_labels text[], p_size text, p_parent_id bigint, p_depends_on bigint[], p_hold boolean, p_workdir text, p_github_ref text, p_priority integer, p_max_attempts integer),
  task_work_start(p_id bigint, p_actor text, p_worker text),
  task_hold(p_id bigint, p_actor text),
  task_release(p_id bigint, p_actor text, p_force boolean),
  task_close(p_id bigint, p_actor text, p_result text, p_result_url text),
  task_cancel(p_id bigint, p_actor text),
  task_retry(p_id bigint, p_actor text, p_note text),
  task_cost(p_id bigint, p_actor text, p_cost numeric, p_worker text),
  task_edit(p_id bigint, p_actor text, p_changes jsonb, p_expected_updated_at timestamp with time zone),
  task_reopen(p_id bigint, p_actor text, p_hold boolean),
  task_work_stop(p_id bigint, p_actor text),
  task_dep_add(p_id bigint, p_actor text, p_depends_on bigint),
  task_dep_remove(p_id bigint, p_actor text, p_depends_on bigint)
  TO PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM taskdesk_app;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM taskdesk_app;
REVOKE USAGE ON SCHEMA public FROM taskdesk_app;
DROP ROLE IF EXISTS taskdesk_app;

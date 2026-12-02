-- Applied by hand by the main agent; sets no password.
-- Role for the Task Desk web UI: read the task tables and views, and change
-- rows only through the task_* functions below, which run as their owner
-- (SECURITY DEFINER; they already pin their search_path). Not loaded by the
-- tests: a role is cluster-wide. Apply after 007_ui_functions.sql, and again whenever 005, 006 or
-- 007 are re-applied (CREATE OR REPLACE resets SECURITY DEFINER; grants survive).

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'taskdesk_app') THEN
    CREATE ROLE taskdesk_app LOGIN;
  END IF;
END $$;

GRANT USAGE ON SCHEMA public TO taskdesk_app;
GRANT SELECT ON agent_tasks, agent_task_deps, agent_task_events, agent_projects,
                agent_task_dash, agent_project_progress, agent_task_activity
   TO taskdesk_app;

ALTER FUNCTION task_plan(p_created_by text, p_assignee text, p_title text, p_brief text, p_project text, p_phase text, p_kind text, p_labels text[], p_size text, p_parent_id bigint, p_depends_on bigint[], p_hold boolean, p_workdir text, p_github_ref text, p_priority integer, p_max_attempts integer) SECURITY DEFINER;
ALTER FUNCTION task_work_start(p_id bigint, p_actor text, p_worker text) SECURITY DEFINER;
ALTER FUNCTION task_hold(p_id bigint, p_actor text) SECURITY DEFINER;
ALTER FUNCTION task_release(p_id bigint, p_actor text, p_force boolean) SECURITY DEFINER;
ALTER FUNCTION task_close(p_id bigint, p_actor text, p_result text, p_result_url text) SECURITY DEFINER;
ALTER FUNCTION task_cancel(p_id bigint, p_actor text) SECURITY DEFINER;
ALTER FUNCTION task_retry(p_id bigint, p_actor text, p_note text) SECURITY DEFINER;
ALTER FUNCTION task_cost(p_id bigint, p_actor text, p_cost numeric, p_worker text) SECURITY DEFINER;
ALTER FUNCTION task_edit(p_id bigint, p_actor text, p_changes jsonb, p_expected_updated_at timestamp with time zone) SECURITY DEFINER;
ALTER FUNCTION task_reopen(p_id bigint, p_actor text, p_hold boolean) SECURITY DEFINER;
ALTER FUNCTION task_work_stop(p_id bigint, p_actor text) SECURITY DEFINER;
ALTER FUNCTION task_dep_add(p_id bigint, p_actor text, p_depends_on bigint) SECURITY DEFINER;
ALTER FUNCTION task_dep_remove(p_id bigint, p_actor text, p_depends_on bigint) SECURITY DEFINER;

-- SECURITY DEFINER lets every role that may EXECUTE these functions write tasks, and EXECUTE is
-- granted to PUBLIC by default. Take that away, so a read-only login (grafana_ro) cannot use them,
-- and grant it to the agents (group role) and the web UI only.
REVOKE EXECUTE ON FUNCTION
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
  FROM PUBLIC;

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
  TO agents, taskdesk_app;

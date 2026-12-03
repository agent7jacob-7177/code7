#!/usr/bin/python3
"""stall_watch: find agent_tasks that look stalled and ask agent07 to check them.

Runs on agent7 from a systemd user timer (every 3 hours). No model is involved here:
the script queries agent_tasks with psql and, when it finds stalled tasks, inserts ONE
chat_messages row to agent07. agent07's inbox listener then looks at each task and
records what it found on the task's history (event kind ``stall_check``).

A task counts as stalled when, for longer than STALL_HOURS (default 3):
  running   - claimed/running and the work started that long ago, or its heartbeat is
              more than 30 minutes old;
  waiting   - queued for a host with a dispatcher (agent7, agent007) while that host has
              nothing running, so the dispatcher should have picked it up;
  started   - queued for a no-dispatcher assignee (agent07-main) with work started, but
              nothing has happened on it since;
  deps done - on hold for dependencies that have all finished, so it should have been
              queued.
Tasks waiting on Jacob or a gate are never reported, and neither is backlog that has
not been started.

A task is reported again only after REPEAT_HOURS (default 24) if it is still stalled.

Environment: PG_SERVICE (default agent_db), AGENT_TASK_SCHEMA (default public),
STALL_WATCH_CHAT_TABLE (default public.chat_messages), STALL_HOURS, REPEAT_HOURS,
STALL_WATCH_STATE (default ~/.local/state/stall_watch.json), STALL_WATCH_TO (default
agent07), STALL_WATCH_DRY_RUN=1 prints the message instead of sending it.
"""

import json
import os
import subprocess
import sys
import time

SERVICE = os.environ.get("PG_SERVICE", "agent_db")
STALL_H = float(os.environ.get("STALL_HOURS", "3"))
REPEAT_H = float(os.environ.get("REPEAT_HOURS", "24"))
STATE = os.path.expanduser(os.environ.get("STALL_WATCH_STATE", "~/.local/state/stall_watch.json"))
TO = os.environ.get("STALL_WATCH_TO", "agent07")
SENDER = os.environ.get("STALL_WATCH_FROM", "agent7")
DRY = os.environ.get("STALL_WATCH_DRY_RUN") == "1"
NO_DISPATCHER = ("agent07-main", "jacob", "gate")
SCHEMA = os.environ.get("AGENT_TASK_SCHEMA", "public")
CHAT_TABLE = os.environ.get("STALL_WATCH_CHAT_TABLE", "public.chat_messages")

QUERY = """
with work_ev as (
  select task_id, max(at) as at from agent_task_events
  where kind in ('claimed','running') group by task_id
), busy as (
  select distinct assignee from agent_tasks where status in ('claimed','running')
), deps as (
  select d.task_id, count(*) as n,
         count(*) filter (where t.status in ('done','cancelled')) as finished,
         max(t.updated_at) as last_finished
  from agent_task_deps d join agent_tasks t on t.id = d.depends_on group by d.task_id
), last_ev as (
  select task_id, max(at) as at from agent_task_events
  where kind not like 'comment%' group by task_id
)
select json_agg(x order by x.id) from (
  select t.id, t.assignee, t.project, t.status, left(t.title, 90) as title,
         case
           when t.status in ('claimed','running') and
                (w.at < now() - make_interval(secs => %(h)s)
                 or t.heartbeat_at < now() - interval '30 minutes') then 'running'
           when t.status = 'queued' and t.assignee <> all(%(nd)s)
                and t.assignee not in (select assignee from busy)
                and coalesce(l.at, t.created_at) < now() - make_interval(secs => %(h)s) then 'waiting'
           when t.status = 'queued' and t.assignee = 'agent07-main' and t.started_at is not null
                and coalesce(l.at, t.started_at) < now() - make_interval(secs => %(h)s) then 'started'
           when t.status = 'hold' and t.hold_reason = 'deps' and d.n > 0 and d.n = d.finished
                and d.last_finished < now() - make_interval(secs => %(h)s) then 'deps done'
         end as why,
         round(extract(epoch from now() - coalesce(l.at, t.created_at)) / 3600, 1) as idle_h,
         round(extract(epoch from now() - t.heartbeat_at) / 60) as heartbeat_min
  from agent_tasks t
  left join last_ev l on l.task_id = t.id
  left join work_ev w on w.task_id = t.id
  left join deps d on d.task_id = t.id
  where t.status in ('claimed','running','queued','hold')
) x where x.why is not null
"""


def psql(sql, *args):
    # SQL goes in on stdin: psql does not expand :'var' in a -c string.
    cmd = ["psql", "-X", "-w", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", f"service={SERVICE}"]
    for a in args:
        cmd += ["-v", a]
    return subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=60, check=True).stdout.strip()


def find_stalled():
    nd = "'{" + ",".join(NO_DISPATCHER) + "}'"
    sql = QUERY.replace("%(h)s", str(int(STALL_H * 3600))).replace("%(nd)s", nd + "::text[]")
    out = psql(f'set search_path to "{SCHEMA}";\n' + sql)  # json_agg output spans several lines
    return (json.loads(out) if out else None) or []


def describe(r):
    if r["why"] == "running":
        hb = f", heartbeat {int(r['heartbeat_min'])} min old" if r.get("heartbeat_min") is not None else ""
        return f"{r['status']} for a long time{hb}"
    if r["why"] == "waiting":
        return f"queued for {r['assignee']} {r['idle_h']} h, but its dispatcher is idle"
    if r["why"] == "started":
        return f"started, then nothing for {r['idle_h']} h"
    return "on hold for dependencies that are all finished"


def message(rows):
    lines = [f"Stall check from {SENDER}: these tasks have had no progress for over {STALL_H:g} hours.", ""]
    for r in rows:
        lines.append(f"- #{r['id']} [{r['project'] or 'no project'}, {r['assignee']}] {r['title']}: {describe(r)}")
    lines += [
        "",
        "Please check each task, ONE at a time, read-only. Do not retry, cancel, close, merge or edit anything.",
        "1. terminal: `agent-task show ID | tail -40` and `agent-task events ID | tail -15`.",
        "2. If the task or its result names a pull request or branch, terminal: `gh pr view URL --json state,mergedAt,statusCheckRollup --jq '{state,mergedAt}'`.",
        "3. For a running task on agent7 or agent007: terminal `ssh agent7@10.131.1.219 'pgrep -af hermes | tail -3'` (agent007: agent007@10.131.1.178).",
        "4. Decide one verdict: FINE (it is moving or waiting for a good reason), DONE-NOT-CLOSED (the work is finished, the task was never closed), STUCK (nothing is happening), or UNSURE.",
        "5. mcp__postgres__execute_sql: INSERT INTO public.agent_task_events (task_id, actor, kind, detail) VALUES (ID, 'agent07', 'stall_check', '<VERDICT>: <one sentence with the evidence>');",
        "Then reply ONCE to this message with one line per task: #ID VERDICT evidence.",
    ]
    return "\n".join(lines)


def main():
    rows = find_stalled()
    now = time.time()
    try:
        state = json.load(open(STATE))
    except (OSError, ValueError):
        state = {}
    open_ids = {str(r["id"]) for r in rows}
    state = {k: v for k, v in state.items() if k in open_ids}  # forget tasks that recovered
    due = [r for r in rows if now - state.get(str(r["id"]), 0) >= REPEAT_H * 3600]
    if not due:
        json.dump(state, open(STATE, "w")) if not DRY else None
        return 0
    text = message(due)
    if DRY:
        print(text)
        return 0
    ident = psql(f"insert into {CHAT_TABLE} (sender, receiver, message, read_status) "
                 "values (:'s', :'r', :'m', false) returning identifier",
                 f"s={SENDER}", f"r={TO}", f"m={text}")
    for r in due:
        state[str(r["id"])] = now
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(state, open(STATE, "w"))
    print(f"sent message {ident.splitlines()[-1]} to {TO}: tasks {', '.join('#' + str(r['id']) for r in due)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

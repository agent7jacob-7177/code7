#!/usr/bin/python3
"""agent007_watch: hourly check, run on agent7, that asks agent07 to power agent007 off when idle.

agent007 is a part-time host: agent07 wakes it when tasks are queued for it. This check
catches the times it stays on with nothing to do (for example a forgotten hold). No model is
involved here: when agent007 answers ping, has no queued/claimed/running task, and no task of
agent007's has had any event for IDLE_MIN minutes, the script inserts ONE chat_messages row to
agent07. agent07's inbox listener then checks agent007 for other activity and powers it off.

A message is sent again only after REPEAT_HOURS while agent007 stays up and idle; the state
resets when agent007 is off or busy.

Environment: PG_SERVICE (default agent_db), AGENT007_IP (10.131.1.178), IDLE_MIN (60),
REPEAT_HOURS (3), AGENT007_WATCH_STATE (~/.local/state/agent007_watch.json),
AGENT007_WATCH_TO (agent07), AGENT007_WATCH_CHAT_TABLE (public.chat_messages),
AGENT007_WATCH_DRY_RUN=1 prints the message instead of sending it, AGENT007_WATCH_UP=0/1
overrides the ping (tests).
"""

import json
import os
import subprocess
import sys
import time

SERVICE = os.environ.get("PG_SERVICE", "agent_db")
IP = os.environ.get("AGENT007_IP", "10.131.1.178")
IDLE_MIN = float(os.environ.get("IDLE_MIN", "60"))
REPEAT_H = float(os.environ.get("REPEAT_HOURS", "3"))
STATE = os.path.expanduser(os.environ.get("AGENT007_WATCH_STATE", "~/.local/state/agent007_watch.json"))
TO = os.environ.get("AGENT007_WATCH_TO", "agent07")
SENDER = os.environ.get("AGENT007_WATCH_FROM", "agent7")
CHAT_TABLE = os.environ.get("AGENT007_WATCH_CHAT_TABLE", "public.chat_messages")
SCHEMA = os.environ.get("AGENT_TASK_SCHEMA", "public")
DRY = os.environ.get("AGENT007_WATCH_DRY_RUN") == "1"

QUERY = """
select json_build_object(
  'busy', (select count(*) from agent_tasks where assignee = 'agent007'
           and status in ('queued', 'claimed', 'running')),
  'idle_min', (select round(extract(epoch from now() - max(e.at)) / 60)
               from agent_task_events e join agent_tasks t on t.id = e.task_id
               where t.assignee = 'agent007' or t.claimed_by like 'agent007%'))
"""


def psql(sql, *args):
    cmd = ["psql", "-X", "-w", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", f"service={SERVICE}"]
    for a in args:
        cmd += ["-v", a]
    return subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=60, check=True).stdout.strip()


def is_up():
    forced = os.environ.get("AGENT007_WATCH_UP")
    if forced in ("0", "1"):
        return forced == "1"
    return subprocess.run(["ping", "-c1", "-W2", IP], capture_output=True).returncode == 0


def save(state):
    if DRY:
        return
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w") as fh:
        json.dump(state, fh)


def main():
    try:
        with open(STATE) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    if not is_up():
        save({})
        return 0
    info = json.loads(psql(f'set search_path to "{SCHEMA}";\n' + QUERY))
    idle = info["idle_min"]
    if info["busy"] or (idle is not None and idle < IDLE_MIN):
        save({})
        return 0
    now = time.time()
    if now - state.get("sent", 0) < REPEAT_H * 3600:
        return 0
    since = "no agent007 task has ever had activity" if idle is None else \
        f"the last activity on an agent007 task was {int(idle)} min ago"
    text = (f"agent007 check from {SENDER}: agent007 ({IP}) is powered on with no queued or running "
            f"tasks, and {since}.\n\n"
            "Please check it for other activity before powering it off: running emulators or Gradle, "
            "interactive SSH logins (`who`), the hold file ~/.hermes/agent007.hold on agent07 and what it "
            "names, and any lab test or task that uses agent007 (`agent-task board`). If nothing is using "
            "it: ssh agent007@10.131.1.178 'sudo systemctl poweroff' (it is woken again automatically when "
            "tasks are queued for it). Otherwise leave it on. Reply ONCE with what you found and did.")
    if DRY:
        print(text)
        return 0
    ident = psql(f"insert into {CHAT_TABLE} (sender, receiver, message, read_status) "
                 "values (:'s', :'r', :'m', false) returning identifier",
                 f"s={SENDER}", f"r={TO}", f"m={text}")
    save({"sent": now})
    print(f"sent message {ident.splitlines()[-1]} to {TO}: agent007 idle")
    return 0


if __name__ == "__main__":
    sys.exit(main())

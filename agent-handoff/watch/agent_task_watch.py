#!/usr/bin/python3
"""agent_task_watch: alert-only watcher for agent07 tasks.

Reads unseen events for tasks created_by='agent07', marks them seen, and
prints one alert line only for actionable events.  Also checks whether any
running task has a stale heartbeat (15+ min) and alerts once.

Silence mode: prints nothing when there is nothing to report.

Environment:
    PG_DSN                  PostgreSQL DSN (default: service=agent_db,
                            see ~/.pg_service.conf)
    AGENT_TASK_SCHEMA       Schema name for search_path (default: public)
    AGENT_TASK_HUMANS       Actors whose own events raise no alert (default: jacob)
    AGENT_TASK_WATCH_STATE  Path to the JSON state file (default:
                            ~/.hermes/agent_task_watch.json)
"""

import json
import os
import sys
import time

import psycopg
from psycopg.rows import dict_row


def inline_service(dsn):
    """Expand ``service=NAME`` from ~/.pg_service.conf into explicit parameters.

    psycopg only fails over across hosts it can see itself: with a host list
    hidden inside a libpq service file it keeps retrying the first host. Since
    agent_db is a Patroni cluster, inline the service before connecting.
    """
    import configparser
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    params = conninfo_to_dict(dsn)
    name = params.pop("service", None)
    if not name:
        return dsn
    parser = configparser.ConfigParser(interpolation=None)
    parser.read([os.environ.get("PGSERVICEFILE", os.path.expanduser("~/.pg_service.conf"))])
    if not parser.has_section(name):
        return dsn
    merged = dict(parser[name])
    merged.update(params)
    return make_conninfo("", **merged)

# ── defaults ──────────────────────────────────────────────────────────

DEFAULT_DSN = "service=agent_db"
DEFAULT_SCHEMA = "public"
DEFAULT_STATE = os.path.expanduser("~/.hermes/agent_task_watch.json")
CREATOR = "agent07"
SILENT_S = 15 * 60  # 15 minutes
HUMAN_ACTORS = {x.strip() for x in os.environ.get("AGENT_TASK_HUMANS", "jacob").split(",") if x.strip()}


# ── connection ────────────────────────────────────────────────────────

def _connect(dsn=None, schema=None):
    """Return an autocommit connection with the right search_path."""
    dsn = dsn or os.environ.get("PG_DSN", DEFAULT_DSN)
    schema = schema or os.environ.get("AGENT_TASK_SCHEMA", DEFAULT_SCHEMA)
    conn = psycopg.connect(inline_service(dsn), autocommit=True, row_factory=dict_row,
                           connect_timeout=10)
    conn.execute(f'SET search_path TO "{schema}"')
    return conn


# ── state file ────────────────────────────────────────────────────────

def load_state(path=DEFAULT_STATE):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path=DEFAULT_STATE, state=None):
    if state is None:
        state = load_state(path)
    with open(path, "w") as f:
        json.dump(state, f)


# ── main logic ────────────────────────────────────────────────────────

def main():
    state_path = os.environ.get("AGENT_TASK_WATCH_STATE", DEFAULT_STATE)
    st = load_state(state_path)
    now = time.time()

    # ── DB unreachable ───────────────────────────────────────────────
    # Both hosts are on Wi-Fi: retry once in-run, and alert only after 2 consecutive failed runs
    # (a single dropped connection is noise; a down DB fails every 2-minute run).
    conn, exc = None, None
    for attempt in range(2):
        try:
            conn = _connect()
            break
        except Exception as e:  # noqa: BLE001 - any connect failure counts
            exc = e
            if attempt == 0:
                time.sleep(5)
    if conn is None:
        st["db_failures"] = st.get("db_failures", 0) + 1
        if st["db_failures"] >= 2 and not st.get("db_alerted"):
            print(f"agent_task_watch: can't reach agent_db for {st['db_failures']} runs in a row ({exc})")
            st["db_alerted"] = True
        save_state(state_path, st)
        sys.exit(0)

    # Reset DB-failure tracking on success
    if st.pop("db_alerted", None):
        print("agent_task_watch: agent_db reachable again")
    st.pop("db_failures", None)

    alerts = []

    # ── 1. Unseen events for agent07's tasks ─────────────────────────
    try:
        cur = conn.execute(
            "UPDATE agent_task_events SET seen_by_creator = true "
            "WHERE NOT seen_by_creator "
            "AND EXISTS (SELECT 1 FROM agent_tasks "
            "            WHERE id = agent_task_events.task_id "
            "            AND created_by = %s) "
            "RETURNING id, task_id, actor, kind, detail, at",
            (CREATOR,),
        )
        unseen = cur.fetchall()
    except Exception:
        # If we can't even read, treat as unreachable
        if not st.get("db_alerted"):
            print(f"agent_task_watch: can't reach agent_db (events query)")
            st["db_alerted"] = True
            save_state(state_path, st)
        sys.exit(0)

    # Idle tracking persists across runs: {task_id: epoch when idle started}
    idle_since = st.setdefault("idle_since", {})

    for ev in sorted(unseen, key=lambda e: e["id"]):
        kind = ev["kind"]
        detail = ev["detail"] or ""
        at = ev["at"]
        task_id = ev["task_id"]

        # Changes Jacob made himself (Task Desk writes them with actor jacob) are not news to him.
        # The main agent reads them with `agent-task events --actor jacob --since ...`.
        if ev["actor"] in HUMAN_ACTORS:
            continue

        if kind == "done":
            alerts.append(f"Task #{task_id} done: {detail}")
            # Include result_url — we need to fetch it
            result_url = conn.execute(
                "SELECT result_url FROM agent_tasks WHERE id = %s",
                (task_id,),
            ).fetchone()
            if result_url and result_url["result_url"]:
                alerts[-1] += f" ({result_url['result_url']})"

        elif kind == "blocked":
            alerts.append(f"Task #{task_id} blocked: {detail}")

        elif kind == "failed":
            alerts.append(f"Task #{task_id} failed: {detail}")

        elif kind == "requeued":
            alerts.append(f"Task #{task_id} requeued: {detail}")

        elif kind == "cancelled":
            alerts.append(f"Task #{task_id} cancelled: {detail}")

        elif kind == "heartbeat_state":
            # Only alert on idle; track idle_since for 15+ min check
            if detail == "idle":
                idle_since.setdefault(str(task_id), at.timestamp())
            else:
                idle_since.pop(str(task_id), None)  # back to working

    # ── 2. Heartbeat_state idle lasting 15+ min (alert once) ─────────
    if idle_since:
        rows = conn.execute(
            "SELECT id, status, progress->>'state' AS st FROM agent_tasks WHERE id = ANY(%s)",
            ([int(t) for t in idle_since],),
        ).fetchall()
        cur_state = {str(r["id"]): (r["status"], r["st"]) for r in rows}
        alerted = st.setdefault("idle_alerted", [])
        for tid, idle_at in list(idle_since.items()):
            status, pst = cur_state.get(tid, (None, None))
            if status not in ("claimed", "running") or pst != "idle":
                idle_since.pop(tid, None)
                if tid in alerted:
                    alerted.remove(tid)
            elif now - idle_at > SILENT_S and tid not in alerted:
                alerts.append(f"Task #{tid} idle for {int((now - idle_at) // 60)} min")
                alerted.append(tid)

    # ── 3. Stale heartbeat for running tasks ─────────────────────────
    try:
        stale = conn.execute(
            "SELECT id, claimed_by, heartbeat_at, "
            "  EXTRACT(EPOCH FROM (now() - heartbeat_at))::int AS age_s "
            "FROM agent_tasks "
            "WHERE status = 'running' AND heartbeat_at IS NOT NULL "
            "AND EXTRACT(EPOCH FROM (now() - heartbeat_at)) > %s",
            (SILENT_S,),
        ).fetchall()
    except Exception:
        # If stale-heartbeat query fails, just skip that check
        stale = []

    for row in stale:
        task_id = row["id"]
        claimed_by = row["claimed_by"] or "unknown"
        host = claimed_by.split(":")[0] if claimed_by != "unknown" else "unknown"
        age_min = row["age_s"] // 60
        key = f"silent_{task_id}"
        if not st.get(key):
            alerts.append(
                f"dispatcher on {host} silent for {age_min} min on task #{task_id}"
            )
            st[key] = now

    # ── 4. Output ────────────────────────────────────────────────────
    if alerts:
        print("\n".join(alerts))

    save_state(state_path, st)
    conn.close()


if __name__ == "__main__":
    main()

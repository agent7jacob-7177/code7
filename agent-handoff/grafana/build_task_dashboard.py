#!/usr/bin/env python3
"""Builds the Grafana dashboard "Projects and tasks" (uid projects) from the agent_db views
agent_task_dash, agent_task_activity and agent_project_progress (sql/006_dashboard.sql).

usage: build_task_dashboard.py > projects.json
Install: copy the JSON to /var/lib/grafana/dashboards/projects/projects.json on the grafana host
(file-provisioned, picked up within a minute).
"""
import json
import os

DS = {"type": "grafana-postgresql-datasource", "uid": "agentdb"}
# Task Desk, the web interface for changing tasks (taskdesk repo); override with TASKDESK_URL.
TASKDESK = os.environ.get("TASKDESK_URL", "http://10.131.1.160:8787")
SCOPE = "project in ($project) and kind <> 'epic' and assignee <> 'smoke_nobody'"
LINK = ("case when github_ref like '%/%#%' then 'https://github.com/' || replace(github_ref, '#', '/issues/') "
        "else result_url end as link")
_ids = iter(range(1, 1000))


def target(sql, fmt="table"):
    return [{"refId": "A", "format": fmt, "rawQuery": True, "rawSql": " ".join(sql.split())}]


def panel(kind, title, x, y, w, h, sql, description="", fmt="table", **extra):
    p = {"id": next(_ids), "type": kind, "title": title, "description": description,
         "gridPos": {"x": x, "y": y, "w": w, "h": h}, "datasource": DS, "targets": target(sql, fmt)}
    p.update(extra)
    return p


def row(title, y):
    return {"id": next(_ids), "type": "row", "title": title, "collapsed": False,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}


def stat(title, x, sql, color, description="", unit="none", zero_color=None, decimals=None, y=0, w=4, h=4):
    """A big number. With zero_color the tile is quiet at 0 and coloured above it."""
    steps = [{"color": color, "value": None}]
    if zero_color:
        steps = [{"color": zero_color, "value": None}, {"color": color, "value": 1}]
    defaults = {"unit": unit, "color": {"mode": "thresholds"}, "noValue": "0",
                "thresholds": {"mode": "absolute", "steps": steps}}
    if decimals is not None:
        defaults["decimals"] = decimals
    return panel("stat", title, x, y, w, h, sql, description,
                 fieldConfig={"defaults": defaults, "overrides": []},
                 options={"colorMode": "value", "graphMode": "none", "justifyMode": "center",
                          "textMode": "value", "wideLayout": True,
                          "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}})


def prop(name, value):
    return {"id": name, "value": value}


def col(name, *props):
    return {"matcher": {"id": "byName", "options": name}, "properties": list(props)}


def width(n):
    return prop("custom.width", n)


def hidden(name):
    return col(name, prop("custom.hidden", True), prop("custom.hideFrom", {"viz": True}))


def linked(name):
    """The title cell opens the task in Task Desk in a new tab (same target as its number)."""
    return col(name, prop("links", [{"title": "Open in Task Desk", "targetBlank": True,
                                     "url": TASKDESK + '/task/${__data.fields["#"]}'}]))


def result_link(name, w):
    """The result cell opens the row's `link` (the PR or result page) in a new tab."""
    return col(name, width(w), prop("links", [{"title": "Open the PR or result", "url": "${__data.fields.link}",
                                               "targetBlank": True}]))


def task_id(name="#", w=55):
    """The task number opens that task in Task Desk (view, edit, change status) in a new tab."""
    return col(name, width(w), prop("links", [{"title": "Open in Task Desk", "targetBlank": True,
                                               "url": TASKDESK + "/task/${__value.raw}"}]))


def chip(name, mapping, w=110):
    """Text in a colour per value: {value: colour}."""
    options = {k: {"color": v, "index": i} for i, (k, v) in enumerate(mapping.items())}
    return col(name, width(w), prop("custom.cellOptions", {"type": "color-text"}),
               prop("mappings", [{"type": "value", "options": options}]))


def ago(name, w=130):
    return col(name, width(w), prop("unit", "dateTimeFromNow"))


def blank(*names):
    """Columns that may be null: show a dash there, not the table's empty-state text."""
    return [col(n, prop("noValue", "-")) for n in names]


def table(title, x, y, w, h, sql, overrides, description="", sort=None, empty="Nothing here"):
    options = {"showHeader": True, "cellHeight": "md", "footer": {"show": False}}
    if sort:
        options["sortBy"] = [{"displayName": sort[0], "desc": sort[1]}]
    return panel("table", title, x, y, w, h, sql, description,
                 fieldConfig={"defaults": {"custom": {"align": "auto", "filterable": False, "inspect": True, "wrapText": False},
                                           "noValue": empty},
                              "overrides": overrides},
                 options=options)


def count(state_filter):
    return f"select count(*) from agent_task_dash where {SCOPE} and {state_filter}"


BLUE, ORANGE, PURPLE, GREY, RED, GREEN = "#5B8FF9", "#F0994A", "#A97FDB", "#7A828E", "#EC5F6B", "#56B870"

panels = [
    # ── summary ─────────────────────────────────────────────────────────────
    stat("To do", 0, count("state = 'todo'"), BLUE, "Ready to start, nobody is on it yet."),
    stat("In progress", 4, count("state = 'in progress'"), ORANGE, "Being worked on right now.", zero_color=GREY),
    stat("Waiting on you", 8, count("state = 'needs jacob'"), PURPLE,
         "Needs a decision or an action from Jacob now.", zero_color=GREY),
    stat("On hold", 12, count("state = 'waiting'"), GREY,
         "Waiting for an earlier task, a gate or a manual release."),
    stat("Completed", 16, count("state = 'done' and $__timeFilter(updated_at)"), GREEN,
         "Finished in the selected time range."),
    stat("Needs attention", 20, count("state = 'problem'"), RED, "Failed or blocked.", zero_color=GREY),

    # ── now ─────────────────────────────────────────────────────────────────
    row("Now and next", 4),
    table("In progress", 0, 5, 24, 6,
          f"""select id as "#", title as task, project, worker as "who is on it",
                     started_at as started, heartbeat_at as "last update", {LINK}
                from agent_task_dash where {SCOPE} and state = 'in progress' order by started_at""",
          [task_id(), linked("task"), col("project", width(130)), col("who is on it", width(220)),
           ago("started", 140), ago("last update", 140), hidden("link")] + blank("started", "last update"),
          "What is being worked on and by whom.", empty="Nothing is being worked on right now"),
    table("Needs your input", 0, 11, 12, 8,
          f"""select id as "#", title as "what I need from you", project,
                     case when state = 'needs jacob' then 'now' else 'later' end as "when",
                     case when state = 'needs jacob' then ''
                          when cardinality(waiting_on) > 0
                            then 'after ' || (select string_agg('#' || w, ', ') from unnest(waiting_on) w)
                          else 'when its phase starts' end as "comes up",
                     {LINK}
                from agent_task_dash
               where project in ($project) and assignee = 'jacob' and status in ('queued', 'hold')
               order by (state <> 'needs jacob'), phase, id""",
          [task_id(), linked("what I need from you"), col("project", width(105)),
           chip("when", {"now": PURPLE, "later": GREY}, 65), col("comes up", width(165)), hidden("link")],
          "\"now\" items are waiting on you today. \"later\" items are yours too, but something else has to finish first.",
          empty="Nothing needs you"),

    table("Up next", 12, 11, 12, 8,
          f"""select id as "#", title as task, project, phase, assignee as owner, {LINK}
                from agent_task_dash where {SCOPE} and state = 'todo' order by priority desc, id""",
          [task_id(), linked("task"), col("project", width(105)), col("phase", width(165)),
           col("owner", width(115)), hidden("link")] + blank("phase"),
          "Ready to start, in the order they will be picked up.", empty="The queue is empty"),

    # ── progress ────────────────────────────────────────────────────────────
    row("Progress", 19),
    table("Projects", 0, 20, 12, 8,
          """select project_name as project,
                    count(*) filter (where state = 'done') as done,
                    count(*) as total,
                    round(100.0 * count(*) filter (where state = 'done') / count(*)) as progress,
                    count(*) filter (where state = 'in progress') as "in progress",
                    count(*) filter (where state = 'todo') as "to do",
                    count(*) filter (where state in ('waiting', 'needs jacob')) as waiting,
                    count(*) filter (where state = 'problem') as failed
               from agent_task_dash
              where project in ($project) and kind in ('task', 'admin') and state <> 'cancelled'
              group by project_name order by (count(*) filter (where state <> 'done') = 0), project_name""",
          [col("progress", prop("unit", "percent"), prop("min", 0), prop("max", 100), width(170),
               prop("custom.cellOptions", {"type": "gauge", "mode": "basic", "valueDisplayMode": "text"}),
               prop("color", {"mode": "fixed", "fixedColor": GREEN})),
           col("done", width(60)), col("total", width(60)), col("in progress", width(95)),
           col("to do", width(60)), col("waiting", width(75)),
           col("failed", width(65), prop("custom.cellOptions", {"type": "color-text"}),
               prop("thresholds", {"mode": "absolute", "steps": [{"color": "text", "value": None},
                                                               {"color": RED, "value": 1}]}))],
          "Tasks and admin items per project. Epics, gates and cancelled tasks are left out."),
    panel("timeseries", "Completed per day, by who did it", 12, 20, 12, 8,
          f"""select $__timeGroupAlias(updated_at, '1d'), worker as metric, count(*) as value
                from agent_task_dash where {SCOPE} and state = 'done' and $__timeFilter(updated_at)
               group by 1, 2 order by 1""",
          fmt="time_series",
          fieldConfig={"defaults": {"unit": "none", "decimals": 0, "min": 0,
                                    "color": {"mode": "palette-classic"},
                                    "custom": {"drawStyle": "bars", "fillOpacity": 80, "lineWidth": 0,
                                               "barAlignment": 0, "stacking": {"mode": "normal", "group": "A"}}},
                       "overrides": []},
          options={"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                   "tooltip": {"mode": "multi", "sort": "desc"}}),

    # ── done ────────────────────────────────────────────────────────────────
    row("Completed", 28),
    table("Completed in the selected time range", 0, 29, 24, 10,
          f"""select updated_at as finished, id as "#", title as task, project,
                     worker as "completed by", cost_usd as cost, result, {LINK}
                from agent_task_dash where {SCOPE} and state = 'done' and $__timeFilter(updated_at)
               order by updated_at desc limit 300""",
          [ago("finished", 125), task_id(), linked("task"), col("project", width(115)),
           col("completed by", width(190)),
           col("cost", width(80), prop("unit", "currencyUSD"), prop("decimals", 2), prop("custom.align", "right")),
           result_link("result", 600), hidden("link")] + blank("cost", "result"),
          "Cost is the model cost of the task. Subscription value, not money billed; local models are $0; "
          "\"-\" means it was not measured.", empty="Nothing finished in this time range"),
    panel("piechart", "Who completed them", 0, 39, 8, 7,
          f"""select worker, count(*) as tasks from agent_task_dash
               where {SCOPE} and state = 'done' and $__timeFilter(updated_at) group by 1 order by 2 desc""",
          fieldConfig={"defaults": {"color": {"mode": "palette-classic"}, "unit": "none"}, "overrides": []},
          options={"pieType": "donut", "displayLabels": ["value"],
                   "legend": {"displayMode": "table", "placement": "right", "showLegend": True, "values": ["value"]},
                   "reduceOptions": {"calcs": ["lastNotNull"], "fields": "/^tasks$/", "values": True},
                   "tooltip": {"mode": "single"}}),
    table("Cost by project and who did it", 8, 39, 10, 7,
          f"""select project, worker as "who", count(*) as tasks,
                     sum(cost_usd) as cost, round(avg(cost_usd), 2) as "per task"
                from agent_task_dash
               where {SCOPE} and state = 'done' and $__timeFilter(updated_at) and cost_usd is not null
               group by 1, 2 order by sum(cost_usd) desc, count(*) desc""",
          [col("project", width(120)), col("tasks", width(70)),
           col("cost", width(90), prop("unit", "currencyUSD"), prop("decimals", 2)),
           col("per task", width(90), prop("unit", "currencyUSD"), prop("decimals", 2))],
          "Tasks with a recorded cost. Subscription value, not money billed; local models are $0.",
          empty="No costs recorded in this time range"),
    stat("Cost in this time range", 18, f"select coalesce(sum(cost_usd), 0) from agent_task_dash where {SCOPE} "
         "and state = 'done' and $__timeFilter(updated_at)", PURPLE,
         "Model cost of the tasks finished in the selected time range. On the Claude subscription this is the "
         "value used, not money billed. Local models count as $0.", unit="currencyUSD", decimals=2, y=39, w=6, h=4),
    stat("Completed, all time", 18, count("state = 'done'"), GREEN, y=43, w=6, h=3),

    # ── waiting, failed, history ───────────────────────────────────────────────────────────────
    row("Waiting, failed and history", 46),
    table("On hold", 0, 47, 12, 9,
          f"""select id as "#", title as task, project, phase,
                     case when cardinality(waiting_on) > 0
                            then 'after ' || (select string_agg('#' || w, ', ') from unnest(waiting_on) w)
                          when kind = 'gate' then 'gate not passed yet'
                          when hold_reason = 'deps' then 'earlier tasks'
                          else 'released by hand' end as "waiting for",
                     {LINK}
                from agent_task_dash where {SCOPE} and state = 'waiting' and assignee <> 'jacob'
               order by project_name, phase, id""",
          [task_id(), linked("task"), col("project", width(105)), col("phase", width(110)),
           col("waiting for", width(160)), hidden("link")] + blank("phase"), empty="Nothing is on hold"),

    # ── trouble and history ─────────────────────────────────────────────────
    table("Failed or blocked", 12, 47, 12, 9,
          f"""select id as "#", title as task, project, status, worker as who,
                     updated_at as "since", left(coalesce(error, result, ''), 160) as "what happened", {LINK}
                from agent_task_dash where {SCOPE} and state = 'problem' order by updated_at desc""",
          [task_id(), linked("task"), col("project", width(105)),
           chip("status", {"failed": RED, "blocked": ORANGE}, 75), col("who", width(190)),
           ago("since", 115), hidden("what happened"), hidden("link")],
          "Tasks that stopped without finishing. Retry, finish by hand or cancel them.", empty="Nothing failed"),
    table("Recent activity", 0, 56, 24, 9,
          """select at as "when", kind as event, '#' || task_id || '  ' || title as task, task_id, actor as by,
                    left(coalesce(detail, ''), 140) as detail
               from agent_task_activity where project in ($project) and $__timeFilter(at)
              order by at desc limit 200""",
          [ago("when", 120),
           chip("event", {"done": GREEN, "created": BLUE, "started": ORANGE, "claimed": ORANGE,
                          "running": ORANGE, "failed": RED, "blocked": RED, "crashed": RED,
                          "cancelled": GREY, "held": GREY, "released": BLUE,
                          "requeued": ORANGE, "retry": ORANGE}, 85),
           col("task", width(560), prop("links", [{"title": "Open in Task Desk", "targetBlank": True,
                                                    "url": TASKDESK + "/task/${__data.fields.task_id}"}])),
           hidden("task_id"), col("by", width(110))], empty="No activity in this time range"),
]

# ---- Claude Max quota (task 353): Prometheus, fed by ~/.hermes/scripts/claude_usage_exporter.py on agent07
PROM = {"type": "prometheus", "uid": "admzqz4mp8v0ga"}
QUOTA_H = 6  # height of the quota band inserted under the tiles


def prom(kind, title, x, y, w, h, expr, description="", legend="", **extra):
    # Gauges and stats read the latest value with an instant query: a range query on a narrow panel
    # gets a step of an hour or more, and on a series younger than one step it returns no points.
    instant = kind != "timeseries"
    p = {"id": next(_ids), "type": kind, "title": title, "description": description,
         "gridPos": {"x": x, "y": y, "w": w, "h": h}, "datasource": PROM,
         "targets": [{"refId": "A", "expr": expr, "legendFormat": legend, "datasource": PROM,
                      "instant": instant, "range": not instant}]}
    p.update(extra)
    return p


def quota_gauge(title, x, window, description):
    return prom("gauge", title, x, 5, 4, 5, f'claude_max_utilization_percent{{window="{window}"}}', description,
                fieldConfig={"defaults": {"unit": "percent", "min": 0, "max": 100, "decimals": 0,
                                          "noValue": "no data (lookup failing)",
                                          "color": {"mode": "thresholds"},
                                          "thresholds": {"mode": "absolute", "steps": [
                                              {"color": GREEN, "value": None}, {"color": ORANGE, "value": 70},
                                              {"color": RED, "value": 90}]}}, "overrides": []},
                options={"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                         "showThresholdMarkers": True, "showThresholdLabels": False})


def resets_in(title, x, window):
    return prom("stat", title, x, 5, 4, 5,
                f'claude_max_resets_at_seconds{{window="{window}"}} - time()', "Time until this window starts over.",
                fieldConfig={"defaults": {"unit": "dtdurations", "decimals": 0, "noValue": "-",
                                          "color": {"mode": "fixed", "fixedColor": BLUE}}, "overrides": []},
                options={"colorMode": "value", "graphMode": "none", "justifyMode": "center", "textMode": "value",
                         "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}})


QUOTA_NOTE = ("Share of the Claude Max subscription used (Claude Code on agent07 and agent7, and Hermes on the "
              "subscription). Read every 5 minutes from the endpoint behind Claude Code's /usage screen, which "
              "Anthropic does not document, so it may change. 100% means work pauses until the reset.")
quota_panels = [
    row("Claude Max quota", 4),
    quota_gauge("5-hour window used", 0, "5h", QUOTA_NOTE),
    resets_in("5-hour resets in", 4, "5h"),
    quota_gauge("Weekly window used", 8, "7d", QUOTA_NOTE),
    resets_in("Weekly resets in", 12, "7d"),
    prom("timeseries", "Quota used over time", 16, 5, 8, 5, "claude_max_utilization_percent", QUOTA_NOTE,
         legend="{{window}}",
         fieldConfig={"defaults": {"unit": "percent", "min": 0, "max": 100,
                                   "custom": {"lineWidth": 2, "fillOpacity": 10, "spanNulls": False}},
                      "overrides": []},
         options={"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}}),
]
for p_ in panels:
    if p_["gridPos"]["y"] >= 4:
        p_["gridPos"]["y"] += QUOTA_H
panels = panels[:6] + quota_panels + panels[6:]

dashboard = {
    "uid": "projects",
    "title": "Projects and tasks",
    "description": "All work tracked in agent_db: what is queued, running, waiting on Jacob and finished.",
    "tags": ["projects", "tasks"],
    "timezone": "browser",
    "schemaVersion": 39,
    "version": 6,
    "links": [{"title": "Task Desk (edit tasks)", "type": "link", "icon": "external link",
               "url": TASKDESK, "targetBlank": True}],
    "editable": True,
    "graphTooltip": 1,
    "refresh": "1m",
    "time": {"from": "now-7d", "to": "now"},
    "timepicker": {"refresh_intervals": ["30s", "1m", "5m", "15m"]},
    "templating": {"list": [{
        "name": "project", "label": "Project", "type": "query", "datasource": DS,
        "query": "select distinct project from agent_task_dash order by 1",
        "refresh": 2, "multi": True, "includeAll": True, "sort": 1,
        "current": {"text": "All", "value": "$__all"},
    }]},
    "panels": panels,
}

if __name__ == "__main__":
    print(json.dumps(dashboard, indent=1))

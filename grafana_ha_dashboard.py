#!/usr/bin/env python3
"""Build + push the 'Home Assistant' Grafana dashboard (run on grafana host 229)."""
import json, sys, urllib.request

PROM = {"type": "prometheus", "uid": "admzqz4mp8v0ga"}
LOKI = {"type": "loki", "uid": "loki"}
J = 'job="node_export_226"'
HA = '{host="homeassistant", unit="home-assistant@homeassistant.service"}'
RX = r'| regexp `^\S+ \S+ (?P<halevel>[A-Z]+) \((?P<thread>[^)]*)\) \[(?P<logger>[^\]]+)\]`'

panels, pid, y = [], [0], [0]


def nid():
    pid[0] += 1
    return pid[0]


def row(title):
    panels.append({"type": "row", "title": title, "id": nid(), "collapsed": False,
                   "gridPos": {"h": 1, "w": 24, "x": 0, "y": y[0]}, "panels": []})
    y[0] += 1


def P(ptype, title, targets, x, w, h, ds=PROM, unit=None, thresholds=None, mappings=None,
      options=None, custom=None, minv=None, maxv=None, decimals=None, overrides=None, desc=None):
    tg = []
    for i, t in enumerate(targets):
        t = dict(t)
        t.setdefault("refId", chr(65 + i))
        t["datasource"] = ds
        tg.append(t)
    defaults = {}
    if unit: defaults["unit"] = unit
    if minv is not None: defaults["min"] = minv
    if maxv is not None: defaults["max"] = maxv
    if decimals is not None: defaults["decimals"] = decimals
    if thresholds:
        defaults["thresholds"] = {"mode": "absolute", "steps": [
            {"color": c, "value": v} for v, c in thresholds]}
        defaults["color"] = {"mode": "thresholds"}
    if mappings: defaults["mappings"] = mappings
    if custom: defaults["custom"] = custom
    p = {"type": ptype, "title": title, "id": nid(), "datasource": ds, "targets": tg,
         "gridPos": {"h": h, "w": w, "x": x, "y": y[0]},
         "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
         "options": options or {}}
    if desc: p["description"] = desc
    panels.append(p)
    return p


def prom(expr, legend=None, instant=False):
    t = {"expr": expr, "range": not instant, "instant": instant}
    if legend: t["legendFormat"] = legend
    return t


def loki(expr, legend=None, instant=False):
    t = {"expr": expr, "queryType": "instant" if instant else "range"}
    if legend: t["legendFormat"] = legend
    return t


STAT = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        "colorMode": "background", "graphMode": "none", "textMode": "value", "justifyMode": "center"}
STAT_SPARK = dict(STAT, graphMode="area", colorMode="value")
GAUGE = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
         "showThresholdLabels": False, "showThresholdMarkers": True}
TS = {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
      "tooltip": {"mode": "multi", "sort": "desc"}}
LOGS = {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending",
        "enableLogDetails": True, "dedupStrategy": "none", "prettifyLogMessage": False}
LINE = {"drawStyle": "line", "lineWidth": 1, "fillOpacity": 10, "showPoints": "never",
        "spanNulls": True}
BARS = {"drawStyle": "bars", "fillOpacity": 80, "lineWidth": 1, "stacking": {"mode": "normal"},
        "showPoints": "never"}
UPDOWN = [{"type": "value", "options": {
    "1": {"text": "RUNNING", "color": "green", "index": 0},
    "0": {"text": "DOWN", "color": "red", "index": 1}}},
    {"type": "special", "options": {"match": "null", "result": {"text": "NO DATA", "color": "red"}}}]

# ---------------- Overview ----------------
row("Overview")
P("stat", "Home Assistant service",
  [prom(f'node_systemd_unit_state{{{J},name="home-assistant@homeassistant.service",state="active"}}', instant=True)],
  0, 4, 4, mappings=UPDOWN, thresholds=[(None, "red"), (1, "green")], options=STAT,
  desc="systemd state of home-assistant@homeassistant.service (node_exporter systemd collector)")
P("stat", "Exporter reachable", [prom(f'up{{{J}}}', instant=True)], 4, 3, 4,
  mappings=[{"type": "value", "options": {"1": {"text": "UP", "color": "green"},
                                          "0": {"text": "DOWN", "color": "red"}}}],
  thresholds=[(None, "red"), (1, "green")], options=STAT)
P("stat", "Host uptime", [prom(f'node_time_seconds{{{J}}} - node_boot_time_seconds{{{J}}}', instant=True)],
  7, 3, 4, unit="s", decimals=1, thresholds=[(None, "blue")], options=dict(STAT, colorMode="value"))
P("gauge", "CPU temp", [prom(f'max(node_hwmon_temp_celsius{{{J}}})')], 10, 3, 4, unit="celsius",
  minv=30, maxv=85, decimals=1, thresholds=[(None, "green"), (65, "orange"), (75, "red")], options=GAUGE)
P("gauge", "CPU", [prom(f'100 * (1 - avg(rate(node_cpu_seconds_total{{{J},mode="idle"}}[$__rate_interval])))')],
  13, 3, 4, unit="percent", minv=0, maxv=100, decimals=0,
  thresholds=[(None, "green"), (70, "orange"), (90, "red")], options=GAUGE)
P("gauge", "RAM", [prom(f'100 * (1 - node_memory_MemAvailable_bytes{{{J}}} / node_memory_MemTotal_bytes{{{J}}})')],
  16, 3, 4, unit="percent", minv=0, maxv=100, decimals=0,
  thresholds=[(None, "green"), (75, "orange"), (90, "red")], options=GAUGE)
P("gauge", "Root disk", [prom(f'100 * (1 - node_filesystem_avail_bytes{{{J},mountpoint="/"}} / node_filesystem_size_bytes{{{J},mountpoint="/"}})')],
  19, 2, 4, unit="percent", minv=0, maxv=100, decimals=0,
  thresholds=[(None, "green"), (80, "orange"), (90, "red")], options=GAUGE)
P("stat", "HA errors (1h)",
  [loki(f'sum(count_over_time({HA} |~ "^\\\\S+ \\\\S+ (ERROR|CRITICAL) " [1h]))', instant=True)],
  21, 3, 2, ds=LOKI, thresholds=[(None, "green"), (1, "orange"), (50, "red")], decimals=0,
  mappings=[{"type": "special", "options": {"match": "null", "result": {"text": "0", "color": "green"}}}],
  options=STAT)
P("stat", "HA warnings (1h)",
  [loki(f'sum(count_over_time({HA} |~ "^\\\\S+ \\\\S+ WARNING " [1h]))', instant=True)],
  21, 3, 2, ds=LOKI, thresholds=[(None, "green"), (1, "yellow"), (100, "orange")], decimals=0,
  mappings=[{"type": "special", "options": {"match": "null", "result": {"text": "0", "color": "green"}}}],
  options=STAT)
panels[-1]["gridPos"]["y"] = y[0] + 2
y[0] += 4

P("state-timeline", "Service state",
  [prom(f'node_systemd_unit_state{{{J},state="active"}}', legend="{{name}}")], 0, 12, 6,
  mappings=UPDOWN[:1], thresholds=[(None, "red"), (1, "green")],
  options={"showValue": "never", "mergeValues": True, "rowHeight": 0.8,
           "legend": {"showLegend": False}}, custom={"fillOpacity": 80, "lineWidth": 0})
P("stat", "Alloy log shipping (lines / 5m)",
  [loki('sum(count_over_time({host="homeassistant"} [5m]))', legend="lines")], 12, 4, 6, ds=LOKI,
  thresholds=[(None, "red"), (1, "green")], options=STAT_SPARK, decimals=0,
  desc="0 means the Pi stopped shipping journald to Loki (docker container 'alloy' on the Pi)")
P("bargauge", "Top HA error sources ($__range)",
  [loki(f'topk(10, sum by (logger) (count_over_time({HA} {RX} | halevel=~"ERROR|CRITICAL" [$__range])))',
        legend="{{logger}}", instant=True)], 16, 8, 6, ds=LOKI, decimals=0,
  thresholds=[(None, "orange"), (100, "red")],
  options={"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
           "orientation": "horizontal", "displayMode": "gradient", "showUnfilled": True})
y[0] += 6

# ---------------- System ----------------
row("Raspberry Pi system")
P("timeseries", "CPU usage by mode",
  [prom(f'100 * sum by (mode) (rate(node_cpu_seconds_total{{{J},mode!="idle"}}[$__rate_interval])) / scalar(count(node_cpu_seconds_total{{{J},mode="idle"}}))', legend="{{mode}}")],
  0, 8, 7, unit="percent", minv=0, custom=dict(LINE, stacking={"mode": "normal"}, fillOpacity=40), options=TS)
P("timeseries", "Load average",
  [prom(f'node_load1{{{J}}}', "1m"), prom(f'node_load5{{{J}}}', "5m"), prom(f'node_load15{{{J}}}', "15m"),
   prom(f'count(node_cpu_seconds_total{{{J},mode="idle"}})', "cores")],
  8, 8, 7, minv=0, custom=LINE, options=TS,
  overrides=[{"matcher": {"id": "byName", "options": "cores"}, "properties": [
      {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}},
      {"id": "color", "value": {"mode": "fixed", "fixedColor": "red"}},
      {"id": "custom.fillOpacity", "value": 0}]}])
P("timeseries", "CPU temperature",
  [prom(f'max(node_hwmon_temp_celsius{{{J}}})', "cpu")], 16, 8, 7, unit="celsius", custom=LINE, options=TS,
  thresholds=[(None, "green"), (65, "orange"), (75, "red")])
panels[-1]["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "line+area"}
panels[-1]["fieldConfig"]["defaults"]["color"] = {"mode": "palette-classic"}
y[0] += 7
P("timeseries", "Memory",
  [prom(f'node_memory_MemTotal_bytes{{{J}}} - node_memory_MemAvailable_bytes{{{J}}}', "used"),
   prom(f'node_memory_Buffers_bytes{{{J}}} + node_memory_Cached_bytes{{{J}}}', "cache+buffers"),
   prom(f'node_memory_MemTotal_bytes{{{J}}}', "total"),
   prom(f'node_memory_SwapTotal_bytes{{{J}}} - node_memory_SwapFree_bytes{{{J}}}', "swap used")],
  0, 8, 7, unit="bytes", minv=0, custom=LINE, options=TS)
P("timeseries", "Disk usage",
  [prom(f'100 * (1 - node_filesystem_avail_bytes{{{J},fstype=~"ext4|vfat"}} / node_filesystem_size_bytes{{{J},fstype=~"ext4|vfat"}})', "{{mountpoint}}")],
  8, 8, 7, unit="percent", minv=0, maxv=100, custom=LINE, options=TS)
P("timeseries", "SD card I/O",
  [prom(f'rate(node_disk_read_bytes_total{{{J},device="mmcblk0"}}[$__rate_interval])', "read"),
   prom(f'-rate(node_disk_written_bytes_total{{{J},device="mmcblk0"}}[$__rate_interval])', "write")],
  16, 8, 7, unit="Bps", custom=LINE, options=TS)
y[0] += 7
P("timeseries", "Network (wlan0)",
  [prom(f'rate(node_network_receive_bytes_total{{{J},device="wlan0"}}[$__rate_interval])', "rx"),
   prom(f'-rate(node_network_transmit_bytes_total{{{J},device="wlan0"}}[$__rate_interval])', "tx")],
  0, 12, 7, unit="Bps", custom=LINE, options=TS)
P("timeseries", "Network errors / drops (wlan0)",
  [prom(f'rate(node_network_receive_errs_total{{{J},device="wlan0"}}[$__rate_interval])', "rx errs"),
   prom(f'rate(node_network_transmit_errs_total{{{J},device="wlan0"}}[$__rate_interval])', "tx errs"),
   prom(f'rate(node_network_receive_drop_total{{{J},device="wlan0"}}[$__rate_interval])', "rx drop")],
  12, 12, 7, unit="pps", minv=0, custom=LINE, options=TS)
y[0] += 7

# ---------------- HA logs ----------------
row("Home Assistant logs")
P("timeseries", "HA log events by level",
  [loki(f'sum by (halevel) (count_over_time({HA} {RX} | halevel=~"ERROR|WARNING|CRITICAL" [$__interval]))', "{{halevel}}")],
  0, 24, 7, ds=LOKI, minv=0, custom=BARS, options=TS,
  overrides=[{"matcher": {"id": "byName", "options": n}, "properties": [
      {"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]}
      for n, c in [("ERROR", "red"), ("WARNING", "yellow"), ("CRITICAL", "purple")]])
y[0] += 7
P("logs", "HA errors & warnings",
  [loki(f'{HA} |~ "^\\\\S+ \\\\S+ (ERROR|WARNING|CRITICAL) " |~ "(?i)$search"')], 0, 24, 12, ds=LOKI, options=LOGS)
y[0] += 12
P("logs", "All HA logs (incl. tracebacks)",
  [loki(f'{HA} |~ "(?i)$search"')], 0, 24, 12, ds=LOKI, options=LOGS)
y[0] += 12

# ---------------- Host logs ----------------
row("Host logs (journald)")
P("timeseries", "Log lines by unit",
  [loki('sum by (unit) (count_over_time({host="homeassistant", unit=~".+"} [$__interval]))', "{{unit}}")],
  0, 12, 8, ds=LOKI, minv=0, custom=BARS, options=TS)
P("logs", "Host errors (all units, journald priority err+)",
  [loki('{host="homeassistant", level=~"error|crit|alert|emerg"} |~ "(?i)$search"')],
  12, 12, 8, ds=LOKI, options=LOGS)
y[0] += 8

dash = {
    "uid": "home-assistant", "title": "Home Assistant", "tags": ["homeassistant", "raspberry-pi", "226"],
    "timezone": "browser", "editable": True, "refresh": "1m", "schemaVersion": 39,
    "time": {"from": "now-6h", "to": "now"},
    "description": "Home Assistant Pi 10.131.1.226: service state, system metrics (prometheus 229, job node_export_226) and logs (Loki, host=homeassistant). Built by agent07.",
    "templating": {"list": [{"type": "textbox", "name": "search", "label": "Log search (regex)",
                             "query": "", "current": {"text": "", "value": ""}, "hide": 0}]},
    "links": [{"title": "Home Assistant UI", "type": "link", "url": "http://10.131.1.226:8123",
               "targetBlank": True, "icon": "external link"},
              {"title": "Devices Lite", "type": "link", "url": "/d/bdn094yxpsa9se/devices-lite", "icon": "dashboard"}],
    "panels": panels,
}

if __name__ == "__main__":
    body = {"dashboard": dash, "folderUid": "", "overwrite": True,
            "message": "agent07: Home Assistant dashboard"}
    req = urllib.request.Request("http://127.0.0.1:3000/api/dashboards/db", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "X-AGENT-USER": "admin"})
    print(urllib.request.urlopen(req).read().decode())
    # run every target through Grafana's query API to prove they return data
    import time
    now = int(time.time() * 1000)
    bad = 0
    for p in panels:
        for t in p.get("targets", []):
            q = dict(t)
            q["expr"] = q["expr"].replace("$__rate_interval", "2m").replace("$__interval", "5m") \
                .replace("$__range", "6h").replace("$search", "")
            q["intervalMs"] = 60000; q["maxDataPoints"] = 100
            r = urllib.request.Request("http://127.0.0.1:3000/api/ds/query",
                                       data=json.dumps({"from": str(now - 6 * 3600 * 1000), "to": str(now), "queries": [q]}).encode(),
                                       headers={"Content-Type": "application/json", "X-AGENT-USER": "admin"})
            try:
                res = json.load(urllib.request.urlopen(r))["results"]["A" if False else q["refId"]]
                frames = res.get("frames", [])
                rows = sum(len(f["data"]["values"][0]) if f["data"]["values"] else 0 for f in frames)
                status = "ERR " + res["error"] if res.get("error") else ("ok" if rows else "EMPTY")
            except Exception as e:
                status = "EXC %s" % e
            if status != "ok": bad += 1
            print(f'{status:6} {p["title"][:40]:40} {q["refId"]} frames={len(frames) if "frames" in dir() else "-"}')
    print("problems:", bad)

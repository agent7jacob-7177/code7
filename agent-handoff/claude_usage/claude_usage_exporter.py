#!/usr/bin/python3
"""Write Claude Max quota usage to the node textfile collector (task 353).

Reads the OAuth access token Claude Code keeps in ~/.claude/.credentials.json (never printed or
exported) and asks the endpoint behind Claude Code's /usage screen (undocumented, may change) for
the 5-hour and weekly utilisation. Writes /var/lib/node-textfile/claude_max.prom atomically;
Alloy ships it to Prometheus on the grafana host.

On failure the old utilisation lines are dropped and claude_max_scrape_ok is 0, so Grafana shows
"no data / stale" instead of an old value. Run by the user timer claude-usage.timer (every 5 min).
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime

CREDS = os.path.expanduser("~/.claude/.credentials.json")
OUT = os.environ.get("CLAUDE_USAGE_PROM", "/var/lib/node-textfile/claude_max.prom")
URL = "https://api.anthropic.com/api/oauth/usage"
WINDOWS = {"five_hour": "5h", "seven_day": "7d", "seven_day_opus": "7d_opus", "seven_day_sonnet": "7d_sonnet"}


def fetch() -> dict:
    with open(CREDS) as fh:
        oauth = json.load(fh)["claudeAiOauth"]
    req = urllib.request.Request(URL, headers={
        "Authorization": "Bearer " + oauth["accessToken"],
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-code",
    })
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.load(resp)
    data["_token_expires"] = oauth.get("expiresAt", 0) / 1000
    return data


def render(data: dict | None, error: str = "") -> str:
    now = time.time()
    lines = [
        "# HELP claude_max_scrape_ok 1 when the last usage lookup worked.",
        "# TYPE claude_max_scrape_ok gauge",
        f"claude_max_scrape_ok {1 if data else 0}",
        "# HELP claude_max_scrape_timestamp_seconds Time of the last lookup attempt.",
        "# TYPE claude_max_scrape_timestamp_seconds gauge",
        f"claude_max_scrape_timestamp_seconds {now:.0f}",
    ]
    if not data:
        return "\n".join(lines) + "\n"
    lines += ["# HELP claude_max_utilization_percent Share of the Claude Max usage window used.",
              "# TYPE claude_max_utilization_percent gauge"]
    resets = []
    for key, label in WINDOWS.items():
        win = data.get(key)
        if not win or win.get("utilization") is None:
            continue
        pct = win.get("utilization_precise", win["utilization"])
        lines.append(f'claude_max_utilization_percent{{window="{label}"}} {float(pct)}')
        if win.get("resets_at"):
            ts = datetime.fromisoformat(win["resets_at"]).timestamp()
            resets.append(f'claude_max_resets_at_seconds{{window="{label}"}} {ts:.0f}')
    lines += ["# HELP claude_max_resets_at_seconds When the usage window resets (unix time).",
              "# TYPE claude_max_resets_at_seconds gauge", *resets,
              "# HELP claude_max_token_expires_seconds When Claude Code's saved access token expires.",
              "# TYPE claude_max_token_expires_seconds gauge",
              f"claude_max_token_expires_seconds {data['_token_expires']:.0f}"]
    return "\n".join(lines) + "\n"


def main() -> int:
    try:
        data, err = fetch(), ""
    except Exception as exc:  # network, expired token, changed endpoint
        data, err = None, f"{type(exc).__name__}: {exc}"
    tmp = OUT + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(render(data))
    os.replace(tmp, OUT)
    if err:
        print("claude usage lookup failed:", err, file=sys.stderr)
        return 1
    print("ok", {k: data[k]["utilization"] for k in WINDOWS if data.get(k)})
    return 0


if __name__ == "__main__":
    sys.exit(main())

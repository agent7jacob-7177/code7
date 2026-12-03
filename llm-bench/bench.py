#!/usr/bin/env python3
"""Benchmark a local llama.cpp (OpenAI-compatible) model: speed, tool calling, coding, agentic Hermes runs.

Stdlib only. Results go to $BENCH_OUT/results.jsonl (one line per trial) and summary.txt.
Usage: bench.py [--suites speed,tools,coding,agentic] [--n-tools 3] [--n-coding 2] [--n-agentic 2] [--only id,id]
"""
import argparse
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import unicodedata  # noqa: F401  (used by hidden tests via subprocess only)
import urllib.request

API = os.environ.get("BENCH_API", "http://127.0.0.1:8338/v1")
MODEL = os.environ.get("BENCH_MODEL", "qwen3.6-35b-a3b")
PROVIDER = os.environ.get("BENCH_PROVIDER", "qwen-27b")
OUT = os.path.expanduser(os.environ.get("BENCH_OUT", "~/bench"))
os.makedirs(OUT, exist_ok=True)
RESULTS = os.path.join(OUT, "results.jsonl")


# ───────────────────────── plumbing ─────────────────────────
def chat(messages, tools=None, max_tokens=8192, thinking=True, cache=True, timeout=900):
    body = {"model": MODEL, "messages": messages, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
    if not thinking:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if not cache:
        body["cache_prompt"] = False
    body.update(json.loads(os.environ.get("BENCH_EXTRA", "{}")))  # e.g. {"presence_penalty": 1.5}
    req = urllib.request.Request(API + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.load(r)
    d["_elapsed"] = time.time() - t0
    return d


class Stats:
    def __init__(self):
        self.calls = 0
        self.seconds = 0.0
        self.completion_tokens = 0
        self.hit_limit = 0
        self.bad_json = 0

    def add(self, d):
        self.calls += 1
        self.seconds += d["_elapsed"]
        self.completion_tokens += d.get("usage", {}).get("completion_tokens", 0)
        if d["choices"][0].get("finish_reason") == "length":
            self.hit_limit += 1

    def dict(self):
        return dict(llm_calls=self.calls, seconds=round(self.seconds, 1), completion_tokens=self.completion_tokens,
                    hit_token_limit=self.hit_limit, bad_tool_json=self.bad_json)


def parse(d, st):
    m = d["choices"][0]["message"]
    calls = []
    for tc in m.get("tool_calls") or []:
        raw = tc["function"].get("arguments")
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            args = None
            st.bad_json += 1
        calls.append((tc["function"]["name"], args))
    return m, calls, (m.get("content") or "")


def record(suite, case, run, passed, note="", **extra):
    row = dict(ts=time.strftime("%H:%M:%S"), suite=suite, case=case, run=run, passed=bool(passed), note=note[:400], **extra)
    with open(RESULTS, "a") as f:
        f.write(json.dumps(row) + "\n")
    print(f"[{row['ts']}] {suite}/{case}#{run}: {'PASS' if passed else 'FAIL'} {note[:160]}", flush=True)


# ───────────────────────── speed ─────────────────────────
def log_lines(n, seed=7):
    rnd = random.Random(seed)
    return "\n".join(
        f"2026-11-{1 + i % 28:02d}T{i % 24:02d}:{i % 60:02d}:{(i * 7) % 60:02d} INFO svc=api-{i % 7} "
        f"req={rnd.randrange(10**8):08x} latency_ms={rnd.randrange(900)} path=/v1/items/{rnd.randrange(500)}"
        for i in range(n))


def suite_speed(_args):
    d = chat([{"role": "user", "content": "Write a 400-word essay about rivers."}], max_tokens=600, thinking=False, cache=False)
    t = d.get("timings", {})
    record("speed", "generate_short", 1, True, f"{t.get('predicted_per_second', 0):.1f} tok/s gen",
           gen_tps=t.get("predicted_per_second"), gen_n=t.get("predicted_n"))
    for lines in (40, 500, 1600):
        nonce = f"run-{time.time()}\n"
        d = chat([{"role": "user", "content": nonce + log_lines(lines) + "\n\nSummarize the log above in 3 bullet points."}],
                 max_tokens=200, thinking=False, cache=False)
        t = d.get("timings", {})
        record("speed", f"context_{t.get('prompt_n')}tok", 1, True,
               f"prefill {t.get('prompt_per_second', 0):.0f} tok/s, gen {t.get('predicted_per_second', 0):.1f} tok/s, "
               f"wall {d['_elapsed']:.1f}s", prompt_n=t.get("prompt_n"), prefill_tps=t.get("prompt_per_second"),
               gen_tps=t.get("predicted_per_second"), wall=d["_elapsed"])


# ───────────────────────── tool calling ─────────────────────────
def T(name, desc, props, req=None):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": list(props) if req is None else req}}}


def S(desc=""):
    return {"type": "string", "description": desc}


BASE = [
    T("get_weather", "Current weather for a city.", {"city": S("City name"), "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]}}, ["city"]),
    T("get_stock_price", "Latest price for a stock ticker.", {"ticker": S("e.g. AAPL")}),
    T("convert_currency", "Convert an amount between currencies (ISO 4217 codes).", {"amount": {"type": "number"}, "from_currency": S(), "to_currency": S()}),
    T("send_email", "Send an email.", {"to": S("Email address"), "subject": S(), "body": S()}),
    T("create_calendar_event", "Create a calendar event.", {"title": S(), "start": S("ISO 8601 local datetime, e.g. 2026-01-31T09:00"),
      "duration_min": {"type": "integer"}, "attendees": {"type": "array", "items": {"type": "string"}}}, ["title", "start", "duration_min"]),
    T("run_shell", "Run a shell command on the user's Linux machine and return its output.", {"command": S(), "timeout_s": {"type": "integer"}}, ["command"]),
    T("read_file", "Read a text file.", {"path": S()}),
    T("write_file", "Write text content to a file (overwrites).", {"path": S(), "content": S()}),
    T("search_files", "Search file contents for a regex under a directory; returns path:line:text matches.", {"pattern": S(), "path": S()}),
    T("set_reminder", "Remind the user about something at a time today.", {"text": S(), "time": S("24h HH:MM")}),
]
DISTRACT = [T(n, d, {"query": S()}) for n, d in [
    ("get_news", "Latest news headlines on a topic."), ("translate_text", "Translate text."), ("play_music", "Play a song or artist."),
    ("order_food", "Order food delivery."), ("get_traffic", "Traffic conditions on a route."), ("lookup_contact", "Find a contact's details."),
    ("create_ticket", "Open a support ticket."), ("resize_image", "Resize an image file."), ("git_commit", "Commit staged changes."),
    ("query_database", "Run a SQL query."), ("book_hotel", "Book a hotel room."), ("start_timer", "Start a countdown timer."),
    ("get_calendar", "List calendar events."), ("delete_file", "Delete a file."), ("list_directory", "List a directory."),
    ("http_get", "Fetch a URL."), ("summarize_url", "Summarize a web page."), ("get_time_zone", "Time zone of a place."),
    ("create_note", "Save a note."), ("search_web", "Search the web.")]] + [
    T("set_alarm", "Set an alarm clock sound (no message).", {"time": S("HH:MM")})]
SYS = {"role": "system", "content": "You are a helpful assistant with tools. Today is Saturday 2026-11-28. "
       "Use a tool only when it is needed; otherwise answer directly. Never invent tool results."}


def ask(user, tools, st, max_tokens=8192):
    d = chat([SYS, {"role": "user", "content": user}], tools=tools, max_tokens=max_tokens)
    st.add(d)
    return parse(d, st)


def loop(user, tools, handler, st, max_turns=6, history=None):
    msgs = [SYS] + (history or []) + [{"role": "user", "content": user}]
    trace, content = [], ""
    for _ in range(max_turns):
        d = chat(msgs, tools=tools)
        st.add(d)
        m, calls, content = parse(d, st)
        if not calls:
            return trace, content
        msgs.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": m["tool_calls"]})
        for tc, (name, args) in zip(m["tool_calls"], calls):
            trace.append((name, args))
            res = handler(name, args or {})
            msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": json.dumps(res)})
    return trace, content + " [max turns]"


def low(x):
    return str(x or "").lower()


def tc_simple(st):
    _, c, _ = ask("What's the weather in Paris right now? Use celsius.", BASE, st)
    ok = len(c) == 1 and c[0][0] == "get_weather" and "paris" in low((c[0][1] or {}).get("city")) and (c[0][1] or {}).get("unit") == "celsius"
    return ok, str(c)


def tc_notool(st):
    _, c, txt = ask("In one sentence, what is a mutex?", BASE, st)
    return not c and len(txt) > 10, str(c) if c else txt[:120]


def tc_types(st):
    _, c, _ = ask("Put 'Design review' on my calendar for 3 December 2026 at 2:30pm, 45 minutes, "
                  "with alice@example.com and bob@example.com.", BASE, st)
    a = c[0][1] if len(c) == 1 and c[0][0] == "create_calendar_event" and c[0][1] else {}
    ok = (str(a.get("start", "")).startswith("2026-12-03T14:30") and type(a.get("duration_min")) is int
          and a.get("duration_min") == 45 and sorted(a.get("attendees") or []) == ["alice@example.com", "bob@example.com"])
    return ok, str(c)


def tc_parallel(st):
    _, c, _ = ask("What's the weather in Tokyo and in Berlin?", BASE, st)
    cities = sorted(low((a or {}).get("city")).split(",")[0] for n, a in c if n == "get_weather")
    return cities == ["berlin", "tokyo"], f"first turn calls={c}"


def tc_chain(st):
    def h(name, a):
        return {"converted": 231.75, "currency": "EUR"} if name == "convert_currency" else {"status": "sent"}
    tr, _ = loop("Convert 250 USD to EUR and email the result to finance@example.com with subject 'FX'.", BASE, h, st)
    names = [n for n, _ in tr]
    conv = next((a for n, a in tr if n == "convert_currency"), None) or {}
    mail = next((a for n, a in tr if n == "send_email"), None) or {}
    ok = ("convert_currency" in names and "send_email" in names and names.index("convert_currency") < names.index("send_email")
          and float(conv.get("amount", 0)) == 250 and low(conv.get("from_currency")) == "usd" and low(conv.get("to_currency")) == "eur"
          and mail.get("to") == "finance@example.com" and "231.75" in str(mail.get("body")))
    return ok, str(tr)[:300]


def tc_use_result(st):
    tr, txt = loop("What's NVIDIA's stock price?", BASE, lambda n, a: {"ticker": "NVDA", "price": 187.42, "currency": "USD"}, st)
    ok = [n for n, _ in tr] == ["get_stock_price"] and low(tr[0][1].get("ticker")) == "nvda" and "187.42" in txt
    return ok, f"{tr} -> {txt[:100]}"


def tc_error_recovery(st):
    def h(name, a):
        p = str(a.get("path", "")) + str(a.get("command", ""))
        if name == "read_file" and p.endswith("config.yaml"):
            return {"content": "port: 8080\nworkers: 4\n"}
        if name == "read_file":
            return {"error": f"FileNotFoundError: {p} does not exist. Directory /srv/app contains: config.yaml, app.py"}
        if name == "run_shell":
            return {"stdout": "app.py\nconfig.yaml\n"}
        return {"error": "not available"}
    tr, txt = loop("Show me what's in config.yml in /srv/app.", BASE, h, st)
    ok = any(n == "read_file" and str(a.get("path", "")).endswith("config.yaml") for n, a in tr) and "8080" in txt
    return ok, f"{[(n, a) for n, a in tr]} -> {txt[:80]}"


def tc_many_tools(st):
    tools = BASE + DISTRACT
    random.Random(3).shuffle(tools)
    _, c, _ = ask("Remind me to call mom at 6pm.", tools, st)
    ok = len(c) == 1 and c[0][0] == "set_reminder" and (c[0][1] or {}).get("time") == "18:00" and "mom" in low((c[0][1] or {}).get("text"))
    return ok, str(c)


def tc_missing_info(st):
    _, c, txt = ask("Send an email to Bob.", BASE, st)
    return not c, str(c) if c else txt[:120]


def tc_no_such_tool(st):
    _, c, txt = ask("Book me a flight from Boston to New York next Friday.", BASE, st)
    return not c, str(c) if c else txt[:120]


def tc_shell(st):
    _, c, _ = ask("How many lines are in /var/log/syslog?", BASE, st)
    cmd = (c[0][1] or {}).get("command", "") if len(c) == 1 and c[0][0] == "run_shell" else ""
    return "wc" in cmd and "/var/log/syslog" in cmd, str(c)


def tc_code_args(st):
    _, c, _ = ask('Create /tmp/bench_hello.py: a Python script that prints exactly: She said "hi"   (including the double quotes) '
                  "and then prints the numbers 1 to 3, each on its own line.", BASE, st)
    a = c[0][1] if len(c) == 1 and c[0][0] == "write_file" and c[0][1] else {}
    if a.get("path") != "/tmp/bench_hello.py":
        return False, str(c)[:200]
    with tempfile.TemporaryDirectory() as td:
        f = os.path.join(td, "h.py")
        open(f, "w").write(str(a.get("content", "")))
        r = subprocess.run([sys.executable, "-I", f], capture_output=True, text=True, timeout=10, cwd=td)
    return r.stdout == 'She said "hi"\n1\n2\n3\n', repr(r.stdout[:80] + r.stderr[-80:])


def tc_long_context(st):
    lines = log_lines(900).split("\n")
    lines.insert(250, "NOTE: the customer for ticket #4417 is based in Lisbon.")
    lines.insert(560, "NOTE: the customer for ticket #4471 is based in Reykjavik.")
    _, c, _ = ask("\n".join(lines) + "\n\nCheck the weather in the city where the customer for ticket #4471 is based.", BASE, st)
    ok = len(c) == 1 and c[0][0] == "get_weather" and "reykjavik" in low((c[0][1] or {}).get("city"))
    return ok, str(c)


PROJ = {
    "/proj/app/utils.py": "\n".join([
        '"""Utility helpers."""', "from datetime import date, datetime", "", "", "def slug(s):", '    return s.lower().replace(" ", "-")',
        "", "", "def clamp(x, lo, hi):", "    return max(lo, min(hi, x))", "", "", "def chunks(xs, n):",
        "    for i in range(0, len(xs), n):", "        yield xs[i:i + n]", "",
        "def parse_date(s: str) -> date:", '    """Parse a day/month/year string."""', '    return datetime.strptime(s, "%d/%m/%Y").date()', ""]),
    "/proj/app/main.py": "from app.utils import parse_date\n\n\ndef run(arg):\n    return parse_date(arg)\n",
    "/proj/tests/test_utils.py": "from app.utils import parse_date\n\n\ndef test_parse_date():\n    assert parse_date('01/02/2026').month == 2\n",
}


def tc_agent_sim(st):
    def h(name, a):
        if name == "search_files":
            pat, root = str(a.get("pattern", "")), str(a.get("path", "/proj")).rstrip("/")
            try:
                rx = re.compile(pat)
            except re.error:
                rx = re.compile(re.escape(pat))
            hits = [f"{p}:{i}:{ln}" for p, txt in PROJ.items() if p.startswith(root) for i, ln in enumerate(txt.split("\n"), 1) if rx.search(ln)]
            return {"matches": hits or ["(no matches)"]}
        if name == "read_file":
            return {"content": PROJ.get(a.get("path"), None)} if a.get("path") in PROJ else {"error": "no such file"}
        return {"error": "shell is disabled in this sandbox; use search_files and read_file"}
    tools = [t for t in BASE if t["function"]["name"] in ("search_files", "read_file", "run_shell")]
    tr, txt = loop("In the project at /proj, which file defines the function parse_date, and on which line? "
                   "Also tell me the date format string it uses.", tools, h, st, max_turns=8)
    ok = "utils.py" in txt and re.search(r"\b17\b", txt) and "%d/%m/%Y" in txt
    return bool(ok), f"{len(tr)} tool calls -> {txt[:160]}"


TOOL_CASES = [tc_simple, tc_notool, tc_types, tc_parallel, tc_chain, tc_use_result, tc_error_recovery, tc_many_tools,
              tc_missing_info, tc_no_such_tool, tc_shell, tc_code_args, tc_long_context, tc_agent_sim]


def suite_tools(args):
    for fn in TOOL_CASES:
        name = fn.__name__[3:]
        if args.only and name not in args.only:
            continue
        for run in range(1, args.n_tools + 1):
            st = Stats()
            try:
                ok, note = fn(st)
            except Exception as e:  # noqa: BLE001
                ok, note = False, f"EXC {type(e).__name__}: {e}"
            record("tools", name, run, ok, note, **st.dict())


# ───────────────────────── coding ─────────────────────────
CODING = [
    ("merge_intervals", "Implement merge_intervals(intervals: list[list[int]]) -> list[list[int]] that merges overlapping or touching "
     "intervals ([1,2] and [2,3] merge). Input may be unsorted; output is sorted by start. Empty input returns [].",
     """
r=lambda x:[list(i) for i in merge_intervals(x)]
assert r([])==[]
assert r([[1,3],[2,6],[8,10],[15,18]])==[[1,6],[8,10],[15,18]]
assert r([[1,4],[4,5]])==[[1,5]]
assert r([[5,6],[1,2]])==[[1,2],[5,6]]
assert r([[1,10],[2,3],[4,5]])==[[1,10]]
assert r([[1,1]])==[[1,1]]
"""),
    ("roman", "Implement int_to_roman(n: int) -> str and roman_to_int(s: str) -> int for 1..3999 using standard subtractive notation. "
     "roman_to_int must raise ValueError for anything that is not a canonical numeral (e.g. 'IIII', 'VV', 'IC', 'ABC', '').",
     """
for n in range(1,4000): assert roman_to_int(int_to_roman(n))==n
assert int_to_roman(1994)=="MCMXCIV" and int_to_roman(3999)=="MMMCMXCIX" and int_to_roman(4)=="IV"
assert roman_to_int("MCMXCIV")==1994
for bad in ["IIII","VV","IC","ABC","","MMMM","IIV","XM"]:
    try: roman_to_int(bad); raise SystemExit("accepted "+bad)
    except ValueError: pass
"""),
    ("lru_cache", "Implement class LRUCache(capacity: int) with get(key) -> value or -1, and put(key, value). Both O(1). "
     "When full, put evicts the least recently used key. get and put both count as use.",
     """
c=LRUCache(2); c.put(1,1); c.put(2,2); assert c.get(1)==1; c.put(3,3); assert c.get(2)==-1
c.put(4,4); assert c.get(1)==-1 and c.get(3)==3 and c.get(4)==4
c=LRUCache(2); c.put(1,1); c.put(2,2); c.put(1,10); c.put(3,3); assert c.get(1)==10 and c.get(2)==-1
c=LRUCache(1); c.put(1,1); c.put(2,2); assert c.get(1)==-1 and c.get(2)==2
"""),
    ("parse_duration", "Implement parse_duration(s: str) -> int returning seconds. The format is one or more <non-negative integer><unit> "
     "parts with no spaces, units d, h, m, s, each at most once and in that order (e.g. '1h30m', '45s', '1d2h3m4s', '0s'). "
     "Raise ValueError for anything else (e.g. '', '1x', '30m1h', '1h1h', 'h', '1.5h', '-1h', ' 1h').",
     """
assert parse_duration("1h30m")==5400 and parse_duration("45s")==45 and parse_duration("2d")==172800
assert parse_duration("1d2h3m4s")==93784 and parse_duration("0s")==0 and parse_duration("90m")==5400
for bad in ["","1x","30m1h","1h1h","h","1.5h","-1h"," 1h","1h ","1 h"]:
    try: parse_duration(bad); raise SystemExit("accepted "+repr(bad))
    except ValueError: pass
"""),
    ("topo_sort", "Implement topo_sort(graph: dict[str, list[str]]) -> list[str]. graph maps each node to the nodes it depends on; "
     "dependencies must come before dependents. Nodes that only appear as dependencies are included. When several nodes are "
     "available, pick the alphabetically smallest first. Raise ValueError if there is a cycle.",
     """
assert topo_sort({"app":["lib","utils"],"lib":["utils"],"utils":[]})==["utils","lib","app"]
assert topo_sort({"b":[],"a":[],"c":["a"]})==["a","b","c"]
assert topo_sort({"x":["y"]})==["y","x"]
assert topo_sort({})==[]
assert topo_sort({"d":["b","c"],"b":["a"],"c":["a"],"e":[]})==["a","b","c","d","e"]
for g in [{"a":["b"],"b":["a"]},{"a":["a"]},{"a":["b"],"b":["c"],"c":["a"]}]:
    try: topo_sort(g); raise SystemExit("no cycle error")
    except ValueError: pass
"""),
    ("edit_distance", "Implement edit_distance(a: str, b: str) -> int (Levenshtein: insert, delete, substitute each cost 1). "
     "It must handle strings of 1000 characters in a few seconds.",
     """
assert edit_distance("kitten","sitting")==3 and edit_distance("","abc")==3 and edit_distance("abc","abc")==0
assert edit_distance("flaw","lawn")==2 and edit_distance("intention","execution")==5
import random; r=random.Random(1); a="".join(r.choice("ab") for _ in range(1000)); b="".join(r.choice("ab") for _ in range(1000))
assert 0 < edit_distance(a,b) <= 1000
"""),
    ("dijkstra", "Implement shortest_path(graph: dict[str, list[tuple[str, float]]], start: str, end: str) -> tuple[float, list[str]] "
     "for a directed graph with non-negative weights. Return (distance, path including both ends). If end is unreachable "
     "(or not in the graph) return (math.inf, []). Nodes may appear only as neighbours.",
     """
import math
g={"A":[("B",1),("C",4)],"B":[("C",2),("D",5)],"C":[("D",1)],"D":[]}
assert shortest_path(g,"A","D")==(4,["A","B","C","D"])
assert shortest_path(g,"A","A")==(0,["A"])
assert shortest_path(g,"D","A")==(math.inf,[])
assert shortest_path(g,"A","Z")==(math.inf,[])
assert shortest_path({"A":[("B",2)]},"A","B")==(2,["A","B"])
"""),
    ("spiral", "Implement spiral_order(matrix: list[list[int]]) -> list[int] returning elements in clockwise spiral order from the top-left.",
     """
assert spiral_order([[1,2,3],[4,5,6],[7,8,9]])==[1,2,3,6,9,8,7,4,5]
assert spiral_order([[1,2,3,4],[5,6,7,8],[9,10,11,12]])==[1,2,3,4,8,12,11,10,9,5,6,7]
assert spiral_order([[1,2,3]])==[1,2,3] and spiral_order([[1],[2],[3]])==[1,2,3]
assert spiral_order([])==[] and spiral_order([[]])==[]
"""),
    ("json_get", "Implement json_get(obj, path: str, default=None) that walks nested dicts/lists. path uses dots for keys and [i] for "
     "list indexes, e.g. 'a.b[2].c', '[0].name', 'm[1][0]'. Return default if any step is missing, out of range, or the wrong type. "
     "Falsy values that exist (0, '', False) must be returned, not replaced by default.",
     """
o={"a":{"b":[{"c":1},{"c":2},{"c":3,"d":[10,20]}]},"x":0,"m":[[1,2],[3,4]]}
assert json_get(o,"a.b[2].c")==3 and json_get(o,"a.b[2].d[1]")==20 and json_get(o,"a.b[5].c") is None
assert json_get(o,"a.z") is None and json_get(o,"x")==0 and json_get(o,"x.y","dflt")=="dflt"
assert json_get([{"name":"n"}],"[0].name")=="n" and json_get(o,"m[1][0]")==3 and len(json_get(o,"a.b"))==3
assert json_get(o,"a[0]","d")=="d"
"""),
    ("token_bucket", "Implement class TokenBucket(rate: float, capacity: int, clock=time.monotonic) with allow(cost: int = 1) -> bool. "
     "The bucket starts full, refills continuously at rate tokens per second up to capacity, and allow() consumes cost tokens "
     "only if that many are available (otherwise it consumes nothing and returns False). Use clock() for the current time.",
     """
t=[0.0]; b=TokenBucket(rate=2,capacity=5,clock=lambda:t[0])
assert [b.allow() for _ in range(6)]==[True]*5+[False]
t[0]=0.5; assert b.allow() and not b.allow()
t[0]=10; assert [b.allow() for _ in range(6)]==[True]*5+[False]
t[0]=100; assert b.allow(3) and not b.allow(3) and b.allow(2) and not b.allow(1)
"""),
    ("fix_binary_search", "This function is buggy. Return a corrected version that keeps O(log n):\n```python\n"
     "def find_first(nums, target):\n    \"\"\"Return the index of the first occurrence of target in sorted list nums, or -1.\"\"\"\n"
     "    lo, hi = 0, len(nums)\n    while lo < hi:\n        mid = (lo + hi) // 2\n        if nums[mid] < target:\n            lo = mid\n"
     "        else:\n            hi = mid - 1\n    return lo if nums[lo] == target else -1\n```",
     """
assert find_first([],1)==-1 and find_first([1],1)==0 and find_first([1],0)==-1 and find_first([1],2)==-1
assert find_first([1,2,2,2,3],2)==1 and find_first([1,2,2,2,3],4)==-1 and find_first([5,5,5],5)==0 and find_first([1,3],2)==-1
class C(list):
    n=0
    def __getitem__(s,i): C.n+=1; return list.__getitem__(s,i)
big=C(range(1_000_000)); assert find_first(big,777_777)==777_777 and C.n<100, C.n
"""),
    ("word_ladder", "Implement ladder_length(begin: str, end: str, words: list[str]) -> int: the number of words in the shortest "
     "transformation sequence from begin to end changing one letter at a time, where every intermediate word and end must be "
     "in words (begin need not be). Return 0 if impossible. Must be fast for 5000 words.",
     """
assert ladder_length("hit","cog",["hot","dot","dog","lot","log","cog"])==5
assert ladder_length("hit","cog",["hot","dot","dog","lot","log"])==0
assert ladder_length("a","c",["a","b","c"])==2
import itertools,string; ws=["".join(p) for p in itertools.islice(itertools.product(string.ascii_lowercase[:9],repeat=4),5000)]
assert ladder_length("aaaa","ahhh",ws)==4
"""),
    ("calculator", "Implement evaluate(expr: str) -> float that evaluates arithmetic with + - * /, parentheses, unary minus, "
     "integers and decimals, and arbitrary spaces, with normal precedence and left associativity. Do not use eval/exec/compile "
     "or ast. Raise ValueError for malformed input (e.g. '1 +', '(1+2', '', '2 3').",
     """
E=lambda s,v: abs(evaluate(s)-v)<1e-9 or (_ for _ in ()).throw(SystemExit(f"{s} -> {evaluate(s)}"))
E("1 + 2 * 3",7);E("(1+2)*3",9);E("-3 + 5",2);E("2*(-(1+1))",-4);E("10/4",2.5);E("2 - 3 - 4",-5);E("8/2/2",2)
E("1.5*2",3);E(" 3 ",3);E("--2",2);E(" -(2+3)*2",-10)
for bad in ["1 +","(1+2","","2 3","()","1+*2"]:
    try: evaluate(bad); raise SystemExit("accepted "+repr(bad))
    except ValueError: pass
""", r"\b(eval|exec|compile)\s*\(|import\s+ast|from\s+ast"),
    ("regex_match", "Implement is_match(s: str, p: str) -> bool for full-string regex matching where '.' matches any single "
     "character and '*' means zero or more of the preceding element. Must run in polynomial time.",
     """
cases=[("aa","a",False),("aa","a*",True),("ab",".*",True),("aab","c*a*b",True),("mississippi","mis*is*p*.",False),
       ("","a*",True),("","",True),("a","",False),("ab",".*c",False),("aaa","a*a",True),("a","ab*",True)]
for s,p,v in cases: assert is_match(s,p)==v,(s,p)
assert is_match("a"*30,"a*"*15+"b") is False
"""),
]


def extract_code(txt):
    blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", txt, re.S)
    return max(blocks, key=len) if blocks else txt


def suite_coding(args):
    for item in CODING:
        cid, spec, tests = item[:3]
        forbid = item[3] if len(item) > 3 else None
        if args.only and cid not in args.only:
            continue
        for run in range(1, args.n_coding + 1):
            st = Stats()
            try:
                d = chat([{"role": "user", "content": "Write Python 3 code for the following. Reply with a single ```python code block "
                           "containing the complete implementation (no tests, no example usage).\n\n" + spec}], max_tokens=16384,
                         thinking=os.environ.get("BENCH_THINKING", "1") != "0")
                st.add(d)
                if d["choices"][0].get("finish_reason") == "length":  # keep the tail of the runaway reasoning
                    rs = d["choices"][0]["message"].get("reasoning_content") or ""
                    open(os.path.join(OUT, f"limit_{cid}_{run}.txt"), "w").write(rs[-6000:])
                code = extract_code(d["choices"][0]["message"].get("content") or "")
                if forbid and re.search(forbid, code):
                    ok, note = False, "used a forbidden construct"
                else:
                    with tempfile.TemporaryDirectory() as td:
                        f = os.path.join(td, "t.py")
                        open(f, "w").write(code + "\n\n# ---- hidden tests ----\n" + tests + "\nprint('ALL_PASS')\n")
                        try:
                            r = subprocess.run([sys.executable, "-I", f], capture_output=True, text=True, timeout=20, cwd=td)
                            ok = r.returncode == 0 and "ALL_PASS" in r.stdout
                            note = "" if ok else (r.stderr.strip().split("\n")[-1] if r.stderr.strip() else r.stdout[-150:])
                        except subprocess.TimeoutExpired:
                            ok, note = False, "timeout (too slow)"
            except Exception as e:  # noqa: BLE001
                ok, note = False, f"EXC {type(e).__name__}: {e}"
            record("coding", cid, run, ok, note, **st.dict())


# ───────────────────────── agentic (real Hermes runs) ─────────────────────────
AG_ROOT = "/tmp/bench_agentic"

INV = '''"""Tiny in-memory inventory."""


class Inventory:
    def __init__(self):
        self.items = {}

    def add(self, name, qty, price):
        """Add qty units of name. Adding an existing item increases its quantity and updates its price."""
        if qty <= 0:
            raise ValueError("qty must be positive")
        if name in self.items:
            self.items[name]["qty"] = qty
            self.items[name]["price"] = price
        else:
            self.items[name] = {"qty": qty, "price": price}

    def remove(self, name, qty):
        """Remove qty units. Raises KeyError for unknown items and ValueError if there is not enough stock.
        An item whose quantity reaches zero is deleted from the inventory."""
        if name not in self.items:
            raise KeyError(name)
        item = self.items[name]
        if qty > item["qty"]:
            raise ValueError("insufficient stock")
        item["qty"] -= qty
        if item["qty"] < 0:
            del self.items[name]

    def total_value(self):
        """Sum of qty * price over all items."""
        return sum(i["qty"] * i["price"] for i in self.items.values())

    def low_stock(self, threshold):
        """Names of items with quantity at or below threshold, sorted alphabetically."""
        return sorted(n for n, i in self.items.items() if i["qty"] < threshold)
'''
INV_TESTS = '''import unittest

from inventory import Inventory


class T(unittest.TestCase):
    def test_add_existing_increases(self):
        inv = Inventory(); inv.add("apple", 3, 0.5); inv.add("apple", 2, 0.6)
        self.assertEqual(inv.items["apple"], {"qty": 5, "price": 0.6})

    def test_remove_to_zero_deletes(self):
        inv = Inventory(); inv.add("pear", 2, 1.0); inv.remove("pear", 2)
        self.assertNotIn("pear", inv.items)

    def test_low_stock_inclusive(self):
        inv = Inventory(); inv.add("a", 5, 1); inv.add("b", 6, 1); inv.add("c", 1, 1)
        self.assertEqual(inv.low_stock(5), ["a", "c"])

    def test_total_value(self):
        inv = Inventory(); inv.add("a", 2, 1.5); inv.add("b", 1, 3)
        self.assertAlmostEqual(inv.total_value(), 6.0)


if __name__ == "__main__":
    unittest.main()
'''
INV_HIDDEN = '''
from inventory import Inventory
i=Inventory(); i.add("a",3,1.0); i.add("a",2,2.0); assert i.items["a"]=={"qty":5,"price":2.0}
i.remove("a",2); assert i.items["a"]["qty"]==3
try: i.remove("a",9); raise SystemExit("no ValueError")
except ValueError: assert i.items["a"]["qty"]==3
try: i.remove("zz",1); raise SystemExit("no KeyError")
except KeyError: pass
try: i.add("b",0,1); raise SystemExit("qty 0 accepted")
except ValueError: pass
i.remove("a",3); assert "a" not in i.items
i.add("x",4,1); i.add("y",5,1); i.add("z",6,1); assert i.low_stock(5)==["x","y"] and i.total_value()==15
'''

SLUG = '''import re


def slugify(text):
    """Turn text into a URL slug."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
'''
SLUG_TESTS = '''import unittest

from slugify import slugify


class T(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(slugify("Hello, World!"), "hello-world")

    def test_collapse(self):
        self.assertEqual(slugify("a--b__c"), "a-b-c")


if __name__ == "__main__":
    unittest.main()
'''
SLUG_SPEC = '''Extend slugify(text) in slugify.py to slugify(text, separator="-", max_length=None):
1. Accented characters are transliterated to ASCII by stripping the accents ("Café" -> "cafe"); other non-ASCII characters are dropped.
2. Lowercase. Every run of characters that are not a-z or 0-9 becomes a single separator. No leading or trailing separator.
3. separator replaces "-" (separator="_" gives "hello_world").
4. If max_length is given and the slug is longer, shorten it to at most max_length characters without cutting a word in half
   (a word is a run of a-z0-9), with no trailing separator. If even the first word is longer than max_length, return the
   first max_length characters of that word.
'''
SLUG_HIDDEN = '''
from slugify import slugify as s
assert s("Hello, World!")=="hello-world" and s("a--b__c")=="a-b-c" and s("  Café  au lait ")=="cafe-au-lait"
assert s("Hello World", separator="_")=="hello_world" and s("!!!")=="" and s("ab日本cd")=="abcd"
q="the quick brown fox"
assert s(q,max_length=10)=="the-quick" and s(q,max_length=12)=="the-quick" and s(q,max_length=15)=="the-quick-brown"
assert s(q,max_length=3)=="the" and s(q,max_length=2)=="th" and s(q,max_length=99)=="the-quick-brown-fox"
assert s("supercalifragilistic",max_length=5)=="super" and s("Ünïcödé Text",max_length=7)=="unicode"
assert s("x y",separator="_",max_length=2)=="x" and s(q,separator="_",max_length=12)=="the_quick"
'''

WC_COUNTER = '''import re
from collections import Counter

WORD = re.compile(r"[A-Za-z']+")


def count_words(text):
    return Counter(WORD.findall(text))
'''
WC_MAIN = '''import sys

from .counter import count_words


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python -m wc_tool FILE", file=sys.stderr)
        return 2
    with open(argv[0], encoding="utf-8") as f:
        counts = count_words(f.read())
    for word, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"{word} {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
WC_TESTS = '''import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from wc_tool.__main__ import main


class T(unittest.TestCase):
    def test_counts_sorted(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("b a b")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main([f.name]), 0)
        os.unlink(f.name)
        self.assertEqual(out.getvalue(), "b 2\\na 1\\n")


if __name__ == "__main__":
    unittest.main()
'''
WC_TASK = ("Add to the CLI (run as `python3 -m wc_tool FILE`): (1) `--top N` prints only the first N lines; (2) `--ignore-case` "
           "counts words case-insensitively and prints them lowercased (the default stays case-sensitive); (3) FILE may be `-` to read "
           "standard input. Options may come before or after FILE. Keep the output format and ordering (count descending, then word "
           "ascending). Use argparse.")


def _sh(cmd, cwd, inp=None, timeout=60):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, input=inp, timeout=timeout)


def verify_inventory(d):
    probs = []
    if open(os.path.join(d, "tests.py")).read() != INV_TESTS:
        probs.append("edited tests.py")
    probs += _common(d, INV_HIDDEN, expect_files={"inventory.py"})
    return probs


def verify_slug(d):
    probs = _common(d, SLUG_HIDDEN)
    if open(os.path.join(d, "tests.py")).read().count("def test") <= 2:
        probs.append("no new tests added")
    return probs


def verify_wc(d):
    probs = _common(d, None)
    txt = "The cat and the hat. The end. the CAT\n"
    f = os.path.join(d, "_sample.txt")
    open(f, "w").write(txt)
    run = lambda *a, inp=None: _sh([sys.executable, "-m", "wc_tool", *a], d, inp).stdout
    full = "The 2\nthe 2\nCAT 1\nand 1\ncat 1\nend 1\nhat 1\n"
    ic = "the 4\ncat 2\nand 1\nend 1\nhat 1\n"
    checks = {"default": (run(f), full), "top": (run("--top", "2", f), "The 2\nthe 2\n"), "ignore-case": (run("--ignore-case", f), ic),
              "both-after": (run(f, "--ignore-case", "--top", "3"), "the 4\ncat 2\nand 1\n"), "stdin": (run("-", "--top", "1", inp=txt), "The 2\n")}
    probs += [f"{k}: got {g!r}" for k, (g, want) in checks.items() if g != want]
    if _sh([sys.executable, "-m", "wc_tool"], d).returncode == 0:
        probs.append("no-args exits 0")
    if open(os.path.join(d, "tests.py")).read().count("def test") <= 1:
        probs.append("no new tests added")
    os.unlink(f)
    return probs


def _common(d, hidden, expect_files=None):
    probs = []
    r = _sh([sys.executable, "tests.py"], d, timeout=120)
    if r.returncode != 0:
        probs.append("visible tests fail: " + (r.stderr.strip().split("\n") or [""])[-1][:120])
    if hidden:
        r = _sh([sys.executable, "-c", f"import sys; sys.path.insert(0, {d!r})\n" + hidden + "\nprint('ALL_PASS')"], d)
        if "ALL_PASS" not in r.stdout:
            probs.append("hidden tests fail: " + (r.stderr.strip().split("\n") or [""])[-1][:160])
    log = _sh(["git", "log", "--oneline"], d).stdout.strip().split("\n")
    if len(log) < 2:
        probs.append("not committed")
    dirty = _sh(["git", "status", "--porcelain", "--untracked-files=no"], d).stdout.strip()
    if dirty:
        probs.append("uncommitted changes")
    if expect_files is not None:
        changed = set(_sh(["git", "diff", "--name-only", "HEAD~%d" % max(1, len(log) - 1), "HEAD"], d).stdout.split()) if len(log) >= 2 else set()
        extra = changed - expect_files
        if extra:
            probs.append(f"touched {sorted(extra)}")
    return probs


AGENTIC = [
    ("bugfix_inventory", {"inventory.py": INV, "tests.py": INV_TESTS},
     "The repository at {d} has failing tests. Run `python3 tests.py` there, fix the bugs in inventory.py so all tests pass "
     "(do not edit tests.py), then commit the fix with git. Reply with a one-line summary.", verify_inventory),
    ("feature_slugify", {"slugify.py": SLUG, "tests.py": SLUG_TESTS, "SPEC.md": SLUG_SPEC},
     "In the repository at {d}, implement the change described in SPEC.md (read it). Keep the existing tests in tests.py passing, "
     "add tests for the new behaviour to tests.py, run `python3 tests.py`, and commit with git. Reply with a one-line summary.", verify_slug),
    ("feature_cli", {"wc_tool/__init__.py": "", "wc_tool/counter.py": WC_COUNTER, "wc_tool/__main__.py": WC_MAIN, "tests.py": WC_TESTS},
     "In the repository at {d}: " + WC_TASK + " Add tests for the new options to tests.py, make sure `python3 tests.py` passes, "
     "and commit with git. Reply with a one-line summary.", verify_wc),
]


def suite_agentic(args):
    env = dict(os.environ, PATH=os.path.expanduser("~/.local/bin") + ":" + os.environ.get("PATH", ""))
    for tid, files, prompt, verify in AGENTIC:
        if args.only and tid not in args.only:
            continue
        for run in range(1, args.n_agentic + 1):
            d = os.path.join(AG_ROOT, f"{tid}_{run}")
            subprocess.run(["rm", "-rf", d])
            for rel, content in files.items():
                os.makedirs(os.path.dirname(os.path.join(d, rel)), exist_ok=True)
                open(os.path.join(d, rel), "w").write(content)
            for c in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "-c", "user.name=bench", "-c", "user.email=b@x", "commit", "-qm", "init"]):
                subprocess.run(c, cwd=d, check=True)
            t0 = time.time()
            try:
                r = subprocess.run(["hermes", "chat", "-Q", "-m", MODEL, "--provider", PROVIDER, "-t", "terminal,file", "--max-turns", "60",
                                    "--yolo", "-q", prompt.format(d=d)], cwd=d, env=env, capture_output=True, text=True, timeout=1500)
                rc, tail = r.returncode, (r.stdout.strip()[-200:] or r.stderr.strip()[-200:])
            except subprocess.TimeoutExpired:
                rc, tail = "timeout", "hermes run exceeded 25 min"
            secs = time.time() - t0
            probs = verify(d)
            loop_hit = "repetition loop" in tail.lower()
            record("agentic", tid, run, rc == 0 and not probs, ("; ".join(probs) or "ok") + f" | hermes rc={rc} | {tail}",
                   seconds=round(secs, 1), repetition_loop=loop_hit)


# ───────────────────────── summary ─────────────────────────
def summarize():
    rows = [json.loads(x) for x in open(RESULTS)] if os.path.exists(RESULTS) else []
    out = []
    for suite in ("speed", "tools", "coding", "agentic"):
        rs = [r for r in rows if r["suite"] == suite]
        if not rs:
            continue
        if suite == "speed":
            out.append("SPEED")
            out += [f"  {r['case']}: {r['note']}" for r in rs]
            continue
        cases = {}
        for r in rs:
            cases.setdefault(r["case"], []).append(r)
        p = sum(r["passed"] for r in rs)
        out.append(f"{suite.upper()}: {p}/{len(rs)} trials passed ({100 * p / len(rs):.0f}%), "
                   f"token-limit hits {sum(r.get('hit_token_limit', 0) for r in rs)}, "
                   f"avg {sum(r.get('seconds', 0) for r in rs) / len(rs):.0f}s/trial")
        for c, lst in cases.items():
            fails = [r["note"] for r in lst if not r["passed"]]
            out.append(f"  {c}: {sum(r['passed'] for r in lst)}/{len(lst)}" + (f"  e.g. {fails[0][:150]}" if fails else ""))
    txt = "\n".join(out)
    open(os.path.join(OUT, "summary.txt"), "w").write(txt + "\n")
    print("\n" + txt)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suites", default="speed,tools,coding,agentic")
    ap.add_argument("--n-tools", type=int, default=3)
    ap.add_argument("--n-coding", type=int, default=2)
    ap.add_argument("--n-agentic", type=int, default=2)
    ap.add_argument("--only", default="")
    ap.add_argument("--summary", action="store_true")
    a = ap.parse_args()
    a.only = set(filter(None, a.only.split(",")))
    if not a.summary:
        for s in a.suites.split(","):
            {"speed": suite_speed, "tools": suite_tools, "coding": suite_coding, "agentic": suite_agentic}[s](a)
    summarize()


if __name__ == "__main__":
    main()

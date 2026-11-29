"""Reference solutions: every hidden test in bench.py must pass against these (guards against broken oracles)."""
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench  # noqa: E402

REFS = {
"merge_intervals": '''
def merge_intervals(iv):
    out=[]
    for s,e in sorted(iv):
        if out and s<=out[-1][1]: out[-1][1]=max(out[-1][1],e)
        else: out.append([s,e])
    return out
''',
"roman": '''
V=[(1000,"M"),(900,"CM"),(500,"D"),(400,"CD"),(100,"C"),(90,"XC"),(50,"L"),(40,"XL"),(10,"X"),(9,"IX"),(5,"V"),(4,"IV"),(1,"I")]
def int_to_roman(n):
    s=""
    for v,r in V:
        while n>=v: s+=r; n-=v
    return s
def roman_to_int(s):
    m={"I":1,"V":5,"X":10,"L":50,"C":100,"D":500,"M":1000}
    if not s or any(c not in m for c in s): raise ValueError(s)
    t=0
    for i,c in enumerate(s):
        t+= -m[c] if i+1<len(s) and m[s[i+1]]>m[c] else m[c]
    if not 1<=t<=3999 or int_to_roman(t)!=s: raise ValueError(s)
    return t
''',
"lru_cache": '''
from collections import OrderedDict
class LRUCache:
    def __init__(s,c): s.c=c; s.d=OrderedDict()
    def get(s,k):
        if k not in s.d: return -1
        s.d.move_to_end(k); return s.d[k]
    def put(s,k,v):
        s.d[k]=v; s.d.move_to_end(k)
        if len(s.d)>s.c: s.d.popitem(last=False)
''',
"parse_duration": '''
import re
def parse_duration(s):
    m=re.fullmatch(r"(?:(\\d+)d)?(?:(\\d+)h)?(?:(\\d+)m)?(?:(\\d+)s)?",s)
    if not s or not m or not any(m.groups()): raise ValueError(s)
    d,h,mi,se=(int(x or 0) for x in m.groups()); return d*86400+h*3600+mi*60+se
''',
"topo_sort": '''
import heapq
def topo_sort(g):
    nodes=set(g)|{d for v in g.values() for d in v}
    indeg={n:0 for n in nodes}; rev={n:[] for n in nodes}
    for n,ds in g.items():
        for d in ds: indeg[n]+=1; rev[d].append(n)
    h=[n for n in nodes if indeg[n]==0]; heapq.heapify(h); out=[]
    while h:
        n=heapq.heappop(h); out.append(n)
        for m in rev[n]:
            indeg[m]-=1
            if indeg[m]==0: heapq.heappush(h,m)
    if len(out)!=len(nodes): raise ValueError("cycle")
    return out
''',
"edit_distance": '''
def edit_distance(a,b):
    p=list(range(len(b)+1))
    for i,ca in enumerate(a,1):
        c=[i]
        for j,cb in enumerate(b,1): c.append(min(p[j]+1,c[j-1]+1,p[j-1]+(ca!=cb)))
        p=c
    return p[-1]
''',
"dijkstra": '''
import heapq,math
def shortest_path(g,s,e):
    dist={s:0}; prev={}; h=[(0,s)]
    while h:
        d,u=heapq.heappop(h)
        if d>dist.get(u,math.inf): continue
        if u==e:
            p=[u]
            while p[-1]!=s: p.append(prev[p[-1]])
            return d,p[::-1]
        for v,w in g.get(u,[]):
            if d+w<dist.get(v,math.inf): dist[v]=d+w; prev[v]=u; heapq.heappush(h,(d+w,v))
    return math.inf,[]
''',
"spiral": '''
def spiral_order(m):
    out=[]
    m=[r[:] for r in m if r]
    while m:
        out+=m.pop(0); m=[list(r) for r in zip(*m)][::-1]
    return out
''',
"json_get": '''
import re
def json_get(o,path,default=None):
    for k,i in re.findall(r"([^.\\[\\]]+)|\\[(\\d+)\\]",path):
        if k:
            if not isinstance(o,dict) or k not in o: return default
            o=o[k]
        else:
            if not isinstance(o,list) or int(i)>=len(o): return default
            o=o[int(i)]
    return o
''',
"token_bucket": '''
import time
class TokenBucket:
    def __init__(s,rate,capacity,clock=time.monotonic): s.r=rate; s.c=capacity; s.clock=clock; s.t=clock(); s.tok=capacity
    def allow(s,cost=1):
        n=s.clock(); s.tok=min(s.c,s.tok+(n-s.t)*s.r); s.t=n
        if s.tok>=cost: s.tok-=cost; return True
        return False
''',
"fix_binary_search": '''
def find_first(nums,target):
    lo,hi=0,len(nums)
    while lo<hi:
        mid=(lo+hi)//2
        if nums[mid]<target: lo=mid+1
        else: hi=mid
    return lo if lo<len(nums) and nums[lo]==target else -1
''',
"word_ladder": '''
from collections import deque
import string
def ladder_length(b,e,words):
    ws=set(words)
    if e not in ws: return 0
    q=deque([(b,1)]); seen={b}
    while q:
        w,d=q.popleft()
        if w==e: return d
        for i in range(len(w)):
            for c in string.ascii_lowercase:
                n=w[:i]+c+w[i+1:]
                if n in ws and n not in seen: seen.add(n); q.append((n,d+1))
    return 0
''',
"calculator": '''
import re
def evaluate(s):
    toks=re.findall(r"\\d+\\.?\\d*|[-+*/()]|\\S",s); p=[0]
    def peek(): return toks[p[0]] if p[0]<len(toks) else None
    def take(): t=peek(); p[0]+=1; return t
    def expr():
        v=term()
        while peek() in ("+","-"): v = v+term() if take()=="+" else v-term()
        return v
    def term():
        v=fac()
        while peek() in ("*","/"): v = v*fac() if take()=="*" else v/fac()
        return v
    def fac():
        t=take()
        if t=="-": return -fac()
        if t=="(":
            v=expr()
            if take()!=")": raise ValueError
            return v
        if t and re.fullmatch(r"\\d+\\.?\\d*",t): return float(t)
        raise ValueError(t)
    v=expr()
    if peek() is not None: raise ValueError
    return v
''',
"regex_match": '''
from functools import lru_cache
def is_match(s,p):
    @lru_cache(None)
    def m(i,j):
        if j==len(p): return i==len(s)
        f=i<len(s) and p[j] in (s[i],".")
        if j+1<len(p) and p[j+1]=="*": return m(i,j+2) or (f and m(i+1,j))
        return f and m(i+1,j+1)
    return m(0,0)
''',
}

FIX_INV = bench.INV.replace('self.items[name]["qty"] = qty', 'self.items[name]["qty"] += qty').replace(
    'if item["qty"] < 0:', 'if item["qty"] == 0:').replace('i["qty"] < threshold', 'i["qty"] <= threshold')
FIX_SLUG = '''import re
import unicodedata


def slugify(text, separator="-", max_length=None):
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    words = re.findall(r"[a-z0-9]+", t)
    if max_length is not None:
        out = []
        for w in words:
            if len(separator.join(out + [w])) > max_length:
                break
            out.append(w)
        if not out and words:
            return words[0][:max_length]
        words = out
    return separator.join(words)
'''
FIX_WC = '''import argparse
import sys

from .counter import count_words


def main(argv=None):
    ap = argparse.ArgumentParser(prog="wc_tool")
    ap.add_argument("file")
    ap.add_argument("--top", type=int)
    ap.add_argument("--ignore-case", action="store_true")
    a = ap.parse_args(argv)
    text = sys.stdin.read() if a.file == "-" else open(a.file, encoding="utf-8").read()
    counts = count_words(text.lower() if a.ignore_case else text)
    rows = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    for word, n in rows[: a.top] if a.top is not None else rows:
        print(f"{word} {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def main():
    bad = 0
    for item in bench.CODING:
        cid, _, tests = item[:3]
        with tempfile.TemporaryDirectory() as td:
            f = os.path.join(td, "t.py")
            open(f, "w").write(REFS[cid] + "\n" + tests + "\nprint('ALL_PASS')\n")
            r = subprocess.run([sys.executable, "-I", f], capture_output=True, text=True, timeout=30)
        ok = "ALL_PASS" in r.stdout
        bad += not ok
        print(f"coding/{cid}: {'ok' if ok else 'BROKEN ORACLE ' + r.stderr[-300:]}")
    fixes = {"bugfix_inventory": {"inventory.py": FIX_INV},
             "feature_slugify": {"slugify.py": FIX_SLUG, "tests.py": bench.SLUG_TESTS.replace("    def test_collapse", "    def test_new(self):\n        self.assertEqual(slugify('x y', separator='_'), 'x_y')\n\n    def test_collapse")},
             "feature_cli": {"wc_tool/__main__.py": FIX_WC, "tests.py": bench.WC_TESTS.replace("\n\nif __name__", "\n    def test_x(self):\n        pass\n\n\nif __name__")}}
    for tid, files, _, verify in bench.AGENTIC:
        with tempfile.TemporaryDirectory() as d:
            for rel, c in {**files, **fixes[tid]}.items():
                os.makedirs(os.path.dirname(os.path.join(d, rel)), exist_ok=True)
                open(os.path.join(d, rel), "w").write(c)
            # baseline commit with the ORIGINAL files, then the fix as a second commit
            tmp = {rel: open(os.path.join(d, rel)).read() for rel in fixes[tid]}
            for rel in fixes[tid]:
                open(os.path.join(d, rel), "w").write(files.get(rel, ""))
            g = lambda *a: subprocess.run(["git", "-c", "user.name=b", "-c", "user.email=b@x", *a], cwd=d, check=True, capture_output=True)
            g("init", "-q"); g("add", "-A"); g("commit", "-qm", "init")
            for rel, c in tmp.items():
                open(os.path.join(d, rel), "w").write(c)
            g("add", "-A"); g("commit", "-qm", "fix")
            probs = verify(d)
            # and the unfixed original must FAIL verification
            g("reset", "-q", "--hard", "HEAD~1")
            g("commit", "--allow-empty", "-qm", "noop")
            unfixed = verify(d)
        bad += bool(probs) or not unfixed
        print(f"agentic/{tid}: ref {'ok' if not probs else 'BROKEN ' + str(probs)}; unfixed fails={bool(unfixed)}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()

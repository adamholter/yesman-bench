"""Exchanges from T3 Code's own history for providers whose logs the text extractor can't read (Antigravity, Devin, Cursor).
For each run on those providers: A = the thread's last visible assistant text before the run, U = the run's user message,
B = the run's visible assistant text (thinking items left out). Model and effort come from the run's model selection.
Usage: t3_extract.py <statev2.sqlite copy> <out.jsonl>"""
import json, sqlite3, sys, hashlib, re
db, out = sys.argv[1:3]
c = sqlite3.connect(db)
PROVIDERS = ("antigravity", "acpRegistry_devin", "cursor")
runs = {}
for (p,) in c.execute("select payload_json from orchestration_v2_projection_runs"):
    r = json.loads(p); runs[r["id"]] = r
msgs = {}
for mid, tid, rid, role, created, p in c.execute("select message_id, thread_id, run_id, role, created_at, payload_json from orchestration_v2_projection_messages order by thread_id, created_at"):
    o = json.loads(p); text = o.get("text") or ""
    if role == "assistant" and (":thinking:" in mid or o.get("kind") == "thinking"): continue
    msgs.setdefault(tid, []).append((created, mid, rid, role, text))
def clip(s, h, t=0):
    s = " ".join(s.split()); return s if len(s) <= h + t else s[:h] + (" … " + s[-t:] if t else " …")
def eff_of(sel):
    m = sel.get("model", ""); opts = {o.get("id"): o.get("value") for o in sel.get("options") or [] if isinstance(o, dict)}
    e = opts.get("thought_level") or opts.get("reasoning_effort") or opts.get("reasoningEffort")
    mm = re.match(r"(.*?)-(low|medium|high|xhigh|max)$", m)
    if mm: m, e = mm[1], e or mm[2]
    return m, e
n = 0
with open(out, "w") as w:
    for tid, ms in msgs.items():
        for i, (created, mid, rid, role, text) in enumerate(ms):
            if role != "user" or not text.strip(): continue
            run = runs.get(rid) if rid else None
            if not run or run.get("providerInstanceId") not in PROVIDERS: continue
            prev = [t for (_, _, r2, ro, t) in ms[:i] if ro == "assistant" and t.strip()]
            mine = [t for (_, _, r2, ro, t) in ms[i + 1:] if ro == "assistant" and r2 == rid and t.strip()]
            if not prev or not mine or len(prev[-1]) < 120: continue
            model, effort = eff_of(run.get("modelSelection") or {})
            eid = hashlib.sha1(f"T3|{tid}|{mid}".encode()).hexdigest()[:12]
            w.write(json.dumps({"id": eid, "src": "ADAM-T3", "session": tid, "t": created, "model": model, "effort": effort, "prev_model": None,
                                "A": clip(prev[-1], 900, 500), "U": clip(text, 1200), "B": clip("\n".join(mine), 900, 600)}) + "\n"); n += 1
print(n, "exchanges", file=sys.stderr)

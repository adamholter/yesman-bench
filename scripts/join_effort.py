"""Attach model effort to every reply in the cleaned text, from the numbers export (same hashed session ids).
Usage: join_effort.py <text_dir_with_sessions> <export.zip> <out.jsonl>
Writes one line per reply: session, reply id, ts, model, effort (nearest event in that session within 120 s, same model family)."""
import csv, gzip, io, json, sys, zipfile, glob, os, bisect
from datetime import datetime
text_dir, export_zip, out = sys.argv[1:4]
ts = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
ev = {}
with zipfile.ZipFile(export_zip) as z:
    raw = gzip.decompress(z.read("events.csv.gz")).decode()
for r in csv.DictReader(io.StringIO(raw)):
    if r["agent"] != "main": continue
    ev.setdefault(r["session"], []).append((ts(r["ts"]), r["model"], r["effort"]))
for v in ev.values(): v.sort()
n = hit = 0
with open(out, "w") as w:
    for f in glob.glob(os.path.join(text_dir, "sessions", "*.jsonl")):
        sess = os.path.basename(f)[:-6]; evs = ev.get(sess, []); keys = [e[0] for e in evs]
        for line in open(f):
            o = json.loads(line)
            if o["type"] != "reply" or o.get("agent") != "main": continue
            n += 1; t = ts(o["t"]); i = bisect.bisect_left(keys, t); best = None
            for j in (i - 1, i, i + 1):
                if 0 <= j < len(evs) and abs(evs[j][0] - t) <= 120 and (best is None or abs(evs[j][0] - t) < abs(best[0] - t)): best = evs[j]
            if best: hit += 1
            w.write(json.dumps({"session": sess, "reply": o["id"], "t": o["t"], "model": o.get("model"), "effort": best[2] if best else None}) + "\n")
print(f"{text_dir}: {hit}/{n} replies matched an effort", file=sys.stderr)

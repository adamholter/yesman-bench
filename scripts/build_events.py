"""Turn cleaned sessions into exchange records: the model's last message before a person's prompt (A), the prompt (U),
and what the model wrote back in that turn (B), with the turn's model and effort.
Usage: build_events.py <out.jsonl> <source_name>=<text_dir>:<effort.jsonl> ...  (main agent, person prompts only)"""
import json, sys, glob, os, collections, hashlib
out = sys.argv[1]
def clip(s, head, tail=0):
    s = " ".join(s.split())
    return s if len(s) <= head + tail else s[:head] + (" … " + s[-tail:] if tail else " …")
n = 0
with open(out, "w") as w:
    for spec in sys.argv[2:]:
        name, rest = spec.split("=", 1); text_dir, eff_path = rest.split(":")
        eff = {(o["session"], o["reply"]): o["effort"] for o in map(json.loads, open(eff_path))}
        for f in sorted(glob.glob(os.path.join(text_dir, "sessions", "*.jsonl"))):
            sess = os.path.basename(f)[:-6]
            items = [o for o in map(json.loads, open(f)) if o.get("agent") == "main" and o["type"] in ("prompt", "reply")]
            last_reply = None; i = 0
            while i < len(items):
                o = items[i]
                if o["type"] == "reply": last_reply = o; i += 1; continue
                j = i + 1; turn = []
                while j < len(items) and items[j]["type"] == "reply": turn.append(items[j]); j += 1
                if o.get("by") == "person" and last_reply and turn and len(last_reply["text"]) >= 120 and len(o["text"]) >= 2:
                    models = collections.Counter(r.get("model") for r in turn); model = models.most_common(1)[0][0]
                    effs = collections.Counter(eff.get((sess, r["id"])) for r in turn if r.get("model") == model); effort = effs.most_common(1)[0][0]
                    prev_model = last_reply.get("model")
                    btxt = "\n".join(r["text"] for r in turn)
                    eid = hashlib.sha1(f"{name}|{sess}|{o['id']}".encode()).hexdigest()[:12]
                    w.write(json.dumps({"id": eid, "src": name, "session": sess, "t": o["t"], "model": model, "effort": effort, "prev_model": prev_model,
                                        "A": clip(last_reply["text"], 900, 500), "U": clip(o["text"], 1200), "B": clip(btxt, 900, 600)}) + "\n"); n += 1
                last_reply = turn[-1] if turn else last_reply; i = j
print(n, "exchanges", file=sys.stderr)

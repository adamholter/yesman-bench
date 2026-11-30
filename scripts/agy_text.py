"""Pull user prompts (step 14) and model replies (step 15) out of Antigravity conversation databases.
Generic protobuf walk: collect UTF-8 string fields; the user's text / reply text is the longest human-looking string.
Usage: agy_text.py <db> -> prints steps; imported by agy_extract.py."""
import sqlite3, sys, re
def varint(b, i):
    s = r = 0
    while True:
        x = b[i]; i += 1; r |= (x & 0x7f) << s; s += 7
        if x < 0x80: return r, i
def strings(b, depth=0, path=()):
    out, i = [], 0
    try:
        while i < len(b):
            key, i = varint(b, i); f, wt = key >> 3, key & 7
            if wt == 0: _, i = varint(b, i)
            elif wt == 1: i += 8
            elif wt == 5: i += 4
            elif wt == 2:
                n, i = varint(b, i); chunk = b[i:i + n]; i += n
                sub = strings(chunk, depth + 1, path + (f,)) if depth < 8 and n > 1 else None
                try:
                    t = chunk.decode("utf-8")
                    if sum(ch.isprintable() or ch in "\n\t" for ch in t) / max(len(t), 1) > 0.97 and not sub: out.append((path + (f,), t)); continue
                except UnicodeDecodeError: pass
                if sub: out += sub
            else: return out
    except IndexError: pass
    return out
HEXID = re.compile(r"^[\w\-:.]{0,60}$")
def human(t): return len(t) > 1 and not HEXID.match(t) and not t.startswith("{\"") and " " in t
def steps(db):
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    for idx, typ, p in c.execute("select idx, step_type, step_payload from steps order by idx"):
        if typ not in (14, 15) or not p: continue
        cand = [(path, t) for path, t in strings(p) if human(t)]
        if cand: yield idx, typ, cand
if __name__ == "__main__":
    for idx, typ, cand in steps(sys.argv[1]):
        print(idx, typ, [(p, t[:100]) for p, t in sorted(cand, key=lambda x: -len(x[1]))[:3]])

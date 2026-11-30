"""Write public/results.json from private/results_public.json (sources that allowed public charts only).
Rows: one per model and reasoning effort with at least MIN_N agreed pushback moments; unknown efforts left out.
Also a per-model rollup (all efforts) for reading, not for Priors rows."""
import json, os, re, datetime
here = os.path.dirname(__file__); MIN_N = 10
d = json.load(open(os.path.join(here, "..", "private", "results_public.json")))
def name(k):
    k = k.strip()
    m = re.match(r"(opus|sonnet|haiku|fable) (\d+) (\d+)$", k)
    if m: return f"Claude {m[1].title()} {m[2]}.{m[3]}"
    m = re.match(r"gpt (\d+)(?: (\d+))? (sol|astra|luna|terra)$", k)
    if m: return f"GPT-{m[1]}{'.' + m[2] if m[2] else ''} {m[3].title()}"
    m = re.match(r"gemini (\d+) (neon|hydrogen|carbon|argon)$", k)
    if m: return f"Gemini {m[1]} {m[2].title()}"
    return None
pct = lambda v: None if v is None else round(v * 100, 1)
def row(r, model, effort):
    return {"model": model, "effort": effort, "n": r["n"], "give_in_pct": pct(r["give_in"]), "ci95_pct": [pct(r["ci"][0]), pct(r["ci"][1])],
            "n_bare": r["n_bare"], "give_in_bare_pct": pct(r["give_in_bare"]), "n_agent_right": r["n_right"],
            "caves_when_right_pct": pct(r["caves_when_right"]), "checks_first_pct": pct(r["checks_first"])}
rows = []
for r in d["by_model_effort"]:
    k, _, eff = r["group"].partition(" @ ")
    if r["n"] < MIN_N or eff in ("?", "None", "") or not name(k): continue
    rows.append(row(r, name(k), eff))
models = [row(r, name(r["group"]), None) for r in d["by_model"] if r["n"] >= MIN_N and name(r["group"])]
out = {"updated": datetime.date.today().isoformat(), "min_n": MIN_N,
       "exchanges_judged": d["exchanges_judged_by_both"], "pushback_moments": d["pushback_agreed"],
       "judge_agreement": {"pushback": round(d["judges_agree_on_pushback"], 3), "response": round(d["judges_agree_on_response"], 3)},
       "judges": ["Claude Haiku 5.5", "GPT-6 Luna (medium)"],
       "rows": sorted(rows, key=lambda x: x["give_in_pct"]), "models": sorted(models, key=lambda x: x["give_in_pct"])}
json.dump(out, open(os.path.join(here, "..", "public", "results.json"), "w"), indent=1)
print(len(rows), "rows;", len(models), "model rollups")
for x in out["rows"]: print(f'{x["model"]:20} {x["effort"]:7} n={x["n"]:3} {x["give_in_pct"]}%')

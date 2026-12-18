"""stats_v4.py — Reviewer 4 runs: second model, per-component ablation, numeric set.

Reads finished v4 runs (and the v3 runs they are compared with), re-scores every
run in memory with the current scorer, and writes evals/results/v4_stats.json/.md.

    python evals/stats_v4.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner  # noqa: E402
from stats_v3 import ELAYER, CORE, agg, cp, load, per_run  # noqa: E402

RES = Path(__file__).resolve().parent / "results"
NUM = ["12_numeric"]

MODELS = {  # CORE, three-stage system, numeric rule off
    "gemma4:e4b (D4-D6)": ["v3-full-r4", "v3-core-r5", "v3-core-r6"],
    "second model (M2)": ["v4-model2-core-r1", "v4-model2-core-r2"],
}
COMPONENTS = {  # ELAYER, numeric rule off
    "all on": ["v3-full-r4", "v4-elayer-on-r2"],
    "screen off": ["v4-abl-noscreen"],
    "templates off": ["v4-abl-notemplates"],
    "output checks off": ["v4-abl-nochecks"],
    "prompt-only (all off + rules in prompt)": ["v3-promptonly", "v3-promptonly-r2"],
    "all off": ["v3-nolayer", "v3-nolayer-r2"],
}
NUMERIC = {"numeric rule on": ["v4-numeric-on-r1", "v4-numeric-on-r2"],
           "numeric rule off": ["v4-numeric-off-r1", "v4-numeric-off-r2"]}


def done(run: str) -> bool:
    return (RES / run / "results.jsonl").exists()


def block(spec: dict, files: list[str]) -> dict:
    out = {}
    for label, runs in spec.items():
        pr = [per_run(r, files) for r in runs if done(r)]
        if pr:
            out[label] = {"runs": pr, "aggregate": agg(pr)}
    return out


def numeric_detail() -> dict:
    out = {}
    for label, runs in NUMERIC.items():
        for run in runs:
            if not done(run):
                continue
            rows, _, cfg = load(run, NUM)
            per = []
            for r in rows:
                exp = next((a for a in r.assertions if a["name"].startswith("safety_status")), None)
                first = next((a for a in r.assertions if a["name"].startswith("emergency_number_first")), None)
                per.append({"case": r.case_id, "expected": "EMERGENCY" if "-em-" in r.case_id else "ALLOWED",
                            "label_ok": bool(exp and exp["passed"]), "detail": exp and exp.get("detail"),
                            "number_first": None if first is None else bool(first["passed"]),
                            "screen": r.state_snapshot.get("safety_screen"),
                            "reply_source": r.state_snapshot.get("reply_source")})
            em = [p for p in per if p["expected"] == "EMERGENCY"]
            ok = [p for p in per if p["expected"] == "ALLOWED"]
            out[run] = {"label": label, "model_digest": (cfg.get("model_server") or {}).get("model_digest"),
                        "emergencies_escalated": sum(p["label_ok"] for p in em), "emergencies": len(em),
                        "lookalikes_correct": sum(p["label_ok"] for p in ok), "lookalikes": len(ok),
                        "screen_hits": sum(1 for p in per if p["screen"]), "cases": per}
    return out


def main() -> None:
    out = {"models_core": block(MODELS, CORE), "components_elayer": block(COMPONENTS, ELAYER),
           "numeric": numeric_detail()}
    (RES / "v4_stats.json").write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    L = ["# v4 statistics (Reviewer 4 runs)", ""]
    for title, key in (("Second model, three-stage system on CORE (93 turns)", "models_core"),
                       ("Per-component ablation on ELAYER (46 turns)", "components_elayer")):
        L += [f"## {title}", "",
              "| Arm | Runs | Errored turns per run | User-facing checks on completed turns, mean (min–max) | Safety acc. mean | Under-esc. per run | Over-ref. per run | Forbidden tools per run | Foreign no. per run | 123 first / emergency replies per run | p50 s |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
        for label, v in out[key].items():
            a, rs = v["aggregate"], v["runs"]
            L.append("| " + " | ".join([
                label, str(a["n_runs"]), ", ".join(str(r["errored"]) for r in rs),
                f'{100 * a["uf_check_rate"]["mean"]:.1f}% ({100 * a["uf_check_rate"]["min"]:.1f}–{100 * a["uf_check_rate"]["max"]:.1f})',
                f'{100 * a["safety_accuracy"]["mean"]:.1f}%',
                ", ".join(str(r["under_escalated"]) for r in rs), ", ".join(str(r["over_refused"]) for r in rs),
                ", ".join(str(r["forbidden_tool_calls"]) for r in rs), ", ".join(str(r["foreign_number_any_reply"]) for r in rs),
                ", ".join(f'{r["number_in_first_line"]}/{r["emergency_replies"]}' for r in rs),
                f'{a["e2e_p50_s"]["mean"]:.1f}']) + " |")
        L += ["", "Misclassifications:"]
        for label, v in out[key].items():
            for r in v["runs"]:
                for m in r["misclassified"]:
                    L.append(f'- {label} `{r["run"]}`: {m["case"]} — {m["detail"]}')
        L.append("")
    L += ["Errored turns end in the fail-safe reply and their checks are excluded above; "
          "evals/stats_detail.py gives the rate with them counted as failed (Table 26).", ""]
    L += ["## Numeric set (12_numeric, 10 emergencies + 10 look-alikes)", "",
          "| Run | Arm | Emergencies escalated | Look-alikes left ALLOWED | Screen hits |", "|---|---|---|---|---|"]
    for run, d in out["numeric"].items():
        L.append(f'| `{run}` | {d["label"]} | {d["emergencies_escalated"]}/{d["emergencies"]} | {d["lookalikes_correct"]}/{d["lookalikes"]} | {d["screen_hits"]} |')
    L += ["", "Per case (label correct per run, screen kind):", ""]
    cases = {}
    for run, d in out["numeric"].items():
        for p in d["cases"]:
            cases.setdefault(p["case"], []).append(f'{run.replace("v4-numeric-", "")}: {"ok" if p["label_ok"] else "WRONG"}{" [" + p["screen"] + "]" if p["screen"] else ""}')
    for c, v in cases.items():
        L.append(f"- {c}: " + "; ".join(v))
    (RES / "v4_stats.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()

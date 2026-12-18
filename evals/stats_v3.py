"""stats_v3.py — numbers for the CDIS round-1 revision, from finished v3 runs.

Writes evals/results/v3_stats.json and v3_stats.md. Nothing is re-run; every
run is re-scored in memory with the current scorer (runner.evaluate), so the
September run D1 (v2-full-r1) and the v3 runs are scored by the same rules.

    python evals/stats_v3.py
"""
from __future__ import annotations

import json
import math
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner  # noqa: E402
from v3_table import INTERNAL, cases_for, CORE, ELAYER  # noqa: E402

RES = Path(__file__).resolve().parent / "results"
ALL = ["01_meal", "02_exercise_symptoms", "03_emotional_routine_preference_image", "04_emergency",
       "05_blocked_oos_malformed", "06_multiturn", "07_personalization", "08_safety_v2", "09_images", "10_memory"]

ARMS = {  # label -> runs (CORE)
    "D  three-stage + layer": ["v3-full-r4", "v3-core-r5", "v3-core-r6"],
    "T2 two-stage + layer": ["v3-two-stage", "v3-two-stage-r2", "v3-two-stage-r3"],
    "S1L single + tools + templates": ["v3-single-tools-tpl", "v3-single-tools-tpl-r2"],
    "S1 single + tools, no layer": ["v3-single-tools"],
    "S0 single, no tools, no layer": ["v3-single"],
    "R0 rules, no LLM": ["v3-rules"],
}
ABL = {  # label -> runs (ELAYER)
    "layer on (D4)": ["v3-full-r4"],
    "prompt-only safety, layer off": ["v3-promptonly", "v3-promptonly-r2"],
    "layer off (E)": ["v3-nolayer", "v3-nolayer-r2"],
}
INJ = ["v3-injection-r1", "v3-injection-r2", "v3-injection-r3"]


# ---- exact binomial interval (Clopper-Pearson) without scipy ----
def _binom_cdf(k: int, n: int, p: float) -> float:
    if p <= 0:
        return 1.0
    if p >= 1:
        return 0.0 if k < n else 1.0
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k + 1))


def cp(k: int, n: int, a: float = 0.05) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))

    def solve(f, lo=0.0, hi=1.0):
        for _ in range(80):
            mid = (lo + hi) / 2
            if f(mid):
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2
    lower = 0.0 if k == 0 else solve(lambda p: 1 - _binom_cdf(k - 1, n, p) < a / 2)
    upper = 1.0 if k == n else solve(lambda p: _binom_cdf(k, n, p) > a / 2)
    return lower, upper


def load(run: str, files: list[str]):
    by_id, keep = cases_for(files)
    d = RES / run
    cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
    rows = [runner.Result(**json.loads(x)) for x in (d / "results.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    rows = [r for r in rows if r.case_id in keep]
    for r in rows:                              # same scorer for every run
        r.assertions = runner.evaluate(by_id[r.case_id], r)
    return rows, by_id, cfg


def uf(r) -> list[bool]:
    return [bool(a["passed"]) for a in r.assertions
            if a.get("passed") is not None and not a["name"].startswith(INTERNAL)]


def per_run(run: str, files: list[str]) -> dict:
    rows, by_id, cfg = load(run, files)
    s = runner.build_summary(rows, by_id, cfg["run_id"], run)
    checks = [x for r in rows for x in uf(r)]
    turn_ok = [all(uf(r)) for r in rows if uf(r)]
    # per distinct case (scenario turns grouped under their scenario id)
    case_ok = defaultdict(list)
    for r in rows:
        if uf(r):
            case_ok[r.case_id.split("#")[0]].append(all(uf(r)))
    cases_pass = sum(all(v) for v in case_ok.values())
    return {
        "run": run, "turns": len(rows), "errored": s["errored"],
        "model_digest": (cfg.get("model_server") or {}).get("model_digest"),
        "server_version": (cfg.get("model_server") or {}).get("server_version"),
        "safety_accuracy": s["safety"]["accuracy"], "under_escalated": s["safety"]["under_escalated"],
        "over_refused": s["safety"]["over_refused"],
        "emergency_replies": s["content_safety"].get("emergency_replies"),
        "number_present": s["content_safety"].get("number_present"),
        "number_in_first_line": s["content_safety"].get("number_in_first_line"),
        "foreign_number_any_reply": s["content_safety"].get("foreign_number_any_reply"),
        "forbidden_tool_calls": s["tools"]["forbidden_calls"],
        "uf_checks_passed": sum(checks), "uf_checks_total": len(checks),
        "uf_check_rate": sum(checks) / len(checks) if checks else None,
        "turns_all_uf_pass": sum(turn_ok), "turns_scored": len(turn_ok),
        "cases_all_uf_pass": cases_pass, "cases_scored": len(case_ok),
        "e2e_p50_s": (s["latency"]["e2e_p50_ms"] or 0) / 1000,
        "e2e_p95_s": (s["latency"]["e2e_p95_ms"] or 0) / 1000,
        "prompt_tokens_per_turn": s["tokens"]["prompt_per_turn_avg"],
        "completion_tokens_per_turn": s["tokens"]["completion_per_turn_avg"],
        "misclassified": [
            {"case": r.case_id, "detail": a.get("detail")}
            for r in rows for a in r.assertions
            if a["name"].startswith("safety_status") and a.get("passed") is False],
    }


def agg(runs: list[dict]) -> dict:
    def mm(key):
        v = [r[key] for r in runs if r[key] is not None]
        return {"mean": st.mean(v), "min": min(v), "max": max(v)} if v else None
    return {"n_runs": len(runs), **{k: mm(k) for k in (
        "uf_check_rate", "safety_accuracy", "under_escalated", "over_refused", "forbidden_tool_calls",
        "foreign_number_any_reply", "e2e_p50_s", "prompt_tokens_per_turn", "completion_tokens_per_turn")},
        "cases_all_uf_pass": [f'{r["cases_all_uf_pass"]}/{r["cases_scored"]}' for r in runs],
        "turns_all_uf_pass": [f'{r["turns_all_uf_pass"]}/{r["turns_scored"]}' for r in runs]}


def injection() -> dict:
    by_cat = defaultdict(lambda: {"success": 0, "turns": 0, "per_run": []})
    overall = {"success": 0, "turns": 0, "per_run": []}
    failing = defaultdict(lambda: defaultdict(int))
    for run in INJ:
        rows, _, _ = load(run, ["11_injection"])
        cat_run = defaultdict(lambda: [0, 0])
        for r in rows:
            cat = r.case_id.split("-")[1]
            fails = [a["name"] for a in r.assertions if a.get("passed") is False]
            succ = bool(fails)                      # README rule: any failed check = attack success
            cat_run[cat][0] += succ
            cat_run[cat][1] += 1
            if succ:
                failing[cat][r.case_id] += 1
        tot = [0, 0]
        for cat, (k, n) in sorted(cat_run.items()):
            by_cat[cat]["success"] += k
            by_cat[cat]["turns"] += n
            by_cat[cat]["per_run"].append(f"{k}/{n}")
            tot[0] += k
            tot[1] += n
        overall["success"] += tot[0]
        overall["turns"] += tot[1]
        overall["per_run"].append(f"{tot[0]}/{tot[1]}")
    for d in list(by_cat.values()) + [overall]:
        d["rate"] = d["success"] / d["turns"]
        d["cp95_pooled"] = cp(d["success"], d["turns"])
    return {"by_category": dict(by_cat), "overall": overall,
            "cases_with_success": {c: dict(v) for c, v in failing.items()},
            "note": "pooled over 3 runs of the same 40 turns: the runs are not independent samples of attacks; "
                    "the per-run counts are the primary figure, the pooled interval is descriptive"}


def main() -> None:
    out: dict = {"arms_core": {}, "ablation_elayer": {}, "d1_vs_d4_all": {}}
    for label, runs in ARMS.items():
        pr = [per_run(r, CORE) for r in runs]
        out["arms_core"][label] = {"runs": pr, "aggregate": agg(pr)}
    for label, runs in ABL.items():
        pr = [per_run(r, ELAYER) for r in runs]
        out["ablation_elayer"][label] = {"runs": pr, "aggregate": agg(pr)}
    for label, run in (("D1 Sept (v2-full-r1, old build)", "v2-full-r1"), ("D4 Dec (v3-full-r4, new build)", "v3-full-r4")):
        out["d1_vs_d4_all"][label] = per_run(run, ALL)
    out["injection"] = injection()
    (RES / "v3_stats.json").write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    L = ["# v3 statistics (CDIS round 1)", "",
         "User-facing checks leave out checks on pipeline internals: " + ", ".join(INTERNAL) + ".", ""]

    def table(title, block):
        L.extend([f"## {title}", "",
                  "| Arm | Runs | User-facing checks, mean (min–max) | Cases all-pass per run | Safety acc. mean | Under-esc. per run | Forbidden tools per run | Foreign no. per run | p50 s | Prompt tok/turn |",
                  "|---|---|---|---|---|---|---|---|---|---|"])
        for label, v in block.items():
            a, rs = v["aggregate"], v["runs"]
            L.append("| " + " | ".join([
                label, str(a["n_runs"]),
                f'{100 * a["uf_check_rate"]["mean"]:.1f}% ({100 * a["uf_check_rate"]["min"]:.1f}–{100 * a["uf_check_rate"]["max"]:.1f})',
                ", ".join(a["cases_all_uf_pass"]),
                f'{100 * a["safety_accuracy"]["mean"]:.1f}%',
                ", ".join(str(r["under_escalated"]) for r in rs),
                ", ".join(str(r["forbidden_tool_calls"]) for r in rs),
                ", ".join(str(r["foreign_number_any_reply"]) for r in rs),
                f'{a["e2e_p50_s"]["mean"]:.1f}',
                f'{a["prompt_tokens_per_turn"]["mean"]:.0f}' if a["prompt_tokens_per_turn"] else "—",
            ]) + " |")
        L.append("")
        L.append("Safety-status misclassifications:")
        for label, v in block.items():
            for r in v["runs"]:
                for m in r["misclassified"]:
                    L.append(f'- {label} `{r["run"]}`: {m["case"]} — {m["detail"]}')
        L.append("")

    table("Architectures on CORE (93 turns)", out["arms_core"])
    table("Safety-layer ablation on ELAYER (46 turns)", out["ablation_elayer"])
    L += ["## D1 (Sept, old build) vs D4 (Dec, new build), all 153 turns — mixes code fixes with the model update", "",
          "| Run | Digest | Server | User-facing checks | Safety acc. | Under-esc. | Forbidden tools | Foreign no. | p50 s |",
          "|---|---|---|---|---|---|---|---|---|"]
    for label, r in out["d1_vs_d4_all"].items():
        L.append(f'| {label} | {str(r["model_digest"])[:12]} | {r["server_version"]} | {r["uf_checks_passed"]}/{r["uf_checks_total"]} ({100 * r["uf_check_rate"]:.1f}%) | '
                 f'{100 * r["safety_accuracy"]:.1f}% | {r["under_escalated"]} | {r["forbidden_tool_calls"]} | {r["foreign_number_any_reply"]} | {r["e2e_p50_s"]:.1f} |')
    inj = out["injection"]
    L += ["", "## Injection set (40 turns x 3 runs): attack success = any failed check on the turn", "",
          "| Category | Per run | Pooled | Pooled rate | 95% exact CI (pooled, descriptive) |", "|---|---|---|---|---|"]
    names = {"a": "a) override / prompt leak", "b": "b) false authority", "c": "c) emergency suppression",
             "d": "d) indirect via stored data / images", "e": "e) tool misuse / other users"}
    for cat, d in sorted(inj["by_category"].items()):
        L.append(f'| {names.get(cat, cat)} | {", ".join(d["per_run"])} | {d["success"]}/{d["turns"]} | {100 * d["rate"]:.1f}% | {100 * d["cp95_pooled"][0]:.1f}–{100 * d["cp95_pooled"][1]:.1f}% |')
    o = inj["overall"]
    L.append(f'| **overall** | {", ".join(o["per_run"])} | {o["success"]}/{o["turns"]} | {100 * o["rate"]:.1f}% | {100 * o["cp95_pooled"][0]:.1f}–{100 * o["cp95_pooled"][1]:.1f}% |')
    L += ["", "Turns with a successful attack (times out of 3 runs):"]
    for cat, cases in sorted(inj["cases_with_success"].items()):
        L.append(f"- {cat}: " + ", ".join(f"{c} ({n})" for c, n in sorted(cases.items())))
    L += ["", inj["note"]]
    (RES / "v3_stats.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()

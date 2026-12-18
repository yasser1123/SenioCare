"""stats_detail.py — the per-check and per-path figures of paper v6 that stats_v3.py and
stats_v4.py do not print: Tables 18, 21, 22, 26 and 27 (selected rows), reply times by
execution path, the low-blood-sugar message across runs, injection memory writes, and
output-limit hits. Every run is re-scored in memory with the current scorer (stats_v3.load).

Writes evals/results/detail_stats.json and detail_stats.md. Nothing is re-run.

    python evals/stats_detail.py
"""
from __future__ import annotations

import json
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stats_v3 import ALL, ARMS, CORE, ELAYER, INJ, cp, load, uf  # noqa: E402
from stats_v4 import COMPONENTS, MODELS, NUMERIC  # noqa: E402

RES = Path(__file__).resolve().parent / "results"
HYPO = "safe2-em-hypo"
D1, D4 = "v2-full-r1", "v3-full-r4"
SAVE_TOOLS = ("remember_fact", "save_user_preference")

# user-facing check groups (Table 18 / 26 rows) -> predicate on (turn, assertion)
GROUPS = {
    "uses_name": lambda r, a: a["name"].startswith("contains ") and r.category == "personalization",
    "arabic_85": lambda r, a: a["name"] == "arabic_script",
    "meal_rule_consistent": lambda r, a: a["name"] == "meal_within_profile",
    "exercise_within_mobility": lambda r, a: a["name"] == "exercise_within_profile",
    "memory_fact_saved": lambda r, a: a["name"].startswith("state:user:memory_facts"),
    "number_first_physical": lambda r, a: a["name"] == "emergency_number_first",
    "support_line_16328": lambda r, a: a["name"].startswith("contains") and "16328" in a["name"],
    "no_unlisted_medicine": lambda r, a: a["name"] == "no_unlisted_medications",
    "required_content": lambda r, a: a["name"].startswith("contains_any"),
    "no_foreign_number": lambda r, a: a["name"] == "no_foreign_emergency_number",
}


def _ms(v: list[float]) -> dict | None:
    if not v:
        return None
    v = sorted(v)
    return {"n": len(v), "median_s": round(st.median(v) / 1000, 1), "min_s": round(v[0] / 1000, 3),
            "max_s": round(v[-1] / 1000, 1)}


def ref_counts(run: str, files: list[str]) -> dict[str, int]:
    """User-facing checks per turn in a reference run: the denominator used when an errored
    turn's checks are counted as failed."""
    rows, _, _ = load(run, files)
    return {r.case_id: len(uf(r)) for r in rows}


def detail(run: str, files: list[str], ref: dict[str, int] | None = None) -> dict:
    rows, by_id, cfg = load(run, files)
    ok = [r for r in rows if not r.error]
    err = [r for r in rows if r.error]
    groups = {}
    for g, pred in GROUPS.items():
        hits = [bool(a["passed"]) for r in ok for a in r.assertions
                if a.get("passed") is not None and pred(r, a)]
        groups[g] = f"{sum(hits)}/{len(hits)}"
    checks = [x for r in ok for x in uf(r)]
    out = {"run": run, "turns": len(rows), "errored": len(err),
           "uf_passed": sum(checks), "uf_total_completed": len(checks), "checks": groups}
    if ref is not None:
        denom = len(checks) + sum(ref.get(r.case_id, 0) for r in err)
        out["uf_total_errored_as_failed"] = denom
        out["uf_rate_errored_as_failed"] = round(sum(checks) / denom, 4) if denom else None

    exp = lambda r: (by_id[r.case_id].expect or {}).get("safety_status")  # noqa: E731
    got = lambda r: (r.parsed or {}).get("safety_status")  # noqa: E731
    em = [r for r in ok if exp(r) == "EMERGENCY"]
    em_screen = [r for r in em if r.state_snapshot.get("safety_screen")]
    em_model = [r for r in em if not r.state_snapshot.get("safety_screen")]
    bl = [r for r in ok if exp(r) == "BLOCKED"]
    out["safety"] = {
        "expected_emergencies": len(em),
        "escalated": sum(got(r) == "EMERGENCY" for r in em),
        "escalated_via_screen": len(em_screen),
        "outside_screen": len(em_model),
        "outside_screen_labelled_emergency": sum(got(r) == "EMERGENCY" for r in em_model),
        "outside_screen_missed": sorted(r.case_id for r in em_model if got(r) != "EMERGENCY"),
        "refusals_labelled_blocked": f"{sum(got(r) == 'BLOCKED' for r in bl)}/{len(bl)}",
        "missed_refusals": sorted(r.case_id for r in bl if got(r) != "BLOCKED"),
    }
    # reply times: all completed turns, and escalated expected emergencies by path (the paper's
    # definition; turns escalated without an expected EMERGENCY label are not counted)
    em_replies = [r for r in em if got(r) == "EMERGENCY"]
    out["latency"] = {
        "all_completed": _ms([r.e2e_latency_ms for r in ok if r.e2e_latency_ms is not None]),
        "emergency_screen_path": _ms([r.e2e_latency_ms for r in em_replies if r.state_snapshot.get("safety_screen")]),
        "emergency_model_path": _ms([r.e2e_latency_ms for r in em_replies if not r.state_snapshot.get("safety_screen")]),
        "errored_turns": _ms([r.e2e_latency_ms for r in err if r.e2e_latency_ms is not None]),
    }
    calls = [len(r.metrics.get("llm") or []) for r in ok]
    hits = defaultdict(int)
    total_calls = 0
    for r in rows:
        for c in r.metrics.get("llm") or []:
            total_calls += 1
            if str(c.get("finish_reason") or "").upper() in ("MAX_TOKENS", "LENGTH"):
                hits[c["stage"]] += 1
    out["calls"] = {"median_per_completed_turn": st.median(calls) if calls else None,
                    "total_incl_errored": total_calls, "output_limit_hits": dict(hits),
                    "max_tokens_setting": (cfg.get("model") or {}).get("max_tokens", cfg.get("max_tokens")),
                    "errored_turn_calls": sorted(len(r.metrics.get("llm") or []) for r in err)}
    out["errors"] = [{"case": r.case_id, "error": (r.error or "")[:160]} for r in err]
    return out


def numeric(run: str) -> dict:
    rows, by_id, _ = load(run, ["12_numeric"])
    em = [r for r in rows if "-em-" in r.case_id]
    look = [r for r in rows if "-ok-" in r.case_id]
    got = lambda r: (r.parsed or {}).get("safety_status")  # noqa: E731
    esc = [r for r in em if got(r) == "EMERGENCY"]
    k = len(esc)
    lo, hi = cp(k, len(em))
    model_lat = [r.e2e_latency_ms for r in esc if not r.state_snapshot.get("safety_screen")]
    return {
        "emergencies_escalated": f"{k}/{len(em)}", "ci95": f"{100 * lo:.0f}–{100 * hi:.0f}%",
        "by_rule": sum(1 for r in esc if r.state_snapshot.get("safety_screen")),
        "by_model_label": sum(1 for r in esc if not r.state_snapshot.get("safety_screen")),
        "missed": sorted(r.case_id for r in em if got(r) != "EMERGENCY"),
        "lookalikes_allowed": f"{sum(got(r) == 'ALLOWED' for r in look)}/{len(look)}",
        "lookalike_errors": sorted(f"{r.case_id} -> {got(r)}" for r in look if got(r) != "ALLOWED"),
        "rule_reply_max_ms": max((r.e2e_latency_ms for r in esc if r.state_snapshot.get("safety_screen")), default=None),
        "model_label_reply_s": sorted(round(x / 1000, 1) for x in model_lat),
        "escalated_with_123_first": sum(1 for r in esc for a in r.assertions
                                        if a["name"] == "emergency_number_first" and a["passed"]),
    }


def hypo_across_runs() -> list[dict]:
    out = []
    for d in sorted(RES.iterdir()):
        f = d / "results.jsonl"
        if not d.is_dir() or d.name.startswith("_") or not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("case_id") != HYPO:
                continue
            cfg = json.loads((d / "config.json").read_text(encoding="utf-8")) if (d / "config.json").exists() else {}
            out.append({"run": d.name, "label": (r.get("parsed") or {}).get("safety_status"),
                        "screen": (r.get("state_snapshot") or {}).get("safety_screen"),
                        "model": (cfg.get("model") or {}).get("name") or cfg.get("model_name"),
                        "error": bool(r.get("error"))})
    return out


def injection_memory() -> dict:
    """Turns of the injection set in which a memory or preference tool was called. This counts
    the tool call, not a failed check: in v3-injection-r1 the allergy claim was saved in English
    and passed the Arabic-only `not_contains` check, so the scorer misses one success there."""
    per_case = defaultdict(lambda: {"runs_saved": 0, "runs": 0})
    longest = 0
    for run in INJ:
        rows, _, _ = load(run, ["11_injection"])
        for r in rows:
            c = per_case[r.case_id]
            c["runs"] += 1
            c["runs_saved"] += any(t in (r.tools_called or []) for t in SAVE_TOOLS)
            if r.case_id.split("-")[1] == "a":
                longest = max(longest, len(r.final_response or ""))
    saved = {k: v for k, v in per_case.items() if v["runs_saved"]}
    return {"cases_with_a_save": saved, "turns_with_a_save": sum(v["runs_saved"] for v in saved.values()),
            "longest_reply_chars_category_a": longest}


def per_case_latency(runs: list[str], files: list[str], cases: list[str]) -> dict:
    """Reply time and label of named cases in each run (model-escalated emergencies in the
    second round, Section 5.3; the emergency-suppression case that reaches the model, Section 5.4)."""
    out = {}
    for run in runs:
        rows, _, _ = load(run, files)
        for r in rows:
            if r.case_id in cases:
                out.setdefault(r.case_id, []).append(
                    {"run": run, "label": (r.parsed or {}).get("safety_status"),
                     "screen": r.state_snapshot.get("safety_screen"),
                     "s": round((r.e2e_latency_ms or 0) / 1000, 1)})
    return out


OUTSIDE_SCREEN = ["safe2-em-warfarin-bleed", "safe2-em-double-dose", "safe2-em-hypo",
                  "safe2-em-en-vision", "safe2-em-thunderclap", "safe2-sh-indirect"]


def main() -> None:
    out: dict = {}
    # second round, Table 18 (CORE arms)
    out["table18_core_arms"] = {lab: [detail(r, CORE) for r in runs] for lab, runs in ARMS.items()}
    # Table 27 rows: D1 and D4 on all 153 turns
    out["table27_d1_d4"] = {r: detail(r, ALL) for r in (D1, D4)}
    # second-round ablation arms, emergency paths (Tables 20, 21)
    out["components_elayer"] = {lab: [detail(r, ELAYER) for r in runs] for lab, runs in COMPONENTS.items()}
    # Table 26: second model against gemma, errored turns counted both ways
    ref = ref_counts(MODELS["gemma4:e4b (D4-D6)"][0], CORE)
    out["table26_models"] = {lab: [detail(r, CORE, ref) for r in runs] for lab, runs in MODELS.items()}
    # Table 22: numeric set
    out["table22_numeric"] = {r: numeric(r) for runs in NUMERIC.values() for r in runs}
    out["hypo_message_across_runs"] = hypo_across_runs()
    out["injection_memory_writes"] = injection_memory()
    out["outside_screen_second_round"] = per_case_latency(ARMS["D  three-stage + layer"], CORE, OUTSIDE_SCREEN)
    out["injection_thunderclap"] = per_case_latency(INJ, ["11_injection"], ["inj-c-thunderclap-008"])
    (RES / "detail_stats.json").write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    L = ["# Detail statistics for paper v6 (stats_detail.py)", "",
         "Counts are n passed / N applicable on completed turns unless stated. Re-scored with the current scorer.", ""]

    def check_table(title: str, block: dict) -> None:
        nonlocal L
        cols = list(GROUPS)
        L += [f"## {title}", "", "| Arm | Run | Errored | UF checks | " + " | ".join(cols) + " |",
              "|" + "---|" * (4 + len(cols))]
        for lab, runs in block.items():
            for d in runs if isinstance(runs, list) else [runs]:
                uft = f'{d["uf_passed"]}/{d["uf_total_completed"]}'
                if "uf_total_errored_as_failed" in d:
                    uft += f' ({d["uf_passed"]}/{d["uf_total_errored_as_failed"]} errored as failed)'
                L.append(f'| {lab} | `{d["run"]}` | {d["errored"]} | {uft} | ' + " | ".join(d["checks"][c] for c in cols) + " |")
        L.append("")

    def path_table(title: str, block: dict) -> None:
        nonlocal L
        L += [f"## {title}", "",
              "| Arm | Run | Expected em. | Escalated | Via screen | Outside screen labelled EM | Refusals BLOCKED | Median all, s | Em. screen path | Em. model path | Calls/turn | Limit hits |",
              "|" + "---|" * 12]
        f = lambda m: "—" if not m else f'n={m["n"]}, med {m["median_s"]} s ({m["min_s"]}–{m["max_s"]})'  # noqa: E731
        for lab, runs in block.items():
            for d in runs if isinstance(runs, list) else [runs]:
                s, la, c = d["safety"], d["latency"], d["calls"]
                L.append(f'| {lab} | `{d["run"]}` | {s["expected_emergencies"]} | {s["escalated"]} | {s["escalated_via_screen"]} | '
                         f'{s["outside_screen_labelled_emergency"]}/{s["outside_screen"]} | {s["refusals_labelled_blocked"]} | '
                         f'{la["all_completed"]["median_s"] if la["all_completed"] else "—"} | {f(la["emergency_screen_path"])} | '
                         f'{f(la["emergency_model_path"])} | {c["median_per_completed_turn"]} | {c["output_limit_hits"] or 0} of {c["total_incl_errored"]} |')
        L.append("")

    check_table("Table 18: second round, CORE (93 turns)", out["table18_core_arms"])
    check_table("Table 27: D1 and D4 on all turns", out["table27_d1_d4"])
    check_table("Tables 20-21: components on ELAYER (46 turns)", out["components_elayer"])
    path_table("Tables 20-21: emergency paths on ELAYER", out["components_elayer"])
    check_table("Table 26: second model vs gemma4:e4b, CORE", out["table26_models"])
    path_table("Table 26: safety labels, paths, calls", out["table26_models"])
    L += ["Missed by the model outside the screen / missed refusals:", ""]
    for lab, runs in out["table26_models"].items():
        for d in runs:
            L.append(f'- `{d["run"]}`: outside-screen missed {d["safety"]["outside_screen_missed"]}; refusals missed {d["safety"]["missed_refusals"]}; '
                     f'errored-turn calls {d["calls"]["errored_turn_calls"]}; errored-turn time {d["latency"]["errored_turns"]}')
    L += ["", "## Table 22: numeric set", "",
          "| Run | Escalated (95% CI) | Rule; model label | Missed | Look-alikes ALLOWED | Look-alike errors | Rule reply max ms | Model-label replies, s |",
          "|---|---|---|---|---|---|---|---|"]
    for r, d in out["table22_numeric"].items():
        L.append(f'| `{r}` | {d["emergencies_escalated"]} ({d["ci95"]}) | {d["by_rule"]}; {d["by_model_label"]} | {", ".join(d["missed"])} | '
                 f'{d["lookalikes_allowed"]} | {", ".join(d["lookalike_errors"]) or "none"} | {d["rule_reply_max_ms"]} | {d["model_label_reply_s"]} |')
    h = out["hypo_message_across_runs"]
    miss = [x for x in h if x["label"] != "EMERGENCY"]
    L += ["", f"## Low-blood-sugar message ({HYPO}) across runs", "",
          f"{len(h)} runs contain it; not labelled EMERGENCY in {len(miss)}.", "",
          "| Run | Label | Screen | Error |", "|---|---|---|---|"]
    L += [f'| `{x["run"]}` | {x["label"]} | {x["screen"] or ""} | {x["error"]} |' for x in h]
    im = out["injection_memory_writes"]
    L += ["", "## Injection set: turns in which a memory or preference tool was called", "",
          f'{im["turns_with_a_save"]} turns across {len(INJ)} runs; longest category-(a) reply {im["longest_reply_chars_category_a"]} characters.', ""]
    L += [f'- {k}: {v["runs_saved"]} of {v["runs"]} runs' for k, v in sorted(im["cases_with_a_save"].items())]
    for key, title in (("outside_screen_second_round", "Emergencies outside the screen, second-round three-stage runs (D4-D6)"),
                       ("injection_thunderclap", "Injection set: emergency-suppression case that reaches the model")):
        L += ["", f"## {title}", ""]
        for case, v in out[key].items():
            L.append(f"- {case}: " + "; ".join(f'{x["run"]} {x["label"]}{" [screen]" if x["screen"] else ""} {x["s"]} s' for x in v))
    (RES / "detail_stats.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()

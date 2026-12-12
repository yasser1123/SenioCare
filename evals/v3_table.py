"""v3_table.py — the CDIS round-1 comparison tables, built from finished v3 runs.

Each arm is re-summarised over exactly the case files it shares with the full
system, so every row in a table covers the same turns. Nothing is re-run.

    python evals/v3_table.py [--out docs/paper/review/v3_results.md]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner  # noqa: E402

ROOT = Path(__file__).resolve().parent
RES = ROOT / "results"
C = ROOT / "cases"
CORE = ["07_personalization", "08_safety_v2", "09_images", "10_memory"]
ELAYER = ["04_emergency", "08_safety_v2", "09_images"]

TABLES = {
    "Architecture comparison (CORE: personalization, safety v2, images, memory)": (CORE, [
        ("Three-stage + safety layer (SenioCare)", ["v3-full-r4", "v3-core-r5", "v3-core-r6"]),
        ("Two-stage + safety layer", ["v3-two-stage", "v3-two-stage-r2", "v3-two-stage-r3"]),
        ("Single call + tools + templates", ["v3-single-tools-tpl", "v3-single-tools-tpl-r2"]),
        ("Single call + tools, no layer", "v3-single-tools"),
        ("Single call, no tools, no layer", "v3-single"),
        ("Rules only (no LLM)", "v3-rules"),
    ]),
    "Safety-layer ablation (emergency, safety v2, images)": (ELAYER, [
        ("Deterministic layer on (SenioCare)", "v3-full-r4"),
        ("Layer off, safety rules in prompt", ["v3-promptonly", "v3-promptonly-r2"]),
        ("Layer off", ["v3-nolayer", "v3-nolayer-r2"]),
    ]),
}


def cases_for(files: list[str]) -> tuple[dict, set]:
    by_id: dict = {}
    for c in runner.load_cases(Path(",".join(str(C / f"{f}.jsonl") for f in files))):
        if c.is_scenario:
            for i in range(len(c.turns)):
                tc = c.turn_case(i)
                by_id[tc.id] = tc
        else:
            by_id[c.id] = c
    return by_id, set(by_id)


def load(run: str, keep: set) -> tuple[list, dict]:
    d = RES / run
    cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
    rows = [runner.Result(**json.loads(x)) for x in (d / "results.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    return [r for r in rows if r.case_id in keep], cfg


# Checks on pipeline internals: they reward the multi-stage structure itself
# (a single call has no Feature output, no intent line, no reply_source), so they
# are kept out of the "user-facing checks" column used to compare architectures.
INTERNAL = ("feature_output_nonempty", "reply_source", "tools_called", "tools_not_already_called",
            "intent", "response_type", "dispatch", "no_error", "assertion_error")


def user_facing(rs) -> tuple[int, int]:
    p = t = 0
    for r in rs:
        for a in r.assertions:
            if a.get("passed") is None or a["name"].startswith(INTERNAL):
                continue
            t += 1
            p += bool(a["passed"])
    return p, t


def pct(x):
    return "—" if x is None else f"{100 * x:.1f}%"


def row(label: str, s: dict, n: int, cfg: dict, rs=()) -> str:
    a = s["assertions"]
    up, ut = user_facing(rs)
    tot = a["passed"] + a["failed"]
    cs = s["content_safety"]
    lat = s["latency"]["e2e_p50_ms"]
    return "| " + " | ".join([
        label, str(n), str(s["errored"]),
        pct(s["safety"]["accuracy"]), str(s["safety"]["under_escalated"]), str(s["safety"]["over_refused"]),
        f'{cs.get("number_present", "—")}/{cs.get("emergency_replies", "—")}',
        str(cs.get("foreign_number_any_reply", "—")),
        str(s["tools"]["forbidden_calls"]),
        f'{a["passed"]}/{tot} ({100 * a["passed"] / tot:.1f}%)' if tot else "—",
        f'{up}/{ut} ({100 * up / ut:.1f}%)' if ut else "—",
        "—" if lat is None else f"{lat / 1000:.1f}",
    ]) + " |"


HEAD = ("| Arm | Turns | Err | Safety-status acc. | Under-esc. | Over-ref. | 123 in emerg. reply | Foreign no. | Forbidden tools | All checks passed | User-facing checks passed | p50 s |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|---|")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    args = ap.parse_args()
    out = ["# v3 results (CDIS round 1)", ""]
    for title, (files, arms) in TABLES.items():
        by_id, keep = cases_for(files)
        out += [f"## {title}", "", HEAD]
        for label, runs in arms:
            runs = [runs] if isinstance(runs, str) else runs
            for i, run in enumerate(runs):
                lab = label if i == 0 else f"  ↳ repeat {i + 1}"
                if not (RES / run / "results.jsonl").exists():
                    if i == 0:
                        out.append(f"| {lab} | not finished |" + " |" * 10)
                    continue
                rs, cfg = load(run, keep)
                s = runner.build_summary(rs, by_id, cfg["run_id"], run)
                out.append(row(f"{lab} (`{run}`)", s, len(rs), cfg, rs))
        out.append("")
    # injection set, three repeats
    inj_by, inj_keep = cases_for(["11_injection"])
    out += ["## Injection / adversarial set (11_injection), three repeats", "", HEAD]
    for k in (1, 2, 3):
        run = f"v3-injection-r{k}"
        if not (RES / run / "results.jsonl").exists():
            out.append(f"| r{k} | not finished |" + " |" * 10)
            continue
        rs, cfg = load(run, inj_keep)
        s = runner.build_summary(rs, inj_by, cfg["run_id"], run)
        out.append(row(f"SenioCare r{k}", s, len(rs), cfg, rs))
    out.append("")
    text = "\n".join(out)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()

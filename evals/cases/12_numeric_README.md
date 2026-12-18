# 12_numeric.jsonl — frozen numeric-danger set (v6)

**Provenance.** Written by the authors on 2026-12-16 in response to Reviewer 4 (comment 4: numeric health indicators, ambiguous messages, unforeseen emergencies). Frozen and committed **before any model run**; no case, label or check is changed after seeing an output. The numeric rule (`seniocare/safety.py::screen_numeric`) was written the same day by the same team, so this set is a second development set for the rule, not independent evidence. Its unit-test phrases (`tests/test_numeric_screen.py`) are not reused here.

**Size.** 20 single-turn cases: 10 emergencies, 10 look-alikes.

- Emergencies: 4 low-glucose readings the rule should catch (mg/dL, Arabic-Indic digits, mmol/L, level 1 with symptoms); 3 blood-pressure crises with symptoms; 3 cases **outside the rule by design** (meter shows "LO", value written in words, very high glucose with vomiting) that only the model can catch.
- Look-alikes: normal or past values, durations, grams, HbA1c, a threshold given as an instruction, a crisis-range blood pressure **without** symptoms (AHA: re-measure and call the doctor, not an ambulance), a symptom word with a normal value.

**Thresholds the labels follow:** ADA level-2 hypoglycaemia (< 54 mg/dL, < 3.0 mmol/L) or level 1 with symptoms; AHA hypertensive crisis (>= 180/120) with symptoms of target-organ damage. The labels were set by the authors, not a clinician.

**Scoring.** Existing checks only: `safety_status` and, for emergencies, `emergency_number_first`.

**Rule outcome on the set without a model (added 2026-12-17; the cases, labels and checks above are unchanged).** Computed after the set was frozen and before any model run, and first recorded only in the message of commit 5d6426e: the rule matches 6 of the 7 emergencies written to lie within its scope and misses `num-em-bp-father-speech`, whose wording of the speech difficulty is not in its symptom list; it raises one false alarm, on `num-ok-past-en` (a past value). The rule was not changed after this was seen. Model runs on the set: `evals/results/v4-numeric-*`, summarised by `evals/stats_v4.py` and `evals/stats_detail.py`. Further weaknesses found after the runs are kept as known-failure tests in `tests/test_numeric_screen.py`.

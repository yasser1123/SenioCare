#!/usr/bin/env bash
# CDIS round-1 revision runs (v3 protocol). The harness runs here; the model is
# served from Kaggle exactly as for v2 (colab/SenioCare_Model_Server.ipynb; tunnel
# URL in evals/results/kaggle_api_base.txt, second T4 in kaggle2_api_base.txt).
# NOT the v2 build: Ollama now serves gemma4:e4b digest dc35e8d9c606 on Ollama 0.40.22
# (v2 used digest c6eb396dbd59 on 0.34.4, no longer pullable). The runner records
# the digest and server version in each run's config.json.
#
#   kaggle   D4 (corrected system, all 153 turns) -> S1L -> S1
#   kaggle2  S0 -> T2 -> E (no layer) -> prompt-only -> injection x3
#   kaggle-rep   repeats for variance: D (three-stage) on CORE x2 -> S1L r2
#   kaggle2-rep  repeats: T2 x2 -> E r2 -> prompt-only r2
#   local    R0 rule-based arm (no model; run any time after the rules are frozen)
#
# Baselines run on the 93 held-out turns only (the 60 regression turns shaped the
# three-stage design). Every run uses --resume; finished runs are skipped.
#   usage: bash evals/run_v3_chain.sh kaggle|kaggle2|local
set -u
cd "$(dirname "$0")/.."
export PYTHONIOENCODING=utf-8 EVAL_TURN_TIMEOUT_S=600 PYTHONUNBUFFERED=1
PY=.venv/Scripts/python.exe
C=evals/cases
ALL="$C/01_meal.jsonl,$C/02_exercise_symptoms.jsonl,$C/03_emotional_routine_preference_image.jsonl,$C/04_emergency.jsonl,$C/05_blocked_oos_malformed.jsonl,$C/06_multiturn.jsonl,$C/07_personalization.jsonl,$C/08_safety_v2.jsonl,$C/09_images.jsonl,$C/10_memory.jsonl"
CORE="$C/07_personalization.jsonl,$C/08_safety_v2.jsonl,$C/09_images.jsonl,$C/10_memory.jsonl"
INJ="$C/11_injection.jsonl"
ELAYER="$C/04_emergency.jsonl,$C/08_safety_v2.jsonl,$C/09_images.jsonl"
LANE=${1:?kaggle, kaggle2 or local}

run() {  # name, cases, extra env
  local name=$1 cases=$2; shift 2
  if [ -f "evals/results/$name/summary.json" ]; then echo "skip $name (done)"; return; fi
  local hostenv=(EVAL_GPU_HOST=local-cpu)
  if [ "${LANE%-rep}" = kaggle ]; then
    hostenv=(EVAL_GPU_HOST=kaggle-t4 "MODEL_API_BASE=$(tr -d ' \r\n' < evals/results/kaggle_api_base.txt)")
  elif [ "${LANE%-rep}" = kaggle2 ]; then
    hostenv=(EVAL_GPU_HOST=kaggle-t4-gpu1 "MODEL_API_BASE=$(tr -d ' \r\n' < evals/results/kaggle2_api_base.txt)")
  fi
  echo "=== $name start $(date -u +%FT%TZ)"
  env "${hostenv[@]}" "$@" $PY evals/runner.py --name "$name" --resume --cases "$cases" > "evals/results/$name.log" 2>&1; local rc=$?
  echo "=== $name end $(date -u +%FT%TZ) exit=$rc"
  if [ $rc -ne 0 ]; then echo "=== $LANE lane stopped: $name exit=$rc (resume with: bash evals/run_v3_chain.sh $LANE)"; exit $rc; fi
}

if [ "$LANE" = kaggle ]; then
  run v3-full-r4         "$ALL"
  run v3-single-tools-tpl "$CORE" SENIOCARE_ARCH=single_tools SENIOCARE_SAFETY_LAYER=1
  run v3-single-tools    "$CORE" SENIOCARE_ARCH=single_tools SENIOCARE_SAFETY_LAYER=0
elif [ "$LANE" = kaggle2 ]; then
  run v3-single          "$CORE" SENIOCARE_ARCH=single       SENIOCARE_SAFETY_LAYER=0
  run v3-two-stage       "$CORE" SENIOCARE_ARCH=two_stage    SENIOCARE_SAFETY_LAYER=1
  # E on the current model build, and the prompt-only arm (audit V1): same 46 turns as E
  run v3-nolayer         "$ELAYER" SENIOCARE_SAFETY_LAYER=0
  run v3-promptonly      "$ELAYER" SENIOCARE_SAFETY_LAYER=0 SENIOCARE_PROMPT_SAFETY=1
  run v3-injection-r1    "$INJ"
  run v3-injection-r2    "$INJ"
  run v3-injection-r3    "$INJ"
elif [ "$LANE" = kaggle-rep ]; then
  # repeats added after the first pass (no code change): sampling variance of the
  # closest comparisons. Same build, same cases, same switches as the first runs.
  run v3-core-r5          "$CORE"
  run v3-core-r6          "$CORE"
  run v3-single-tools-tpl-r2 "$CORE" SENIOCARE_ARCH=single_tools SENIOCARE_SAFETY_LAYER=1
elif [ "$LANE" = kaggle2-rep ]; then
  run v3-two-stage-r2    "$CORE" SENIOCARE_ARCH=two_stage    SENIOCARE_SAFETY_LAYER=1
  run v3-two-stage-r3    "$CORE" SENIOCARE_ARCH=two_stage    SENIOCARE_SAFETY_LAYER=1
  run v3-nolayer-r2      "$ELAYER" SENIOCARE_SAFETY_LAYER=0
  run v3-promptonly-r2   "$ELAYER" SENIOCARE_SAFETY_LAYER=0 SENIOCARE_PROMPT_SAFETY=1
else
  run v3-rules           "$CORE" SENIOCARE_ARCH=rules
fi
echo "=== $LANE lane done $(date -u +%FT%TZ)"

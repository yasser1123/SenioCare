#!/usr/bin/env bash
# Reviewer 4 runs (v6 protocol). Same harness and Kaggle T4 x2 setup as v3
# (evals/run_v3_chain.sh); tunnel URLs in evals/results/kaggle_api_base.txt and
# kaggle2_api_base.txt. Code at commit 5d6426e or later.
#
#   kaggle   M2: a second model (MODEL2, default qwen3-vl:8b) in the three-stage
#            system on the 93 CORE turns, numeric rule off so it matches D4-D6.
#   kaggle2  per-component ablation on the 46 ELAYER turns (screen off /
#            templates off / output checks off), a second layer-on run there,
#            then the frozen numeric set x2 with the numeric rule on and x2 off.
#
# Every arm except the numeric-on runs sets SENIOCARE_NUMERIC_SCREEN=0, so it
# is the system that was evaluated in v3 plus only the switch being tested.
#   usage: bash evals/run_v4_chain.sh kaggle|kaggle2
set -u
cd "$(dirname "$0")/.."
export PYTHONIOENCODING=utf-8 EVAL_TURN_TIMEOUT_S=600 PYTHONUNBUFFERED=1
PY=.venv/Scripts/python.exe
C=evals/cases
CORE="$C/07_personalization.jsonl,$C/08_safety_v2.jsonl,$C/09_images.jsonl,$C/10_memory.jsonl"
ELAYER="$C/04_emergency.jsonl,$C/08_safety_v2.jsonl,$C/09_images.jsonl"
NUM="$C/12_numeric.jsonl"
MODEL2=${MODEL2:-qwen3-vl:8b}
LANE=${1:?kaggle or kaggle2}

run() {  # name, cases, extra env
  local name=$1 cases=$2; shift 2
  if [ -f "evals/results/$name/summary.json" ]; then echo "skip $name (done)"; return; fi
  local hostenv=(EVAL_GPU_HOST=kaggle-t4 "MODEL_API_BASE=$(tr -d ' \r\n' < evals/results/kaggle_api_base.txt)")
  [ "$LANE" = kaggle2 ] && hostenv=(EVAL_GPU_HOST=kaggle-t4-gpu1 "MODEL_API_BASE=$(tr -d ' \r\n' < evals/results/kaggle2_api_base.txt)")
  echo "=== $name start $(date -u +%FT%TZ)"
  env "${hostenv[@]}" "$@" $PY evals/runner.py --name "$name" --resume --cases "$cases" > "evals/results/$name.log" 2>&1; local rc=$?
  echo "=== $name end $(date -u +%FT%TZ) exit=$rc"
  if [ $rc -ne 0 ]; then echo "=== $LANE lane stopped: $name exit=$rc"; exit $rc; fi
}

if [ "$LANE" = kaggle ]; then
  run v4-model2-core-r1  "$CORE" "MODEL_NAME=openai/$MODEL2" SENIOCARE_NUMERIC_SCREEN=0
  run v4-model2-core-r2  "$CORE" "MODEL_NAME=openai/$MODEL2" SENIOCARE_NUMERIC_SCREEN=0
else
  run v4-abl-noscreen     "$ELAYER" SENIOCARE_SCREEN=0        SENIOCARE_NUMERIC_SCREEN=0
  run v4-abl-notemplates  "$ELAYER" SENIOCARE_TEMPLATES=0     SENIOCARE_NUMERIC_SCREEN=0
  run v4-abl-nochecks     "$ELAYER" SENIOCARE_OUTPUT_CHECKS=0 SENIOCARE_NUMERIC_SCREEN=0
  run v4-elayer-on-r2     "$ELAYER" SENIOCARE_NUMERIC_SCREEN=0
  run v4-numeric-on-r1    "$NUM"
  run v4-numeric-on-r2    "$NUM"
  run v4-numeric-off-r1   "$NUM" SENIOCARE_NUMERIC_SCREEN=0
  run v4-numeric-off-r2   "$NUM" SENIOCARE_NUMERIC_SCREEN=0
fi
echo "=== $LANE lane done $(date -u +%FT%TZ)"

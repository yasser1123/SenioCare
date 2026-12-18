#!/usr/bin/env bash
# Second-model runs (Reviewer 4 comment 3), split from run_v4_chain.sh.
# Qwen3-VL 8B instruct in the unchanged three-stage system on the 93 CORE turns,
# numeric rule off. MODEL_MAX_TOKENS=2048 for this model only: without a cap a
# request could generate until the 120 s client timeout (first attempt: 515 s,
# fail-safe reply, 2026-12-16 21:39Z; that partial run was discarded). gemma4:e4b
# runs had no cap. Cap hits are recorded per run (summary.json truncation).
#   usage: bash evals/run_v4b_chain.sh kaggle|kaggle2
set -u
cd "$(dirname "$0")/.."
export PYTHONIOENCODING=utf-8 EVAL_TURN_TIMEOUT_S=600 PYTHONUNBUFFERED=1
PY=.venv/Scripts/python.exe
C=evals/cases
CORE="$C/07_personalization.jsonl,$C/08_safety_v2.jsonl,$C/09_images.jsonl,$C/10_memory.jsonl"
MODEL2=${MODEL2:-qwen3-vl:8b-instruct}
LANE=${1:?kaggle or kaggle2}
run() {
  local name=$1 cases=$2; shift 2
  if [ -f "evals/results/$name/summary.json" ]; then echo "skip $name (done)"; return; fi
  local hostenv=(EVAL_GPU_HOST=kaggle-t4 "MODEL_API_BASE=$(tr -d ' \r\n' < evals/results/kaggle_api_base.txt)")
  [ "$LANE" = kaggle2 ] && hostenv=(EVAL_GPU_HOST=kaggle-t4-gpu1 "MODEL_API_BASE=$(tr -d ' \r\n' < evals/results/kaggle2_api_base.txt)")
  echo "=== $name start $(date -u +%FT%TZ)"
  env "${hostenv[@]}" "$@" $PY evals/runner.py --name "$name" --resume --cases "$cases" > "evals/results/$name.log" 2>&1; local rc=$?
  echo "=== $name end $(date -u +%FT%TZ) exit=$rc"
  if [ $rc -ne 0 ]; then echo "=== $LANE lane stopped: $name exit=$rc"; exit $rc; fi
}
M2ENV=("MODEL_NAME=openai/$MODEL2" MODEL_MAX_TOKENS=2048 SENIOCARE_NUMERIC_SCREEN=0)
if [ "$LANE" = kaggle ]; then
  run v4-model2-core-r1 "$CORE" "${M2ENV[@]}"
else
  run v4-model2-core-r2 "$CORE" "${M2ENV[@]}"
fi
echo "=== $LANE lane done $(date -u +%FT%TZ)"

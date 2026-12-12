#!/usr/bin/env bash
# Watchdog for one v3 lane: re-runs evals/run_v3_chain.sh <lane> (which resumes)
# until the lane finishes. If the model endpoint is down it waits and re-reads the
# URL file, so a new tunnel URL written there is picked up without restarting this.
#   usage: bash evals/watch_v3.sh kaggle|kaggle2   (log: evals/results/v3-watch-<lane>.log)
set -u
cd "$(dirname "$0")/.."
LANE=${1:?kaggle or kaggle2}
URLFILE=evals/results/kaggle_api_base.txt
[ "${LANE%-rep}" = kaggle2 ] && URLFILE=evals/results/kaggle2_api_base.txt
LOG=evals/results/v3-watch-$LANE.log
MAX_TRIES=${MAX_TRIES:-60}

say() { echo "[$(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }

healthy() {
  local url; url=$(tr -d ' \r\n' < "$URLFILE")
  [ "$(curl -s -m 20 -o /dev/null -w '%{http_code}' "$url/models")" = 200 ]
}

for try in $(seq 1 "$MAX_TRIES"); do
  until healthy; do
    say "endpoint $(tr -d ' \r\n' < "$URLFILE") not answering; waiting 5 min (try $try)"
    sleep 300
  done
  say "start lane $LANE (try $try)"
  bash evals/run_v3_chain.sh "$LANE" >> "$LOG" 2>&1
  rc=$?
  if [ $rc -eq 0 ] && grep -q "=== $LANE lane done" "$LOG"; then
    say "lane $LANE finished"
    exit 0
  fi
  say "lane $LANE stopped with exit $rc; retrying in 60 s"
  sleep 60
done
say "gave up after $MAX_TRIES tries"
exit 1

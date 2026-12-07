#!/usr/bin/env bash
# Re-process a range of service days with the current code, oldest first, in the background-friendly
# way: low priority, one day at a time, taking turns with the nightly run (shared lock).
#   bash scripts/reprocess.sh 2026-11-19 2026-12-06
set -euo pipefail
cd "$(dirname "$0")/.."
start="$1"; end="$2"
d="$start"
while [[ "$d" < "$end" || "$d" == "$end" ]]; do
  echo "=== $d ($(date -u +%H:%M) UTC) ==="
  flock /tmp/yyc-process.lock env PYTHONUNBUFFERED=1 nice -n 10 .venv/bin/python scripts/run_day.py --date "$d" \
    || echo "FAILED $d"
  d=$(date -I -d "$d + 1 day")
done
echo "reprocess done $(date -u +%Y-%m-%dT%H:%MZ)"

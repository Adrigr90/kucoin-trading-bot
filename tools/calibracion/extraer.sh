#!/usr/bin/env bash
# F4-E4 (02 §6.11.3): the read-only extraction of the recorder for the risk calibration, on
# the server, as root, after the cut C = 2026-12-20 00:00 UTC (from 00:35 UTC):
#
#   sudo bash /opt/kbot/tools/calibracion/extraer.sh /var/tmp/kbot-calibracion
#
# For each UTC day of the window [2026-11-19 22:10, 2026-12-20 00:00) and each query of
# sql/por_dia/*.sql, a gzip CSV in OUT/<query>/<day>.csv.gz; then each query of
# sql/una_vez/*.sql once, in OUT/<query>.csv.gz. Every query carries the window as constants
# (§6.11.2) and runs as postgres in a READ ONLY transaction with a statement_timeout and the
# UTC time zone. Nothing is written to the database. It waits outside minutes :40 to :55 and
# 00:20 to 00:35, as the extraction of E5. Each file is written to a .tmp and published with mv
# only when its query and its compression ended well: an interruption leaves a .tmp, never a
# file that looks whole. At the end, huellas.txt has the SHA-256 of every published file.
set -euo pipefail

FIRST_DAY=2026-11-19
LAST_DAY=2026-12-19
NOT_BEFORE=2026-12-20T00:35:00Z
BASE=(-d kbot)
SQL_DIR="" # that of this folder; extraer_kraken.sh gives another

quiet_time() { # wait while the copies, the upload or the daily archive may run
  while true; do
    local minute hour
    minute=$((10#$(date -u +%M)))
    hour=$((10#$(date -u +%H)))
    if ((minute >= 40 && minute <= 55)) || ((hour == 0 && minute >= 20 && minute <= 35)); then
      sleep 30
    else
      return 0
    fi
  done
}

run_query() { # sql out [day]: one query to out, published only whole
  local sql="$1" out="$2" day="${3:-}"
  rm -f "$out.tmp"
  (cd /tmp && sudo -u postgres env \
    PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=1800s -c work_mem=64MB -c timezone=UTC" \
    psql -X -q -v ON_ERROR_STOP=1 -v dia="$day" "${BASE[@]}" -f "$sql") | gzip -c >"$out.tmp"
  mv "$out.tmp" "$out"
}

main() {
  if [[ $EUID -ne 0 ]]; then
    echo "run as root (sudo)" >&2
    exit 1
  fi
  local out="${1:?output directory}"
  if (($(date -u +%s) < $(date -u -d "$NOT_BEFORE" +%s))); then
    echo "the window ends at C: run it from $NOT_BEFORE" >&2
    exit 1
  fi
  local here day sql name started
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  local queries="${SQL_DIR:-$here/sql}"
  install -d -m 0755 "$out"

  day="$FIRST_DAY"
  while [[ ! "$day" > "$LAST_DAY" ]]; do
    for sql in "$queries"/por_dia/*.sql; do
      name="$(basename "$sql" .sql)"
      install -d -m 0755 "$out/$name"
      quiet_time
      started=$(date +%s.%N)
      run_query "$sql" "$out/$name/$day.csv.gz" "$day"
      printf '%s,%s,%s,%s\n' "$day" "$name" "$(date +%s.%N)" "$started" >>"$out/tiempos.csv"
    done
    day=$(date -u -d "$day + 1 day" +%F)
  done
  for sql in "$queries"/una_vez/*.sql; do
    name="$(basename "$sql" .sql)"
    quiet_time
    started=$(date +%s.%N)
    run_query "$sql" "$out/$name.csv.gz"
    printf '%s,%s,%s,%s\n' "-" "$name" "$(date +%s.%N)" "$started" >>"$out/tiempos.csv"
  done

  (cd "$out" && find . -name '*.csv.gz' -print0 | sort -z | xargs -0 sha256sum) >"$out/huellas.txt.tmp"
  mv "$out/huellas.txt.tmp" "$out/huellas.txt"
  du -sb "$out"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi

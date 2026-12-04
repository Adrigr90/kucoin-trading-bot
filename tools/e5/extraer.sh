#!/usr/bin/env bash
# E5 (02 §13.2, point 2): the read-only extraction, on the server, as root. For each UTC day
# from FROM to TO (both included) and each query of tools/e5/*.sql, a CSV in OUT/<query>/:
#
#   sudo bash /opt/kbot/tools/e5/extraer.sh 2026-11-18 2026-12-06 /var/tmp/kbot-e5
#
# Each query runs as postgres in a READ ONLY transaction with a statement_timeout, and gives
# aggregates (the pairs of volumen_pares are the one per-minute extraction). Nothing is written
# to the database. It waits outside minutes :40 to :55 and 00:20 to 00:35, and also takes the
# recorder's journal (connections, cuts, pongs and REST errors) for the same days.
#
# Every file is written to a .tmp and published with mv only once what wrote it ended well:
# an interruption or a failure leaves a .tmp, never a file that looks whole (E5-11).
set -euo pipefail

EVENTS='"event": "(ws_connected|ws_disconnected|ws_slow_pong|rest_error|task_ended|stop_recorded|recorder_started)"'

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

copy_journal() { # from to out: the recorder's events of the window, published only whole
  local from="$1" to="$2" out="$3" status=0
  rm -f "$out/diario_grabador.jsonl.tmp" "$out/diario_completo.tmp"
  # A failure of journalctl, even after it wrote some lines, publishes nothing.
  journalctl -u svc-ingest -o cat --no-pager \
    --since "$from 00:00:00 UTC" --until "$to 23:59:59 UTC" >"$out/diario_completo.tmp" || {
    echo "journalctl failed: the journal is not published" >&2
    return 1
  }
  # grep gives 1 when nothing matches, a valid answer; 2 or more is a failure.
  grep -E "$EVENTS" "$out/diario_completo.tmp" >"$out/diario_grabador.jsonl.tmp" || status=$?
  rm -f "$out/diario_completo.tmp"
  if ((status > 1)); then
    echo "the filter of the journal failed ($status): the journal is not published" >&2
    return 1
  fi
  mv "$out/diario_grabador.jsonl.tmp" "$out/diario_grabador.jsonl"
}

main() {
  if [[ $EUID -ne 0 ]]; then
    echo "run as root (sudo)" >&2
    exit 1
  fi
  local from="${1:?first UTC day, YYYY-MM-DD}"
  local to="${2:?last UTC day, YYYY-MM-DD}"
  local out="${3:?output directory}"
  local here day sql name started
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  install -d -m 0755 "$out"

  day="$from"
  while [[ ! "$day" > "$to" ]]; do
    for sql in "$here"/*.sql; do
      name="$(basename "$sql" .sql)"
      install -d -m 0755 "$out/$name"
      quiet_time
      started=$(date +%s.%N)
      (cd /tmp && sudo -u postgres env \
        PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=600s -c work_mem=64MB" \
        psql -X -q -v ON_ERROR_STOP=1 -v dia="$day" -d kbot -f "$sql") >"$out/$name/$day.csv.tmp"
      mv "$out/$name/$day.csv.tmp" "$out/$name/$day.csv"
      printf '%s,%s,%s,%s\n' "$day" "$name" "$(date +%s.%N)" "$started" >>"$out/tiempos.csv"
    done
    day=$(date -u -d "$day + 1 day" +%F)
  done

  copy_journal "$from" "$to" "$out"
  # The consumption of E4d and Oracle's readings, for the memory of B30.
  install -d -m 0755 "$out/consumo" "$out/metricas"
  cp /var/log/kbot/consumo-*.csv "$out/consumo/" 2>/dev/null || true
  cp /var/lib/kbot-metricas/*.json "$out/metricas/" 2>/dev/null || true
  du -sb /srv/kbot/postgresql /srv/kbot/archive /srv/kbot/backups /srv/kbot/restore >"$out/espacio.txt"
  df -B1 /srv/kbot / >>"$out/espacio.txt"
  du -sb "$out"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi

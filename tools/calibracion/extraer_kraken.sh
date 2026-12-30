#!/usr/bin/env bash
# F5-K2c (02 §7.12.6): the extraction of extraer.sh from Kraken's recorder, on the server, as
# root, once the window has ended (from 00:35 UTC of the day after its last one):
#
#   sudo bash /opt/kbot-kraken/tools/calibracion/extraer_kraken.sh 2027-01-08 k1 /var/tmp/kbot-k1
#
# The first argument is G, the first UTC midnight after the installation; the second says how
# long the window is: 14 days for k1 and 30 for k2, and there is no third one. The queries are
# those of sql/ with that window in the place of KuCoin's, and Kraken's name for the opening of
# a contract; they stay in OUT/sql. One more, sql_kraken/, brings the fees that the recorder
# captured. Nothing is written to the database.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=tools/calibracion/extraer.sh
source "$here/extraer.sh"

window() { # G version: sets the days of the window and its cut
  [[ "$1" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || {
    echo "G is a date, AAAA-MM-DD: $1" >&2
    return 1
  }
  local days
  case "$2" in
    k1) days=14 ;;
    k2) days=30 ;;
    *)
      echo "the versions of Kraken are k1 and k2: $2" >&2
      return 1
      ;;
  esac
  FIRST_DAY="$(date -u -d "$1" +%F)"
  LAST_DAY="$(date -u -d "$1 + $((days - 1)) days" +%F)"
  CUT="$(date -u -d "$1 + $days days" +%F)"
  NOT_BEFORE="${CUT}T00:35:00Z"
}

queries() { # out: the queries of this window
  local kind sql name
  for kind in por_dia una_vez; do
    install -d -m 0755 "$1/$kind"
    for sql in "$here/sql/$kind"/*.sql "$here/sql_kraken/$kind"/*.sql; do
      [[ -e "$sql" ]] || continue
      name="$(basename "$sql")"
      sed -e "s/2026-11-19 22:10/$FIRST_DAY 00:00/g" -e "s/2026-12-20 00:00/$CUT 00:00/g" \
        -e "s/'firstOpenDate'/'openingDate'/" "$sql" >"$1/$kind/$name"
      chmod 0644 "$1/$kind/$name"
    done
  done
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  window "${1:?G, AAAA-MM-DD}" "${2:?k1 or k2}"
  out="${3:?output directory}"
  BASE=(-p 5434 -d kbot_kraken)
  SQL_DIR="$out/sql"
  install -d -m 0755 "$out"
  queries "$SQL_DIR"
  main "$out"
fi

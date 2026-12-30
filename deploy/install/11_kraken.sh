#!/usr/bin/env bash
# kbot, stage F5-K1 (02 §7.11.6): the recorder of Kraken's public data, beside KuCoin's and apart
# from it: its own clone, its own cluster of PostgreSQL, its own directories and its own units.
# Nothing of KuCoin's is updated, restarted or written (KI6). Run as root, from a copy of this
# file, because the clone does not exist the first time:
#
#   sudo systemd-run --unit=kbot-instala-kraken --collect bash /root/11_kraken.sh <tag>
#   journalctl -fu kbot-instala-kraken
#
# It takes some three hours: one is of measuring the books, and the upload has its window of each
# hour (§7.11.5). It can be repeated whole after an interruption at any point, and it deletes
# nothing. To go back: stop and disable the units -kraken and postgresql@18-kraken. The data and
# the directories stay.
set -euo pipefail
shopt -s inherit_errexit

if [[ $EUID -ne 0 ]]; then
  echo "run as root" >&2
  exit 1
fi
tag="${1:?tag approved by the owner, for example v0.3.0-kraken}"
kucoin=/opt/kbot
repo=/opt/kbot-kraken
python="$repo/.venv/bin/python"
data=/srv/kbot
own="$data/kraken"
notes="$own/instalacion"
version=18
cluster=kraken
port=5434
pgdata="$own/postgresql/$version/$cluster"
conf="/etc/postgresql/$version/$cluster"
uv_version="0.13.7"
books_seconds=3600
recorder=svc-ingest-kraken.service
timers=(kbot-archive-daily-kraken.timer kbot-backup-kraken.timer kbot-upload-kraken.timer
  kbot-estadisticas-kraken.timer kbot-backup-globals-kraken.timer kbot-vigila-kraken.timer)

step() { printf '\n== %s\n' "$*"; }
stop() {
  echo "$*" >&2
  exit 1
}
# As the user of the clones: git refuses a clone of somebody else, and root needs none of this.
as_ubuntu() { sudo -u ubuntu -H "$@"; }
# As postgres, in Kraken's cluster: every tool of the new tree checks whose it is (KI1).
as_postgres() { sudo -u postgres env KBOT_INSTANCIA=kraken "$@"; }
# KuCoin's base is only read, with psql: the tools of the new tree refuse it.
read_kucoin() {
  sudo -u postgres env PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=60s' \
    psql -X -At -v ON_ERROR_STOP=1 -h /var/run/postgresql -p 5432 -d kbot "$@"
}
read_kraken() {
  sudo -u postgres env PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=60s' \
    psql -X -At -v ON_ERROR_STOP=1 -h /var/run/postgresql -p "$port" -d kbot_kraken "$@"
}
kucoin_is() {
  as_ubuntu git -C "$kucoin" rev-parse HEAD
  systemctl show svc-ingest.service -p InvocationID --value
  read_kucoin -c 'SELECT pg_postmaster_start_time()'
}
kucoin_catalog() {
  (cd "$kucoin" && sudo -u postgres "$kucoin/.venv/bin/python" -m kbot.ops.pgcheck --repo "$kucoin")
}

the_server() {
  step "1. the server is as it has to be"
  cd /
  mountpoint -q "$data" || stop "$data is not mounted"
  free="$(df --output=avail -B1 "$data" | tail -n 1)"
  ((free >= 20 * 10 ** 9)) || stop "only $free bytes free in $data"
  systemctl reset-failed '*-kraken*' 2>/dev/null || true # those of an earlier try of this script
  failed="$(systemctl --failed --no-legend --plain)"
  [[ -z "$failed" ]] || stop "there are failed units: $failed"
  systemctl is-active --quiet svc-ingest.service || stop "svc-ingest is not active"
  since="$(date -u +'%Y-%m-%d %H:%M:%S+00')"
  before="$(kucoin_is)"
  echo "$since"
  echo "$before"
  kucoin_catalog
}

the_copy_before() {
  step "2. a copy of KuCoin's base and of its global objects, before anything"
  systemctl start kbot-backup-previa.service kbot-backup-globals.service
}

the_clone() {
  step "3. the clone at $tag"
  install -d -o ubuntu -g ubuntu -m 0755 "$repo"
  as_ubuntu git init --quiet "$repo"
  if ! as_ubuntu git -C "$repo" remote get-url origin >/dev/null 2>&1; then
    as_ubuntu git -C "$repo" remote add origin "$(as_ubuntu git -C "$kucoin" remote get-url origin)"
  fi
  as_ubuntu git -C "$repo" fetch --quiet --tags origin
  as_ubuntu git -C "$repo" -c advice.detachedHead=false checkout --quiet "refs/tags/$tag"
  [[ -z "$(as_ubuntu git -C "$repo" status --short)" ]] || stop "the clone has local changes"
  cmp "$0" "$repo/deploy/install/11_kraken.sh" || stop "this script is not that of $tag"
  cd "$repo"
  # The uv that 02_codigo.sh verified, and copies of the packages: none is a link to KuCoin's.
  [[ "$(uv --version)" == "uv $uv_version"* ]] || stop "uv is not $uv_version: $(uv --version)"
  as_ubuntu env UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT="$repo/.venv" \
    uv sync --frozen --no-dev --directory "$repo"
  chmod -R o-w "$repo"
  for user in kbot_ingest kbot_archive kbot_backup kbot_upload postgres; do
    sudo -u "$user" env KBOT_INSTANCIA=kraken "$python" -c \
      "import kbot.kraken, kbot.archive, kbot.backup, kbot.upload, kbot.ops"
  done
}

the_cluster() {
  step "4. the cluster $version/$cluster, with its data in $pgdata"
  install -d -o root -g root -m 0755 "$own" "$notes"
  install -d -o postgres -g postgres -m 0700 "$own/postgresql"
  if ! pg_lsclusters --no-header | awk '{print $1"/"$2}' | grep -qx "$version/$cluster"; then
    pg_createcluster "$version" "$cluster" --port "$port" --datadir "$pgdata" \
      --locale C.UTF-8 --encoding UTF8
    systemctl daemon-reload
  fi
  actual="$(pg_lsclusters --no-header | awk -v c="$version/$cluster" '$1"/"$2==c {print $3, $6}')"
  [[ "$actual" == "$port $pgdata" ]] || stop "the cluster $version/$cluster is in $actual"
  changed=0
  for pair in "pg_hba.conf pg_hba.conf 0640" "kbot-kraken.conf conf.d/kbot.conf 0644"; do
    read -r from to mode <<<"$pair"
    if ! cmp -s "$repo/deploy/etc/postgresql/$from" "$conf/$to"; then
      install -o postgres -g postgres -m "$mode" "$repo/deploy/etc/postgresql/$from" "$conf/$to"
      changed=1
    fi
  done
  systemctl enable "postgresql@$version-$cluster" >/dev/null
  if [[ $changed -eq 1 ]]; then
    systemctl restart "postgresql@$version-$cluster"
  else
    systemctl start "postgresql@$version-$cluster"
  fi
  pg_lsclusters
  as_postgres "$python" -m kbot.ops.bootstrap "$repo/sql/roles.sql"
  as_postgres "$repo/.venv/bin/alembic" -c "$repo/alembic.ini" upgrade head
  as_postgres "$python" -m kbot.ops.pgcheck --repo "$repo"
}

the_directories() {
  step "5. the directories, with the owners and the modes of KuCoin's"
  for directory in archive backups backups/globales subidas ensayo restore restore/aislado \
    restore/entrada restore/pedidos restore/resultados sftp sftp/restauracion \
    sftp/restauracion/subidas sftp/restauracion/tomados sftp/restauracion/resultados; do
    read -r owner group mode <<<"$(stat -c '%U %G %a' "$data/$directory")"
    install -d -o "$owner" -g "$group" -m "$mode" "$own/$directory"
  done
  if [[ ! -e "$own/subidas/peticiones.json" ]]; then
    printf '%s\n' '{"dias": {}, "formato": "kbot-peticiones-1"}' >"$own/subidas/peticiones.json"
    chown kbot_upload:kbot_backup "$own/subidas/peticiones.json"
    chmod 0640 "$own/subidas/peticiones.json"
  fi
  sync -f "$own"
}

the_units() {
  step "6. the units and the partitions"
  install -o root -g root -m 0644 "$repo/deploy/etc/tmpfiles.d/kbot-kraken.conf" \
    /etc/tmpfiles.d/kbot-kraken.conf
  systemd-tmpfiles --create /etc/tmpfiles.d/kbot-kraken.conf
  units=()
  for unit in "$repo"/deploy/systemd/*-kraken*; do
    install -o root -g root -m 0644 "$unit" "/etc/systemd/system/$(basename "$unit")"
    units+=("/etc/systemd/system/$(basename "$unit")")
  done
  systemctl daemon-reload
  systemd-analyze verify --man=no --generators=no "${units[@]}"
  systemctl start kbot-archive-prepare-kraken.service
}

the_books() {
  step "7. the levels of the book that the checksum does not cover (SK1)"
  # What it finds does not stop the installation: F5-K2 reads it, and with a difference it cannot
  # use the levels 11 to 50. A contract without a measure is not one without differences.
  books="$notes/libros-$tag.txt"
  if [[ ! -e "$books" ]]; then
    said=0
    # shellcheck disable=SC2024 # the file is root's, on purpose: only the check runs as another
    sudo -u kbot_ingest "$python" -m tools.comprueba_libros --segundos "$books_seconds" \
      >"$books.tmp" || said=$?
    [[ -s "$books.tmp" ]] || stop "the check of the books said nothing (it ended with $said)"
    case $said in
      0) echo "resultado: iguales" >>"$books.tmp" ;;
      1) echo "resultado: HAY DIFERENCIAS" >>"$books.tmp" ;;
      2) echo "resultado: SIN MEDIDA de algún contrato" >>"$books.tmp" ;;
      *) stop "the check of the books ended with $said" ;;
    esac
    mv "$books.tmp" "$books"
  fi
  cat "$books"
}

the_recorder() {
  step "8. the recorder: ten minutes in a row with the 20 contracts, after a quarter of an hour"
  now_at="$(as_ubuntu git -C "$repo" rev-parse HEAD)"
  if [[ "$(cat "$notes/grabador" 2>/dev/null || true)" != "$now_at" ]]; then
    systemctl restart "$recorder"
    echo "$now_at" >"$notes/grabador"
  fi
  systemctl enable --now "$recorder"
  started="$(systemctl show "$recorder" -p ActiveEnterTimestamp --value)"
  started_at="$(date -d "$started" +%s)"
  invocation="$(systemctl show "$recorder" -p InvocationID --value)"
  good=""
  while [[ -z "$good" ]]; do
    passed=$(($(date +%s) - started_at))
    if ((passed < 15 * 60)); then
      sleep $((15 * 60 - passed))
      continue
    fi
    [[ "$(systemctl show "$recorder" -p InvocationID --value)" == "$invocation" ]] ||
      stop "the recorder of Kraken has started again by itself"
    minutes="$(read_kraken -v desde="$(date -u -d "@$started_at" +'%Y-%m-%d %H:%M:%S+00')" \
      -f "$repo/deploy/install/kraken_minutos.sql")"
    # The last minute that closes ten good ones, without a message that could not be used in them.
    good="$(awk -F'|' '$4 == "t" {last = $1} END {print last}' <<<"$minutes")"
    if [[ -n "$good" ]]; then
      ends="$(date -d "$good" +%s)"
      unusable="$(journalctl -u "$recorder" -o cat --no-pager --since "@$((ends - 540))" \
        --until "@$((ends + 60))" | grep -c '"message_unusable"' || true)"
      [[ "$unusable" == "0" ]] || good=""
    fi
    if [[ -z "$good" ]]; then
      ((passed < 60 * 60)) || {
        tail -n 30 <<<"$minutes"
        stop "in an hour there have not been ten minutes in a row complete"
      }
      sleep 60
    fi
  done
  echo "ten minutes complete until $good"
  seconds=$(($(date +%s) - started_at))
  cpu="$(systemctl show "$recorder" -p CPUUsageNSec --value)"
  peak="$(systemctl show "$recorder" -p MemoryPeak --value)"
  echo "the recorder: $((cpu / seconds / 10 ** 7)) % of a core in $seconds s"
  echo "its memory: $((peak / 2 ** 20)) MB at most"
}

the_copy_and_its_restore() {
  step "9. a copy in the bucket, read again, and a rehearsal of its restore"
  systemctl start kbot-backup-globals-kraken.service
  # Before the minute 30 there is time for the listing, the copy and its upload. If the upload is
  # deferred all the same, it ends without an error and says so in its state: the next hour.
  for try in 1 2 3; do
    minute="$(date -u +%-M)"
    if ((minute < 1 || minute >= 30)); then
      sleep $((((61 - minute) % 60) * 60))
    fi
    copied=0
    systemctl start kbot-upload-kraken.service
    systemctl start kbot-backup-kraken.service
    # The upload takes one hot copy in every six hours: this one is asked for by its name.
    newest="$(find "$own/backups" -maxdepth 1 -name 'caliente-*' -printf '%f\n' | sort | tail -n 1)"
    [[ -n "$newest" ]] || stop "there is no hot copy of Kraken"
    install -o kbot_upload -g kbot_upload -m 0640 /dev/stdin "$own/subidas/pedida" <<<"$newest"
    systemctl start kbot-upload-kraken.service
    "$python" - "$own/subidas/estado.json" "$newest" <<'PY' || copied=$?
import json
import sys
from pathlib import Path

state = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if state.get("aplazada"):
    print("deferred:", state["aplazada"])
    sys.exit(3)
newest = sys.argv[2]
if state["errores"] or not state["listado"]["ok"]:
    sys.exit(f"the upload did not end well: {state['errores']}")
if newest not in state["verificadas"] or not state["ultima_subida_completa"]:
    sys.exit(f"{newest} is not verified in the bucket: {sorted(state['verificadas'])}")
print("verified in the bucket:", ", ".join(sorted(state["verificadas"])))
print("bytes in the bucket:", state["ocupado"], "- requests in 32 days:", state["peticiones"])
PY
    [[ $copied -ne 3 ]] && break
    echo "try $try: deferred until the next hour"
    minute="$(date -u +%-M)"
    sleep $(((61 - minute) * 60))
  done
  [[ $copied -eq 0 ]] || stop "there is no copy of Kraken in the bucket"
  systemctl start kbot-vigila-kraken.service
  rehearsed=0
  at="$(date +%s)"
  systemctl start kbot-ensayo-kraken.service || rehearsed=1
  journalctl --no-pager -o cat -u kbot-ensayo-kraken.service --since "@$at" | tail -n 5
  KBOT_INSTANCIA=kraken "$python" -m kbot.restore comprobar || rehearsed=1
  [[ $rehearsed -eq 0 ]] || stop "the rehearsal did not end parcial: see $own/restore/resultados"
}

the_timers_and_kucoin() {
  step "10. the timers, and KuCoin's as it was"
  systemctl enable --now "${timers[@]}"
  systemctl list-timers --no-pager '*-kraken*'
  kucoin_catalog
  after="$(kucoin_is)"
  if [[ "$after" != "$before" ]]; then
    printf 'KuCoin was\n%s\nand is\n%s\n' "$before" "$after" >&2
    stop "something of KuCoin's has changed or started again"
  fi
  sleep 420 # its candles of the last minutes are not written yet
  lost="$(read_kucoin -v desde="$since" -v hasta=now -f "$repo/deploy/install/kucoin_minutos.sql")"
  day="$(date -u -d "$since 24 hours ago" +'%Y-%m-%d %H:%M:%S+00')"
  usual="$(read_kucoin -v desde="$day" -v hasta="$since" \
    -f "$repo/deploy/install/kucoin_minutos.sql" | grep -c . || true)"
  echo "minutes that KuCoin's recorder lost in the 24 h before: $usual"
  if [[ -n "$lost" ]]; then
    printf 'it has lost since %s (minute|marks|why it says):\n%s\n' "$since" "$lost" >&2
    stop "Kraken is installed and running. Look at those minutes before leaving it so (§7.11.7)"
  fi
  echo "none since $since"
}

# Which steps is a variable only for the CI, that has neither Kraken nor the bucket.
steps=(the_server the_copy_before the_clone the_cluster the_directories the_units the_books
  the_recorder the_copy_and_its_restore the_timers_and_kucoin)
read -r -a chosen <<<"${KBOT_CI_STEPS:-${steps[*]}}"
for name in "${chosen[@]}"; do
  "$name"
done
step "done: Kraken's recorder is installed at $tag"

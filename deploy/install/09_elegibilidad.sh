#!/usr/bin/env bash
# kbot, stage E4c-4b (02 §13.1, point 4, «E4c-4b», point 11): the eligibility, the omission
# by generation, the deletion of the day copies and the retirement. Run as root, after
# 08_operacion.sh, with the code at the approved tag (02_codigo.sh):
#
#   sudo bash /opt/kbot/deploy/install/09_elegibilidad.sh
#
# It is idempotent. It applies the migration 0005 with its roles, takes a copy of the global
# objects with them (E4C4-31), creates the system user kbot_retire, installs the new units,
# seeds the current external copy from the saved state of the verifier, and checks from
# each identity what it can and cannot do. It credits and
# deletes nothing itself: the first daily archive credits the days, and the next hot copy
# leaves them out by their generation.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "run as root (sudo)" >&2
  exit 1
fi
repo=/opt/kbot
python="$repo/.venv/bin/python"
data=/srv/kbot
admin_url="postgresql+psycopg://postgres@/kbot?host=/var/run/postgresql"
# From the clone, which every user here can read, as in 03_postgresql.sh and 04_verificar.sh.
cd "$repo"
units=(kbot-archive-daily.service kbot-archive-elegibilidad.service kbot-retirar.service
  kbot-retirar.timer kbot-upload.service)

step() { printf '\n== %s\n' "$*"; }
as() {
  local user="$1"
  shift
  setpriv --reuid="$user" --regid="$user" --init-groups -- "$@"
}
# kbot_retire with the groups its unit gives it, and only those (E4C4-37).
as_retire() { setpriv --reuid=kbot_retire --regid=kbot_retire --groups=kbot_archive,kbot_sync -- "$@"; }
must_fail() {
  if "$@" 2>/dev/null; then
    echo "allowed, and it must not be: $*" >&2
    exit 1
  fi
}
sql_as() {
  local user="$1"
  shift
  as "$user" psql -X -v ON_ERROR_STOP=1 -At -h /var/run/postgresql -d kbot -c "$@"
}

step "away from the hot copy and its upload (:40 to :55) and from the daily archive"
minute="$(date -u +%-M)"
hour="$(date -u +%-H)"
if ((minute >= 40 && minute <= 55)) || ((hour == 0 && minute >= 20 && minute <= 35)); then
  echo "not between :40 and :55, nor between 00:20 and 00:35 UTC: run it later" >&2
  exit 1
fi

step "the roles and the migration 0005 (resumable, nothing is ever dropped)"
sudo -u postgres "$python" -m kbot.ops.bootstrap "$repo/sql/roles.sql"
sudo -u postgres env KBOT_DB_ADMIN_URL="$admin_url" \
  "$repo/.venv/bin/alembic" -c "$repo/alembic.ini" upgrade head
current="$(sudo -u postgres env KBOT_DB_ADMIN_URL="$admin_url" \
  "$repo/.venv/bin/alembic" -c "$repo/alembic.ini" current 2>/dev/null)"
if [[ "$current" != *"0005"* ]]; then
  echo "the base is not at 0005: $current" >&2
  exit 1
fi
sudo -u postgres "$python" -m kbot.ops.pgcheck --repo "$repo"

step "a copy of the global objects with the new roles (E4C4-31)"
# A hot copy of 0005 restores only with global objects that have kbot_retire and
# kbot_upload; the weekly copy may still be of before. This one is taken after pgcheck has
# seen both roles, so it has them, and the PC chooses the newest.
before="globales-$(date -u +%Y%m%dT%H%M%SZ)"
systemctl start kbot-backup-globals.service
newest="$(find "$data/backups/globales" -mindepth 1 -maxdepth 1 -type d -name 'globales-*' \
  -printf '%f\n' | sort | tail -n 1)"
if [[ -z "$newest" || "$newest" < "$before" ]]; then
  echo "no copy of the global objects after the new roles (newest: ${newest:-none})" >&2
  exit 1
fi
echo "$newest"

step "kbot_retire: a user of its own, by peer, with no group of the services outside its unit"
if ! id kbot_retire >/dev/null 2>&1; then
  useradd --system --shell /usr/sbin/nologin --home-dir /nonexistent --no-create-home kbot_retire
fi
if [[ "$(id -nG kbot_retire)" != "kbot_retire" ]]; then
  echo "kbot_retire belongs to other groups: $(id -nG kbot_retire)" >&2
  exit 1
fi

step "the units"
for unit in "${units[@]}"; do
  install -o root -g root -m 0644 "$repo/deploy/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemd-analyze verify --man=no --generators=no "${units[@]/#//etc/systemd/system/}"
systemctl enable --now kbot-retirar.timer

step "what each identity can and cannot do"
# kbot_upload: the four functions of the deletions, and no table (E4c-4b, point 7).
[[ "$(sql_as kbot_upload "SELECT market.object_has_deletion_intent('cubo', 'x')")" == "f" ]]
must_fail sql_as kbot_upload "SELECT 1 FROM market.day_copy_deletions LIMIT 1"
must_fail sql_as kbot_upload "SELECT 1 FROM market.archive_generations LIMIT 1"
# kbot_archive credits, and never retires (E4C4-19).
must_fail sql_as kbot_archive "SELECT market.retire_day(DATE '2000-01-01', gen_random_uuid())"
# kbot_retire reads the catalog of the archive and never credits.
sql_as kbot_retire "SELECT count(*) FROM market.archive_files" >/dev/null
must_fail sql_as kbot_retire "SELECT market.make_eligible(gen_random_uuid(), 'x', 'y')"
# The results and the Parquet: only with the group of its unit, and read only.
must_fail as kbot_retire ls "$data/restore/resultados"
as_retire ls "$data/restore/resultados" >/dev/null
as_retire ls "$data/archive" >/dev/null
must_fail as_retire touch "$data/archive/x"
must_fail as_retire touch "$data/restore/resultados/x"
# The group kbot_sync gives it only what kbot_sync reads: never the private state of the
# verifier, and nothing to write in what kbot_archive publishes (E4C4-37).
must_fail as_retire ls "$data/externo/privado"
must_fail as_retire touch "$data/externo/publico/x"

step "the current external copy, seeded from the saved state of the verifier"
systemctl start kbot-archive-externo.service
sql_as postgres "SELECT vigente, count(*) FROM (SELECT DISTINCT ON (generation_id) vigente
  FROM market.archive_external_status ORDER BY generation_id, id DESC) s GROUP BY 1"

step "done: the next daily archive credits the days, and kbot-retirar waits for 90 days"
systemctl list-timers kbot-retirar.timer kbot-archive-daily.timer --no-pager

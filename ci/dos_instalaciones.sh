#!/usr/bin/env bash
# CI only: KuCoin's installation, with the tag that the server runs, and Kraken's beside it, on one
# machine with systemd and PostgreSQL 18 (02 §7.11.9). It runs 11_kraken.sh but for what needs
# Kraken or the bucket, a whole cycle of Kraken's while KuCoin's does its own, and the way back. At
# each moment KuCoin's must be what it was, for its own installed checks (KI6).
set -euo pipefail
shopt -s inherit_errexit

installed=v0.2.19-estadisticas # what the server runs
ours=v0.0.0-ci                 # this commit
workspace="$PWD"
data=/srv/kbot
day="$(date -u -d '4 days ago' +%F)" # the newest one that can be sealed, 72 h after its end

say() { printf '\n#### %s\n' "$*"; }
stop() {
  echo "FAIL: $*" >&2
  exit 1
}
must_fail() { # <what it has to say> <command>...
  local said why="$1"
  shift
  if said="$("$@" 2>&1)"; then
    stop "allowed, and it must not be: $*"
  fi
  tail -n 1 <<<"$said"
  [[ "$said" == *"$why"* ]] || stop "refused for another reason, not «$why»: $*"
}
journal() {
  sudo systemctl --failed --no-legend --plain | awk '{print $1}' | while read -r unit; do
    sudo journalctl --no-pager -o cat -n 15 -u "$unit"
  done
}
trap '[[ $? -eq 0 ]] || journal' EXIT # it ends with the code it had
unit_ok() {
  sudo systemctl start "$1" || {
    sudo journalctl --no-pager -o cat -n 25 -u "$1"
    stop "$1"
  }
}
kucoin_psql() { sudo -u postgres psql -X -At -v ON_ERROR_STOP=1 -p 5432 -d kbot "$@"; }
kraken_psql() { sudo -u postgres psql -X -At -v ON_ERROR_STOP=1 -p 5434 -d kbot_kraken "$@"; }

# What must not change of KuCoin's: its code, its cluster and its settings, its roles and its base.
kucoin_is() {
  (
    cd /
    sudo find /opt/kbot -printf '%p %m %U %G %s %T@\n' | sort | sha256sum
    sudo find /etc/postgresql/18/main /etc/systemd/system -name '*kraken*' -prune -o \
      -not -type d -printf '%p %m %U %G %s %T@\n' | grep -v kraken | sort | sha256sum
    kucoin_psql -c 'SELECT pg_postmaster_start_time()'
    systemctl show svc-ingest.service -p InvocationID --value
    # pg_dump writes a random key in the lines \restrict, and each copy of KuCoin's own, like the
    # one before the installation, writes in two tables that it began and that it ended
    sudo -u postgres pg_dumpall -p 5432 --globals-only | grep -v restrict | sha256sum
    sudo -u postgres pg_dump -p 5432 -d kbot --exclude-table-data='market.backup_run*' |
      grep -v restrict | sha256sum
    kucoin_psql -c "SELECT count(*) FROM market.backup_run_ends WHERE state <> 'publicada'"
  )
}
kucoin_checks() {
  (cd /opt/kbot && sudo -u postgres .venv/bin/python -m kbot.ops.pgcheck --repo /opt/kbot)
}
kucoin_as_it_was() {
  kucoin_checks
  [[ "$(kucoin_is)" == "$kucoin_before" ]] || {
    diff <(echo "$kucoin_before") <(kucoin_is) || true
    stop "KuCoin's is not what it was, $1"
  }
  echo "KuCoin's is what it was, $1"
}

say "the machine, as 01_sistema.sh leaves the server"
sudo apt-get update -qq
sudo apt-get install -y -qq age postgresql-common
pg_lsclusters --no-header | while read -r version name _rest; do
  sudo pg_dropcluster --stop "$version" "$name" # those of the image of the runner
done
sudo systemctl reset-failed
sudo truncate -s 40G /var/tmp/kbot.img
sudo mkfs.ext4 -q -L kbot /var/tmp/kbot.img
sudo mkdir -p "$data"
sudo mount -o loop /var/tmp/kbot.img "$data"
getent group kbot >/dev/null || sudo groupadd --system kbot
for user in kbot_ingest kbot_archive kbot_backup kbot_upload kbot_restore kbot_sync kbot_retire; do
  sudo useradd --system --shell /usr/sbin/nologin --home-dir /nonexistent --no-create-home "$user"
done
sudo usermod -a -G kbot kbot_ingest
id ubuntu >/dev/null 2>&1 || sudo useradd --create-home --shell /bin/bash ubuntu
sudo install -o root -g root -m 0755 "$(command -v uv)" /usr/local/bin/uv
# owner, group and mode as the server has them on 27 Dec 2026
while read -r owner group mode directory; do
  sudo install -d -o "$owner" -g "$group" -m "$mode" "$data/$directory"
done <<'DIRECTORIES'
kbot_archive kbot_sync 2750 archive
kbot_backup kbot_upload 2750 backups
postgres kbot_upload 2750 backups/globales
kbot_upload kbot_backup 2750 subidas
kbot_backup kbot_backup 0700 ensayo
root root 0751 restore
kbot_restore kbot_restore 0700 restore/aislado
root kbot_restore 0750 restore/entrada
root root 0700 restore/pedidos
root kbot_archive 2750 restore/resultados
root root 0755 sftp
root root 0755 sftp/restauracion
kbot_sync kbot_sync 0700 sftp/restauracion/subidas
root kbot_restore 0750 sftp/restauracion/tomados
root kbot_sync 2750 sftp/restauracion/resultados
DIRECTORIES

say "KuCoin's, at $installed"
git tag "$ours"
git clone --quiet --bare "$workspace" /tmp/origen.git
sudo mv /tmp/origen.git /srv/origen.git
sudo chown -R ubuntu:ubuntu /srv/origen.git
# Some runners give default ACLs to /opt, and to /home, that the server has not: what uv writes there
# would not be readable by postgres (29 Dec 2026). From its cache, in the home, uv links the files as
# they are (30 Dec 2026).
getfacl --absolute-names /opt /home /home/ubuntu
sudo setfacl --remove-default /opt /home
sudo setfacl --recursive --remove-all --remove-default /home/ubuntu
sudo install -d -o ubuntu -g ubuntu -m 0755 /opt/kbot
(
  cd /
  sudo -u ubuntu -H git clone --quiet /srv/origen.git /opt/kbot
  sudo -u ubuntu -H git -C /opt/kbot -c advice.detachedHead=false checkout -q "$installed"
  sudo -u ubuntu -H uv sync --quiet --frozen --no-dev --directory /opt/kbot
  sudo -u postgres /opt/kbot/.venv/bin/python -c 'import kbot.ops.bootstrap' || {
    # Python passes over in silence a .pth that it cannot read
    find /opt/kbot/.venv/lib -maxdepth 4 -name '*.pth' -exec ls -la {} + -exec cat {} +
    namei -l /opt/kbot/src/kbot/ops/bootstrap.py
    stop "postgres does not find the code of $installed"
  }
)
sudo bash /opt/kbot/deploy/install/03_postgresql.sh
sudo install -d -o root -g root -m 0755 /etc/kbot
sudo install -m 0644 /opt/kbot/deploy/etc/kbot/age-recipients.txt /etc/kbot/age-recipients.txt
sudo install -m 0644 /opt/kbot/deploy/etc/tmpfiles.d/kbot.conf /etc/tmpfiles.d/kbot.conf
sudo systemd-tmpfiles --create /etc/tmpfiles.d/kbot.conf
for unit in archive-prepare archive-daily backup backup-previa backup-globals estadisticas; do
  sudo install -m 0644 "/opt/kbot/deploy/systemd/kbot-$unit.service" /etc/systemd/system/
done
# its recorder needs KuCoin: one that only runs, with its name
printf '[Service]\nExecStart=/usr/bin/sleep infinity\n' |
  sudo tee /etc/systemd/system/svc-ingest.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl start svc-ingest.service
unit_ok kbot-archive-prepare.service
kucoin_psql -q -v dia="$day" -v contrato=XBTUSDTM -f - <ci/un_dia.sql
kucoin_checks
kucoin_before="$(kucoin_is)"
echo "$kucoin_before"

say "11_kraken.sh, twice: it can be repeated"
sudo install -m 0755 deploy/install/11_kraken.sh /root/11_kraken.sh
steps="the_server the_copy_before the_clone the_cluster the_directories the_units"
(cd / && sudo env KBOT_CI_STEPS="$steps" bash /root/11_kraken.sh "$ours")
kucoin_as_it_was "after installing Kraken's"
kraken_since="$(kraken_psql -c 'SELECT pg_postmaster_start_time()')"
(cd / && sudo env KBOT_CI_STEPS="$steps" bash /root/11_kraken.sh "$ours")
[[ "$(kraken_psql -c 'SELECT pg_postmaster_start_time()')" == "$kraken_since" ]] ||
  stop "the second time it started again the cluster"
kucoin_as_it_was "after installing it again"

say "who is who (KI1, KI2, KI5)"
[[ "$(kraken_psql -c 'SELECT name FROM market.exchange')" == kraken ]] || stop "whose base is it"
new=/opt/kbot-kraken/.venv/bin/python
(
  cd /opt/kbot-kraken
  # Without an instance, the new tree is KuCoin's, and refuses its base at 0005.
  nobody="does not say of which exchange it is"
  must_fail "$nobody" sudo -u kbot_backup "$new" -m kbot.backup run
  must_fail "$nobody" sudo -u kbot_archive "$new" -m kbot.archive prepare --root /srv/kbot/archive
  must_fail "$nobody" sudo -u postgres "$new" -m kbot.ops.pgcheck --repo /opt/kbot-kraken
)
for user in kbot_restore kbot_sync; do
  must_fail "role \"$user\" does not exist" \
    sudo -u "$user" psql -X -h /var/run/postgresql -p 5434 -d kbot_kraken -c 'SELECT 1'
done
allowed="$(kraken_psql -c "SELECT string_agg(rolname, ' ' ORDER BY rolname) FROM pg_roles
  WHERE rolname LIKE 'kbot\_%' AND rolcanlogin
    AND has_database_privilege(oid, 'kbot_kraken', 'CONNECT')")"
[[ "$allowed" == "kbot_archive kbot_backup kbot_broker kbot_ingest kbot_retire kbot_risk\
 kbot_strategy kbot_upload kbot_watchdog" ]] ||
  stop "they connect to kbot_kraken: $allowed"
kucoin_as_it_was "after the refusals"

say "a day of Kraken's, archived and copied while KuCoin's does the same"
kraken_psql -q -v dia="$day" -v contrato=PFXBTUSD -f - <ci/un_dia.sql
for pair in "kbot-archive-daily-kraken kbot-archive-daily" \
  "kbot-backup-globals-kraken kbot-backup-globals" "kbot-backup-kraken kbot-backup" \
  "kbot-estadisticas-kraken kbot-estadisticas"; do
  read -r mine theirs <<<"$pair"
  sudo systemctl start "$theirs.service" &
  other=$!
  unit_ok "$mine.service"
  wait "$other" || stop "$theirs"
  echo "$mine and $theirs: well"
done
sudo find "$data/kraken/archive" "$data/archive" -path "*$day*" -type f | sort | head -n 40
for whose in "$data" "$data/kraken"; do
  [[ -n "$(sudo find "$whose/archive/market/$day" -name '*.parquet' -print -quit)" ]] ||
    stop "$day is not archived in $whose"
done
manifest="$(sudo find "$data/kraken/backups" -path '*caliente-*' -name manifiesto.json)"
[[ "$(sudo jq -r .instancia "$manifest")" == kraken ]] || stop "the copy does not say whose it is"
fingerprint() {
  "$1" -c "SELECT md5(string_agg(m::text, '' ORDER BY slot_start)) FROM market.depth_metrics AS m"
}
echo "Kraken's rows: $(fingerprint kraken_psql); KuCoin's: $(fingerprint kucoin_psql)"

say "the rehearsal of the restore of Kraken's"
unit_ok kbot-ensayo-kraken.service
sudo env KBOT_INSTANCIA=kraken "$new" -m kbot.restore comprobar || {
  sudo find "$data/kraken/restore/resultados" -type f -exec cat {} +
  stop "the rehearsal"
}
sudo find "$data/kraken/restore/resultados" -name 'ensayo-*.json' -exec \
  jq -c '{estado, dias: (.dias // [] | length)}' {} +

say "the notices by Telegram, over Kraken's (02 §13.3)"
bash ci/avisos.sh "$ours"

say "the capture of Kraken's public offers (02 §12.9.4)"
bash ci/sombra.sh "$ours"

say "the reader of the portfolio that is followed (02 §12.9.3)"
bash ci/lector.sh "$ours"

say "the way back"
sudo systemctl disable --now postgresql@18-kraken
sudo systemctl stop '*-kraken.service' '*-kraken.timer'
kucoin_checks
unit_ok kbot-backup.service
unit_ok kbot-backup-globals.service
[[ -z "$(systemctl --failed --no-legend --plain)" ]] || stop "there are failed units"

say "another cluster in the port of Kraken's: neither roles nor migrations (KI1)"
sudo pg_createcluster 18 otro --port 5434 --start
sudo -u postgres createdb -p 5434 kbot_kraken
(
  cd /opt/kbot-kraken
  for tool in "$new -m kbot.ops.bootstrap sql/roles.sql" ".venv/bin/alembic upgrade head"; do
    read -ra words <<<"$tool"
    must_fail "not that of kraken" sudo -u postgres env KBOT_INSTANCIA=kraken "${words[@]}"
    # The same with the destination given by hand: it is looked at all the same.
    must_fail "not that of kraken" sudo -u postgres env KBOT_INSTANCIA=kraken \
      KBOT_ADMIN_DSN="host=/var/run/postgresql port=5434 dbname=postgres user=postgres" \
      KBOT_DB_ADMIN_URL="postgresql+psycopg://postgres@/kbot_kraken?host=/var/run/postgresql&port=5434" \
      "${words[@]}"
  done
)
left="$(sudo -u postgres psql -X -At -p 5434 -d kbot_kraken -c "SELECT
  (SELECT count(*) FROM pg_roles WHERE rolname LIKE 'kbot%')
  + (SELECT count(*) FROM pg_namespace WHERE nspname IN ('market', 'config', 'system'))
  + (SELECT count(*) FROM pg_class WHERE relname = 'alembic_version')")"
[[ "$left" == 0 ]] || stop "something was made in the cluster of another"
sudo pg_dropcluster --stop 18 otro

say "a whole restore of KuCoin's, with the installed code and the global objects of now"
# The tests of that tag, in its cluster: they connect as each role, with the map of the CI.
conf=/etc/postgresql/18/main
sudo install -o postgres -g postgres -m 0640 ci/postgres/pg_hba.conf "$conf/pg_hba.conf"
sudo install -o postgres -g postgres -m 0640 ci/postgres/pg_ident.conf "$conf/pg_ident.conf"
sudo pg_ctlcluster 18 main reload
git worktree add --quiet --detach /tmp/instalado "$installed"
cd /tmp/instalado
uv sync --quiet --frozen
KBOT_TEST_DB=1 KBOT_CI=1 KBOT_PGHOST=/var/run/postgresql uv run pytest -q -p no:cacheprovider \
  tests/db/test_restore.py -k "restores_complete or real_global_objects"
say "the two installations: well"

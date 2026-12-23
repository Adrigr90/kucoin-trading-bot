#!/usr/bin/env bash
# kbot, stages E4a and E4b (02 §9 and §13.1): the verification of the whole installation,
# once the system (01), the code (02) and PostgreSQL (03) are in place. Run as root:
#
#   sudo bash /opt/kbot/deploy/install/04_verificar.sh
#
# Every check runs even if an earlier one fails, and the script exits 1 if any failed, so
# one run shows everything that is wrong. Nothing here changes the server.
set -uo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "run as root (sudo)" >&2
  exit 1
fi
repo=/opt/kbot
python="$repo/.venv/bin/python"
failures=0
# From the clone, which every user here can read, as in the CI and in 03_postgresql.sh.
cd "$repo" || { echo "cannot enter $repo" >&2; exit 1; }

check() { # description command...
  local name="$1"
  shift
  printf '\n== %s\n' "$name"
  if "$@"; then
    echo "-- passed: $name"
  else
    echo "-- FAILED: $name" >&2
    failures=$((failures + 1))
  fi
}

units=()
for unit in "$repo"/deploy/systemd/*; do
  units+=("/etc/systemd/system/$(basename "$unit")")
done

check "systemd units (interpreter and PostgreSQL in place)" \
  systemd-analyze verify --man=no --generators=no "${units[@]}"
check "hardening of the server (F2-A10)" "$python" -m kbot.ops
check "PostgreSQL against 02 §9 (catalog, roles, settings, privileges, migrations)" \
  sudo -u postgres "$python" -m kbot.ops.pgcheck --repo "$repo"
check "F1-A6 with the real system users (point 31)" bash "$repo/deploy/install/f1a6_servidor.sh"

# The daily archive stopped for nine nights without anyone seeing it (E4C3-33). Three
# separate checks (DC-03): the result of its last run; the freshness, a newest archived day
# at most 5 days old; and the completeness, no sealed day waiting more than 6 hours for its
# generation. An empty catalog is not taken as good.
archive_daily() {
  local result
  result="$(systemctl show -p Result --value kbot-archive-daily.service)"
  local ok=0
  if [[ "$result" == "success" ]]; then
    echo "result: the last run of kbot-archive-daily.service ended well"
  else
    echo "RESULT: the last run of kbot-archive-daily.service ended with '${result:-unknown}'"
    ok=1
  fi
  sudo -u kbot_archive "$python" -m kbot.archive check || ok=1
  return "$ok"
}
check "the daily archive: result, freshness and completeness (E4C3-33)" archive_daily

# The restore (E4c-4a, point 7). The isolation of kbot_restore, seen from its own unit
# (E4C4-08) and from outside it; the probe needs a file of its own in tomados/sonda/, root's,
# which goes at once: the only thing this script writes.
restore_isolation() {
  local probe=/srv/kbot/sftp/restauracion/tomados/sonda
  local ok=0 since
  install -d -o root -g kbot_restore -m 0750 "$probe"
  install -o root -g kbot_restore -m 0640 /dev/null "$probe/prueba"
  # What the probe wrote, by its unit and the second it started: systemd unloads a finished
  # instance that nothing references, and its InvocationID with it.
  since="$(date +%s)"
  systemctl start kbot-restaurar-ejecutar@sonda.service || ok=1
  rm -rf "$probe"
  journalctl --no-pager -o cat _SYSTEMD_UNIT=kbot-restaurar-ejecutar@sonda.service \
    --since "@$since" | grep -E '^(OK|FAIL) '
  if [[ "$(id -nG kbot_restore)" != "kbot_restore" ]]; then
    echo "FAIL kbot_restore belongs to other groups: $(id -nG kbot_restore)"
    ok=1
  fi
  for path in /srv/kbot/postgresql /srv/kbot/backups /srv/kbot/archive /srv/kbot/ensayo; do
    if sudo -u kbot_restore ls "$path" >/dev/null 2>&1; then
      echo "FAIL kbot_restore reads $path"
      ok=1
    fi
  done
  if sudo -u kbot_restore psql -XAtqc 'SELECT 1' "host=/run/postgresql dbname=kbot" >/dev/null 2>&1; then
    echo "FAIL kbot_restore connects to the database of production"
    ok=1
  fi
  return "$ok"
}
check "the isolation of kbot_restore, from its own unit and outside it (E4c-4a)" restore_isolation
check "the newest rehearsal of the restore ended parcial, less than 35 days ago (E4c-4a)" \
  "$python" -m kbot.restore comprobar

# kbot_sync writes in recibos/ and in restauracion/subidas/, and nowhere else of its chroot.
sync_writes() {
  local chroot=/srv/kbot/sftp ok=0 place
  for place in recibos restauracion/subidas; do
    if sudo -u kbot_sync touch "$chroot/$place/.prueba" 2>/dev/null; then
      rm -f "$chroot/$place/.prueba"
    else
      echo "FAIL kbot_sync cannot write $place/"
      ok=1
    fi
  done
  for place in . copias archivo desafios restauracion restauracion/tomados restauracion/resultados; do
    if sudo -u kbot_sync touch "$chroot/$place/.prueba" 2>/dev/null; then
      rm -f "$chroot/$place/.prueba"
      echo "FAIL kbot_sync writes $place/"
      ok=1
    fi
  done
  return "$ok"
}
check "kbot_sync writes only recibos/ and restauracion/subidas/ of its chroot (E4c-4a)" sync_writes

# The operation (E4d, 02 §13.1, point 5): the consumption every 5 minutes, and Oracle's
# memory of the instance over 7 days, judged minute by minute (B30, F2-A13, E4D-01).
check "the consumption of the server: a fresh sample, no file too old (E4d)" \
  "$python" -m kbot.ops.consumo --dir /var/log/kbot comprobar
check "Oracle's memory of the instance, sustained over 7 days at 25 % or more (E4d, B30)" \
  "$python" -m kbot.ops.metricas --dir /var/lib/kbot-metricas comprobar
check "the statistics of the partitioned tables, less than 48 h old (E4d)" \
  sudo -u postgres "$python" -m kbot.ops.estadisticas comprobar

if [[ $failures -gt 0 ]]; then
  echo "$failures checks failed" >&2
  exit 1
fi
printf '\nAll checks passed.\n'

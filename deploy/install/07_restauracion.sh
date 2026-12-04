#!/usr/bin/env bash
# kbot, stage E4c-4a (02 §13.1, point 4): the restore. Run as root, after 06_externo.sh, with
# the code at the approved tag (02_codigo.sh):
#
#   sudo bash /opt/kbot/deploy/install/07_restauracion.sh
#
# It is idempotent. It prepares the restore area (/srv/kbot/restore), the directory of the
# rehearsal (/srv/kbot/ensayo) and the 4 GiB image of restauracion/ in the SFTP chroot, installs
# the units, checks from each identity what it can and cannot do, probes the isolation of
# kbot_restore from its own unit, and runs a first rehearsal. It touches neither production
# nor the owner's keys: the rehearsal uses test keys of its own.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "run as root (sudo)" >&2
  exit 1
fi
repo=/opt/kbot
python="$repo/.venv/bin/python"
data=/srv/kbot
restore="$data/restore"
chroot="$data/sftp"
# From the clone, which every user here can read, as in 03_postgresql.sh and 04_verificar.sh.
cd "$repo"
units=(srv-kbot-sftp-restauracion.mount kbot-restaurar.path kbot-restaurar.service
  kbot-restaurar-ejecutar@.service kbot-restaurar-limpieza.service
  kbot-restaurar-limpieza.timer kbot-ensayo.service kbot-ensayo.timer
  kbot-ensayo-copia.service)

step() { printf '\n== %s\n' "$*"; }
as() {
  local user="$1"
  shift
  setpriv --reuid="$user" --regid="$user" --init-groups -- "$@"
}
must_fail() {
  if "$@" 2>/dev/null; then
    echo "allowed, and it must not be: $*" >&2
    exit 1
  fi
}

step "kbot_restore: no role in production and no group of the services"
id kbot_restore >/dev/null
if [[ "$(id -nG kbot_restore)" != "kbot_restore" ]]; then
  echo "kbot_restore belongs to other groups: $(id -nG kbot_restore)" >&2
  exit 1
fi
if [[ -n "$(sudo -u postgres psql -XAtc "SELECT 1 FROM pg_roles WHERE rolname = 'kbot_restore'")" ]]; then
  echo "kbot_restore has a role in production: stopping" >&2
  exit 1
fi

step "the restore area and the directory of the rehearsal"
install -d -o root -g root -m 0751 "$restore"
install -d -o kbot_restore -g kbot_restore -m 0700 "$restore/aislado"
install -d -o root -g kbot_restore -m 0750 "$restore/entrada"
install -d -o root -g root -m 0700 "$restore/pedidos"
install -d -o root -g kbot_archive -m 2750 "$restore/resultados"
install -d -o kbot_backup -g kbot_backup -m 0700 "$data/ensayo"
# begin: the image of restauracion/
image="$restore/restauracion.img"
if [[ ! -e "$image" ]]; then
  # Allocated in full, so what the PC uploads never takes the free space of the volume, and
  # prepared aside and published by a rename: a cut leaves no image, never half of one.
  rm -f "$image.tmp"
  fallocate -l "${image_size:-4G}" "$image.tmp"  # the size is a variable only for the CI
  # nodiscard: mkfs.ext4 would otherwise punch the allocated blocks out of the file again.
  mkfs.ext4 -q -F -E nodiscard -L kbot-restore "$image.tmp"
  sync "$image.tmp"
  mv "$image.tmp" "$image"
elif ! mountpoint -q "$chroot/restauracion"; then
  # An image already there may hold a request or a result: checked read-only, never
  # formatted again.
  if ! e2fsck -n "$image" >/dev/null 2>&1; then
    echo "$image does not pass e2fsck -n: stopping without formatting it" >&2
    exit 1
  fi
fi
chown root:root "$image"
chmod 0600 "$image"
# end: the image of restauracion/
if ! mountpoint -q "$chroot/restauracion"; then
  install -d -o root -g root -m 0755 "$chroot/restauracion"
fi

step "the units"
for unit in "${units[@]}"; do
  install -o root -g root -m 0644 "$repo/deploy/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemd-analyze verify --man=no --generators=no "${units[@]/#//etc/systemd/system/}"
systemctl enable --now srv-kbot-sftp-restauracion.mount
chown root:root "$chroot/restauracion"
chmod 0755 "$chroot/restauracion"
install -d -o kbot_sync -g kbot_sync -m 0700 "$chroot/restauracion/subidas"
install -d -o root -g kbot_restore -m 0750 "$chroot/restauracion/tomados"
install -d -o root -g kbot_sync -m 2750 "$chroot/restauracion/resultados"
sync -f "$chroot/restauracion"

step "what kbot_sync can and cannot do, from its own identity"
as kbot_sync touch "$chroot/restauracion/subidas/.prueba"
as kbot_sync rm "$chroot/restauracion/subidas/.prueba"
as kbot_sync ls "$chroot/restauracion/resultados" >/dev/null
must_fail as kbot_sync touch "$chroot/restauracion/x"
must_fail as kbot_sync touch "$chroot/restauracion/resultados/x"
must_fail as kbot_sync ls "$chroot/restauracion/tomados"
must_fail as kbot_sync ls "$restore/pedidos"

step "what kbot_restore cannot do, even outside its unit"
must_fail as kbot_restore ls "$data/backups"
must_fail as kbot_restore ls "$data/archive"
must_fail as kbot_restore ls "$data/postgresql"
must_fail as kbot_restore ls "$data/ensayo"
must_fail as kbot_restore ls "$restore/pedidos"
must_fail as kbot_restore touch "$restore/entrada/x"
must_fail as kbot_restore psql -XAtqc 'SELECT 1' "host=/run/postgresql dbname=kbot"

step "the isolation of kbot_restore, from its own unit (E4C4-08)"
probe="$chroot/restauracion/tomados/sonda"
install -d -o root -g kbot_restore -m 0750 "$probe"
install -o root -g kbot_restore -m 0640 /dev/null "$probe/prueba"
probed=0
# What the probe wrote, by its unit and the second it started: systemd unloads a finished
# instance that nothing references, and its InvocationID with it.
since="$(date +%s)"
systemctl start kbot-restaurar-ejecutar@sonda.service || probed=1
journalctl --no-pager -o cat _SYSTEMD_UNIT=kbot-restaurar-ejecutar@sonda.service \
  --since "@$since" | grep -E '^(OK|FAIL) ' || true
rm -rf "$probe"
if [[ $probed -ne 0 ]]; then
  echo "the restore unit is not isolated as designed: stopping before any rehearsal" >&2
  exit 1
fi

step "the request path, the hourly sanitizing and the monthly rehearsal"
systemctl enable kbot-restaurar-limpieza.service
systemctl start kbot-restaurar-limpieza.service
systemctl enable --now kbot-restaurar.path kbot-restaurar-limpieza.timer kbot-ensayo.timer
systemctl list-timers kbot-restaurar-limpieza.timer kbot-ensayo.timer --no-pager

step "a first rehearsal, by sample, with test keys (it took an hour on 3 Dec 2026)"
rehearsed=0
since="$(date +%s)"
systemctl start kbot-ensayo.service || rehearsed=1
journalctl --no-pager -o cat _SYSTEMD_UNIT=kbot-ensayo.service --since "@$since" | tail -n 5
"$python" -m kbot.restore comprobar || rehearsed=1
if [[ $rehearsed -ne 0 ]]; then
  echo "the first rehearsal did not end parcial: see its result in $restore/resultados" >&2
  exit 1
fi

step "done: the owner can now run tools\\pc\\restaurar.ps1 with the SD card of the keys"

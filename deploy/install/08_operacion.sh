#!/usr/bin/env bash
# kbot, stage E4d (02 §13.1, point 5): the operation and its measures. Run as root, after
# 07_restauracion.sh, with the code at the approved tag (02_codigo.sh), and after the owner
# has added the statement of "read metrics" to the policy of the dynamic group
# (docs/operacion/metricas_oracle.md):
#
#   sudo bash /opt/kbot/deploy/install/08_operacion.sh
#
# It is idempotent. It installs the units of the consumption (every 5 minutes, a dynamic user,
# no network), of Oracle's metrics (every day, as kbot_upload) and of the statistics of the
# partitioned tables (every day, as postgres). It takes one sample and one reading, refreshes
# the statistics once, and shows the three. It changes neither the metadata guard nor any data.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "run as root (sudo)" >&2
  exit 1
fi
repo=/opt/kbot
python="$repo/.venv/bin/python"
# From the clone, which every user here can read, as in 03_postgresql.sh and 04_verificar.sh.
cd "$repo"
units=(kbot-consumo.service kbot-consumo.timer kbot-metricas.service kbot-metricas.timer
  kbot-estadisticas.service kbot-estadisticas.timer)

step() { printf '\n== %s\n' "$*"; }

step "the units"
for unit in "${units[@]}"; do
  install -o root -g root -m 0644 "$repo/deploy/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemd-analyze verify --man=no --generators=no "${units[@]/#//etc/systemd/system/}"

step "one sample of the consumption"
systemctl start kbot-consumo.service
"$python" -m kbot.ops.consumo --dir /var/log/kbot comprobar
ls -l /var/log/kbot/

step "the statistics of the partitioned tables"
systemctl start kbot-estadisticas.service
sudo -u postgres "$python" -m kbot.ops.estadisticas comprobar

step "one reading of Oracle's metrics (it needs the statement of the policy)"
read_ok=0
since="$(date +%s)"
systemctl start kbot-metricas.service || read_ok=1
journalctl --no-pager -o cat _SYSTEMD_UNIT=kbot-metricas.service --since "@$since" || true
if [[ $read_ok -ne 0 ]]; then
  echo "the reading failed: if it says the policy needs the statement, the owner adds it" \
    "(docs/operacion/metricas_oracle.md) and this script runs again" >&2
  exit 1
fi
"$python" -m kbot.ops.metricas --dir /var/lib/kbot-metricas comprobar || true

step "the timers"
systemctl enable --now kbot-consumo.timer kbot-metricas.timer kbot-estadisticas.timer
systemctl list-timers kbot-consumo.timer kbot-metricas.timer kbot-estadisticas.timer --no-pager

step "done: the measures of E4d run on their own; the latency is measured by hand"

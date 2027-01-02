#!/usr/bin/env bash
# kbot, stage F7-E1 (02 §13.3.7): the notices by Telegram, in their own clone, with the packages of
# Kraken's. It touches no base, and no other unit is changed or restarted. Run as root, from a copy
# of this file:
#
#   sudo bash /root/14_avisos.sh <tag>
#
# It can be repeated. Nothing is started until the key of the bot and the chat are there: the owner
# puts them from their PC with tools/pon_telegram.py, which runs 15_telegram.sh here. To go back:
# systemctl disable --now kbot-avisos.timer kbot-telegram.timer. The mailbox stays.
set -euo pipefail
shopt -s inherit_errexit

if [[ $EUID -ne 0 ]]; then
  echo "run as root" >&2
  exit 1
fi
tag="${1:?tag approved by the owner}"
kraken=/opt/kbot-kraken
repo=/opt/kbot-avisos
keys=/etc/kbot/credenciales
units=(kbot-avisos.service kbot-avisos.timer kbot-telegram.service kbot-telegram.timer)
as_ubuntu() { sudo -u ubuntu -H "$@"; }
stop() {
  echo "$*" >&2
  exit 1
}
# What is always running, and since which start: none of it is touched.
running() {
  systemctl list-units --type=service --state=active --plain --no-legend 'svc-*' 'postgresql@*' |
    awk '{print $1}' | xargs -r systemctl show -p Id,InvocationID
}
cd /
[[ -x "$kraken/.venv/bin/python" ]] || stop "Kraken's recorder is not installed"
before="$(running)"

# One that is at work ends by itself, in 50 s at most.
systemctl stop kbot-avisos.timer kbot-telegram.timer 2>/dev/null || true
for unit in kbot-avisos.service kbot-telegram.service; do
  while [[ "$(systemctl is-active "$unit" || true)" == *ing ]]; do sleep 1; done
done

install -d -o ubuntu -g ubuntu -m 0755 "$repo"
as_ubuntu git init --quiet "$repo"
if ! as_ubuntu git -C "$repo" remote get-url origin >/dev/null 2>&1; then
  as_ubuntu git -C "$repo" remote add origin "$(as_ubuntu git -C "$kraken" remote get-url origin)"
fi
as_ubuntu git -C "$repo" fetch --quiet --tags origin
as_ubuntu git -C "$repo" -c advice.detachedHead=false checkout --quiet "refs/tags/$tag"
[[ -z "$(as_ubuntu git -C "$repo" status --short)" ]] || stop "the clone has local changes"
cmp "$0" "$repo/deploy/install/14_avisos.sh" || stop "this script is not that of $tag"
# The packages are those of the other clone: they have to be the ones this code was tested with.
cmp "$kraken/uv.lock" "$repo/uv.lock" || stop "the packages of $kraken are not those of $tag"
chmod -R o-w "$repo"

# The user that looks, as 12_simulado_kraken.sh makes it: in no other group. And the group of the
# mailbox, in which there is nobody: only the unit that sends asks for it.
if ! id kbot_watchdog >/dev/null 2>&1; then
  useradd --system --shell /usr/sbin/nologin --home-dir /nonexistent --no-create-home kbot_watchdog
fi
getent group kbot_avisos >/dev/null || groupadd --system kbot_avisos
install -o root -g root -m 0644 "$repo/deploy/etc/tmpfiles.d/kbot-avisos.conf" /etc/tmpfiles.d/
systemd-tmpfiles --create /etc/tmpfiles.d/kbot-avisos.conf
install -d -o root -g root -m 0700 "$keys"

install -o root -g root -m 0644 "${units[@]/#/$repo/deploy/systemd/}" /etc/systemd/system/
systemd-analyze verify "${units[@]/#//etc/systemd/system/}"
systemctl daemon-reload

if [[ -s "$keys/telegram" && -s "$keys/telegram-chat" ]]; then
  systemctl start kbot-avisos.service
  systemctl start kbot-telegram.service
  systemctl enable --now kbot-avisos.timer kbot-telegram.timer
  echo "== done: the notices are installed at $tag, and on"
else
  echo "== done: the notices are installed at $tag, and off: the key and the chat are missing"
fi
[[ "$(running)" == "$before" ]] || stop "something else is not as it was: $(running)"

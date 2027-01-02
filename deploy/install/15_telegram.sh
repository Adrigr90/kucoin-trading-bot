#!/usr/bin/env bash
# kbot, stage F7-E1 (02 §13.3.6): the key of the bot of Telegram, and which chat is the owner's.
# tools/pon_telegram.py runs it from the owner's PC, and gives it the key by its input:
#
#   sudo bash /opt/kbot-avisos/deploy/install/15_telegram.sh <(the key)
#
# The key is in no argument, in no variable and in nothing that is written here. What the owner has
# to read is in Spanish. It can be repeated: until the new key has found its chat, the one that
# there was goes on.
set -euo pipefail
shopt -s inherit_errexit

repo=/opt/kbot-avisos
keys=/etc/kbot/credenciales
unit=/etc/systemd/system/kbot-telegram.service
stop() {
  echo "$*" >&2
  exit 1
}
[[ $EUID -eq 0 ]] || stop "run as root"
[[ -e "$unit" && -d "$keys" ]] || stop "Los avisos no están instalados en el servidor."
cd /
new="$keys/telegram.nueva"
trap 'rm -f "$new"' EXIT
rm -f "$new"
(umask 077 && head -c 200 | tr -d '[:space:]' >"$new")

# It asks Telegram with the isolation of the unit that sends, taken from it. The networks go one by
# one: systemd-run does not take a name, like «multicast», in a list. The number, and what to do with
# it, go out as they come; the chat, alone, to this variable.
mapfile -t isolation < <(sed -n '/^NoNewPrivileges=/,$p' "$unit" | grep -E '^[A-Za-z]+=' |
  awk -F= '/^IPAddress/ { n = split($2, net, " "); while (n) print $1 "=" net[n--]; next } 1')
asks=(systemd-run --quiet --pipe --wait --collect --unit=kbot-empareja
  --property=DynamicUser=yes --property=RuntimeMaxSec=15min
  --property="LoadCredential=clave:$new" --working-directory="$repo"
  --setenv=PYTHONPATH="$repo/src" --setenv=PYTHONUNBUFFERED=1 --setenv=PYTHONDONTWRITEBYTECODE=1
  "${isolation[@]/#/--property=}")
if [[ -n "${KBOT_TELEGRAM_API:-}" ]]; then # the CI: the program only takes one of its machine
  asks+=(--setenv=KBOT_TELEGRAM_API)
fi
chat="$("${asks[@]}" /opt/kbot-kraken/.venv/bin/python -m kbot.avisos empareja </dev/null)" || exit 1
[[ "$chat" =~ ^[0-9]{1,19}$ ]] || stop "No se ha entendido cuál es tu chat. Díselo a Claude."

# The chat goes behind its key, in the same file, and the file takes the place of the other at once:
# wherever this is cut, the unit loads the pair that there was or this one, whole (F7E1-08).
printf '\n%s\n' "$chat" >>"$new"
sync "$new"
mv "$new" "$keys/telegram"
sync -f "$keys"
if ! systemctl start kbot-avisos.service || ! systemctl start kbot-telegram.service; then
  stop "La clave ya está guardada, pero la primera pasada ha fallado. Díselo a Claude."
fi
systemctl enable --quiet --now kbot-avisos.timer kbot-telegram.timer
echo "Hecho: los avisos están en marcha. Ya puedes cerrar esta ventana."

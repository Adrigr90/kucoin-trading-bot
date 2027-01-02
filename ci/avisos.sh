#!/usr/bin/env bash
# CI only: the notices by Telegram on a machine with systemd where ci/dos_instalaciones.sh has just
# installed Kraken's (02 §13.3.8: AV4, AV5, AV7, AV10, AV14 and AV15, with the real units).
# The two installers run as on the server; Telegram is ci/telegram_falso.py, in this machine.
#
#   bash ci/avisos.sh <tag of this commit>
set -euo pipefail
shopt -s inherit_errexit

tag="$1"
fake=/tmp/telegram
api=http://127.0.0.1:8081
box=/var/lib/kbot-avisos
keys=/etc/kbot/credenciales
chat=987654321
account=/etc/kbot/procesos-kraken.env

say() { printf '\n#### notices: %s\n' "$*"; }
stop() {
  echo "FAIL: $*" >&2
  exit 1
}
# The false Telegram: what it has to answer (dice), or what somebody writes to the bot (escribe).
tell() { curl --fail --silent --show-error --json "$2" "$api/$1" >/dev/null; }
sent_at() { # <words> [since]: when it took the first message with them, in seconds
  jq -rs --arg said "$1" --argjson since "${2:-0}" \
    'map(select(.metodo == "sendMessage" and .codigo == 200 and .at >= $since
      and (.campos.text | contains($said)))) | .[0].at // empty' "$fake/peticiones.jsonl"
}
wait_for() { # <seconds> <what> <command>...: until it says something, which is said here too
  local left="$1" what="$2" said
  shift 2
  until said="$("$@")" && [[ -n "$said" ]]; do
    ((left-- > 0)) || stop "not in time: $what"
    sleep 1
  done
  printf '%s\n' "$said"
}
ends() { # it ends with the code it had
  local code=$?
  kill "$server"
  if ((code != 0)); then
    tail -n 12 "$fake/peticiones.jsonl" | cut -c1-240
    sudo journalctl --no-pager -o cat -n 25 -u kbot-avisos.service -u kbot-telegram.service
  fi
  exit "$code"
}
at_second() { # waits for that second of the minute
  while ((10#$(date +%S) != $1)); do sleep 0.3; done
}
inside() { # <unit>, and a program in its input: it runs with everything of the unit but its order
  sudo install -d -m 0755 /opt/prueba
  sudo tee /opt/prueba/dentro.py >/dev/null
  sudo sed -e 's#^ExecStart=.*#ExecStart=/usr/bin/python3 /opt/prueba/dentro.py#' \
    -e 's#^RuntimeDirectory=.*#RuntimeDirectory=prueba-dentro#' \
    "/etc/systemd/system/$1.service" | sudo tee /etc/systemd/system/prueba-dentro.service >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl start prueba-dentro.service || {
    sudo journalctl --no-pager -o cat -n 30 -u prueba-dentro.service
    stop "inside $1"
  }
  sudo journalctl --no-pager -o cat -u prueba-dentro.service -n 40 | grep '^ok:'
  sudo rm /etc/systemd/system/prueba-dentro.service
}

say "14_avisos.sh: nothing is started without the key"
rm -rf "$fake" && mkdir -p "$fake"
python3 ci/telegram_falso.py "$fake" 8081 &
server=$!
trap ends EXIT
# One that is in no file of the repository, so that it can be looked for. It is never shown.
(umask 077 && printf '123456789:AA%s' \
  "$(head -c 24 /dev/urandom | base64 | tr '+/' '-_')" >"$fake/clave")
sudo install -m 0755 deploy/install/14_avisos.sh /root/14_avisos.sh
for _ in 1 2; do # it can be repeated
  (cd / && sudo bash /root/14_avisos.sh "$tag") | tee "$fake/instala.txt"
  grep -q "and off: the key and the chat are missing" "$fake/instala.txt" || stop "it says that it is on"
  for timer in kbot-avisos.timer kbot-telegram.timer; do
    [[ "$(systemctl is-active $timer || true) $(systemctl is-enabled $timer || true)" == \
      "inactive disabled" ]] || stop "$timer is on without a key"
  done
done
[[ -z "$(sudo find "$box" -type f)" ]] || stop "something was looked at, or left, without a key"
sudo find "$box" -printf '%M %u:%g %p\n'

say "15_telegram.sh: a key that is not valid leaves nothing"
sudo install -d /etc/systemd/system/kbot-telegram.service.d
printf '[Service]\nEnvironment=KBOT_TELEGRAM_API=%s\n' "$api" |
  sudo tee /etc/systemd/system/kbot-telegram.service.d/prueba.conf >/dev/null
sudo systemctl daemon-reload
pair() {
  (cd / && sudo env KBOT_TELEGRAM_API="$api" \
    bash /opt/kbot-avisos/deploy/install/15_telegram.sh) >"$fake/pareja.txt" 2>&1
}
tell dice '{"metodo": "getMe", "respuestas": [[401, {"ok": false, "error_code": 401}]]}'
if pair <"$fake/clave"; then stop "a key that Telegram refuses was taken"; fi
cat "$fake/pareja.txt"
grep -q "Telegram no reconoce la clave" "$fake/pareja.txt" || stop "it does not say why"
if pair <<<"esto no es una clave"; then stop "what is not a key was taken"; fi
cat "$fake/pareja.txt"
[[ -z "$(sudo ls -A "$keys")" ]] || stop "something is left of the keys that were not valid"

say "15_telegram.sh: the chat is the private one that sends the number"
tell escribe '{"numero": 5, "chat": 111, "texto": "de antes: 000000"}'
pair <"$fake/clave" &
pairing=$!
number="$(wait_for 60 "the number" sed -n 's/^Abre Telegram.*: \([0-9]\{6\}\)$/\1/p' "$fake/pareja.txt")"
# The key, now that it is in use: in no order and in no environment of any program.
if sudo grep -laFf "$fake/clave" /proc/[0-9]*/{cmdline,environ} 2>/dev/null; then
  stop "the key can be seen from outside"
fi
tell escribe "{\"numero\": 6, \"chat\": 222, \"tipo\": \"group\", \"texto\": \"$number\"}"
tell escribe '{"numero": 7, "chat": 333, "texto": "000000000"}'
tell escribe "{\"numero\": 8, \"chat\": $chat, \"texto\": \"${number:0:3} ${number:3}\"}"
wait "$pairing" || {
  cat "$fake/pareja.txt"
  stop "the pairing"
}
cat "$fake/pareja.txt"
grep -q "^Hecho" "$fake/pareja.txt" || stop "it does not say that it is done"
only_the_pair() { # <file of the key> <chat>: it is there, and nothing else
  printf '\n%s\n' "$2" | cat "$1" - | sudo cmp - "$keys/telegram" || stop "it is not what was given"
  [[ "$(sudo find "$keys" -printf '%M %u:%g %f\n' | sort)" == "-rw------- root:root telegram
drwx------ root:root credenciales" ]] || stop "$(sudo ls -la "$keys")"
}
only_the_pair "$fake/clave" "$chat"
wait_for 1 "the first message" sent_at "Listo. A partir de ahora te aviso aquí" >/dev/null
systemctl is-active kbot-avisos.timer kbot-telegram.timer
systemctl is-enabled kbot-avisos.timer kbot-telegram.timer
sudo test -s "$box/buzon/latido.json" || stop "nobody has looked"

say "AV7: the one that looks has no network, nor the key"
inside kbot-avisos <<'P'
import os, socket, sys

def falla(what, do):
    try:
        do()
    except OSError as error:
        print("ok: no puede", what, "-", type(error).__name__, flush=True)
    else:
        sys.exit(f"puede {what}")

falla("conectarse a esta máquina", lambda: socket.create_connection(("127.0.0.1", 8081), 3))
falla("conectarse a internet", lambda: socket.create_connection(("1.1.1.1", 443), 3))
falla("abrir un socket de red", lambda: socket.socket(socket.AF_INET6, socket.SOCK_DGRAM))
falla("ver la clave", lambda: os.listdir("/etc/kbot/credenciales"))
falla("cambiar su propio código", lambda: open("/opt/kbot-avisos/x", "w"))
falla("escribir al lado del buzón", lambda: open("/var/lib/kbot-avisos/x", "w"))
P

say "AV7: the one that sends sees neither the base nor the state of the other"
inside kbot-telegram <<'P'
import os, socket, sys

BUZON = "/var/lib/kbot-avisos/buzon"

def falla(what, do):
    try:
        do()
    except OSError as error:
        print("ok: no puede", what, "-", type(error).__name__, flush=True)
    else:
        sys.exit(f"puede {what}")

def base(path):
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(path)

for port in (5432, 5434):
    for folder in ("/run/postgresql", "/var/run/postgresql"):
        falla(f"ver la base {folder} {port}", lambda: base(f"{folder}/.s.PGSQL.{port}"))
    falla(f"hablar con la base en {port}", lambda: socket.create_connection(("127.0.0.1", port), 3))
for folder in ("/etc/kbot", "/srv/kbot", "/var/lib/kbot-avisos/estado"):
    falla(f"mirar {folder}", lambda: os.listdir(folder))
falla("quitar una carpeta", lambda: os.rename(f"{BUZON}/pendientes", f"{BUZON}/otra"))
falla("poner un enlace", lambda: os.symlink("/etc", f"{BUZON}/enlace"))
falla("ver los metadatos", lambda: socket.create_connection(("169.254.169.254", 80), 3))
falla("entrar en la red privada", lambda: socket.create_connection(("10.0.0.1", 22), 3))
socket.create_connection(("127.0.0.1", 8081), 3).close()
print("ok: llega a Telegram")
print("ok: ve", sorted(os.listdir(BUZON)))
P

say "AV10: from what fails to its message, in the worst moment and with the real timers"
echo 'KBOT_CUENTA=1' | sudo tee "$account" # the base is looked at from now on, without touching a unit
sudo tee /etc/systemd/system/kbot-prueba-siempre.service >/dev/null <<'U'
[Service]
ExecStart=/usr/bin/sleep infinity
[Install]
WantedBy=multi-user.target
U
sudo systemctl daemon-reload
sudo systemctl enable --now kbot-prueba-siempre.service
at_second 19 # the look of this minute has ended
failed="$(date +%s)"
sudo systemctl kill --signal=KILL kbot-prueba-siempre.service
sudo tee /etc/systemd/system/kbot-prueba-tarea.service >/dev/null <<'U'
[Service]
Type=oneshot
ExecStart=/usr/bin/test -e /run/prueba-tarea
U
printf '[Timer]\nOnActiveSec=1s\nAccuracySec=100ms\n[Install]\nWantedBy=timers.target\n' |
  sudo tee /etc/systemd/system/kbot-prueba-tarea.timer >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now kbot-prueba-tarea.timer
sudo -u postgres psql -X -At -v ON_ERROR_STOP=1 -p 5434 -d kbot_kraken -c "SELECT ops.emit_event(
  NULL, NULL, NULL, 'alerta', 'alertas', 'sin_conjunto:ci', 'ci', NULL,
  '{\"motivo\": \"sin_conjunto\"}', false)"
for words in "Ha dejado de funcionar: «kbot-prueba-siempre" "Ha fallado: «kbot-prueba-tarea" \
  "No hay parámetros de riesgo aprobados"; do
  took="$(wait_for 200 "«$words»" sent_at "$words" "$failed")"
  took="$((${took%.*} - failed))"
  echo "«$words»: $took s"
  ((took < 180)) || stop "more than three minutes"
done
# Only what lives all the time sounds.
jq -cs 'map(select(.metodo == "sendMessage") | [.campos.disable_notification, .campos.text[0:60]])[]' \
  "$fake/peticiones.jsonl"
sounds() {
  jq -rs --arg said "$1" 'map(select(.metodo == "sendMessage" and (.campos.text | contains($said))))
    | .[0].campos.disable_notification | not' "$fake/peticiones.jsonl"
}
[[ "$(sounds "Ha dejado de funcionar: «kbot-prueba-siempre")" == true ]] || stop "it does not sound"
[[ "$(sounds "Ha fallado: «kbot-prueba-tarea")" == false ]] || stop "a job that failed sounds"

say "AV5: when Telegram asks to wait, the rounds that follow wait"
tell dice '{"metodo": "sendMessage", "respuestas": [[429, {"ok": false, "error_code": 429,
  "parameters": {"retry_after": 100}}]]}'
well="$(date +%s)"
sudo touch /run/prueba-tarea
sudo systemctl start kbot-prueba-siempre.service kbot-prueba-tarea.service
for words in "Ya funciona otra vez: «kbot-prueba-siempre" "Ya funciona otra vez: «kbot-prueba-tarea"; do
  wait_for 330 "«$words»" sent_at "$words" "$well" >/dev/null
done
waited="$(jq -rs '(map(.codigo) | index(429)) as $i | .[$i + 1].at - .[$i].at | floor' \
  "$fake/peticiones.jsonl")"
echo "nothing was asked in $waited s"
((waited >= 100)) || stop "it did not wait"
rounds="$(sudo journalctl --no-pager -o cat -u kbot-telegram.service --since "@$well" |
  grep -c 'hasta=' || true)"
echo "rounds that waited: $rounds"
((rounds >= 1)) || stop "no round remembered it"

say "AV15: when something ended well is known only if it did"
ended() { # what the one that looks understands of the job of the trial
  sudo -u kbot_watchdog env PYTHONPATH=/opt/kbot-avisos/src PYTHONDONTWRITEBYTECODE=1 \
    /opt/kbot-kraken/.venv/bin/python -c 'from kbot.avisos import fuentes
print(*(u.acabo_bien for u in fuentes.lee_systemd().unidades
  if u.nombre == "kbot-prueba-tarea.service"))'
}
[[ "$(ended)" == 20*+00:00 ]] || stop "it ended well: $(ended)"
sudo rm /run/prueba-tarea
if sudo systemctl start kbot-prueba-tarea.service 2>/dev/null; then stop "it did not fail"; fi
[[ "$(ended)" == None ]] || stop "it failed: $(ended)"
sudo systemctl reset-failed kbot-prueba-tarea.service
[[ "$(systemctl show -P Result kbot-prueba-tarea.service) $(ended)" == "success None" ]] ||
  stop "forgotten, it is still one that failed: $(ended)"
sudo touch /run/prueba-tarea

say "14_avisos.sh, over the one that is on"
(cd / && sudo bash /root/14_avisos.sh "$tag") | tee "$fake/instala.txt"
grep -q ", and on$" "$fake/instala.txt" || stop "it does not say that it is on"
systemctl is-active kbot-avisos.timer kbot-telegram.timer

say "AV4: the key is in its file, and in no other place"
[[ "$(jq -s 'map(select(.metodo == "sendMessage") | .campos.chat_id) | unique' -c \
  "$fake/peticiones.jsonl")" == "[$chat]" ]] || stop "something was sent to another chat"
sudo journalctl --sync
if sudo journalctl --no-pager -o export | grep -aFqf "$fake/clave"; then stop "it is in the journal"; fi
# Not in the image of the disk, which is looked at where it is mounted: for grep its zeros are one line
# of many gigabytes, and it keeps each line in memory. The machine was cut, or not (2 Jan 2027).
found="$(sudo grep -rlaFf "$fake/clave" --exclude=kbot.img \
  /etc /home /opt /root /run /srv /tmp /var 2>/dev/null || true)"
echo "$found"
[[ "$(sort <<<"$found")" == "$keys/telegram
$fake/clave" ]] || stop "the key is somewhere else"

say "AV14: cut where the key and its chat are changed, the unit loads one pair or the other, whole"
sudo systemctl stop kbot-avisos.timer kbot-telegram.timer
while [[ "$(systemctl is-active kbot-telegram.service || true)" == *ing ]]; do sleep 1; done
(umask 077 && printf '222222222:AA%s' \
  "$(head -c 24 /dev/urandom | base64 | tr '+/' '-_')" >"$fake/clave2")
sudo install -d /opt/prueba/bin
sudo tee /opt/prueba/bin/mv >/dev/null <<'M'
#!/usr/bin/env bash
# The machine goes off where the installer puts the pair: before it, or once it is done.
[[ "$CORTE" == antes ]] || /usr/bin/mv "$@"
[[ "$CORTE" == nunca ]] || kill -KILL "$PPID"
M
sudo chmod 0755 /opt/prueba/bin/mv
written=100
changes() { # <file of the key> <chat> <when it is cut>: the owner sends the number, and it ends
  local running number
  : >"$fake/pareja.txt"
  (cd / && sudo env KBOT_TELEGRAM_API="$api" CORTE="$3" PATH="/opt/prueba/bin:$PATH" \
    bash /opt/kbot-avisos/deploy/install/15_telegram.sh) <"$1" >"$fake/pareja.txt" 2>&1 &
  running=$!
  number="$(wait_for 60 "the number" \
    sed -n 's/^Abre Telegram.*: \([0-9]\{6\}\)$/\1/p' "$fake/pareja.txt")"
  tell escribe "{\"numero\": $((++written)), \"chat\": $2, \"texto\": \"$number\"}"
  if wait "$running"; then [[ "$3" == nunca ]]; else [[ "$3" != nunca ]]; fi ||
    stop "$(cat "$fake/pareja.txt")"
}
goes_with() { # <words>: the bot and the chat with which the unit sends a notice that says them
  sudo -u kbot_watchdog env PYTHONPATH=/opt/kbot-avisos/src PYTHONDONTWRITEBYTECODE=1 \
    /opt/kbot-kraken/.venv/bin/python - "$1" <<'P'
import sys
from datetime import UTC, datetime
from pathlib import Path

from kbot.avisos.buzon import Aviso, Buzon

box = Path("/var/lib/kbot-avisos")
one = Aviso(f"prueba:{sys.argv[1]}", "informativa", datetime.now(UTC), sys.argv[1])
Buzon(box / "buzon", box / "estado").deja([one])
P
  for _ in 1 2 3; do # one that had begun before does not see it
    sudo systemctl start kbot-telegram.service
    if grep -qF "$1" "$fake/peticiones.jsonl"; then break; fi
  done
  jq -r --arg said "$1" 'select(.metodo == "sendMessage" and (.campos.text | contains($said)))
    | "\(.bot) \(.campos.chat_id)"' "$fake/peticiones.jsonl"
}
other=123123123
changes "$fake/clave2" "$other" antes
[[ "$(goes_with "cortado antes")" == "123456789 $chat" ]] || stop "cut before, it is not the old pair"
changes "$fake/clave2" "$other" despues
[[ "$(goes_with "cortado después")" == "222222222 $other" ]] || stop "cut after, it is not the new one"
changes "$fake/clave" "$chat" antes
changes "$fake/clave" "$chat" nunca
[[ "$(goes_with "repetido")" == "123456789 $chat" ]] || stop "repeated, it is not the last pair"
only_the_pair "$fake/clave" "$chat"

say "the way back"
sudo systemctl disable --now kbot-avisos.timer kbot-telegram.timer
for unit in kbot-avisos.service kbot-telegram.service; do
  while [[ "$(systemctl is-active "$unit" || true)" == *ing ]]; do sleep 1; done
done
sudo systemctl disable --now kbot-prueba-siempre.service kbot-prueba-tarea.timer
sudo rm -r /etc/systemd/system/kbot-prueba-* /etc/systemd/system/kbot-telegram.service.d "$account" \
  /run/prueba-tarea /opt/prueba
sudo systemctl daemon-reload
say "well"

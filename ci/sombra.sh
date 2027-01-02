#!/usr/bin/env bash
# CI only: the capture of Kraken's public offers on a machine with systemd where
# ci/dos_instalaciones.sh has just installed Kraken's (02 §12.9.4 and §12.9.10: SB4). The installer
# and the unit are those of the server; Kraken is ci/kraken_falso.py, in this machine.
#
#   bash ci/sombra.sh <tag of this commit>
set -euo pipefail
shopt -s inherit_errexit

tag="$1"
fake=/tmp/kraken
kept=/var/lib/private/kbot-sombra
timers=(kbot-sombra-horaria.timer kbot-sombra-diaria.timer)

say() { printf '\n#### the capture: %s\n' "$*"; }
stop() {
  echo "FAIL: $*" >&2
  exit 1
}
ends() { # it ends with the code it had
  local code=$?
  kill "$server"
  if ((code != 0)); then
    tail -n 5 "$fake/peticiones.jsonl"
    sudo find "$kept" -printf '%M %U %s %p\n' | tail -n 20
    sudo journalctl --no-pager -o cat -n 25 -u 'kbot-sombra@*' -u prueba-dentro.service
  fi
  exit "$code"
}
asked() { wc -l <"$fake/peticiones.jsonl"; }
one_hangs() { # an hourly toma, whose first question Kraken does not answer
  before="$(asked)"
  touch "$fake/calla"
  sudo systemctl start --no-block kbot-sombra@horaria.service
  for _ in {1..300}; do
    (($(asked) > before)) && break
    sleep 0.1
  done
  (($(asked) == before + 1)) || stop "it did not begin"
}
tomas() { sudo python3 ci/mira_sombra.py enteras "$kept"; } # all of them whole; how many, and which

say "16_sombra.sh, twice: it can be repeated"
rm -rf "$fake" && mkdir -p "$fake"
touch "$fake/peticiones.jsonl"
python3 ci/kraken_falso.py "$fake" 8082 &
server=$!
trap ends EXIT
# Everything of the unit, and the same program: only the addresses are those of this machine.
sudo install -d -m 0755 /opt/prueba "/etc/systemd/system/kbot-sombra@.service.d"
sudo tee /opt/prueba/captura.py >/dev/null <<'P'
from kbot.sombra import captura

captura.FUTUROS = "http://127.0.0.1:8082/futuros"
captura.CONTADO = "http://127.0.0.1:8082/contado"
raise SystemExit(captura.main())
P
sed -n 's#^ExecStart=\(.*\) -m kbot.sombra.captura#ExecStart=\n&\nExecStart=\1 /opt/prueba/captura.py#p' \
  "deploy/systemd/kbot-sombra@.service" | sed '/-m kbot/d; 1i [Service]' |
  sudo tee "/etc/systemd/system/kbot-sombra@.service.d/prueba.conf"
sudo install -m 0755 deploy/install/16_sombra.sh /root/16_sombra.sh
for _ in 1 2; do
  (cd / && sudo bash /root/16_sombra.sh "$tag")
  systemctl is-active "${timers[@]}"
  systemctl is-enabled "${timers[@]}"
done
systemctl show -P NextElapseUSecRealtime "${timers[@]}"
sudo systemctl stop "${timers[@]}" # the hour of this machine has no part in what follows
for which in horaria diaria; do # one may have begun at its hour
  while [[ "$(systemctl is-active "kbot-sombra@$which.service" || true)" == *ing ]]; do sleep 1; done
done
done="$(tomas)"
[[ "$done" == [2-9]*" horaria horaria"* ]] || stop "the tomas of the installer: $done"

say "the daily one: three questions a second at most, and no book until a minute after"
before="$(asked)"
sudo systemctl start kbot-sombra@diaria.service
tail -n +"$((before + 1))" "$fake/peticiones.jsonl" >"$fake/diaria.jsonl"
python3 ci/mira_sombra.py diaria "$fake/diaria.jsonl"
[[ "$(tomas)" == *" diaria" ]] || stop "the daily one is missing"

say "never two at once: while one asks, the other asks for nothing"
done="$(tomas)"
one_hangs
if sudo systemctl start kbot-sombra@diaria.service; then stop "two tomas were at work"; fi
sudo journalctl --sync
why="$(sudo journalctl --no-pager -o cat -n 30 -u kbot-sombra@diaria.service)"
[[ "$why" == *"esta no pregunta nada"* ]] || stop "the second one failed for something else: $why"
(($(asked) == before + 1)) || stop "the second one asked"
sudo systemctl reset-failed kbot-sombra@diaria.service # at the end, nothing is to have failed

say "cut in the middle, nothing is left, and the next one is as always"
sudo systemctl kill --signal=KILL kbot-sombra@horaria.service
while [[ "$(systemctl is-active kbot-sombra@horaria.service || true)" == *ing ]]; do sleep 0.2; done
rm "$fake/calla"
[[ "$(systemctl show -P Result kbot-sombra@horaria.service)" == signal ]] || stop "it was not cut"
[[ "$(tomas)" == "$done" ]] || stop "what was cut has its line: $(tomas)"
sudo systemctl start kbot-sombra@horaria.service
[[ "$(tomas)" == *" diaria horaria" ]] || stop "the next one: $(tomas)"
[[ "$(sudo find "$kept" -printf '%U\n' | sort -u | wc -l)" == 1 ]] || stop "they have two owners"

say "what it can reach"
sudo tee /opt/prueba/dentro.py >/dev/null <<'P'
import os, socket, sys

SUYA = "/var/lib/kbot-sombra"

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
for folder in ("/etc/kbot", "/srv/kbot", "/root", "/home/ubuntu"):
    falla(f"mirar {folder}", lambda: os.listdir(folder))
# systemd opens this one to a user of its own, with nothing but its folder in it.
if (ve := os.listdir("/var/lib/private")) != ["kbot-sombra"]:
    sys.exit(f"ve las carpetas de otros: {ve}")
print("ok: no ve la carpeta de ningún otro", flush=True)
falla("cambiar su propio código", lambda: open("/opt/kbot-sombra/x", "w"))
falla("escribir al lado de su carpeta", lambda: open("/var/lib/x", "w"))
falla("ver los metadatos", lambda: socket.create_connection(("169.254.169.254", 80), 3))
falla("entrar en la red privada", lambda: socket.create_connection(("10.0.0.1", 22), 3))
socket.create_connection(("127.0.0.1", 8082), 3).close()
print("ok: llega a Kraken")
print("ok: ve", sorted(os.listdir(SUYA)))
P
sed -e 's#^ExecStart=.*#ExecStart=/usr/bin/python3 /opt/prueba/dentro.py#' -e 's#%i#prueba#' \
  "deploy/systemd/kbot-sombra@.service" |
  sudo tee /etc/systemd/system/prueba-dentro.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl start prueba-dentro.service
sudo journalctl --no-pager -o cat -u prueba-dentro.service -n 40 | grep '^ok:'

say "the way back"
sudo systemctl disable --now "${timers[@]}"
sudo rm -r /etc/systemd/system/prueba-dentro.service "/etc/systemd/system/kbot-sombra@.service.d" \
  /opt/prueba
sudo systemctl daemon-reload
say "well"

#!/usr/bin/env bash
# CI only: the reader of the followed portfolio on a machine with systemd where ci/sombra.sh has
# just left the capture installed (02 §12.9.3 and §12.9.10: SB3). The installer and the units are
# those of the server; Kraken is ci/kraken_falso.py, and the daily tomas are made by the program of
# the capture with the clock of other days.
#
#   bash ci/lector.sh <tag of this commit>
set -euo pipefail
shopt -s inherit_errexit

tag="$1"
frozen=v0.0.0-ci-congelada
fake=/tmp/kraken
past=/var/lib/private/kbot-sombra-lector
decided=/var/lib/private/kbot-sombra-decide
python=/opt/kbot-kraken/.venv/bin/python
since="$(date +%s)"

say() { printf '\n#### the reader: %s\n' "$*"; }
stop() {
  echo "FAIL: $*" >&2
  exit 1
}
ends() { # it ends with the code it had
  local code=$?
  kill "$server"
  if ((code != 0)); then
    tail -n 5 "$fake/peticiones.jsonl"
    sudo find "$past" "$decided" -printf '%M %U %s %p\n' | tail -n 20 || true
    journal | tail -n 25 || true
  fi
  exit "$code"
}
journal() {
  sudo journalctl --sync
  sudo journalctl --no-pager -o cat --since "@$since" -u 'kbot-sombra-*' -u 'prueba-*'
}
asked() { wc -l <"$fake/peticiones.jsonl"; }
history_asked() { grep -c 'from=1640995200&to=' "$fake/peticiones.jsonl" || true; }
what_came_out() { journal | sudo python3 ci/mira_lector.py "$past" "$decided"; }
refused() { # <what it has to say> <unit>: it fails, and for that
  local from
  from="$(date +%s)"
  if sudo systemctl start "$2"; then stop "$2: it must not: $1"; fi
  sudo journalctl --sync
  sudo journalctl --no-pager -o cat --since "@$from" -u "$2" | grep -F -- "$1" ||
    stop "$2 failed for something else"
  sudo systemctl reset-failed "$2"
}

say "a frozen version, and another that is not"
git clone --quiet /srv/origen.git /tmp/congela
(
  cd /tmp/congela
  git config user.name ci
  git config user.email ci@localhost
  git checkout --quiet "$tag"
  git rm --quiet --ignore-unmatch config/sombra/congelado.json
  git commit --quiet --allow-empty -m "sin congelar"
  git tag v0.0.0-ci-aprobada
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:. "$python" - <<'P'
from datetime import UTC, date, datetime

from tools.congela_sombra import RAIZ, congela

print(congela(RAIZ, "v0.0.0-ci-aprobada", date(2027, 1, 18), datetime(2027, 1, 15, 17, tzinfo=UTC)))
P
  git add config/sombra/congelado.json
  git commit --quiet -m "congelada"
  git tag "$frozen"
)
sudo git -c safe.directory='*' -C /srv/origen.git fetch --quiet /tmp/congela \
  "refs/tags/v0.0.0-ci-*:refs/tags/v0.0.0-ci-*"
sudo chown -R ubuntu:ubuntu /srv/origen.git

say "a daily toma, made at its hour"
rm -rf "$fake" && mkdir -p "$fake"
touch "$fake/peticiones.jsonl"
python3 ci/kraken_falso.py "$fake" 8082 &
server=$!
trap ends EXIT
sudo install -d -m 0755 /opt/prueba
sudo tee /opt/prueba/diaria.py >/dev/null <<'P'
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

from kbot.sombra import captura

captura.FUTUROS = "http://127.0.0.1:8082/futuros"
captura.CONTADO = "http://127.0.0.1:8082/contado"
captura.ESPERA = 0.0
ahead = datetime.fromisoformat(f"{sys.argv[1]}T00:03:40+00:00") - datetime.now(UTC)


async def toma():
    async with httpx.AsyncClient(trust_env=False) as client:
        return await captura.captura(
            Path("/var/lib/kbot-sombra"), "diaria", client, ahora=lambda: datetime.now(UTC) + ahead
        )


line = asyncio.run(toma())
assert line["fin"] == "entera" and line["buenas"] == line["peticiones"], line
P
daily() { # <day> <--wait or --no-block>: as the user of the capture, and with its code
  sudo systemd-run --quiet "$2" --collect --unit=prueba-diaria -p DynamicUser=yes \
    -p User=kbot-sombra -p StateDirectory=kbot-sombra -p StateDirectoryMode=0755 \
    -p Environment=PYTHONPATH=/opt/kbot-sombra/src "$python" /opt/prueba/diaria.py "$1"
}
daily 2027-01-17 --wait
# Everything of the units, and the same program: only the addresses are those of this machine, and
# the hour that it is here has no part.
sudo tee /opt/prueba/lector.py >/dev/null <<'P'
from kbot.sombra import captura

captura.FUTUROS = "http://127.0.0.1:8082/futuros"
from kbot.sombra import calienta

calienta.TOMAS = ()
raise SystemExit(calienta.main())
P
for which in baja decide; do
  sudo install -d -m 0755 "/etc/systemd/system/kbot-sombra-$which.service.d"
  sed -n 's#^ExecStart=\(.*\) -m kbot.sombra.calienta#ExecStart=\n&\nExecStart=\1 /opt/prueba/lector.py#p' \
    "deploy/systemd/kbot-sombra-$which.service" | sed '/-m kbot/d; 1i [Service]' |
    sudo tee "/etc/systemd/system/kbot-sombra-$which.service.d/prueba.conf"
done
sudo install -m 0755 deploy/install/17_lector.sh /root/17_lector.sh
instala() { (cd / && sudo bash /root/17_lector.sh "$1"); }

say "17_lector.sh without the freeze: nothing is installed nor asked for"
before="$(asked)"
if instala v0.0.0-ci-aprobada; then stop "it is not frozen"; fi
[[ "$(asked)" == "$before" ]] || stop "it has asked"
[[ ! -e /etc/systemd/system/kbot-sombra-decide.service ]] || stop "its units are there"
sudo test ! -e "$past" || stop "its folder is there"

say "while a toma asks, the reader does not, and leaves nothing"
touch "$fake/calla"
before="$(asked)"
daily 2027-01-18 --no-block
for _ in {1..300}; do
  (($(asked) > before)) && break
  sleep 0.1
done
(($(asked) == before + 1)) || stop "the toma did not begin"
if instala "$frozen"; then stop "two were asking at once"; fi
journal | grep -F "otra toma está preguntando" || stop "it failed for something else"
[[ "$(history_asked)" == 0 ]] || stop "it has asked"
sudo test ! -e "$past/reserva.json" || stop "it has a reservation"
sudo systemctl kill --signal=KILL prueba-diaria.service
while [[ "$(systemctl is-active prueba-diaria.service || true)" == *ing ]]; do sleep 0.2; done
rm "$fake/calla"
sudo systemctl reset-failed kbot-sombra-baja.service

say "17_lector.sh, twice: it can be repeated, and the history is asked for once"
for _ in 1 2; do
  instala "$frozen"
  systemctl is-active kbot-sombra-decide.timer
  systemctl is-enabled kbot-sombra-decide.timer
  [[ "$(history_asked)" == 5 ]] || stop "the beginning of each contract, once: $(history_asked)"
done
systemctl show -P NextElapseUSecRealtime kbot-sombra-decide.timer
refused "la historia ya está bajada" kbot-sombra-baja.service
[[ "$(what_came_out)" == "|" ]] || stop "before the start there is nothing to decide"

say "each day is decided once, and nothing else comes out"
daily 2027-01-18 --wait
sudo systemctl start kbot-sombra-decide.service
[[ "$(what_came_out)" == "2027-01-18 | 2027-01-18" ]] || stop "the first day: $(what_came_out)"
daily 2027-01-19 --wait
for _ in 1 2; do
  sudo systemctl start kbot-sombra-decide.service
  [[ "$(what_came_out)" == "2027-01-18 2027-01-19 | 2027-01-18" ]] ||
    stop "the second day: $(what_came_out)"
done

say "nobody else opens the history"
[[ -z "$(sudo find "$past" -perm /077)" ]] || stop "others may open it"
for user in ubuntu nobody kbot_ingest; do
  if sudo -u "$user" ls "$past" 2>/dev/null; then stop "$user lists it"; fi
  if sudo -u "$user" cat "$past/historia.jsonl.gz" 2>/dev/null; then stop "$user reads it"; fi
done
# Not even where it is put before the eyes of the user of the capture.
if sudo systemd-run --quiet --pipe --wait --collect --unit=prueba-otra -p DynamicUser=yes \
  -p User=kbot-sombra -p StateDirectory=kbot-sombra -p StateDirectoryMode=0755 \
  -p BindReadOnlyPaths="$past" /usr/bin/cat "$past/historia.jsonl.gz" >/tmp/visto; then
  stop "the user of the capture reads it"
fi
[[ ! -s /tmp/visto ]] || stop "the user of the capture has read something"

say "what each one can reach"
sudo tee /opt/prueba/dentro.py >/dev/null <<'P'
import os, socket, sys

QUE, VE = sys.argv[1], sys.argv[2].split(",")
CAPTURA = "/var/lib/kbot-sombra"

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
if (ve := sorted(os.listdir("/var/lib/private"))) != VE:
    sys.exit(f"ve otras carpetas: {ve}")
print("ok: ve", ve, flush=True)
dias = sorted(os.listdir(CAPTURA))
falla("escribir en las capturas", lambda: open(f"{CAPTURA}/{dias[-1]}/x", "w"))
falla("borrar una captura", lambda: os.unlink(f"{CAPTURA}/{dias[-1]}/indice.jsonl"))
falla("cambiar su propio código", lambda: open("/opt/kbot-lector/x", "w"))
falla("escribir al lado de su carpeta", lambda: open("/var/lib/x", "w"))
falla("ver los metadatos", lambda: socket.create_connection(("169.254.169.254", 80), 3))
falla("entrar en la red privada", lambda: socket.create_connection(("10.0.0.1", 22), 3))
if QUE == "decide":
    falla("llegar a Kraken", lambda: socket.create_connection(("127.0.0.1", 8082), 3))
    falla("salir a internet", lambda: socket.create_connection(("1.1.1.1", 443), 3))
else:
    socket.create_connection(("127.0.0.1", 8082), 3).close()
    print("ok: llega a Kraken")
P
for which in baja decide; do
  sees=kbot-sombra,kbot-sombra-lector
  [[ "$which" == baja ]] || sees=kbot-sombra,kbot-sombra-decide,kbot-sombra-lector
  sed "s#^ExecStart=.*#ExecStart=/usr/bin/python3 /opt/prueba/dentro.py $which $sees#" \
    "deploy/systemd/kbot-sombra-$which.service" |
    sudo tee "/etc/systemd/system/prueba-$which.service" >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl start "prueba-$which.service"
  sudo journalctl --sync
  sudo journalctl --no-pager -o cat -u "prueba-$which.service" -n 40 | grep '^ok:'
done

say "another version does not decide"
echo "VOL_A = 0.3" | sudo tee -a /opt/kbot-lector/src/kbot/sombra/senales.py >/dev/null
refused "no es la versión 'v0.0.0-ci-aprobada': src/kbot/sombra/senales.py" \
  kbot-sombra-decide.service
instala "$frozen" && stop "the clone is not that of its tag"
sudo -u ubuntu -H git -C /opt/kbot-lector checkout --quiet -- src/kbot/sombra/senales.py
instala "$frozen"
[[ "$(what_came_out)" == "2027-01-18 2027-01-19 | 2027-01-18" ]] || stop "the same: $(what_came_out)"

say "the way back"
sudo systemctl disable --now kbot-sombra-decide.timer
sudo rm -r /etc/systemd/system/prueba-{baja,decide}.service \
  /etc/systemd/system/kbot-sombra-{baja,decide}.service.d /opt/prueba /tmp/congela /tmp/visto
sudo systemctl daemon-reload
say "well"

#!/usr/bin/env bash
# kbot, 02 §12.9.3: the reader of the portfolio that is followed without money, in its own clone and
# with the packages of Kraken's recorder. It asks once for the past that it needs, and from then on
# it decides each day, without network. It touches no base and restarts nothing. The capture
# (16_sombra.sh) has to be on since a midnight before, and the tag is that of the commit which
# freezes the portfolio (config/sombra/congelado.json). Run as root, from a copy of this file:
#
#   sudo bash /root/17_lector.sh <tag>
#
# The first time it may take 40 minutes, as it does not ask when a toma is due. It can be repeated:
# what is already there is not asked for again. To go back: systemctl disable --now
# kbot-sombra-decide.timer. What was decided stays in /var/lib/kbot-sombra-decide.
set -euo pipefail
shopt -s inherit_errexit

if [[ $EUID -ne 0 ]]; then
  echo "run as root" >&2
  exit 1
fi
tag="${1:?tag approved by the owner}"
kraken=/opt/kbot-kraken
repo=/opt/kbot-lector
captures=/var/lib/private/kbot-sombra
history=/var/lib/private/kbot-sombra-lector
decided=/var/lib/private/kbot-sombra-decide
timer=kbot-sombra-decide.timer
units=(kbot-sombra-baja.service kbot-sombra-decide.service "$timer")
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
grep -qs '"fuente": "diaria"' "$captures"/*/indice.jsonl || stop "there is no daily toma yet"
before="$(running)"

systemctl stop "$timer" 2>/dev/null || true
for which in baja decide; do # one at work ends by itself
  while [[ "$(systemctl is-active "kbot-sombra-$which.service" || true)" == *ing ]]; do sleep 1; done
done

install -d -o ubuntu -g ubuntu -m 0755 "$repo"
as_ubuntu git init --quiet "$repo"
if ! as_ubuntu git -C "$repo" remote get-url origin >/dev/null 2>&1; then
  as_ubuntu git -C "$repo" remote add origin "$(as_ubuntu git -C "$kraken" remote get-url origin)"
fi
as_ubuntu git -C "$repo" fetch --quiet --tags origin
as_ubuntu git -C "$repo" -c advice.detachedHead=false checkout --quiet "refs/tags/$tag"
[[ -z "$(as_ubuntu git -C "$repo" status --short)" ]] || stop "the clone has local changes"
cmp "$0" "$repo/deploy/install/17_lector.sh" || stop "this script is not that of $tag"
# The packages are those of the other clone: they have to be the ones this code was tested with.
cmp "$kraken/uv.lock" "$repo/uv.lock" || stop "the packages of $kraken are not those of $tag"
chmod -R o-w "$repo"
# It would refuse by itself, each time. Here, before anything of it is installed.
as_ubuntu env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo/src" "$kraken/.venv/bin/python" -c \
  'from kbot.sombra import congelado; print(congelado.lee())' || stop "$tag is not a frozen version"

install -o root -g root -m 0644 "${units[@]/#/$repo/deploy/systemd/}" /etc/systemd/system/
systemd-analyze verify "${units[@]/#//etc/systemd/system/}"
systemctl daemon-reload
if ! grep -qs '"estado": "completada"' "$history/reserva.json"; then
  echo "the history: it may take 40 minutes"
  systemctl start kbot-sombra-baja.service
fi
systemctl start kbot-sombra-decide.service
grep -qs '"fuente": "decide"' "$decided"/*/indice.jsonl || stop "nothing was decided"
systemctl enable --now "$timer"
[[ "$(running)" == "$before" ]] || stop "something else is not as it was: $(running)"
echo "== done: the reader is installed at $tag, and on"

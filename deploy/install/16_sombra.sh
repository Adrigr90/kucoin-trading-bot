#!/usr/bin/env bash
# kbot, 02 §12.9.4: the capture of Kraken's public offers, for the portfolio that is followed
# without money, in its own clone and with the packages of Kraken's recorder. It touches no base and
# restarts nothing. Not before 14 Jan 2027: it asks from the same address as the recorder, whose
# window of k1 ends then. Run as root, from a copy of this file:
#
#   sudo bash /root/16_sombra.sh <tag>
#
# It can be repeated. To go back: systemctl disable --now kbot-sombra-horaria.timer
# kbot-sombra-diaria.timer. What was captured stays in /var/lib/kbot-sombra.
set -euo pipefail
shopt -s inherit_errexit

if [[ $EUID -ne 0 ]]; then
  echo "run as root" >&2
  exit 1
fi
tag="${1:?tag approved by the owner}"
kraken=/opt/kbot-kraken
repo=/opt/kbot-sombra
state=/var/lib/kbot-sombra
timers=(kbot-sombra-horaria.timer kbot-sombra-diaria.timer)
units=("kbot-sombra@.service" "${timers[@]}")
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

# A toma that is at work ends by itself, in 8 minutes at most.
systemctl stop "${timers[@]}" 2>/dev/null || true
for which in horaria diaria; do
  while [[ "$(systemctl is-active "kbot-sombra@$which.service" || true)" == *ing ]]; do sleep 1; done
done

install -d -o ubuntu -g ubuntu -m 0755 "$repo"
as_ubuntu git init --quiet "$repo"
if ! as_ubuntu git -C "$repo" remote get-url origin >/dev/null 2>&1; then
  as_ubuntu git -C "$repo" remote add origin "$(as_ubuntu git -C "$kraken" remote get-url origin)"
fi
as_ubuntu git -C "$repo" fetch --quiet --tags origin
as_ubuntu git -C "$repo" -c advice.detachedHead=false checkout --quiet "refs/tags/$tag"
[[ -z "$(as_ubuntu git -C "$repo" status --short)" ]] || stop "the clone has local changes"
cmp "$0" "$repo/deploy/install/16_sombra.sh" || stop "this script is not that of $tag"
# The packages are those of the other clone: they have to be the ones this code was tested with.
cmp "$kraken/uv.lock" "$repo/uv.lock" || stop "the packages of $kraken are not those of $tag"
chmod -R o-w "$repo"

install -o root -g root -m 0644 "${units[@]/#/$repo/deploy/systemd/}" /etc/systemd/system/
systemd-analyze verify "${units[@]/#//etc/systemd/system/}"
systemctl daemon-reload
systemctl start kbot-sombra@horaria.service
[[ -s "$(find -L "$state" -name indice.jsonl | sort | tail -n 1)" ]] || stop "no line was written"
systemctl enable --now "${timers[@]}"
[[ "$(running)" == "$before" ]] || stop "something else is not as it was: $(running)"
echo "== done: the capture is installed at $tag, and on"

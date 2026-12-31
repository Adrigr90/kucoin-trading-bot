#!/usr/bin/env bash
# kbot, 02 §11.1: the recorder of headlines, in its own clone, with the packages of Kraken's. It
# touches no database and restarts nothing. Run as root, from a copy of this file:
#
#   sudo bash /root/13_titulares.sh <tag>
#
# It can be repeated. To go back: systemctl disable --now kbot-titulares.timer. The headlines
# stay in /var/lib/kbot-titulares.
set -euo pipefail
shopt -s inherit_errexit

if [[ $EUID -ne 0 ]]; then
  echo "run as root" >&2
  exit 1
fi
tag="${1:?tag approved by the owner}"
kraken=/opt/kbot-kraken
repo=/opt/kbot-titulares
state=/var/lib/kbot-titulares
as_ubuntu() { sudo -u ubuntu -H "$@"; }
stop() {
  echo "$*" >&2
  exit 1
}
cd /
[[ -x "$kraken/.venv/bin/python" ]] || stop "Kraken's recorder is not installed"
before="$(systemctl show svc-ingest.service svc-ingest-kraken.service -p InvocationID --value)"

systemctl stop kbot-titulares.timer kbot-titulares.service 2>/dev/null || true
install -d -o ubuntu -g ubuntu -m 0755 "$repo"
as_ubuntu git init --quiet "$repo"
if ! as_ubuntu git -C "$repo" remote get-url origin >/dev/null 2>&1; then
  as_ubuntu git -C "$repo" remote add origin "$(as_ubuntu git -C "$kraken" remote get-url origin)"
fi
as_ubuntu git -C "$repo" fetch --quiet --tags origin
as_ubuntu git -C "$repo" -c advice.detachedHead=false checkout --quiet "refs/tags/$tag"
[[ -z "$(as_ubuntu git -C "$repo" status --short)" ]] || stop "the clone has local changes"
cmp "$0" "$repo/deploy/install/13_titulares.sh" || stop "this script is not that of $tag"
# The packages are those of the other clone: they have to be the ones this code was tested with.
cmp "$kraken/uv.lock" "$repo/uv.lock" || stop "the packages of $kraken are not those of $tag"
chmod -R o-w "$repo"

install -o root -g root -m 0644 "$repo"/deploy/systemd/kbot-titulares.{service,timer} \
  /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/kbot-titulares.{service,timer}
systemctl daemon-reload
systemctl start kbot-titulares.service
[[ -s "$(find -L "$state" -name indice.jsonl | sort | tail -n 1)" ]] || stop "no line was written"
systemctl enable --now kbot-titulares.timer
[[ "$(systemctl show svc-ingest.service svc-ingest-kraken.service -p InvocationID --value)" == \
  "$before" ]] || stop "a recorder of prices was restarted"
echo "== done: the recorder of headlines is installed at $tag"

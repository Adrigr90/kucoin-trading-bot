#!/usr/bin/env bash
# kbot, stage F5-K2d (02 §7.8.8 and §7.12.8): the paper account of Kraken on the server, by phases,
# each one after the one before. Nothing of KuCoin's installation is touched (KI6). Run as root with
# Kraken's clone at the approved tag:
#
#   cd /opt/kbot-kraken/deploy/install
#   sudo bash 12_simulado_kraken.sh comprobar <tag> <tag of the recorder in use>
#   sudo bash 12_simulado_kraken.sh base
#   ... grabador, copias, servicios, cuenta and, two hours later, entradas
#
# Each phase can be run again: it looks at what there is and does what is left. It says that it
# ended in $state/<commit>/<phase>, and the next one asks for it, so all of them are of the same
# code. Nothing here goes back in the database: what goes back is the recorder, to its code of
# before (phase 3), and the four services, which are stopped (phase 6).
#
# The whole file is read before anything is done, because phase 3 may change the clone it is in.
# Each phase is called by its name, in main, and it is not seen from here.
# shellcheck disable=SC2317
set -euo pipefail

# The rehearsal gives other places (§7.8.8, «El ensayo»); the installation, none.
repo="${KBOT_REPO:-/opt/kbot-kraken}"
state="${KBOT_STATE:-/var/lib/kbot-simulado-kraken}"
etc="${KBOT_ETC:-/etc/kbot}"
units="${KBOT_UNITS:-/etc/systemd/system}"
socket="${KBOT_SOCKET:-/var/run/postgresql}"
port="${KBOT_PORT:-5434}"
database=kbot_kraken
data="${KBOT_DATA:-/srv/kbot/kraken}"
register="${KBOT_REGISTRO:-/var/lib/kbot-watchdog-kraken/registro}"
python="$repo/.venv/bin/python"

account=simulada-1
head=0013
# Fourteen days of the feed, twice over: what is measured in the rehearsal replaces it.
free_gib=30
recorder=svc-ingest-kraken.service
services=(svc-risk-kraken svc-broker-kraken svc-watchdog-kraken svc-strategy-kraken)
users=(kbot_risk kbot_broker kbot_watchdog kbot_strategy)
# What may write in the base, or in its copies, while it is changed.
busy=(kbot-archive-daily-kraken kbot-archive-prepare-kraken kbot-backup-kraken
  kbot-backup-globals-kraken kbot-ensayo-kraken kbot-upload-kraken)
# Every tool of the clone checks whose base it opens (KI1).
export KBOT_INSTANCIA=kraken
# git reads the clone, which is of the administrator, as in the units.
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0="$repo"

step() { printf '\n== %s\n' "$*"; }
stop() {
  echo "$*" >&2
  exit 1
}
as() {
  local user="$1"
  shift
  setpriv --reuid="$user" --regid="$user" --init-groups -- "$@"
}
sql_as() {
  local user="$1"
  shift
  as "$user" psql -X -v ON_ERROR_STOP=1 -At -h "$socket" -p "$port" -d "$database" "$@"
}
# Refused by the base because of who asks, and not because of anything else.
denied() {
  local said
  if said="$(sql_as "$1" -c "$2" 2>&1)"; then
    stop "allowed to $1, and it must not be: $2"
  fi
  if [[ "$said" != *"permission denied"* ]]; then
    stop "$1 could not, but not for its permissions: $2: $said"
  fi
}
alembic() {
  local url="postgresql+psycopg://postgres@/$database?host=$socket&port=$port"
  as postgres env KBOT_DB_ADMIN_URL="$url" \
    "$repo/.venv/bin/alembic" -c "$repo/alembic.ini" "$@"
}
owner() { as postgres "$python" -m kbot.propietario "$@"; }
commit() { git -C "$repo" rev-parse --verify 'HEAD^{commit}'; }

# phases ------------------------------------------------------------------------------------

begin() { # phase, phase before
  done_in="$state/$(commit)"
  if [[ -n "${2:-}" && ! -e "$done_in/$2" ]]; then
    stop "the phase «$2» of this code ($(commit)) has not ended"
  fi
  step "phase $1, at $(date -u +%FT%TZ)"
}
finish() {
  install -d -o root -g root -m 0755 "$done_in"
  date -u +%FT%TZ >"$done_in/$1.tmp"
  mv "$done_in/$1.tmp" "$done_in/$1"
  step "phase $1: done"
}
# Waits until the query of its input says t: what is waited for, seconds, and psql's arguments.
wait_for() {
  local what="$1" left="$2" query
  shift 2
  query="$(cat)"
  while [[ "$(sql_as postgres "$@" <<<"$query" 2>&1)" != "t" ]]; do
    if ((left <= 0)); then
      echo "not in time: $what" >&2
      return 1
    fi
    sleep 5
    left=$((left - 5))
  done
  echo "ok: $what"
}
idle() {
  local unit
  for unit in "${busy[@]}"; do
    case "$(systemctl is-active "$unit.service" || true)" in
      active | activating | deactivating) stop "$unit.service is running: wait for it" ;;
    esac
  done
}
quiet_hour() {
  local minute hour
  minute="$(date -u +%-M)"
  hour="$(date -u +%-H)"
  if ((hour == 23 || hour == 0)); then
    stop "not between 23:00 and 01:00 UTC: run it later"
  fi
  if ((minute >= 35)); then
    stop "not from :35 on: the hourly copy and its upload are near"
  fi
}

phase_comprobar() {
  local tag="${1:?the approved tag}" before="${2:?the tag of the recorder in use}" free
  begin comprobar
  if [[ "$(git -C "$repo" rev-parse --verify "refs/tags/$tag^{commit}")" != "$(commit)" ]]; then
    stop "the clone is not at $tag"
  fi
  git -C "$repo" rev-parse --verify --quiet "refs/tags/$before^{commit}" >/dev/null ||
    stop "there is no tag $before to go back to"
  if git -C "$repo" status --short | grep -q .; then
    stop "the clone has local changes"
  fi
  # The capture of the fees goes in its folder before, by hand: it is not in the repository.
  (cd "$repo" && "$python" -m kbot.procesos.configuracion --repositorio "$repo")

  step "the newest hot copy, verified in the bucket"
  "$python" - "$data/subidas/estado.json" "$data/backups" <<'PY'
import json, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

with open(sys.argv[1], encoding="utf-8") as file:
    state = json.load(file)
newest = max((p.name for p in Path(sys.argv[2]).glob("caliente-*")), default=None)
print(newest or "there is no hot copy", "- verified:", len(state["verificadas"]))
if newest is None or newest not in state["verificadas"]:
    sys.exit("the newest hot copy is not verified in the bucket")
at = datetime.strptime(newest, "caliente-%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
if at < datetime.now(timezone.utc) - timedelta(hours=13):
    sys.exit("the newest hot copy is older than two of its turns")
PY

  step "the space for the feed"
  free="$(df --output=avail -BG "$data" | tail -n 1 | tr -dc '0-9')"
  echo "$free GiB free in $data"
  if ((free < free_gib)); then
    stop "less than $free_gib GiB free"
  fi
  idle
  quiet_hour
  install -d -o root -g root -m 0755 "$done_in"
  printf '%s\n' "$before" >"$done_in/before"
  finish comprobar
}

# The timers that were on, once: when the phase is run again they are already off.
stop_timers() {
  if [[ ! -e "$done_in/timers" ]]; then
    systemctl list-units --type=timer --state=active --plain --no-legend 'kbot-*-kraken.timer' |
      awk '{print $1}' >"$done_in/timers.tmp"
    mv "$done_in/timers.tmp" "$done_in/timers"
  fi
  xargs -r systemctl stop <"$done_in/timers"
}
start_timers() { xargs -r systemctl start <"$done_in/timers"; }

phase_base() {
  begin base comprobar
  idle
  quiet_hour
  step "the timers of Kraken stop; the recorder goes on"
  stop_timers
  idle
  if [[ "$(alembic current 2>/dev/null)" != *"$head"* ]]; then
    step "a copy of before, and the global objects"
    systemctl start kbot-backup-kraken.service kbot-backup-globals-kraken.service
    step "the roles, and the migrations up to $head from the head that the base says"
    as postgres "$python" -m kbot.ops.bootstrap "$repo/sql/roles.sql"
    alembic upgrade "$head"
  fi
  if [[ "$(alembic current 2>/dev/null)" != *"$head"* ]]; then
    stop "the base is not at $head"
  fi
  as postgres "$python" -m kbot.ops.pgcheck --repo "$repo"
  systemctl is-active "$recorder" >/dev/null || stop "the recorder is not running"
  finish base
}

# The recorder of before writes in the base of now (Q10): it takes the clone back to it.
recorder_before() {
  local before
  before="$(<"$done_in/before")"
  echo "the recorder goes back to $before" >&2
  git -C "$repo" -c advice.detachedHead=false checkout --quiet "refs/tags/$before"
  sudo -u ubuntu -H env UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT="$repo/.venv" \
    uv sync --frozen --no-dev --directory "$repo"
  install -o root -g root -m 0644 "$repo/deploy/systemd/$recorder" "$units/"
  systemctl daemon-reload
  systemctl restart "$recorder"
  start_timers
  stop "the recorder is the one of $before again, over the base of now"
}
# What is recorded since it was started: batches of the feed, and candles of its 20 contracts.
recorded() {
  wait_for "a batch of the feed of the last ten seconds" 120 -v since="$1" <<'SQL' || return 1
SELECT count(*) > 0 FROM market.feed_batches
WHERE recorded_at > :'since'::timestamptz AND hasta > now() - interval '10 seconds'
SQL
  wait_for "candles of a minute of after the start" 300 -v since="$1" <<'SQL' || return 1
SELECT count(DISTINCT symbol) >= 20 FROM market.candles
WHERE series = 'last' AND open_time >= :'since'::timestamptz
SQL
}

phase_grabador() {
  local since cut
  begin grabador base
  if [[ "$(date -u +%-H)" == 23 || "$(date -u +%-H)" == 0 ]]; then
    stop "not between 23:00 and 01:00 UTC: run it later"
  fi
  step "the units that were already installed, as they are in this code"
  for unit in "$repo"/deploy/systemd/*-kraken*; do
    if [[ -e "$units/$(basename "$unit")" ]]; then
      install -o root -g root -m 0644 "$unit" "$units/"
    fi
  done
  systemctl daemon-reload
  # Away from the end of a candle: the minute that is lost is one, and not of five or fifteen.
  while (("$(date -u +%-M)" % 5 != 2 || "$(date -u +%-S)" > 20)); do sleep 1; done
  since="$(date -u +%FT%TZ)"
  systemctl restart "$recorder" || recorder_before
  recorded "$since" || recorder_before
  cut="$(sql_as postgres -v since="$since" <<'SQL'
SELECT coalesce(max(lost_to - lost_from), interval '0') FROM market.feed_batches
WHERE recorded_at > :'since'::timestamptz
SQL
)"
  echo "the feed was cut for $cut"
  start_timers
  finish grabador
}

phase_copias() {
  local since ended=0
  begin copias grabador
  step "the global objects with the new roles, and a hot copy of the new base"
  systemctl start kbot-backup-globals-kraken.service
  systemctl start kbot-backup-kraken.service
  step "it is restored, by sample and with test keys"
  since="$(date +%s)"
  systemctl start kbot-ensayo-kraken.service || ended=1
  journalctl --no-pager -o cat _SYSTEMD_UNIT=kbot-ensayo-kraken.service --since "@$since" | tail -n 5
  # The one of now, of a copy that it made itself, of this head: one of before does not count.
  "$python" -m kbot.restore comprobar --desde "$since" --cabeza "$head" || ended=1
  ((ended == 0)) || stop "the restore did not end well: no account yet"
  finish copias
}

phase_servicios() {
  local user unit capture new=()
  begin servicios copias
  step "a system user for each service, by peer, only with the group that reads the code"
  for user in "${users[@]}"; do
    if ! id "$user" >/dev/null 2>&1; then
      useradd --system --shell /usr/sbin/nologin --home-dir /nonexistent --no-create-home "$user"
    fi
    if [[ "$(id -nG "$user")" != "$user" ]]; then
      stop "$user belongs to other groups: $(id -nG "$user")"
    fi
  done
  step "the capture of the fees, that they read"
  # Only that of its configuration: there may be others beside it, of the other installation.
  capture="$("$python" - "$repo/config/procesos-kraken.json" <<'PY'
import json, sys
from pathlib import PurePosixPath

with open(sys.argv[1], encoding="utf-8") as file:
    folder = PurePosixPath(json.load(file)["riesgo"]["captura"])
if folder.parent != PurePosixPath("/etc/kbot"):
    sys.exit(f"the capture is not in /etc/kbot: {folder}")
print(folder.name)
PY
)"
  [[ -d "$etc/$capture" ]] || stop "there is no $etc/$capture"
  chown -R root:kbot "$etc/$capture"
  chmod -R u=rwX,g=rX,o= "$etc/$capture"
  step "their units, without starting them"
  for unit in "${services[@]/%/.service}" kbot-alerta-kraken@.service \
    kbot-resumen-kraken.service kbot-resumen-kraken.timer kbot-netcheck-kraken@.service \
    kbot-contraste-tasas-kraken.service kbot-contraste-kraken.service kbot-contraste-kraken.timer; do
    install -o root -g root -m 0644 "$repo/deploy/systemd/$unit" "$units/$unit"
    new+=("$units/$unit")
  done
  systemctl daemon-reload
  systemd-analyze verify --man=no --generators=no "${new[@]}"
  identities
  finish servicios
}

# What each one can and cannot do, with the real users (F5-A11). It is run again at the end of the
# window of 72 h (V6): sudo bash 12_simulado_kraken.sh identidades
identities() {
  local user others
  step "what each identity can and cannot do"
  for user in "${users[@]}"; do
    systemctl start "kbot-netcheck-kraken@$user.service" || stop "$user is not isolated from the network"
    [[ "$(sql_as "$user" -c 'SELECT current_user')" == "$user" ]]
    denied "$user" "UPDATE trading.paper_accounts SET name = name"
    denied "$user" "DELETE FROM trading.paper_accounts"
    denied "$user" "UPDATE config.strategy_versions SET family = family"
    denied "$user" "TRUNCATE market.candles"
    denied "$user" "SELECT trading.open_account('x', 1)"
    denied "$user" "SELECT ops.owner_halt(1, false, 'x')"
    others="$(sql_as postgres -v who="$user" <<'SQL'
SELECT string_agg(p.oid::regprocedure::text, ', ')
FROM pg_proc p JOIN (VALUES
    ('trading', 'authorize', 'kbot_risk'), ('trading', 'record_evaluation', 'kbot_risk'),
    ('trading', 'consume', 'kbot_broker'), ('trading', 'record_step', 'kbot_broker'),
    ('ops', 'watchdog_act', 'kbot_watchdog'), ('market', 'record_quiet', 'kbot_ingest')
) AS f (space, name, whose) ON p.pronamespace = f.space::regnamespace AND p.proname = f.name
WHERE f.whose <> :'who' AND has_function_privilege(:'who', p.oid, 'EXECUTE')
SQL
)"
    [[ -z "$others" ]] || stop "$user can call what is of another: $others"
    echo "ok: $user"
  done
}

stop_services() {
  local back=() i
  for ((i = ${#services[@]} - 1; i >= 0; i--)); do back+=("${services[i]}.service"); done
  systemctl disable --now "${back[@]}" kbot-resumen-kraken.timer kbot-contraste-kraken.timer || true
}

phase_cuenta() {
  local hold number since service
  begin cuenta servicios
  since="$(date -u +%FT%TZ)"
  step "the partitions of the turns, the hold of the feed and the account, which is born paused"
  systemctl start kbot-archive-prepare-kraken.service
  if [[ ! -e "$done_in/hold" ]]; then
    sql_as postgres -F $'\n' <<<"SELECT gen_random_uuid(), to_char(now() AT TIME ZONE 'UTC',
      'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')" >"$done_in/hold.tmp"
    mv "$done_in/hold.tmp" "$done_in/hold"
  fi
  { read -r hold && read -r from; } <"$done_in/hold"
  owner conservar --desde "$from" --retencion "$hold" --confirmo "${hold:0:8}"
  owner abrir "$account" --capital 10000 --confirmo "$account"
  number="$(sql_as postgres -v name="$account" <<'SQL'
SELECT paper_account_id FROM trading.paper_accounts WHERE name = :'name'
SQL
)"
  [[ "$number" =~ ^[0-9]+$ ]] || stop "there is no account $account"
  printf 'KBOT_CUENTA=%s\n' "$number" >"$etc/procesos-kraken.env.tmp"
  chmod 0644 "$etc/procesos-kraken.env.tmp"
  mv "$etc/procesos-kraken.env.tmp" "$etc/procesos-kraken.env"

  step "the four services, one after the other"
  for service in "${services[@]}"; do
    if ! systemctl enable --now "$service.service"; then
      stop_services
      stop "$service did not start: the account goes on paused, and without operations"
    fi
  done
  if ! alive "$number" "$since"; then
    stop_services
    stop "the four are stopped: the account goes on paused, and without operations"
  fi
  systemctl enable --now kbot-resumen-kraken.timer kbot-contraste-kraken.timer
  owner estado "$account"
  finish cuenta
}
alive() { # account, since when
  wait_for "the beats of the three services" 180 -v paper="$1" -v since="$2" <<'SQL' || return 1
SELECT count(DISTINCT service) = 3 FROM ops.heartbeats
WHERE paper_account_id = :paper AND beat_at > greatest(:'since', now() - interval '1 minute')
SQL
  wait_for "the reconciled start of svc-risk" 180 -v paper="$1" -v since="$2" <<'SQL' || return 1
SELECT EXISTS (SELECT FROM ops.sessions s JOIN ops.startups u USING (run_id)
WHERE s.paper_account_id = :paper AND s.started_at > :'since' AND u.ready)
SQL
  wait_for "an evaluation with the set adopted" 300 -v paper="$1" -v since="$2" <<'SQL' || return 1
SELECT EXISTS (SELECT FROM trading.risk_evaluations e JOIN trading.parameter_sets p
    ON p.paper_account_id = e.paper_account_id AND p.body_sha256 = e.parameters_sha256
WHERE e.paper_account_id = :paper AND e.evaluated_at > :'since')
SQL
}

phase_entradas() {
  local explained="${1:-}" number opened alerts
  begin entradas cuenta
  opened="$(<"$done_in/cuenta")"
  if (($(date +%s) - $(date -d "$opened" +%s) < 7200)); then
    stop "the account is of $opened: two hours of it have to be seen before"
  fi
  number="$(sed -n 's/^KBOT_CUENTA=//p' "$etc/procesos-kraken.env")"
  systemctl is-active "${services[@]/%/.service}" >/dev/null || stop "not all of them are running"
  step "the alerts since the account was opened"
  alerts="$(sql_as postgres -v paper="$number" <<'SQL'
SELECT recorded_at, dedupe_key, payload FROM ops.events
WHERE paper_account_id = :paper AND kind = 'alerta' ORDER BY seq
SQL
)"
  alerts+="$(find "$register" -name '*.jsonl' -newermt "$opened" \
    -exec grep -h '"alerta"' {} + || true)"
  if [[ -n "$alerts" && -z "$explained" ]]; then
    echo "$alerts"
    stop "with alerts, their explanation has to be given: entradas '<why>'"
  fi
  owner quitar-pausa "$account" --causa "empieza el simulado${explained:+: $explained}" \
    --confirmo "$account"
  finish entradas
}

main() {
  if [[ $EUID -ne 0 ]]; then
    stop "run as root (sudo)"
  fi
  cd "$repo"
  local phase="${1:-}"
  case "$phase" in
    comprobar | base | grabador | copias | servicios | cuenta | entradas)
      shift
      "phase_$phase" "$@"
      ;;
    identidades) identities ;;
    *) stop "phases: comprobar, base, grabador, copias, servicios, cuenta, entradas" ;;
  esac
}

main "$@"
exit

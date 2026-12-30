"""The phases of ``deploy/install/10_simulado.sh`` (02 §7.8.8) with everything that it calls put in
the place of the real one: what it does, in which order, and what it leaves when something fails.
The real commands are for the rehearsal on the server; the queries, for ``test_instalacion_db``.

Rules, as "GI<n> | what failed":
  GI1 no phase begins before the end of the one before, of the same code;
  GI2 each phase does what it has to, in its order, and can be run again;
  GI3 the base is copied before it is changed, and never goes back;
  GI4 a recorder that does not record goes back to its code, and the timers with it;
  GI5 the four services do not go on if one fails, and the account stays paused;
  GI6 the entries are only opened after two hours, and with each alert explained.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy" / "install" / "10_simulado.sh"
PHASES = ("comprobar", "base", "grabador", "copias", "servicios", "cuenta", "entradas")
SERVICES = ("svc-risk", "svc-broker", "svc-watchdog", "svc-strategy")
# Each command writes its line in $HERE/log and answers what is in $HERE/say, by its name.
FAKE = r"""#!/usr/bin/env bash
me="$(basename "$0")"
all="$me $*"
fails() { grep -qxF -- "$1" "$HERE/fails" 2>/dev/null; }
case "$me" in
  setpriv)
    export AS="${1#--reuid=}"
    while [[ "$1" != -- ]]; do shift; done
    shift
    exec "$@"
    ;;
  sudo)
    while [[ "$1" != env ]]; do shift; done
    exec "$@"
    ;;
  date)
    case "$*" in
      *%-H) echo "${HOUR:-10}" ;;
      *%-M) echo "${MINUTE:-12}" ;;
      *%-S) echo 5 ;;
      *) exec "$REAL_DATE" "$@" ;;
    esac
    exit
    ;;
  sleep) exit 0 ;;
  install)
    given=()
    while (($#)); do
      case "$1" in -o | -g) shift 2 ;; *) given+=("$1"); shift ;; esac
    done
    exec "$REAL_INSTALL" "${given[@]}"
    ;;
  df) printf 'Avail\n%sG\n' "${FREE:-79}"; exit ;;
  id)
    if [[ "$1" == -nG ]]; then echo "$2"; else [[ -e "$HERE/users/$1" ]]; fi
    exit
    ;;
  psql)
    input="$*"
    [[ " $* " == *" -c "* ]] || input+=" $(cat)"
    input="${input//$'\n'/ }"
    case "$input" in
      *"SELECT current_user") echo "$AS" ;;
      *TRUNCATE* | *DELETE* | *UPDATE* | *open_account\(* | *owner_halt\(*)
        echo "ERROR: permission denied" >&2
        exit 1
        ;;
      *has_function_privilege*) echo ;;
      *lost_from*) echo 00:00:07 ;;
      *gen_random_uuid*)
        printf '%s\n' 7f0c1f0e-3f0d-4a57-9c42-0d5a3a1b2c3d 2026-12-30T10:00:00Z
        ;;
      *"SELECT paper_account_id"*) echo 1 ;;
      *"SELECT recorded_at, dedupe_key"*) cat "$HERE/alerts" 2>/dev/null ;;
      *candle_readings*) fails readings && echo f || echo t ;;
      *) echo t ;;
    esac
    exit
    ;;
esac
echo "$all" >>"$HERE/log"
case "$all" in
  "useradd "*) touch "$HERE/users/${*: -1}" ;;
  "systemctl list-units"*) sed 's/$/ loaded active waiting/' "$HERE/timers" ;;
  "systemctl is-active"*) [[ "$*" == *svc-* ]] && echo active || { echo inactive; exit 3; } ;;
esac
if fails "$all"; then exit 1; fi
"""
PYTHON = r"""#!/usr/bin/env bash
if [[ "$1" == - ]]; then exec "$REAL_PYTHON" "$@"; fi
echo "python $*" >>"$HERE/log"
! grep -qxF -- "python $*" "$HERE/fails" 2>/dev/null
"""
ALEMBIC = r"""#!/usr/bin/env bash
echo "alembic ${*:3}" >>"$HERE/log"
if grep -qxF -- "alembic ${*:3}" "$HERE/fails" 2>/dev/null; then exit 1; fi
case "$3" in current) cat "$HERE/head" ;; upgrade) echo "$4" >"$HERE/head" ;; esac
"""
FAKES = (
    *("setpriv", "sudo", "date", "sleep", "install", "df", "id", "psql", "useradd", "chown"),
    *("systemctl", "systemd-analyze", "journalctl", "uv"),
)


def check(rule: str, good: bool, what: str) -> None:
    if not good:
        raise AssertionError(f"{rule} | {what}")


@dataclass
class Servidor:
    here: Path
    repo: Path
    env: dict[str, str]
    said: str = ""
    before: int = 0
    given: dict[str, tuple[str, ...]] = field(default_factory=lambda: {"comprobar": ("v2", "v1")})

    def fails(self, *lines: str) -> None:
        (self.here / "fails").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run(self, phase: str, *given: str, **env: str) -> int:
        log = self.here / "log"
        self.before = len(self.lines()) if log.exists() else 0
        done = subprocess.run(
            [
                shutil.which("bash") or "bash",
                str(self.repo / "deploy" / "install" / SCRIPT.name),
                phase,
                *given,
            ],
            env=self.env | env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.said = done.stdout + done.stderr
        return done.returncode

    def lines(self) -> list[str]:
        return (self.here / "log").read_text(encoding="utf-8").splitlines()

    def last(self) -> list[str]:
        """What the last phase did."""
        return self.lines()[self.before :]

    def git(self, *given: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *given], check=True, capture_output=True, text=True
        ).stdout.strip()

    def until(self, last: str) -> None:
        for phase in PHASES[: PHASES.index(last) + 1]:
            given = self.given.get(phase, ())
            check("GI2", self.run(phase, *given) == 0, f"{phase} ended badly:\n{self.said}")

    def in_order(self, *wanted: str) -> None:
        found = iter(self.last())
        for want in wanted:
            check("GI2", any(line.startswith(want) for line in found),
                  f"«{want}» is not there, or not in its place: {self.last()}")  # fmt: skip


@pytest.fixture
def servidor(tmp_path: Path) -> Iterator[Servidor]:
    for name in ("bash", "git", "install", "xargs"):
        if shutil.which(name) is None:
            pytest.skip(f"{name} not installed")
    here, repo = tmp_path / "here", tmp_path / "kbot"
    fakes = here / "bin"
    for folder in (fakes, here / "users", here / "units", here / "etc" / "captura_v3"):
        folder.mkdir(parents=True)
    for name in FAKES:
        (fakes / name).write_text(FAKE, encoding="utf-8", newline="\n")
    (here / "timers").write_text("kbot-backup.timer\nkbot-upload.timer\n", encoding="utf-8")
    (here / "head").write_text("0005 (head)\n", encoding="utf-8")
    (here / "log").touch()
    copy = here / "data" / "externo" / "privado"
    copy.mkdir(parents=True)
    disk = {"ultima_sin_errores": datetime.now(UTC).isoformat(), "punto": {"copia": "c1"}}
    (copy / "estado.json").write_text(json.dumps({"discos": {"d1": disk}}), encoding="utf-8")
    for part in ("deploy/install", "deploy/systemd"):
        shutil.copytree(REPO / part, repo / part)
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count("$EUID -ne 0") == 1
    (repo / "deploy" / "install" / SCRIPT.name).write_text(
        text.replace("$EUID -ne 0", "0 -ne 0"), encoding="utf-8", newline="\n"
    )
    tools = repo / ".venv" / "bin"
    tools.mkdir(parents=True)
    (tools / "python").write_text(PYTHON, encoding="utf-8", newline="\n")
    (tools / "alembic").write_text(ALEMBIC, encoding="utf-8", newline="\n")
    for tool in (*fakes.iterdir(), *tools.iterdir()):
        tool.chmod(0o755)
    (repo / ".gitignore").write_text(".venv\n", encoding="utf-8")
    env = dict(os.environ)
    env |= {
        "HERE": here.as_posix(), "KBOT_REPO": repo.as_posix(),
        "KBOT_STATE": (here / "state").as_posix(), "KBOT_ETC": (here / "etc").as_posix(),
        "KBOT_UNITS": (here / "units").as_posix(), "KBOT_DATA": (here / "data").as_posix(),
        "KBOT_REGISTRO": (here / "registro").as_posix(),
        "REAL_DATE": shutil.which("date") or "", "REAL_INSTALL": shutil.which("install") or "",
        "REAL_PYTHON": Path(sys.executable).as_posix(),
        "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}",
    }  # fmt: skip
    (here / "registro").mkdir()
    made = Servidor(here, repo, env)
    made.git("init", "-q")
    for tag in ("v1", "v2"):
        (repo / "version").write_text(tag, encoding="utf-8")
        made.git("add", "-A")
        made.git("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "-m", tag)
        made.git("tag", tag)
    shutil.copy(REPO / "deploy/systemd/svc-ingest.service", here / "units")
    yield made


def test_the_whole_installation(servidor: Servidor) -> None:
    servidor.until("base")
    servidor.in_order(
        "systemctl stop kbot-backup.timer kbot-upload.timer",
        "systemctl start kbot-backup-previa.service",
        "python -m kbot.ops.bootstrap", "alembic upgrade 0013", "python -m kbot.ops.pgcheck",
    )  # fmt: skip
    check("GI2", not any("start kbot-backup.timer" in x for x in servidor.last()),
          "the timers are back before the recorder")  # fmt: skip
    check("GI2", not any("svc-ingest" in x and "is-active" not in x for x in servidor.last()),
          "the recorder was touched with the base")  # fmt: skip
    check("GI2", servidor.run("grabador") == 0, servidor.said)
    servidor.in_order(
        "systemctl daemon-reload", "systemctl restart svc-ingest.service",
        "systemctl start kbot-backup.timer kbot-upload.timer",
    )  # fmt: skip
    check("GI2", servidor.run("copias") == 0, servidor.said)
    servidor.in_order(
        "systemctl start kbot-backup-globals.service", "systemctl start kbot-backup.service",
        "systemctl start kbot-ensayo.service", "python -m kbot.restore comprobar",
    )  # fmt: skip
    check("GI2", servidor.run("servicios") == 0, servidor.said)
    started = [x for x in servidor.last() if "enable" in x or x.startswith("systemctl start svc")]
    check("GI2", not started, f"a service was started without an account: {started}")
    check("GI2", servidor.run("cuenta") == 0, servidor.said)
    servidor.in_order(
        "systemctl start kbot-archive-prepare.service", "python -m kbot.propietario conservar",
        "python -m kbot.propietario abrir simulada-1 --capital 10000 --confirmo simulada-1",
        *(f"systemctl enable --now {name}.service" for name in SERVICES),
        "systemctl enable --now kbot-resumen.timer",
    )  # fmt: skip
    env = (servidor.here / "etc" / "procesos.env").read_text(encoding="utf-8")
    check("GI2", env == "KBOT_CUENTA=1\n", f"the environment is {env!r}")
    check("GI5", not any("quitar-pausa" in x for x in servidor.lines()), "the pause was removed")


def test_each_phase_asks_for_the_one_before(servidor: Servidor) -> None:
    for before, phase in pairwise(PHASES):
        check("GI1", servidor.run(phase) != 0, f"{phase} began without {before}")
        check("GI1", f"«{before}»" in servidor.said, f"{phase} says {servidor.said!r}")
        check("GI1", not servidor.last(), f"{phase} did {servidor.last()}")
    servidor.until("base")
    servidor.git("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "--allow-empty",
                 "-m", "otro")  # fmt: skip
    check("GI1", servidor.run("grabador") != 0, "it went on with another code")


@pytest.mark.parametrize(
    ("given", "env"),
    [
        (("v1", "v1"), {}),
        (("v2", "v0"), {}),
        (("v2", "v1"), {"FREE": "20"}),
        (("v2", "v1"), {"HOUR": "23"}),
        (("v2", "v1"), {"MINUTE": "41"}),
    ],
)
def test_what_stops_it_before_it_begins(
    servidor: Servidor, given: tuple[str, str], env: dict[str, str]
) -> None:
    check("GI1", servidor.run("comprobar", *given, **env) != 0, f"accepted: {given} {env}")
    check("GI1", servidor.run("base") != 0, "and the next one began")


def test_a_copy_that_is_not_outside_stops_it(servidor: Servidor) -> None:
    state = servidor.here / "data" / "externo" / "privado" / "estado.json"
    good = state.read_text(encoding="utf-8")
    for bad in (good.replace("20", "19", 1), good.replace('{"copia": "c1"}', "null")):
        state.write_text(bad, encoding="utf-8")
        check("GI1", servidor.run("comprobar", "v2", "v1") != 0, f"accepted: {bad}")


def test_a_migration_that_fails_is_taken_up_again(servidor: Servidor) -> None:
    servidor.until("comprobar")
    servidor.fails("alembic upgrade 0013")
    check("GI3", servidor.run("base") != 0, "it went on")
    check("GI3", not any("downgrade" in x for x in servidor.lines()), "the base went back")
    check("GI3", servidor.run("grabador") != 0, "the recorder was changed")
    servidor.fails()
    (servidor.here / "timers").write_text("", encoding="utf-8")  # they are already off
    check("GI2", servidor.run("base") == 0, servidor.said)
    check("GI2", servidor.run("base") == 0, servidor.said)
    done = [x for x in servidor.last() if "upgrade" in x or x.startswith("systemctl start")]
    check("GI3", not done, f"with the base ready it did {done}")
    check("GI2", servidor.run("grabador") == 0, servidor.said)
    servidor.in_order("systemctl start kbot-backup.timer kbot-upload.timer")


@pytest.mark.parametrize("what", ["systemctl restart svc-ingest.service", "readings"])
def test_a_recorder_that_does_not_record_goes_back(servidor: Servidor, what: str) -> None:
    servidor.until("base")
    servidor.fails(what)
    check("GI4", servidor.run("grabador") != 0, "it went on")
    check("GI4", servidor.git("rev-parse", "HEAD") == servidor.git("rev-parse", "v1^{commit}"),
          "the clone is not at the code of before")  # fmt: skip
    if what == "readings":
        servidor.in_order(
            "systemctl restart svc-ingest.service", "uv sync",
            "systemctl restart svc-ingest.service",
            "systemctl start kbot-backup.timer kbot-upload.timer",
        )  # fmt: skip


@pytest.mark.parametrize("failed", SERVICES)
def test_the_four_stop_together(servidor: Servidor, failed: str) -> None:
    servidor.until("servicios")
    servidor.fails(f"systemctl enable --now {failed}.service")
    check("GI5", servidor.run("cuenta") != 0, "it went on")
    back = " ".join(f"{name}.service" for name in reversed(SERVICES))
    servidor.in_order(f"systemctl disable --now {back} kbot-resumen.timer")
    hold = (next((servidor.here / "state").iterdir()) / "hold").read_text(encoding="utf-8")
    servidor.fails()
    check("GI2", servidor.run("cuenta") == 0, servidor.said)
    again = f"python -m kbot.propietario conservar --desde {hold.split()[1]} --retencion"
    servidor.in_order(f"{again} {hold.split()[0]}")


def test_the_entries_wait_and_each_alert_is_explained(servidor: Servidor) -> None:
    servidor.until("cuenta")
    check("GI6", servidor.run("entradas") != 0, "it did not wait")
    ended = next((servidor.here / "state").iterdir()) / "cuenta"
    ended.write_text("2025-01-01T00:00:00Z\n", encoding="utf-8")
    (servidor.here / "alerts").write_text("algo\n", encoding="utf-8")
    check("GI6", servidor.run("entradas") != 0, "an alert without explanation")
    check("GI6", "algo" in servidor.said, "it does not say which one")
    check("GI6", not any("quitar-pausa" in x for x in servidor.lines()), "the pause was removed")
    check("GI6", servidor.run("entradas", "era esperable") == 0, servidor.said)
    servidor.in_order("python -m kbot.propietario quitar-pausa simulada-1 --causa empieza el")

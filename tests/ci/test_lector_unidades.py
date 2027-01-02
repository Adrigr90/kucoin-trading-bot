"""The units and the installer of the reader of the closed history (``02`` §12.9.3). What they do on
a machine with systemd is tested by ``ci/lector.sh``."""

from __future__ import annotations

import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from kbot.avisos.textos import nombre
from kbot.sombra import calienta, captura
from tests.ci.test_avisos_unidades import RAIZ, aislamiento, lee, lineas

BAJA, DECIDE = lineas("kbot-sombra-baja.service"), lineas("kbot-sombra-decide.service")
RELOJ = lineas("kbot-sombra-decide.timer")
GUION = lee("deploy/install/17_lector.sh")
RED = re.compile(r"PrivateNetwork=|RestrictAddressFamilies=|IPAddress(Deny|Allow)=")
HORA = re.compile(r"OnCalendar=\*-\*-\* (\*|\d\d):(\d\d):(\d\d) UTC")


def horas(lines: list[str]) -> set[timedelta]:
    """When a timer goes off, from the beginning of a day."""
    when = [HORA.fullmatch(x) for x in lines if x.startswith("OnCalendar=")]
    assert when and all(when)
    return {
        timedelta(hours=h, minutes=int(x[2]), seconds=int(x[3]))
        for x in when
        if x
        for h in (range(24) if x[1] == "*" else [int(x[1])])
    }


def test_the_download_is_isolated_as_the_recorder_of_headlines() -> None:
    assert aislamiento("kbot-sombra-baja.service") == aislamiento("kbot-titulares.service")


def test_who_decides_is_isolated_the_same_and_has_no_network() -> None:
    suyo, otro = (aislamiento(f"{x}.service") for x in ("kbot-sombra-decide", "kbot-titulares"))
    assert [x for x in suyo if not RED.match(x)] == [x for x in otro if not RED.match(x)]
    assert sorted(x for x in suyo if RED.match(x)) == [
        "IPAddressDeny=any", "PrivateNetwork=yes", "RestrictAddressFamilies=AF_UNIX",
    ]  # fmt: skip


@pytest.mark.parametrize("unit", [BAJA, DECIDE], ids=["baja", "decide"])
def test_both_see_the_captures_without_writing_and_neither_the_base_nor_a_key(
    unit: list[str],
) -> None:
    assert [x for x in unit if x.startswith("Bind")] == [
        "BindReadOnlyPaths=/var/lib/private/kbot-sombra"
    ]
    assert "InaccessiblePaths=/srv/kbot -/etc/kbot -/var/run/postgresql" in unit
    assert not any("redential" in x or "EnvironmentFile" in x for x in unit)
    assert not any(x.startswith("ReadWritePaths=") for x in unit)


@pytest.mark.parametrize("unit", [BAJA, DECIDE], ids=["baja", "decide"])
def test_both_are_the_same_dynamic_user_and_nobody_else_opens_its_folders(unit: list[str]) -> None:
    assert "DynamicUser=yes" in unit and "User=kbot-sombra-lector" in unit
    assert "StateDirectoryMode=0700" in unit and "UMask=0077" in unit
    assert "LimitCORE=0" in unit  # what was in the memory of one that breaks is not left anywhere
    assert not any(x.startswith(("Group=", "SupplementaryGroups=")) for x in unit)


def test_what_is_decided_is_kept_apart_from_the_history() -> None:
    (one,), (other,) = (
        [x for x in unit if x.startswith("StateDirectory=")] for unit in (BAJA, DECIDE)
    )
    assert one == "StateDirectory=kbot-sombra-lector"
    assert other == "StateDirectory=kbot-sombra-lector kbot-sombra-decide"


def test_each_one_does_its_order_with_the_code_of_its_clone() -> None:
    run = "ExecStart=/opt/kbot-kraken/.venv/bin/python -m kbot.sombra.calienta"
    given = "--historia /var/lib/kbot-sombra-lector --capturas /var/lib/kbot-sombra"
    assert [x for x in BAJA if x.startswith("Exec")] == [f"{run} baja {given}"]
    assert [x for x in DECIDE if x.startswith("Exec")] == [
        f"{run} decide {given} --salida /var/lib/kbot-sombra-decide"
    ]
    for unit in (BAJA, DECIDE):
        assert any(x.endswith("PYTHONPATH=/opt/kbot-lector/src") for x in unit)


def test_nothing_else_of_the_server_names_the_history_nor_its_user() -> None:
    """SB3: neither who captures, nor who keeps the account, nor any copy."""
    found = set[str]()
    for folder in ("src", "deploy", "tools", "sql", "config"):
        for path in (RAIZ / folder).rglob("*"):
            if path.is_file() and path.suffix in {".py", ".sh", ".service", ".timer", ".json",
                                                  ".path", ".conf", ".sql", ".toml"}:  # fmt: skip
                text = path.read_text(encoding="utf-8")
                if "kbot-sombra-lector" in text or "historia.jsonl.gz" in text:
                    found.add(path.relative_to(RAIZ).as_posix())
    assert found - {"tools/mutantes_sombra.py"} == {
        "deploy/install/17_lector.sh",
        "deploy/systemd/kbot-sombra-baja.service",
        "deploy/systemd/kbot-sombra-decide.service",
        "src/kbot/sombra/calienta.py",
    }


def test_the_download_has_no_timer_and_the_installer_alone_starts_it() -> None:
    assert not (RAIZ / "deploy/systemd/kbot-sombra-baja.timer").exists()
    assert not any(x.startswith("[Install]") for x in BAJA + DECIDE)
    for path in (RAIZ / "deploy").rglob("*"):
        if path.is_file() and "kbot-sombra-baja" in path.read_text(encoding="utf-8"):
            assert path.name in {"17_lector.sh", "kbot-sombra-baja.service"}, path


def test_the_program_knows_when_the_tomas_are() -> None:
    """The download has the turn of the captures: one that found it taken would be lost."""
    said = {begins: ends - begins for begins, ends in calienta.TOMAS}
    for clase in captura.PLAZO:
        hours = horas(lineas(f"kbot-sombra-{clase}.timer"))
        longest = timedelta(seconds=captura.PLAZO[clase])
        # A minute after the hour of the timer, the longest one has ended.
        assert all(said[h] >= longest + timedelta(seconds=30) for h in hours), clase
    assert len(said) == len(calienta.TOMAS) == 26


def test_whenever_it_is_started_it_finds_its_place_in_time() -> None:
    """Of every ten seconds of two days, how long it waits for its turn; and then it asks."""
    zero, step = datetime(2027, 1, 18, tzinfo=UTC), timedelta(seconds=10)
    waits = longest = timedelta(0)
    for n in range(2 * 8640, -1, -1):  # from the end, as each one waits a step more than the next
        waits = timedelta(0) if calienta.cabe(zero + n * step) else waits + step
        longest = max(longest, waits)
    assert timedelta(minutes=20) < longest <= timedelta(minutes=23, seconds=30)
    assert "TimeoutStartSec=45min" in BAJA
    assert longest + calienta.DURA + timedelta(minutes=5) < timedelta(minutes=45)


def test_it_decides_when_the_daily_toma_is_there_and_makes_up_for_a_day_that_was_missed() -> None:
    (when,) = horas(RELOJ)
    (daily,) = horas(lineas("kbot-sombra-diaria.timer"))
    assert daily + timedelta(seconds=captura.PLAZO["diaria"] + 60) < when < timedelta(hours=1)
    assert "Persistent=true" in RELOJ and "Unit=kbot-sombra-decide.service" in RELOJ
    assert "After=kbot-sombra@diaria.service" in DECIDE
    assert "TimeoutStartSec=2h" in DECIDE


def test_the_installer_asks_for_the_history_only_when_all_is_well_and_touches_nothing_else() -> (
    None
):
    steps = [
        'grep -qs \'"fuente": "diaria"\'',
        'before="$(running)"',
        'systemctl stop "$timer"',
        'cmp "$0"',
        'cmp "$kraken/uv.lock"',
        "print(congelado.lee())",
        "install -o root",
        'grep -qs \'"estado": "completada"\'',
        "systemctl start kbot-sombra-baja.service",
        "systemctl start kbot-sombra-decide.service",
        'systemctl enable --now "$timer"',
        '[[ "$(running)" == "$before" ]]',
    ]
    places = [GUION.index(step) for step in steps]
    assert places == sorted(places)
    touched = re.findall(
        r"^\s*systemctl ((?:stop|start|restart|enable|disable|reload|kill)\b.*)$", GUION, re.M
    )
    assert touched == [
        'stop "$timer" 2>/dev/null || true',
        "start kbot-sombra-baja.service",
        "start kbot-sombra-decide.service",
        'enable --now "$timer"',
    ]
    assert not re.search(r"\b(rm|mv|chown|dd|truncate)\b", GUION)


@pytest.mark.parametrize(
    ("unit", "said"),
    [
        ("kbot-sombra-baja.service", "la bajada única de la historia para la cartera que se sigue"),
        ("kbot-sombra-decide.service", "lo que decide cada día la cartera que se sigue"),
        (
            "kbot-sombra-decide.timer",
            "el reloj que lanza lo que decide cada día la cartera que se sigue",
        ),
    ],
)
def test_the_notices_know_its_name(unit: str, said: str) -> None:
    assert nombre(unit) == said


def test_it_loads_nothing_of_the_base_of_the_keys_nor_of_the_trade() -> None:
    """SB13: of the bot, the follower's own modules, and how a file is written."""
    code = (
        "import sys, kbot.sombra.calienta\n"
        "print(*(m for m in sys.modules if m.startswith(('kbot', 'psycopg', 'sqlalchemy',"
        " 'numpy'))))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    loaded = set(done.stdout.split())
    assert "kbot.sombra.calienta" in loaded
    assert {x for x in loaded if not x.startswith("kbot.sombra")} <= {
        "kbot", "kbot.core", "kbot.core.clock", "kbot.core.disco", "kbot.titulares",
        "kbot.titulares.graba", "kbot.upload", "kbot.upload.durable",
    }  # fmt: skip
    # Neither the account nor what compares it: who reads the history knows nothing of what came.
    assert not {f"kbot.sombra.{x}" for x in ("sigue", "cuenta", "rehace", "informe")} & loaded


def test_everything_that_it_loads_is_frozen() -> None:
    """What decides is what was approved, and not only its own file."""
    code = (
        "import kbot.sombra.calienta\n"
        "from kbot.sombra import congelado\n"
        "congelado.solo_lo_congelado()"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert (done.returncode, done.stderr) == (0, "")

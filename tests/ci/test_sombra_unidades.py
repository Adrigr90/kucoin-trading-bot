"""The units and the installer of the capture (``02`` §12.9.4). What they do on a machine with
systemd is tested by ``ci/sombra.sh``."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from kbot.avisos.textos import nombre
from kbot.sombra import captura
from tests.ci.test_avisos_unidades import aislamiento, lee, lineas

UNIDAD = lineas("kbot-sombra@.service")
RELOJES = {clase: lineas(f"kbot-sombra-{clase}.timer") for clase in captura.PLAZO}
GUION = lee("deploy/install/16_sombra.sh")


def test_it_is_isolated_as_the_recorder_of_headlines() -> None:
    assert aislamiento("kbot-sombra@.service") == aislamiento("kbot-titulares.service")
    assert "InaccessiblePaths=/srv/kbot -/etc/kbot -/var/run/postgresql" in UNIDAD
    assert not any("Credential" in x or "EnvironmentFile" in x for x in UNIDAD)


def test_both_tomas_are_of_the_same_dynamic_user_which_owns_the_folder() -> None:
    assert "DynamicUser=yes" in UNIDAD and "User=kbot-sombra" in UNIDAD
    assert "StateDirectory=kbot-sombra" in UNIDAD
    assert not any(x.startswith(("Group=", "SupplementaryGroups=")) for x in UNIDAD)


def test_it_runs_its_own_code_with_the_packages_of_the_other_clone() -> None:
    (order,) = [x for x in UNIDAD if x.startswith("ExecStart=")]
    assert order == (
        "ExecStart=/opt/kbot-kraken/.venv/bin/python -m kbot.sombra.captura %i"
        " --dir /var/lib/kbot-sombra"
    )
    assert any(x.endswith("PYTHONPATH=/opt/kbot-sombra/src") for x in UNIDAD)


def test_each_timer_has_the_hours_of_the_design_and_makes_up_for_none() -> None:
    hours = {
        "horaria": ["*-*-* *:00:40 UTC", "*-*-* 08:20:40 UTC"],
        "diaria": ["*-*-* 00:03:40 UTC"],
    }
    for clase, lines in RELOJES.items():
        assert [x.partition("=")[2] for x in lines if x.startswith("OnCalendar=")] == hours[clase]
        assert f"Unit=kbot-sombra@{clase}.service" in lines
        assert not any(x.startswith(("Persistent", "RandomizedDelay")) for x in lines)


def test_systemd_waits_for_the_longest_toma_and_no_two_are_ever_at_once() -> None:
    assert "TimeoutStartSec=9min" in UNIDAD and max(captura.PLAZO.values()) < 9 * 60
    # From 00:00:40 to 00:03:40, and from 00:03:40 to 01:00:40.
    assert captura.PLAZO["horaria"] < 180 and captura.PLAZO["diaria"] < 57 * 60


def test_the_installer_starts_the_timers_last_and_touches_nothing_else() -> None:
    steps = [
        'before="$(running)"',
        'systemctl stop "${timers[@]}"',
        'cmp "$0"',
        'cmp "$kraken/uv.lock"',
        "systemctl start kbot-sombra@horaria.service",
        'systemctl enable --now "${timers[@]}"',
        '[[ "$(running)" == "$before" ]]',
    ]
    places = [GUION.index(step) for step in steps]
    assert places == sorted(places)
    touched = re.findall(
        r"^\s*systemctl (?:stop|start|restart|enable|disable|reload|kill)\b(.*)$", GUION, re.M
    )
    assert touched == [
        ' stop "${timers[@]}" 2>/dev/null || true'.removeprefix(" stop"),
        " kbot-sombra@horaria.service",
        ' --now "${timers[@]}"',
    ]


@pytest.mark.parametrize(
    ("unit", "said"),
    [
        ("kbot-sombra@horaria.service", "la captura de las ofertas de Kraken"),
        (
            "kbot-sombra-horaria.timer",
            "el reloj que lanza la captura de cada hora de las ofertas de Kraken",
        ),
        (
            "kbot-sombra-diaria.timer",
            "el reloj que lanza la captura diaria de las ofertas de Kraken",
        ),
    ],
)
def test_the_notices_know_its_name(unit: str, said: str) -> None:
    assert nombre(unit) == said


def test_it_loads_nothing_of_the_base_of_the_keys_nor_of_the_trade() -> None:
    """SB13, for what the server runs every hour."""
    code = (
        "import sys, kbot.sombra.captura\n"
        "print(*(m for m in sys.modules if m.startswith(('kbot', 'psycopg', 'sqlalchemy'))))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert set(done.stdout.split()) <= {
        "kbot", "kbot.core", "kbot.core.clock", "kbot.core.disco", "kbot.sombra",
        "kbot.sombra.captura", "kbot.titulares", "kbot.titulares.graba", "kbot.upload",
        "kbot.upload.durable",
    }  # fmt: skip


def test_nothing_of_the_bot_imports_it() -> None:
    """SB13."""
    source = Path(captura.__file__).parents[1]
    named = re.compile(r"^\s*(?:from|import)\s+kbot(?:\.|\s+import\s+)sombra\b", re.M)
    found = {
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if named.search(path.read_text(encoding="utf-8"))
    }
    assert {x for x in found if not x.startswith("sombra/")} == set()

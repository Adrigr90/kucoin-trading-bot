"""The units and the installation of the recorder of headlines (``02`` §11.1)."""

import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
UNIDAD = (RAIZ / "deploy/systemd/kbot-titulares.service").read_text(encoding="utf-8")
RELOJ = (RAIZ / "deploy/systemd/kbot-titulares.timer").read_text(encoding="utf-8")
GUION = (RAIZ / "deploy/install/13_titulares.sh").read_text(encoding="utf-8")


def test_it_has_no_user_no_key_and_no_way_to_the_bases():
    assert "\nDynamicUser=yes\n" in UNIDAD
    assert "\nUser=" not in UNIDAD
    assert "Credential" not in UNIDAD and "EnvironmentFile" not in UNIDAD
    assert "\nInaccessiblePaths=/srv/kbot -/etc/kbot -/var/run/postgresql\n" in UNIDAD
    assert "\nCapabilityBoundingSet=\n" in UNIDAD


def test_a_round_ends_before_the_next_one():
    assert "\nTimeoutStartSec=4min\n" in UNIDAD
    assert "\nOnCalendar=*-*-* *:02/5:20\n" in RELOJ


def test_the_installation_starts_the_timer_last_and_restarts_no_recorder():
    pasos = [
        "systemctl stop kbot-titulares.timer",
        'cmp "$0"',
        'cmp "$kraken/uv.lock"',
        "systemctl start kbot-titulares.service",
        "systemctl enable --now kbot-titulares.timer",
        "a recorder of prices was restarted",
    ]
    lugares = [GUION.index(paso) for paso in pasos]
    assert lugares == sorted(lugares)
    tocadas = re.findall(r"^systemctl (?:stop|start|restart|enable|disable)\b(.*)$", GUION, re.M)
    assert len(tocadas) == 3
    assert all("svc-" not in unidades for unidades in tocadas)


def test_it_runs_its_own_code_with_the_packages_of_the_other_clone():
    assert "PYTHONPATH=/opt/kbot-titulares/src\n" in UNIDAD
    assert "\nWorkingDirectory=/opt/kbot-titulares\n" in UNIDAD
    assert "\nExecStart=/opt/kbot-kraken/.venv/bin/python -m kbot.titulares " in UNIDAD


def test_its_network_is_that_of_the_recorder_of_prices():
    precios = (RAIZ / "deploy/systemd/svc-ingest.service").read_text(encoding="utf-8")
    red = [x for x in precios.splitlines() if x.startswith("IPAddress")]
    assert len(red) == 2
    assert [x for x in UNIDAD.splitlines() if x.startswith("IPAddress")] == red

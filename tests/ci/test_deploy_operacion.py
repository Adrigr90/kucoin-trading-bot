"""The units and the installation of E4d, the operation and its measures (02 §13.1, point 5).

``test_deploy.py`` already runs ``systemd-analyze verify`` and the common isolation checks on
every unit of ``deploy/systemd``; this file checks what is particular to these six.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"


def _unit(name: str) -> str:
    return (DEPLOY / "systemd" / name).read_text(encoding="utf-8")


def test_the_consumption_runs_with_a_dynamic_user_and_no_network() -> None:
    unit = _unit("kbot-consumo.service")
    assert "DynamicUser=yes\n" in unit
    assert not any(line.startswith(("User=", "Group=")) for line in unit.splitlines())
    assert "IPAddressDeny=any\n" in unit and "RestrictAddressFamilies=AF_UNIX\n" in unit
    assert "LogsDirectory=kbot\n" in unit
    assert "-m kbot.ops.consumo --dir /var/log/kbot muestra\n" in unit
    assert "ReadWritePaths" not in unit and "SupplementaryGroups" not in unit
    timer = _unit("kbot-consumo.timer")
    assert "OnCalendar=*-*-* *:00/5:00\n" in timer


def test_the_metrics_run_as_kbot_upload_with_its_network_and_no_database() -> None:
    """kbot_upload is the only service user the metadata guard lets through (E4-D04): the
    guard does not change. Its network is the one of kbot-upload.service."""
    unit = _unit("kbot-metricas.service")
    upload = _unit("kbot-upload.service")
    assert "User=kbot_upload\n" in unit and "Group=kbot_upload\n" in unit
    for directive in ("IPAddressDeny=", "IPAddressAllow=", "RestrictAddressFamilies="):
        mine = [line for line in unit.splitlines() if line.startswith(directive)]
        theirs = [line for line in upload.splitlines() if line.startswith(directive)]
        assert mine == theirs, directive
    assert "StateDirectory=kbot-metricas\n" in unit
    assert "-m kbot.ops.metricas --dir /var/lib/kbot-metricas leer\n" in unit
    assert "ReadWritePaths" not in unit and "SupplementaryGroups" not in unit
    guard = (DEPLOY / "etc" / "kbot" / "metadata-guard.nft").read_text(encoding="utf-8")
    assert "kbot_upload" in guard


def test_the_statistics_run_as_postgres_with_only_the_socket() -> None:
    unit = _unit("kbot-estadisticas.service")
    assert "User=postgres\n" in unit and "Group=postgres\n" in unit
    assert "IPAddressDeny=any\n" in unit and "RestrictAddressFamilies=AF_UNIX\n" in unit
    assert "-m kbot.ops.estadisticas actualizar\n" in unit
    assert "ReadWritePaths" not in unit and "SupplementaryGroups" not in unit


@pytest.mark.parametrize("name", ["kbot-metricas.timer", "kbot-estadisticas.timer"])
def test_the_daily_timers_avoid_the_copies_and_the_archive(name: str) -> None:
    timer = _unit(name)
    match = re.search(r"^OnCalendar=\*-\*-\* (\d\d):(\d\d):00 UTC$", timer, re.MULTILINE)
    assert match is not None
    hour, minute = int(match[1]), int(match[2])
    assert not 40 <= minute <= 55  # the hot copy and the upload
    assert not (hour == 0 and 20 <= minute <= 35)  # the daily archive
    assert "Persistent=true" in timer


def test_08_installs_reads_and_then_enables_and_04_checks_both() -> None:
    install = (DEPLOY / "install" / "08_operacion.sh").read_text(encoding="utf-8")
    assert install.startswith("#!/usr/bin/env bash\n") and "set -euo pipefail" in install
    assert (
        install.index("systemctl daemon-reload")
        < install.index("systemctl start kbot-consumo.service")
        < install.index("systemctl start kbot-metricas.service")
        < install.index("systemctl enable --now kbot-consumo.timer kbot-metricas.timer")
    )
    assert (
        install.index("systemctl daemon-reload")
        < install.index("systemctl start kbot-estadisticas.service")
        < install.index("kbot.ops.estadisticas comprobar")
        < install.index("kbot-metricas.timer kbot-estadisticas.timer\n")
    )
    assert (
        "_SYSTEMD_UNIT=kbot-metricas.service" in install and "_SYSTEMD_INVOCATION_ID" not in install
    )
    assert "metadata-guard" not in install and "nft " not in install
    verify = (DEPLOY / "install" / "04_verificar.sh").read_text(encoding="utf-8")
    assert '"$python" -m kbot.ops.consumo --dir /var/log/kbot comprobar' in verify
    assert '"$python" -m kbot.ops.metricas --dir /var/lib/kbot-metricas comprobar' in verify
    assert 'sudo -u postgres "$python" -m kbot.ops.estadisticas comprobar' in verify

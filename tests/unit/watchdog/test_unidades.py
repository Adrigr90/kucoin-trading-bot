"""The units of the three services and of their alert (``02`` §7.7.2 and §7.7.8): what the design
asks of them. That systemd takes them is checked by ``tests/ci/test_deploy.py``."""

from __future__ import annotations

from pathlib import Path

import pytest

UNITS = Path(__file__).resolve().parents[3] / "deploy" / "systemd"
SERVICES = {"svc-risk": "riesgo", "svc-broker": "broker", "svc-watchdog": "watchdog"}


def lines(name: str) -> list[str]:
    text = (UNITS / f"{name}.service").read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line and not line.startswith("#")]


@pytest.mark.parametrize("name", [*SERVICES, "kbot-alerta@"])
def test_they_have_no_network_and_nothing_to_write_but_their_state(name: str) -> None:
    found = lines(name)
    for line in ("PrivateNetwork=yes", "RestrictAddressFamilies=AF_UNIX", "IPAddressDeny=any",
                 "ProtectSystem=strict", "CapabilityBoundingSet=", "UMask=0077"):  # fmt: skip
        assert line in found, f"{name}: {line}"
    state = [line for line in found if line.startswith(("StateDirectory=", "ReadWritePaths="))]
    register = ["StateDirectory=kbot-watchdog kbot-watchdog/registro"]
    assert state == (register if name in ("svc-watchdog", "kbot-alerta@") else []), name


@pytest.mark.parametrize("name", SERVICES)
def test_a_service_is_one_role_and_its_failure_is_told(name: str) -> None:
    found = lines(name)
    role = {"riesgo": "kbot_risk"}.get(SERVICES[name], f"kbot_{SERVICES[name]}")
    assert f"User={role}" in found and f"Group={role}" in found
    assert f"ExecStart=/opt/kbot/.venv/bin/python -m kbot.procesos {SERVICES[name]}" \
        " --cuenta ${KBOT_CUENTA}" in found  # fmt: skip
    assert "OnFailure=kbot-alerta@%N.service" in found
    # longer than the longest transaction of any of them, which is of 90 s
    assert "Type=notify" in found and "WatchdogSec=180s" in found


def test_the_alert_is_of_the_watchdog_and_calls_nobody() -> None:
    found = lines("kbot-alerta@")
    assert "User=kbot_watchdog" in found and "Type=oneshot" in found
    assert "ExecStart=/opt/kbot/.venv/bin/python -m kbot.watchdog alerta %i" in found
    assert not any(
        line.startswith(("OnFailure=", "Restart=", "EnvironmentFile=")) for line in found
    )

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


@pytest.mark.parametrize("name", [*SERVICES, "svc-strategy", "kbot-alerta@", "kbot-resumen"])
def test_they_have_no_network_and_nothing_to_write_but_their_state(name: str) -> None:
    found = lines(name)
    for line in ("PrivateNetwork=yes", "RestrictAddressFamilies=AF_UNIX", "IPAddressDeny=any",
                 "ProtectSystem=strict", "CapabilityBoundingSet=", "UMask=0077"):  # fmt: skip
        assert line in found, f"{name}: {line}"
    state = [line for line in found if line.startswith(("StateDirectory=", "ReadWritePaths="))]
    register = "StateDirectory=kbot-watchdog kbot-watchdog/registro"
    own = {"svc-watchdog": [register], "kbot-alerta@": [register]}
    own["kbot-resumen"] = [f"{register} kbot-watchdog/resumen"]
    assert state == own.get(name, []), name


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


def test_svc_strategy_goes_behind_the_others_and_its_cycle_is_watched() -> None:
    """02 §7.8.4: a cycle each quarter of an hour, and the first one takes some nine minutes."""
    found = lines("svc-strategy")
    order = "/opt/kbot/.venv/bin/python -m kbot.strategies --repositorio /opt/kbot"
    for line in (
        "User=kbot_strategy", "Group=kbot_strategy", f"ExecStart={order}", "Type=notify",
        "WatchdogSec=45min", "Nice=10", "CPUWeight=20", "OnFailure=kbot-alerta@%N.service",
        "Restart=on-failure", "RestartPreventExitStatus=2",
    ):  # fmt: skip
        assert line in found, line
    others = {name: lines(name) for name in SERVICES}
    assert not any(line.startswith(("Nice=", "CPUWeight=")) for x in others.values() for line in x)
    isolation = [x[x.index("NoNewPrivileges=yes") :] for x in (found, *others.values())]
    assert all(x == isolation[0] for x in isolation), "it is less isolated than the others"


def test_the_alert_is_of_the_watchdog_and_calls_nobody() -> None:
    found = lines("kbot-alerta@")
    assert "User=kbot_watchdog" in found and "Type=oneshot" in found
    assert "ExecStart=/opt/kbot/.venv/bin/python -m kbot.watchdog alerta %i" in found
    assert not any(
        line.startswith(("OnFailure=", "Restart=", "EnvironmentFile=")) for line in found
    )


def test_the_summary_is_of_each_day_and_its_failure_is_told() -> None:
    found = lines("kbot-resumen")
    assert "User=kbot_watchdog" in found and "Type=oneshot" in found
    order = "/opt/kbot/.venv/bin/python -m kbot.watchdog resumen --cuenta ${KBOT_CUENTA}"
    assert f"ExecStart={order}" in found
    assert "OnFailure=kbot-alerta@%N.service" in found
    timer = (UNITS / "kbot-resumen.timer").read_text(encoding="utf-8").splitlines()
    assert "OnCalendar=*-*-* 00:20:00 UTC" in timer and "Persistent=true" in timer

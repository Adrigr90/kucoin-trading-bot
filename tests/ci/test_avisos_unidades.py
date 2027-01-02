"""The units and the two installers of the notices by Telegram (``02`` §13.3). What they do on a
machine with systemd is tested by ``ci/avisos.sh``."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from kbot.avisos import recogida
from tools import pon_telegram

RAIZ = Path(__file__).resolve().parents[2]
SYSTEMD = RAIZ / "deploy" / "systemd"
AISLADO = re.compile(r"(No|Protect|Private|Restrict|Lock|SystemCall|Capability|Ambient|IPAddress)")


def lee(path: str) -> str:
    return (RAIZ / path).read_text(encoding="utf-8")


def lineas(unidad: str) -> list[str]:
    text = (SYSTEMD / unidad).read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line and not line.startswith("#")]


def aislamiento(unidad: str) -> list[str]:
    return [line for line in lineas(unidad) if AISLADO.match(line)]


MIRA, ENVIA = lineas("kbot-avisos.service"), lineas("kbot-telegram.service")
INSTALA, EMPAREJA = lee("deploy/install/14_avisos.sh"), lee("deploy/install/15_telegram.sh")


def test_the_one_that_looks_is_isolated_as_the_watchdog_and_has_no_network() -> None:
    assert aislamiento("kbot-avisos.service") == aislamiento("svc-watchdog-kraken.service")
    for line in ("PrivateNetwork=yes", "RestrictAddressFamilies=AF_UNIX", "IPAddressDeny=any"):
        assert line in MIRA


def test_the_one_that_sends_is_isolated_as_the_recorder_of_headlines() -> None:
    assert aislamiento("kbot-telegram.service") == aislamiento("kbot-titulares.service")


def test_who_has_the_network_does_not_see_the_base_and_who_sees_the_base_has_no_key() -> None:
    assert "DynamicUser=yes" in ENVIA
    assert not any(line.startswith("User=") for line in ENVIA)
    assert "InaccessiblePaths=/srv/kbot -/etc/kbot -/var/run/postgresql" in ENVIA
    groups = [line for line in ENVIA if line.startswith("SupplementaryGroups=")]
    assert groups == ["SupplementaryGroups=kbot_avisos"]
    assert "ReadWritePaths=/var/lib/kbot-avisos/buzon" in ENVIA  # not the state of the other one
    assert "User=kbot_watchdog" in MIRA
    assert not any("SupplementaryGroups" in line or "Credential" in line for line in MIRA)
    assert "InaccessiblePaths=-/etc/kbot/credenciales" in MIRA


def test_only_the_sender_gets_the_key_and_never_by_the_environment() -> None:
    assert [line for line in ENVIA if "redential" in line] == [
        "LoadCredential=telegram:/etc/kbot/credenciales/telegram",  # with its chat (F7E1-08)
    ]
    assert not any(line.startswith("EnvironmentFile") for line in ENVIA)


def test_a_round_ends_before_the_next_one_and_the_sender_goes_after_the_look() -> None:
    for unit in (MIRA, ENVIA):
        assert "TimeoutStartSec=50s" in unit and "TimeoutStopSec=5s" in unit
    seconds = []
    for timer in ("kbot-avisos.timer", "kbot-telegram.timer"):
        assert "AccuracySec=1s" in lineas(timer)
        (when,) = (line for line in lineas(timer) if line.startswith("OnCalendar="))
        seconds.append(int(when.removeprefix("OnCalendar=*-*-* *:*:")))
    assert seconds == [15, 35]


def test_what_the_sender_remembers_lasts_from_one_round_to_the_next() -> None:
    assert "RuntimeDirectory=kbot-telegram" in ENVIA
    assert "RuntimeDirectoryPreserve=yes" in ENVIA


def test_both_run_their_own_code_with_the_packages_of_the_other_clone() -> None:
    for unit, order in ((MIRA, "recoge"), (ENVIA, "envia")):
        assert any(line.endswith(" PYTHONPATH=/opt/kbot-avisos/src") for line in unit)
        (starts,) = (line for line in unit if line.startswith("ExecStart="))
        assert starts.startswith(
            f"ExecStart=/opt/kbot-kraken/.venv/bin/python -m kbot.avisos {order} "
        )


def test_the_sender_only_writes_in_the_three_folders() -> None:
    """Of what is above them its group only reads, so it cannot take a folder away and put a link
    there, which whoever looks, or root, would follow."""
    folders = {}
    for line in lee("deploy/etc/tmpfiles.d/kbot-avisos.conf").splitlines():
        if line.startswith("d "):
            _, path, mode, owner, group, _ = line.split()
            folders[path.removeprefix("/var/lib/kbot-avisos")] = (mode, owner, group)
    mine = ("kbot_watchdog", "kbot_avisos")
    assert folders == {
        "": ("0755", "root", "root"),
        "/estado": ("2700", *mine),
        "/buzon": ("2750", *mine),
        "/buzon/pendientes": ("2770", *mine),
        "/buzon/enviados": ("2770", *mine),
        "/buzon/rechazados": ("2770", *mine),
    }


def test_the_installation_starts_nothing_without_the_key_and_the_timers_go_last() -> None:
    steps = [
        "systemctl stop kbot-avisos.timer kbot-telegram.timer",
        'cmp "$0"',
        'cmp "$kraken/uv.lock"',
        "systemd-tmpfiles --create",
        "systemd-analyze verify",
        'if [[ -s "$keys/telegram" ]]; then',
        "systemctl start kbot-avisos.service",
        "systemctl start kbot-telegram.service",
        "systemctl enable --now kbot-avisos.timer kbot-telegram.timer",
        "\nelse\n",
        '[[ "$(running)" == "$before" ]]',
    ]
    assert [step for step in steps if step not in INSTALA] == []
    places = [INSTALA.index(step) for step in steps]
    assert places == sorted(places)
    verbs = r"^\s*(?:if ! )?systemctl (?:stop|start|restart|enable|disable|reload)\b(.*)$"
    touched = re.findall(verbs, INSTALA, re.M)
    assert len(touched) == 4
    assert all(re.search(r"kbot-(avisos|telegram)\.", units) for units in touched)


def test_the_script_of_the_key_neither_names_it_nor_shows_it() -> None:
    """It goes from the input to a file that only root reads; what has it is never a word."""
    assert "head -c 200 | tr -d '[:space:]' >\"$new\"" in EMPAREJA
    assert "trap 'rm -f \"$new\"' EXIT" in EMPAREJA
    # All that is done with its file, and to begin with that is not to show it.
    assert [line.strip() for line in EMPAREJA.splitlines() if "$new" in line] == [
        "trap 'rm -f \"$new\"' EXIT",
        'rm -f "$new"',
        "(umask 077 && head -c 200 | tr -d '[:space:]' >\"$new\")",
        '--property="LoadCredential=clave:$new" --working-directory="$repo"',
        'printf \'\\n%s\\n\' "$chat" >>"$new"',
        'sync "$new"',
        'mv "$new" "$keys/telegram"',
    ]
    assert EMPAREJA.count("telegram.nueva") == 1 and EMPAREJA.count("$keys") == 4
    assert "$(<" not in EMPAREJA and "set -x" not in EMPAREJA
    # Until the new key has found its chat, the one that there was goes on.
    assert EMPAREJA.index("empareja </dev/null") < EMPAREJA.index('mv "$new" "$keys/telegram"')


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_the_one_that_asks_for_the_chat_has_the_isolation_of_the_one_that_sends() -> None:
    """It is taken from the unit: everything from its first line of isolation on. The networks, one
    by one: systemd-run takes «multicast» only alone (seen in the CI on 2 Jan 2027)."""
    takes = re.search(r"^mapfile -t isolation .*?\n(?=asks=)", EMPAREJA, re.M | re.S)
    assert takes is not None
    unit = (SYSTEMD / "kbot-telegram.service").as_posix()
    done = subprocess.run(
        [
            shutil.which("bash") or "bash",
            "-c",
            f"unit='{unit}'\n{takes[0]}printf '%s\\n' \"${{isolation[@]}}\"",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    given = done.stdout.splitlines()
    nets = [line for line in given if line.startswith("IPAddress")]
    assert all(len(line.split()) == 1 for line in nets)
    assert "IPAddressDeny=multicast" in nets
    assert "IPAddressAllow=localhost" in nets
    joined: dict[str, list[str]] = {}
    for line in nets:
        joined.setdefault(line.partition("=")[0], []).insert(0, line.partition("=")[2])
    whole = {line for line in given if line not in nets}
    whole |= {f"{name}={' '.join(words)}" for name, words in joined.items()}
    first = next(i for i, line in enumerate(ENVIA) if line.startswith("NoNewPrivileges="))
    wanted = set(ENVIA[first:])
    assert whole == wanted
    assert set(aislamiento("kbot-telegram.service")) <= wanted
    assert "InaccessiblePaths=/srv/kbot -/etc/kbot -/var/run/postgresql" in wanted
    assert not any("redential" in line or "Exec" in line for line in wanted)


def test_what_says_that_the_copy_is_recent_is_the_check_of_every_hour() -> None:
    """Not an upload, that ends well also when it has nothing to send (F7E1-07)."""
    assert recogida.COPIA == "kbot-vigila-kraken.service"
    (starts,) = (line for line in lineas(recogida.COPIA) if line.startswith("ExecStart="))
    assert starts.endswith(" -m kbot.upload vigila")
    assert "OnCalendar=*-*-* *:15:00" in lineas(recogida.COPIA.replace(".service", ".timer"))


def test_the_tool_of_the_owner_runs_that_script() -> None:
    assert pon_telegram.ORDEN == "sudo bash /opt/kbot-avisos/deploy/install/15_telegram.sh"
    assert pon_telegram.ORDEN in EMPAREJA

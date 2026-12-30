"""KI8: a unit of Kraken's installation is that of KuCoin's, line by line, except for what the
table of 02 §7.11.4 says. The rules are written here, not taken from the files."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from kbot.core.instancia import INSTANCES
from kbot.kraken import rest
from kbot.restore import executor
from kbot.upload import turno

SYSTEMD = Path(__file__).resolve().parents[2] / "deploy" / "systemd"
KRAKEN = INSTANCES["kraken"]
INSTANCE = "Environment=PYTHONUNBUFFERED=1"

# Kraken's unit: that of KuCoin's, and what changes besides the tree, the instance, the
# directories and the description.
PAIRS: dict[str, tuple[str, dict[str, str]]] = {
    "svc-ingest-kraken.service": (
        "svc-ingest.service",
        {
            "Environment=KBOT_REST_LOCK=/run/kbot/kucoin-rest.lock": (
                f"Environment={rest.BLOQUEO_ENV}=/run/kbot/kraken-rest.lock"
            ),
            "ReadWritePaths=/run/kbot/kucoin-rest.lock": (
                "ReadWritePaths=/run/kbot/kraken-rest.lock"
            ),
            "-m kbot.ingest --sink db": "-m kbot.kraken",
            "Description=kbot recorder of KuCoin market data": (
                "Description=kbot recorder of Kraken market data"
            ),
        },
    ),
    "kbot-archive-prepare-kraken.service": ("kbot-archive-prepare.service", {}),
    "kbot-archive-daily-kraken.service": (
        "kbot-archive-daily.service",
        {"OnSuccess=kbot-archive-elegibilidad.service\n": ""},
    ),
    "kbot-archive-daily-kraken.timer": (
        "kbot-archive-daily.timer",
        {"OnCalendar=*-*-* 00:20:00 UTC": "OnCalendar=*-*-* 01:20:00 UTC"},
    ),
    "kbot-backup-kraken.service": ("kbot-backup.service", {}),
    "kbot-backup-kraken.timer": (
        "kbot-backup.timer",
        {
            "OnCalendar=*-*-* *:40:00": "OnCalendar=*-*-* 00/6:10:00 UTC",
            "Description=kbot: hourly local": "Description=kbot: local",
        },
    ),
    "kbot-upload-kraken.service": ("kbot-upload.service", {}),
    "kbot-upload-kraken.timer": (
        "kbot-upload.timer",
        {
            "OnCalendar=*-*-* *:55:00": "OnCalendar=*-*-* 00/6:05,25:00 UTC",
            "Persistent=true\n": "",
            "Description=kbot: hourly upload": "Description=kbot: upload",
        },
    ),
    "kbot-estadisticas-kraken.service": ("kbot-estadisticas.service", {}),
    "kbot-estadisticas-kraken.timer": (
        "kbot-estadisticas.timer",
        {
            "OnCalendar=*-*-* 05:20:00 UTC": "OnCalendar=*-*-* *:35:00 UTC",
            "tables, every day": "tables, every hour",
        },
    ),
    "kbot-backup-globals-kraken.service": ("kbot-backup-globals.service", {}),
    "kbot-backup-globals-kraken.timer": (
        "kbot-backup-globals.timer",
        {"OnCalendar=Sun *-*-* 03:40:00": "OnCalendar=Sun *-*-* 04:10:00 UTC"},
    ),
    # the rehearsal of the restore, that only the installation starts: no timer, no SFTP mount
    "kbot-ensayo-kraken.service": (
        "kbot-ensayo.service",
        {
            "RequiresMountsFor=/srv/kbot/sftp/restauracion\n": "",
            "After=postgresql.service kbot-restaurar-limpieza.service": "After=postgresql.service",
            "Description=kbot: monthly rehearsal": "Description=kbot: rehearsal",
        },
    ),
    "kbot-ensayo-copia-kraken.service": (
        "kbot-ensayo-copia.service",
        {"copy of the monthly rehearsal": "copy of the rehearsal"},
    ),
    "kbot-restaurar-ejecutar-kraken@.service": (
        "kbot-restaurar-ejecutar@.service",
        {
            "InaccessiblePaths=-/srv/kbot/kraken\n": (
                "InaccessiblePaths=-/srv/kbot/postgresql -/srv/kbot/backups -/srv/kbot/archive\n"
                "InaccessiblePaths=-/srv/kbot/ensayo -/srv/kbot/subidas -/srv/kbot/externo\n"
                "InaccessiblePaths=-/srv/kbot/restore -/srv/kbot/sftp\n"
            ),
        },
    ),
}
# The simulated account (02 §7.12.8): what changes is in the rules of every unit.
SIMULATED = {
    **{
        f"{name}-kraken.service": (f"{name}.service", {})
        for name in ("svc-risk", "svc-broker", "svc-watchdog", "svc-strategy", "kbot-resumen")
    },
    "kbot-resumen-kraken.timer": ("kbot-resumen.timer", {}),
    "kbot-alerta-kraken@.service": ("kbot-alerta@.service", {}),
    "kbot-netcheck-kraken@.service": ("kbot-netcheck@.service", {}),
}
PAIRS |= SIMULATED
OWN = (  # what KuCoin's has not: the hourly check (F5K1C-08) and the comparison (02 §7.12.8)
    "kbot-vigila-kraken.service",
    "kbot-vigila-kraken.timer",
    "kbot-contraste-tasas-kraken.service",
    "kbot-contraste-kraken.service",
    "kbot-contraste-kraken.timer",
)


def directives(name: str) -> list[str]:
    text = (SYSTEMD / name).read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line and not line.startswith("#")]


def expected(name: str) -> list[str]:
    """The lines that Kraken's unit has to have, from those of KuCoin's."""
    pair, changes = PAIRS[name]
    lines = "\n".join(directives(pair)) + "\n"
    # the directories first: what the table says is already of Kraken's
    lines = re.sub(r"/srv/kbot/(?!kraken\b)", "/srv/kbot/kraken/", lines)
    lines = re.sub(r"/opt/kbot(?=[/\n])", "/opt/kbot-kraken", lines)
    lines = lines.replace("kbot-ensayo\n", "kbot-ensayo-kraken\n")
    lines = lines.replace("/run/kbot-ensayo/", "/run/kbot-ensayo-kraken/")
    lines = lines.replace("kbot-archive-prepare.service", "kbot-archive-prepare-kraken.service")
    lines = lines.replace("/etc/kbot/procesos.env", "/etc/kbot/procesos-kraken.env")
    lines = lines.replace("kbot-watchdog", "kbot-watchdog-kraken")  # its register and summaries
    if name.endswith(".timer"):
        lines = lines.replace(f"Unit={pair[:-6]}.service", f"Unit={name[:-6]}.service")
    for before, after in changes.items():
        before = before.replace("/srv/kbot/sftp", "/srv/kbot/kraken/sftp")
        assert lines.count(before) == 1, f"{pair} does not say {before!r} once"
        lines = lines.replace(before, after)
    if name.endswith(".service"):
        assert lines.count(INSTANCE + "\n") == 1
        lines = lines.replace(INSTANCE, INSTANCE + "\nEnvironment=KBOT_INSTANCIA=kraken")
        # the alert is of this tree: that of KuCoin's has none (02 §7.12.8)
        failure = "OnFailure=kbot-alerta-kraken@%N.service"
        if "OnFailure=" in lines:
            lines = lines.replace("OnFailure=kbot-alerta@%N.service", failure)
        elif not name.startswith(("kbot-alerta", "kbot-netcheck")):
            lines = lines.replace("[Service]", f"{failure}\n[Service]")
    return [
        line + " (Kraken)" if line.startswith("Description=") and "Kraken" not in line else line
        for line in lines.splitlines()
    ]


@pytest.mark.parametrize("name", PAIRS)
def test_a_unit_of_kraken_is_that_of_kucoin_but_for_the_table(name: str) -> None:
    assert directives(name) == expected(name)


def test_there_is_no_other_unit_of_kraken() -> None:
    found = {p.name for p in SYSTEMD.iterdir() if "kraken" in p.name}
    assert found == {*PAIRS, *OWN}


@pytest.mark.parametrize("name", [n for n in (*PAIRS, *OWN) if n.endswith(".service")])
def test_no_unit_of_kraken_writes_out_of_its_directories(name: str) -> None:
    """KI6: neither the tree nor the data of KuCoin's, but for what the services share."""
    for line in directives(name):
        option, _, value = line.partition("=")
        if option in ("ReadWritePaths", "BindPaths"):
            for path in value.split():
                path = path.lstrip("-")
                assert path.startswith("/srv/kbot/kraken/") or path in (
                    "/run/kbot/kraken-rest.lock",
                ), f"{name}: {line}"
        if option in ("WorkingDirectory", "ExecStart"):
            assert value.startswith("/opt/kbot-kraken"), f"{name}: {line}"


@pytest.mark.parametrize("suffix", ["", "-kraken"])
def test_a_restore_sees_no_installation(suffix: str) -> None:
    """The executor checks it again from inside (``executor.HIDDEN``)."""
    lines = directives(f"kbot-restaurar-ejecutar{suffix}@.service")
    hidden = [
        Path(p.lstrip("-"))
        for line in lines
        if line.startswith(("InaccessiblePaths=", "TemporaryFileSystem="))
        for p in line.split("=", 1)[1].removesuffix(":ro").split()
    ]
    for path in executor.HIDDEN:
        assert any(path.is_relative_to(h) for h in hidden), f"{path} can be seen"


def _minutes(name: str) -> set[int]:
    found = set()
    for line in directives(name):
        if line.startswith("OnCalendar="):
            found |= {int(m) for m in line.split(":")[1].split(",")}
    return found


def test_the_uploads_of_the_two_have_their_part_of_the_hour() -> None:
    assert _minutes("kbot-upload.timer") == {55}
    assert _minutes("kbot-upload-kraken.timer") == {5, 25}
    assert max(_minutes("kbot-upload-kraken.timer")) < turno.CLOSES < turno.KILLED < 55
    # the copy goes between the listing that it needs and the upload that takes it
    assert _minutes("kbot-backup-kraken.timer") == {10}


def test_the_hourly_check() -> None:
    lines = directives("kbot-vigila-kraken.service")
    assert "ExecStart=/opt/kbot-kraken/.venv/bin/python -m kbot.upload vigila" in lines
    assert "Environment=KBOT_INSTANCIA=kraken" in lines and "User=kbot_upload" in lines
    assert "IPAddressDeny=any" in lines and "PrivateNetwork=yes" in lines
    assert not any(line.startswith("ReadWritePaths") for line in lines)
    timer = directives("kbot-vigila-kraken.timer")
    assert "OnCalendar=*-*-* *:15:00" in timer


def test_the_one_with_network_knows_nothing_of_the_account() -> None:
    """02 §7.12.8 and F5-A11: none of the identities of the account opens a connection."""
    rates = directives("kbot-contraste-tasas-kraken.service")
    lives = directives("kbot-contraste-kraken.service")
    folder = next(x for x in rates if x.startswith("StateDirectory=")).split("=")[1]
    assert "User=kbot_ingest" in rates and "Group=kbot" in rates and "UMask=0027" in rates
    assert not any("PrivateNetwork" in x or "CUENTA" in x or "procesos" in x for x in rates)
    assert rates[-2:] == directives("svc-ingest-kraken.service")[-4:-2]  # the same way out
    assert "User=kbot_broker" in lives and "SupplementaryGroups=kbot" in lives
    assert "PrivateNetwork=yes" in lives and "IPAddressDeny=any" in lives
    (order,) = (x for x in lives if x.startswith("ExecStart="))
    assert f"--tasas /var/lib/{folder} " in order
    assert "Wants=kbot-contraste-tasas-kraken.service" in lives  # a day without rates, it goes on
    assert not any("Requires" in x or "BindsTo" in x for x in lives)
    said = {x for x in directives("kbot-resumen-kraken.service") if "=" in x}
    kept = {x for x in said if x.startswith(("No", "Protect", "Private", "Restrict", "System"))}
    for lines in (rates, lives):
        assert kept - {"PrivateNetwork=yes", "RestrictAddressFamilies=AF_UNIX"} <= set(lines)


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="there is no systemd")
@pytest.mark.parametrize("name", [n for n in (*PAIRS, *OWN) if n.endswith(".timer")])
def test_the_moments_of_each_timer(name: str) -> None:
    """systemd reads each one, and it says the hours that the table says."""
    calendar = next(x for x in directives(name) if x.startswith("OnCalendar=")).split("=", 1)[1]
    done = subprocess.run(
        ["systemd-analyze", "calendar", "--iterations=30", calendar],
        check=True,
        capture_output=True,
        text=True,
    )
    hours = set(re.findall(r"(\d\d:\d\d):00 UTC", done.stdout))
    wanted = {
        "kbot-backup-kraken.timer": {"00:10", "06:10", "12:10", "18:10"},
        "kbot-upload-kraken.timer": {
            f"{h}:{m}" for h in ("00", "06", "12", "18") for m in ("05", "25")
        },
        "kbot-archive-daily-kraken.timer": {"01:20"},
        "kbot-estadisticas-kraken.timer": {f"{h:02}:35" for h in range(24)},
        "kbot-backup-globals-kraken.timer": {"04:10"},
        "kbot-contraste-kraken.timer": {"03:30"},
    }
    if name in wanted:
        assert hours == wanted[name], done.stdout

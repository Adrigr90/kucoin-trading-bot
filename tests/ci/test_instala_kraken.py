"""The installation of Kraken's recorder, ``deploy/install/11_kraken.sh`` (02 §7.11.6): what can be
told without a server. The CI runs its steps for real, beside an installation of KuCoin
(``ci/dos_instalaciones.sh``)."""

from __future__ import annotations

import re
from pathlib import Path

from kbot.core.instancia import INSTANCES, VERSION
from kbot.kraken import rest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
SCRIPT = DEPLOY / "install" / "11_kraken.sh"
TEXT = SCRIPT.read_text(encoding="utf-8")
COMMANDS = re.sub(r"\\\n\s*", "", TEXT)  # one line each
LINES = [x.strip() for x in COMMANDS.splitlines() if x.strip() and not x.strip().startswith("#")]
KRAKEN = INSTANCES["kraken"]
# what the script of the simulated installs, whose steps are looked at in its own test
SIMULATED = {"kbot-resumen-kraken.timer", "kbot-contraste-kraken.timer"}
SIMULATED_TEXT = (DEPLOY / "install" / "12_simulado_kraken.sh").read_text(encoding="utf-8")
STEPS = (
    "the_server",
    "the_copy_before",
    "the_clone",
    "the_cluster",
    "the_directories",
    "the_units",
    "the_books",
    "the_recorder",
    "the_copy_and_its_restore",
    "the_timers_and_kucoin",
)


def _body(name: str) -> str:
    found = re.search(rf"^{name}\(\) {{\n(.*?)^}}$", TEXT, flags=re.MULTILINE | re.DOTALL)
    assert found, name
    return found[1]


def _array(name: str) -> list[str]:
    found = re.search(rf"^\s*{name}=\(([^)]*)\)", TEXT, flags=re.MULTILINE)
    assert found, name
    return found[1].split()


def test_the_ten_steps_in_the_order_of_the_design() -> None:
    assert _array("steps") == list(STEPS)
    assert [f"{n}." in _body(name).split("\n")[0] for n, name in enumerate(STEPS, 1)] == [True] * 10
    assert "set -euo pipefail\nshopt -s inherit_errexit\n" in TEXT


def test_it_deletes_nothing() -> None:
    words = (
        r"\b(rm|rmdir|unlink|shred|truncate|pg_dropcluster|dropdb|userdel|DROP|DELETE|TRUNCATE)\b"
    )
    assert [line for line in LINES if re.search(words, line)] == []


def test_it_starts_or_stops_nothing_of_kucoins_but_its_two_copies() -> None:
    """KI6. And it installs no package: that would restart both clusters."""
    acts = re.compile(r"systemctl (?:start|stop|restart|reload|enable|disable|mask|kill)\b(.*)")
    touched = [found[1] for line in LINES if (found := acts.search(line))]
    assert len(touched) >= 10
    allowed = {"kbot-backup-previa.service", "kbot-backup-globals.service"}
    own = ('"postgresql@$version-$cluster"', '"$recorder"', '"${timers[@]}"')
    for words in touched:
        for word in words.replace(">/dev/null", "").split("||")[0].split():
            assert word == "--now" or word in allowed or word in own or "-kraken" in word, words
    assert "recorder=svc-ingest-kraken.service" in LINES
    assert not re.search(r"\bapt(-get)?\b|\bpip\b|pg_ctlcluster", "\n".join(LINES))


def test_kucoins_tree_and_directories_are_only_read() -> None:
    written = re.compile(r"\b(install|chown|chmod|mv|cp|tee|mkdir|touch|sed)\b|>+\s*\"")
    for line in LINES:
        if not written.search(line):
            continue
        assert "$kucoin/" not in line, line
        for place in re.findall(r"\$data\S*", line.split("<<<")[0]):
            assert line.startswith("read ") or "stat " in line, (line, place)
    reads = re.findall(r"-d (kbot\S*)", COMMANDS)
    assert reads == ["kbot", "kbot_kraken"]
    assert COMMANDS.count("default_transaction_read_only=on") == 2


def test_the_cluster_is_the_one_of_the_instance() -> None:
    said = dict(re.findall(r"^(data|own|version|cluster|port|repo)=(\S+)$", TEXT, re.MULTILINE))
    assert Path(said["repo"]) == KRAKEN.code
    assert said["own"] == '"$data/kraken"' and f"{said['data']}/kraken" == KRAKEN.data.as_posix()
    assert (said["version"], said["cluster"], int(said["port"])) == (
        VERSION,
        KRAKEN.cluster,
        KRAKEN.port,
    )
    assert 'pgdata="$own/postgresql/$version/$cluster"' in LINES
    assert KRAKEN.cluster_data.as_posix() == "/srv/kbot/kraken/postgresql/18/kraken"


def test_its_configuration_is_kucoins_but_for_the_memory() -> None:
    def settings(name: str) -> list[str]:
        text = (DEPLOY / "etc" / "postgresql" / name).read_text(encoding="utf-8")
        return [x for x in text.splitlines() if x and not x.startswith("#")]

    ours, theirs = settings("kbot-kraken.conf"), settings("kbot.conf")
    assert [x for x in ours if x not in theirs] == ["shared_buffers = 512MB"]
    assert [x for x in theirs if x not in ours] == ["shared_buffers = 3GB"]
    assert len(ours) == len(theirs)


def test_every_unit_of_kraken_is_installed_and_every_timer_enabled() -> None:
    units = {p.name for p in (DEPLOY / "systemd").glob("*-kraken*")}
    assert 'for unit in "$repo"/deploy/systemd/*-kraken*; do' in LINES
    timers = {u for u in units if u.endswith(".timer")}
    assert set(_array("timers")) == timers - SIMULATED
    # those of the simulated wait for its account: its own script enables them, and only it
    enabled = re.findall(r"^ *systemctl enable --now (.*\.timer)$", SIMULATED_TEXT, re.MULTILINE)
    assert [set(line.split()) for line in enabled] == [SIMULATED]
    assert timers >= SIMULATED
    started = set(re.findall(r"systemctl start (\S+-kraken\.service)", COMMANDS))
    assert started <= units
    # the ones with no timer and nobody that starts them but this script
    assert "kbot-ensayo-kraken.service" in started


def test_the_directories_are_all_that_its_units_write() -> None:
    made = _body("the_directories").split("for directory in ")[1].split("; do")[0]
    made = {KRAKEN.data.as_posix() + "/" + d for d in made.replace("\\", " ").split()}
    written = set()
    for unit in (DEPLOY / "systemd").glob("*-kraken*.service"):
        for line in unit.read_text(encoding="utf-8").splitlines():
            if line.startswith("ReadWritePaths="):
                written |= set(line.split("=", 1)[1].split())
    lock = "/run/kbot/kraken-rest.lock"
    assert written - {lock} <= made
    recorder = (DEPLOY / "systemd" / "svc-ingest-kraken.service").read_text(encoding="utf-8")
    assert f"Environment={rest.BLOQUEO_ENV}={lock}" in recorder.splitlines()
    creates = (DEPLOY / "etc" / "tmpfiles.d" / "kbot-kraken.conf").read_text(encoding="utf-8")
    assert f"f {lock} 0660 root kbot -" in creates.splitlines()


def test_uv_is_the_one_that_was_verified() -> None:
    code = (DEPLOY / "install" / "02_codigo.sh").read_text(encoding="utf-8")
    version = re.search(r'^uv_version="(\S+)"$', code, re.MULTILINE)
    assert version and f'uv_version="{version[1]}"' in LINES


def test_the_upload_is_waited_for_and_its_deferral_is_not_a_success() -> None:
    body = _body("the_copy_and_its_restore")
    assert body.index("kbot-upload-kraken") < body.index("kbot-backup-kraken")
    assert body.rindex("kbot-backup-kraken") < body.rindex("kbot-upload-kraken")
    assert 'if state.get("aplazada"):' in body and "sys.exit(3)" in body
    assert '[[ $copied -eq 0 ]] || stop "there is no copy of Kraken in the bucket"' in body
    assert body.index("kbot-ensayo-kraken") > body.index("$copied -eq 0")

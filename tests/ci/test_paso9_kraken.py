"""The step 9 of ``11_kraken.sh`` run by bash (02 §7.11.6, KI7; F5K1C-10): the copy that it makes is
uploaded, read again and verified at whatever hour it gets there. The clock, systemd and the bucket
are of the test (``paso9.py``); the step, the upload and its cadence are the real ones."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kbot.upload import state

BASH = shutil.which("bash")
SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "install" / "11_kraken.sh"
FOUND = re.search(
    r"^the_copy_and_its_restore\(\) {\n.*?^}$",
    SCRIPT.read_text(encoding="utf-8"),
    flags=re.MULTILINE | re.DOTALL,
)
HARNESS = """set -euo pipefail
shopt -s inherit_errexit
root=$1 units=$2 python=$3 own=$1/kraken
step() { :; }
stop() { echo "$*" >&2; exit 1; }
date() { command date -d "@$(cat "$root/ahora")" "$@"; }
sleep() { echo $(($(cat "$root/ahora") + $1)) >"$root/ahora"; }
systemctl() { "$python" "$units" "$root" "$2"; }
journalctl() { :; }
install() { cat >"${@: -1}"; }
restored() { :; }
"""


def _run(root: Path, moment: str, deferred: list[int]) -> subprocess.CompletedProcess[str]:
    assert FOUND and BASH
    at = int(datetime.fromisoformat(f"2026-12-28T{moment}:00+00:00").astimezone(UTC).timestamp())
    (root / "ahora").write_text(f"{at}\n", encoding="utf-8")
    (root / "aplazadas").write_text(json.dumps(deferred), encoding="utf-8")
    # the last command asks for the restore of a server, that is not here
    body = FOUND[0].replace('KBOT_INSTANCIA=kraken "$python" -m kbot.restore comprobar', "restored")
    script = root / "paso.sh"
    script.write_text(
        f"{HARNESS}{body}\nthe_copy_and_its_restore\n", encoding="utf-8", newline="\n"
    )
    units = Path(__file__).with_name("paso9.py")
    return subprocess.run(
        [
            BASH,
            script.as_posix(),
            root.as_posix(),
            units.as_posix(),
            Path(sys.executable).as_posix(),
        ],
        capture_output=True,
        text=True,
        timeout=100,
        check=False,
    )


def _verified(root: Path) -> list[str]:
    known = state.load(root / "kraken" / "subidas" / state.STATE)
    assert known is not None
    return sorted(known["verificadas"])


@pytest.mark.parametrize(
    ("moment", "copy"),
    [("06:10", "0610"), ("07:10", "0710"), ("11:05", "1105"), ("23:40", "0001")],
)
def test_the_copy_is_in_the_bucket_at_whatever_hour(tmp_path: Path, moment: str, copy: str) -> None:
    done = _run(tmp_path, moment, [])
    assert done.returncode == 0, done.stderr
    assert [n[18:22] for n in _verified(tmp_path)] == [copy]


def test_a_deferral_takes_it_to_an_hour_without_cadence(tmp_path: Path) -> None:
    """At 06 the turn is another's: at 07 that copy goes, and then the new one, that is of 07."""
    done = _run(tmp_path, "06:10", [6])
    assert done.returncode == 0, done.stderr
    assert "try 1: deferred" in done.stdout
    assert [n[18:22] for n in _verified(tmp_path)] == ["0610", "0701"]


def test_repeated_it_wants_the_new_copy_and_not_the_old_one(tmp_path: Path) -> None:
    for moment in ("07:10", "08:10"):
        done = _run(tmp_path, moment, [])
        assert done.returncode == 0, done.stderr
    assert [n[18:22] for n in _verified(tmp_path)] == ["0710", "0810"]


def test_three_deferrals_are_no_copy(tmp_path: Path) -> None:
    done = _run(tmp_path, "06:10", [6, 7, 8])
    assert done.returncode == 1
    assert "there is no copy of Kraken in the bucket" in done.stderr
    assert "kbot-ensayo-kraken.service" not in (tmp_path / "unidades").read_text(encoding="utf-8")

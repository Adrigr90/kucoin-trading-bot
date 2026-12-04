"""E5-11: the journal of the extraction is published only when journalctl and the filter end
well, with a journalctl simulated on the PATH (tools/e5/extraer.sh, ``copy_journal``)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "e5" / "extraer.sh"
EVENT = '{"event": "ws_connected", "trade_type": "SPOT"}'
OTHER = '{"event": "candle_closed"}'

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash"
)


def _run(tmp_path: Path, lines: list[str], code: int) -> tuple[int, Path]:
    stub = tmp_path / "bin"
    stub.mkdir()
    body = "".join(f"printf '%s\\n' '{line}'\n" for line in lines)
    (stub / "journalctl").write_text(f"#!/bin/sh\n{body}exit {code}\n", encoding="utf-8")
    (stub / "journalctl").chmod(0o755)
    out = tmp_path / "out"
    out.mkdir()
    done = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}"; copy_journal 2026-11-18 2026-11-19 "{out}"'],
        env={"PATH": f"{stub}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, out / "diario_grabador.jsonl"


def test_a_good_reading_publishes_only_the_events(tmp_path: Path) -> None:
    code, journal = _run(tmp_path, [EVENT, OTHER, EVENT], 0)
    assert code == 0
    assert journal.read_text(encoding="utf-8").splitlines() == [EVENT, EVENT]
    assert not list(journal.parent.glob("*.tmp"))


def test_a_failure_after_whole_lines_publishes_nothing(tmp_path: Path) -> None:
    """The reproduction of the review: three whole lines, then exit 42."""
    code, journal = _run(tmp_path, [EVENT, EVENT, EVENT], 42)
    assert code != 0 and not journal.exists()


def test_a_failure_without_output_publishes_nothing(tmp_path: Path) -> None:
    code, journal = _run(tmp_path, [], 1)
    assert code != 0 and not journal.exists()


def test_no_event_is_a_valid_empty_answer(tmp_path: Path) -> None:
    """grep finds nothing: an empty journal is published, and medir_e5 refuses it later."""
    code, journal = _run(tmp_path, [OTHER], 0)
    assert code == 0 and journal.read_text(encoding="utf-8") == ""


def test_sourcing_the_script_runs_nothing() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.rstrip().endswith('if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then\n  main "$@"\nfi')
    assert "|| true\nmv" not in text

"""The extraction of the calibration publishes a file only when its query and its compression
ended well, with sudo/psql simulated on the PATH (tools/calibracion/extraer.sh, ``run_query``)."""

from __future__ import annotations

import gzip
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "calibracion" / "extraer.sh"
QUERIES = ROOT / "tools" / "calibracion" / "sql"

POSIX = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash"
)


def _run(tmp_path: Path, lines: list[str], code: int) -> tuple[int, Path]:
    stub = tmp_path / "bin"
    stub.mkdir()
    body = "".join(f"printf '%s\\n' '{line}'\n" for line in lines)
    (stub / "sudo").write_text(f"#!/bin/sh\n{body}exit {code}\n", encoding="utf-8")
    (stub / "sudo").chmod(0o755)
    out = tmp_path / "libros.csv.gz"
    done = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}"; run_query x.sql "{out}" 2026-12-05'],
        env={"PATH": f"{stub}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, out


@POSIX
def test_a_good_query_publishes_its_compressed_output(tmp_path: Path) -> None:
    code, out = _run(tmp_path, ["a,b", "1,2"], 0)
    assert code == 0
    assert gzip.decompress(out.read_bytes()).decode("utf-8").splitlines() == ["a,b", "1,2"]
    assert not list(tmp_path.glob("*.tmp"))


@POSIX
def test_a_failed_query_after_some_lines_publishes_nothing(tmp_path: Path) -> None:
    code, out = _run(tmp_path, ["a,b", "1,2"], 3)
    assert code != 0
    assert not out.exists()


@POSIX
def test_the_script_passes_shellcheck() -> None:
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck is not installed")
    done = subprocess.run(["shellcheck", str(SCRIPT)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout


def test_the_queries_never_write_nor_read_a_fee() -> None:
    for path in QUERIES.glob("*/*.sql"):
        text = path.read_text(encoding="utf-8")
        code = "\n".join(line for line in text.splitlines() if not line.startswith("--"))
        for verb in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE ", "ALTER ", "DROP ", "CREATE "):
            assert verb not in code.upper(), (path.name, verb)
        assert code.lstrip().startswith("COPY (") and "TO STDOUT" in code, path.name
        assert "fee" not in code.lower(), path.name  # F4E4-14
        assert "'2026-12-20 00:00:00+00'" in code, path.name
        if path.parent.name == "por_dia":
            assert "'2026-11-19 22:10:00+00'" in code and ":'dia'" in code, path.name
    script = (ROOT / "tools" / "calibracion" / "extraer.sh").read_text(encoding="utf-8")
    for needed in (
        "default_transaction_read_only=on",
        "statement_timeout=1800s",
        "timezone=UTC",
        "sudo -u postgres",
        "quiet_time",
        "NOT_BEFORE=2026-12-20T00:35:00Z",
    ):
        assert needed in script, needed

"""Mutation testing of the tests of the external disk (02 §13.1, point 4, E4c-3; fourteenth
review): it puts back, one at a time, bugs the reviews found, and checks that the tests
catch each one.

Each mutant of the verifier or of the model of the PC is measured twice, apart, each on a
clean Hypothesis database: by the fixed traces (``test_trace_*``) and by the random search
alone (``TestExternalDisk``). The two mutants of the real script are measured by its own
test, which runs it whole with Windows PowerShell 5.1 or PowerShell 7. A mutant of the
model of the PC never reaches the real script, and the other way round: each is measured
where it lives.

Usage, from the repository root (it restores every file it touches, also when stopped with
Ctrl+C; never while another test is running on the same checkout)::

    python -m tools.mutantes_externo [--examples N] [--only TEXT ...] [--how trazas,azar,guion]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "src" / "kbot" / "archive" / "externo.py"
MODEL = REPO / "tests" / "unit" / "archive" / "test_externo_model.py"
SCRIPT = REPO / "tools" / "pc" / "sincronizar.ps1"
MODEL_TEST = "tests/unit/archive/test_externo_model.py"
SCRIPT_TEST = "tests/unit/pc/test_sincronizar.py"


@dataclass(frozen=True)
class Mutant:
    label: str
    path: Path
    old: str
    new: str


MUTANTS = (
    Mutant(
        "E4C3-09: the acknowledgements published before the state is saved",
        SOURCE,
        "        self._prune()\n        self._save()\n",
        "        self._prune()\n        self._announce()\n        self._save()\n",
    ),
    Mutant(
        "E4C3-09, residual: the loaded state announced without confirming it",
        SOURCE,
        "        self._load()\n        self._confirm()\n        self._announce()",
        "        self._load()\n        self._announce()",
    ),
    Mutant(
        "E4C3-10: the point never goes back",
        SOURCE,
        '        record["punto"] = point\n',
        '        if point is not None or record.get("punto") is None:\n'
        '            record["punto"] = point\n',
    ),
    Mutant(
        "E4C3-20: the unreadable files retried first",
        SOURCE,
        "                if name in unreadable:\n                    continue",
        "                if False and name in unreadable:\n                    continue",
    ),
    Mutant(
        "E4C3-21: a resynchronization answered before the observation is settled",
        SOURCE,
        "        # Answered only once the last observation the disk sent is settled: read and\n",
        '        record["resincronizacion"] = nonce\n        return\n'
        "        # Answered only once the last observation the disk sent is settled: read and\n",
    ),
    Mutant(
        "E4C3-19: the barrier of a retirement ignored",
        SOURCE,
        'if disk not in self.state["discos"] and seen in retired.get("barrera", []):',
        'if False and disk not in self.state["discos"] and seen in retired.get("barrera", []):',
    ),
    Mutant(
        "E4C3-02, model of the PC: an observation without its dependencies",
        MODEL,
        '                "dependencias": held,\n',
        '                "dependencias": [],\n',
    ),
    Mutant(
        "E4C3-01, model of the PC: an answer from other bytes",
        MODEL,
        "data[offset : offset + length]",
        "data[offset + 1 : offset + 1 + length]",
    ),
    Mutant(
        "E4C3-11, model of the PC: a cached fingerprint trusted in a full check",
        MODEL,
        "        if known and (key in self.computed or (not fresh and not self.full)):\n",
        "        if known:\n",
    ),
    Mutant(
        "E4C3-16, model of the PC: the closing only when a resynchronization was answered",
        MODEL,
        "        close = True  # the closing goes with every observation\n",
        "        close = resynced  # the closing goes with every observation\n",
    ),
    Mutant(
        "E4C3-16, model of the PC: a blocked visit keeps its number",
        MODEL,
        '                "secuencia": number if reliable else None,  # kept only when reliable\n',
        '                "secuencia": number,  # kept only when reliable\n',
    ),
    Mutant(
        "E4C3-16, real script: the closing only when a resynchronization was answered",
        SCRIPT,
        '    Write-Utf8 (Join-Path $Salida "resincronizar_$Disco.json")'
        " (ConvertTo-Json $cierre -Compress)\n",
        '    if ($Resincronizado) { Write-Utf8 (Join-Path $Salida "resincronizar_$Disco.json")'
        " (ConvertTo-Json $cierre -Compress) }\n",
    ),
    Mutant(
        "E4C3-16, real script: a blocked visit keeps its number",
        SCRIPT,
        "        secuencia = $(if ($ContadorFiable) { $Secuencia } else { $null })\n",
        "        secuencia = $Secuencia\n",
    ),
)


def _caught(selection: list[str], examples: int) -> tuple[bool, str]:
    shutil.rmtree(REPO / ".hypothesis", ignore_errors=True)  # no example of another mutant
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", KBOT_MODEL_EXAMPLES=str(examples))
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-x", *selection],
        cwd=REPO,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    detail = next(
        (line[1:].strip()[:150] for line in done.stdout.splitlines() if line.startswith("E  ")),
        "",
    )
    return done.returncode != 0, detail


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--examples", type=int, default=300)
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--how", default="trazas,azar,guion")
    args = parser.parse_args(argv)
    hows = set(args.how.split(","))
    escaped = 0  # mutants that no measure catches
    for mutant in MUTANTS:
        if args.only and not any(o in mutant.label for o in args.only):
            continue
        original = mutant.path.read_bytes()
        text = original.decode("utf-8")
        if text.count(mutant.old) != 1:
            print(f"NO SE APLICA  {mutant.label}: el texto que muta no está una sola vez")
            return 2
        mutant.path.write_bytes(text.replace(mutant.old, mutant.new).encode("utf-8"))
        try:
            if mutant.path == SCRIPT:
                runs = {"guion": [SCRIPT_TEST]}
            else:
                runs = {
                    "trazas": [MODEL_TEST, "-k", "trace"],
                    "azar": [MODEL_TEST, "-k", "TestExternalDisk"],
                }
            measured = caught_by_any = False
            for how, selection in runs.items():
                if how not in hows:
                    continue
                hit, detail = _caught(selection, args.examples)
                measured, caught_by_any = True, caught_by_any or hit
                print(
                    f"{'CAZADO' if hit else 'ESCAPA'}  {how:6} {mutant.label}  {detail}", flush=True
                )
            escaped += measured and not caught_by_any
        finally:
            mutant.path.write_bytes(original)
    return 1 if escaped else 0


if __name__ == "__main__":
    raise SystemExit(main())

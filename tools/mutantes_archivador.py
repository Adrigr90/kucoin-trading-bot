"""Mutation testing of the model of the archiver (02 §3.9, format 3, DC-04): it puts back,
one at a time, the bugs that the rules R1 to R6 of ``tests/unit/archive/test_archiver_model.py``
must catch, and checks that the model catches each one.

Each mutant of ``src/kbot/archive/archiver.py`` is measured by the random search of the
model, once per seed, each on a clean Hypothesis database; it is caught only if every seed
catches it. A measure catches a mutant only when a test fails (pytest ends with 1); any other
end (an error collecting the tests, an internal error, an interruption) measures nothing, is
shown as ERROR, and the tool then ends with 2.

Usage, from the repository root (it restores the file byte for byte, also when stopped with
Ctrl+C; never while another test is running on the same checkout)::

    python -m tools.mutantes_archivador [--seeds 1 2 ...]
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TARGET = REPO / "src" / "kbot" / "archive" / "archiver.py"
MODEL = "tests/unit/archive/test_archiver_model.py"
EXCEPT_REMOVAL = (
    '                    log.error("day_not_archived", day=day.isoformat(), error=reason)\n'
    "                    remove_orphans(lock, root)\n"
)
MUTANTS: list[tuple[str, list[tuple[str, str]]]] = [
    (
        "M1 publica con una conexión propia, no con la del candado (residual de DC-04)",
        [("archive_day(connect, root, day, publisher=lock)", "archive_day(connect, root, day)")],
    ),
    (
        "M2 no pregunta si el día quedó publicado (COMMIT aplicado, respuesta perdida)",
        [("found = published_generation(lock, day)", "found = None")],
    ),
    (
        "M3 reconcilia (pregunta y retira) con una conexión nueva",
        [
            (
                "                    found = published_generation(lock, day)\n",
                "                    other = connect()\n"
                "                    found = published_generation(other, day)\n",
            ),
            (
                EXCEPT_REMOVAL,
                EXCEPT_REMOVAL.replace("remove_orphans(lock, root)", "remove_orphans(other, root)"),
            ),
        ],
    ),
    (
        "M4 se detiene en el primer día que falla (E4C3-33)",
        [
            (
                "                except Exception as error:\n",
                "                except BaseException:\n                    raise\n"
                "                except Exception as error:  # noqa: BLE001\n",
            )
        ],
    ),
    (
        "M5 no retira los huérfanos al empezar",
        [("        try:\n            remove_orphans(lock, root)\n", "        try:\n")],
    ),
]


def measure(seed: str) -> tuple[int, str]:
    shutil.rmtree(REPO / ".hypothesis", ignore_errors=True)
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            MODEL,
            "-q",
            "-p",
            "no:cacheprovider",
            f"--hypothesis-seed={seed}",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    # The rule that failed is the message of the AssertionError, not a line of the context of
    # the traceback, which shows other rules near it.
    failed = re.search(r"AssertionError: (R[1-6]: [^\n]*)", done.stdout)
    rule = failed.group(1) if failed else ""
    if not rule and done.returncode == 1:
        unexpected = re.search(r"^E\s+(\w+(?:Error|Exception|Archived)\b[^\n]*)", done.stdout, re.M)
        rule = f"excepción inesperada: {unexpected.group(1)}" if unexpected else ""
    return done.returncode, rule


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", nargs="+", default=["1", "2"])
    args = parser.parse_args(argv)
    original = TARGET.read_bytes()
    escaped = errors = 0
    try:
        for label, replacements in MUTANTS:
            text = original.decode("utf-8")
            if any(text.count(old) != 1 for old, _ in replacements):
                print(f"NO SE APLICA  {label}: el texto que muta no está una sola vez")
                return 2
            for old, new in replacements:
                text = text.replace(old, new)
            TARGET.write_bytes(text.encode("utf-8"))
            results = [measure(seed) for seed in args.seeds]
            codes = [code for code, _ in results]
            rule = next((r for _, r in results if r), "")
            if any(code not in (0, 1) for code in codes):
                errors += 1
                print(f"ERROR    {label}: salidas {codes}")
                continue
            caught = all(code == 1 for code in codes)
            escaped += not caught
            print(f"{'CAZADO ' if caught else 'ESCAPA '}  {label}: salidas {codes}  {rule[:90]}")
    finally:
        TARGET.write_bytes(original)
        shutil.rmtree(REPO / ".hypothesis", ignore_errors=True)
    print(f"archivo restaurado: {TARGET.read_bytes() == original}")
    if errors:
        return 2
    return 1 if escaped else 0


if __name__ == "__main__":
    sys.exit(main())

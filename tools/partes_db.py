"""The test files of PostgreSQL in parts that take about the same, one for each job of the CI. All
in one job took 44 of its 45 minutes; by their size, one of three parts took from 36 to more than
45 (26 Dec 2026). Each job says in an annotation how long each of its files took
(``tests/db/conftest.py``): what is slow goes from there to ``SEGUNDOS``.

    python -m tools.partes_db 1/4    # the files of the first of four parts
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Final

CARPETA = Path("tests/db")
# What the slow files took in the CI (26 Dec 2026), and about what the newest take on a PC. The
# recorder makes and drops the partitions of its days in each of its tests.
SEGUNDOS: Final = {
    "test_ingest.py": 1726,
    "test_broker_db.py": 828,
    "test_kraken_db.py": 600,
    "test_declaraciones_db.py": 330,
    "test_index_5_db.py": 250,
    "test_actuaciones_db.py": 203,
    "test_acreditados_db.py": 200,
    "test_resolucion_db.py": 200,
    "test_averias_db.py": 187,
    "test_procesos_db.py": 119,
    "test_recuperacion_db.py": 114,
    "test_instancia_db.py": 110,
    "test_recorrido_db.py": 110,
    "test_procesos_vivos.py": 106,
    "test_asiento_db.py": 102,
    "test_sucesos_db.py": 96,
}
OTRO: Final = 60  # any other: none took more than a minute and a half


def partes(pesos: Mapping[str, int], n: int) -> tuple[tuple[str, ...], ...]:
    """Each file in the part that weighs the least so far, from the slowest file to the fastest:
    every one is in one part and only one. The slowest is in the last part: the job of the first one
    also runs the tests that use no base."""
    out: list[list[str]] = [[] for _ in range(n)]
    total = [0] * n
    for name in sorted(pesos, key=lambda f: (-pesos[f], f)):
        k = total.index(min(total))
        out[k].append(name)
        total[k] += pesos[name]
    return tuple(tuple(sorted(part)) for part in reversed(out))


def ficheros(carpeta: Path = CARPETA) -> dict[str, int]:
    """Those that pytest collects, with about how many seconds they take."""
    return {path.as_posix(): SEGUNDOS.get(path.name, OTRO) for path in carpeta.rglob("test_*.py")}


def main() -> int:
    k, n = (int(number) for number in sys.argv[1].split("/"))
    if not 1 <= k <= n:
        raise SystemExit(f"there is no part {k} of {n}")
    print(*partes(ficheros(), n)[k - 1])
    return 0


if __name__ == "__main__":
    sys.exit(main())

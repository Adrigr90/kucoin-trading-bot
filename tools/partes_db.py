"""The test files of PostgreSQL in parts of about the same size, one for each job of the CI: all in
one job took 44 of its 45 minutes (26 Dec 2026). Each job says in an annotation how long each of its
files took (``tests/db/conftest.py``).

    python -m tools.partes_db 1/3    # the files of the first of three parts
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

CARPETA = Path("tests/db")


def partes(pesos: Mapping[str, int], n: int) -> tuple[tuple[str, ...], ...]:
    """Each file in the part that weighs the least so far, from the largest file to the smallest:
    every one is in one part and only one."""
    out: list[list[str]] = [[] for _ in range(n)]
    total = [0] * n
    for name in sorted(pesos, key=lambda f: (-pesos[f], f)):
        k = total.index(min(total))
        out[k].append(name)
        total[k] += pesos[name]
    return tuple(tuple(sorted(part)) for part in out)


def ficheros(carpeta: Path = CARPETA) -> dict[str, int]:
    """Those that pytest collects, with their size, which says about how long they take. The end of
    a line is one byte in the CI and two in a copy of Windows: it does not count."""
    return {
        path.as_posix(): len(path.read_bytes().replace(b"\r", b""))
        for path in carpeta.rglob("test_*.py")
    }


def main() -> int:
    k, n = (int(number) for number in sys.argv[1].split("/"))
    if not 1 <= k <= n:
        raise SystemExit(f"there is no part {k} of {n}")
    print(*partes(ficheros(), n)[k - 1])
    return 0


if __name__ == "__main__":
    sys.exit(main())

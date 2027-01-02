"""Freezes the portfolio in the shadow (``02`` §12.9.1): writes ``config/sombra/congelado.json``.

    python -m tools.congela_sombra v0.5.0-sombra 2027-01-18

The tag is the one that the reviewer approved, and every file that has a part in the result has to
be here as it is there. The start is a Monday between the 18th of January and the 15th of February
of 2027, and it has to be written before the Friday before it at 18:00 UTC. Once there is one, it
is not written again: another version is another tag, and somebody has to delete the file with a
commit that says why (§12.9.9)."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import tarfile
import tempfile
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Final

from kbot.sombra.congelado import (
    CARPETA,
    DE_FUERA,
    ESPECIFICACION,
    NUMEROS,
    RAIZ,
    RUTA,
    distintos,
    huellas,
)

PRIMERO: Final = date(2027, 1, 18)
ULTIMO: Final = date(2027, 2, 15)
ANTES: Final = timedelta(hours=54)  # from Friday at 18:00 to Monday at 00:00


class NoSeCongela(Exception):
    """One of the conditions is not met."""


def a_tiempo(arranque: date, ahora: datetime) -> None:
    if arranque.weekday() != 0 or not PRIMERO <= arranque <= ULTIMO:
        raise NoSeCongela(f"{arranque} no es un lunes entre el {PRIMERO} y el {ULTIMO}")
    if ahora >= datetime.combine(arranque, time(), UTC) - ANTES:
        raise NoSeCongela(f"para arrancar el {arranque} había que hacerlo antes del viernes 18:00")


def de_la_etiqueta(raiz: Path, etiqueta: str) -> dict[str, str]:
    """The fingerprints of the same files in the tag."""

    def git(*orden: str) -> bytes:
        hecho = subprocess.run(["git", "-C", str(raiz), *orden], capture_output=True, check=False)
        if hecho.returncode:
            raise NoSeCongela(f"git {orden[0]}: {hecho.stderr.decode(errors='replace').strip()}")
        return hecho.stdout

    commit = git("rev-parse", "--verify", f"refs/tags/{etiqueta}^{{commit}}").decode().strip()
    suyos = git("archive", "--format=tar", commit, CARPETA, *DE_FUERA, NUMEROS, ESPECIFICACION)
    with tempfile.TemporaryDirectory() as aparte:
        with tarfile.open(fileobj=io.BytesIO(suyos)) as tar:
            tar.extractall(aparte, filter="data")
        return huellas(Path(aparte))


def congela(raiz: Path, etiqueta: str, arranque: date, ahora: datetime) -> Path:
    a_tiempo(arranque, ahora)
    ruta = raiz / RUTA
    if ruta.exists():
        raise NoSeCongela(f"ya hay {RUTA}")
    suyas, aqui = de_la_etiqueta(raiz, etiqueta), huellas(raiz)
    if cambian := distintos(suyas, aqui):
        raise NoSeCongela(f"no es lo que hay en {etiqueta}: {', '.join(cambian)}")
    dice = {"etiqueta": etiqueta, "arranque": arranque.isoformat(), "archivos": aqui}
    ruta.write_bytes((json.dumps(dice, indent=2, ensure_ascii=False) + "\n").encode())
    return ruta


def main() -> int:
    opciones = argparse.ArgumentParser(prog="tools.congela_sombra")
    opciones.add_argument("etiqueta")
    opciones.add_argument("arranque", type=date.fromisoformat)
    a = opciones.parse_args()
    try:
        print(congela(RAIZ, a.etiqueta, a.arranque, datetime.now(UTC)))
    except NoSeCongela as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

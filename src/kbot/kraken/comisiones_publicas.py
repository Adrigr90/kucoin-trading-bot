"""One capture of Kraken's fees by hand, for the evaluation of the PC (``02`` §12.7.6)::

    python -m kbot.kraken.comisiones_publicas CARPETA_NUEVA

The same two public answers as the daily capture of the recorder (§7.12.6), whole and with the same
index, in a folder that did not exist. A capture that does not give the fee of any contract is not
written."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from kbot.ingest.comisiones import Recibida, observacion
from kbot.kraken.comisiones import RESPUESTAS
from kbot.kraken.rest import Rest


async def recoge(rest: Rest) -> list[Recibida]:
    out = []
    for archivo, ruta in RESPUESTAS:
        answer = await rest.pide(ruta)
        out.append(Recibida(archivo, answer.url, answer.recibida, answer.texto.encode()))
    return out


def guarda(folder: Path, recibidas: Sequence[Recibida]) -> None:
    files = json.loads(json.loads(observacion(recibidas, ("FUTURES",)))["body"])
    folder.mkdir(parents=True)  # never over another one
    for name, text in files.items():
        (folder / name).write_bytes(text.encode())


async def captura(folder: Path) -> None:
    async with Rest() as rest:
        guarda(folder, await recoge(rest))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Las comisiones públicas de Kraken")
    parser.add_argument("carpeta", type=Path)
    folder: Path = parser.parse_args(argv).carpeta
    if folder.exists():
        parser.error(f"{folder} ya existe: cada captura va en una carpeta nueva")
    asyncio.run(captura(folder))
    return 0


if __name__ == "__main__":
    sys.exit(main())

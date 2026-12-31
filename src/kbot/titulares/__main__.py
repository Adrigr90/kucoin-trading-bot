"""``python -m kbot.titulares --dir DIR --fuentes FILE``: one round (``02`` §11.1)."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

import httpx
import structlog

from kbot.titulares.graba import AGENTE, PLAZO, Fuente, fuentes, ronda
from kbot.upload.durable import read_json

log = structlog.get_logger("kbot.titulares")


async def _ronda(carpeta: Path, lista: tuple[Fuente, ...]) -> tuple[int, int]:
    async with httpx.AsyncClient(
        headers={"User-Agent": AGENTE}, timeout=PLAZO, trust_env=False
    ) as cliente:
        return await ronda(carpeta, lista, cliente)


def main() -> int:
    opciones = argparse.ArgumentParser(prog="kbot.titulares")
    opciones.add_argument("--dir", type=Path, required=True)
    opciones.add_argument("--fuentes", type=Path, required=True)
    a = opciones.parse_args()
    lista = fuentes(read_json(a.fuentes))
    pedidas, malas = asyncio.run(_ronda(a.dir, lista))
    log.info("titulares.ronda", pedidas=pedidas, fallidas=malas)
    # One source down is normal and has its line. All of them down is ours.
    return 1 if malas == pedidas > 1 else 0


if __name__ == "__main__":
    raise SystemExit(main())

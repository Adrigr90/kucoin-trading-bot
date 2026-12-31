"""``python -m kbot.titulares --dir DIR --fuentes FILE``: one round (``02`` §11.1)."""

from __future__ import annotations

import argparse
from pathlib import Path

import httpx
import structlog

from kbot.titulares.graba import AGENTE, PLAZO, fuentes, ronda
from kbot.upload.durable import read_json

log = structlog.get_logger("kbot.titulares")


def main() -> int:
    opciones = argparse.ArgumentParser(prog="kbot.titulares")
    opciones.add_argument("--dir", type=Path, required=True)
    opciones.add_argument("--fuentes", type=Path, required=True)
    a = opciones.parse_args()
    lista = fuentes(read_json(a.fuentes))
    with httpx.Client(
        headers={"User-Agent": AGENTE}, timeout=PLAZO, follow_redirects=False, trust_env=False
    ) as cliente:
        pedidas, malas = ronda(a.dir, lista, cliente)
    log.info("titulares.ronda", pedidas=pedidas, fallidas=malas)
    # One source down is normal and has its line. All of them down is ours.
    return 1 if malas == pedidas > 1 else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""``python -m kbot.avisos recoge|envia|empareja``: one pass of each program (``02`` §13.3).

``recoge`` looks and has no network; ``envia`` talks to Telegram and does not see the base;
``empareja``, once, finds which chat is the owner's. They begin every minute, so each one loads
only what it uses."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from kbot.avisos.buzon import Buzon, MalConfigurado

if TYPE_CHECKING:
    from kbot.avisos.telegram import Telegram

log = structlog.get_logger("kbot.avisos")

CUENTA = "KBOT_CUENTA"  # the paper account, when the simulated is installed
PRUEBA = "KBOT_TELEGRAM_API"  # the address of a test, which has to be of this machine


def recoge(dir_: Path, resumenes: Path) -> int:
    from kbot.avisos.recogida import Ojos, Recogida

    eyes, account = Ojos(), os.environ.get(CUENTA, "")
    if account:
        from kbot.core.instancia import INSTANCE
        from kbot.db.conexion import connect

        eyes = Ojos(
            conectar=lambda: connect(INSTANCE.dsn("kbot_watchdog")),
            cuenta=int(account),
            resumenes=resumenes,
        )
    state = dir_ / "estado"
    done = Recogida(Buzon(dir_ / "buzon", state), state, eyes)
    new = done.pasada(datetime.now(UTC))
    log.info("pasada", nuevos=new, fuentes_sin_leer=sorted(done.fallos))
    return 0


def envia(dir_: Path, memoria: Path) -> int:
    from kbot.avisos.envio import Envio
    from kbot.avisos.telegram import CHAT

    # Of one file, so they are always of the same pairing (F7E1-08).
    key, _, chat = _secreto("telegram").partition("\n")
    if not CHAT.fullmatch(chat):
        raise MalConfigurado("el chat no es un número")
    done = Envio(Buzon(dir_ / "buzon"), _telegram(key), int(chat), memoria)
    return 0 if done.pasada(datetime.now(UTC)) else 1


def empareja_el_chat() -> int:
    """The chat goes to the output, alone; what the owner has to read, to the other one."""
    from kbot.avisos.empareja import SinPareja, empareja, saluda

    telegram = _telegram(_secreto("clave"))
    try:
        chat = empareja(telegram, lambda line: print(line, file=sys.stderr, flush=True))
        saluda(telegram, chat)
    except SinPareja as error:
        print(error, file=sys.stderr)
        return 1
    print(chat)
    return 0


def _secreto(name: str) -> str:
    """What ``LoadCredential=`` leaves, which only this program sees."""
    return (Path(os.environ["CREDENTIALS_DIRECTORY"]) / name).read_text("utf-8").strip()


def _telegram(key: str) -> Telegram:
    from kbot.avisos.telegram import Telegram, direccion

    return Telegram(key, api=direccion(os.environ.get(PRUEBA)))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kbot.avisos")
    orders = parser.add_subparsers(dest="orden", required=True)
    for name in ("recoge", "envia"):
        orders.add_parser(name).add_argument("--dir", type=Path, required=True)
    orders.choices["recoge"].add_argument("--resumenes", type=Path, required=True)
    orders.choices["envia"].add_argument("--memoria", type=Path, required=True)
    orders.add_parser("empareja")
    given = parser.parse_args(argv)
    try:
        if given.orden == "recoge":
            return recoge(given.dir, given.resumenes)
        if given.orden == "envia":
            return envia(given.dir, given.memoria)
        return empareja_el_chat()
    except MalConfigurado as error:  # it does not say what was given
        print(error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

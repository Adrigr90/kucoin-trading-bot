"""``python -m kbot.watchdog verificar|alerta|resumen`` (``02`` §7.7.8 and §7.7.9): whether the
local register of the watchdog holds, and says the same as the base; the line that systemd leaves
in it when a service fails (``kbot-alerta@.service``); and the summary of a day for the owner
(``kbot-resumen.timer``), yesterday's if it is not said which. The summary ends with 1 if there is
something that it could not read.

``verificar`` writes nothing, and it can be run with the watchdog alive. What it finds comes out
one line each, and it ends with 1. It cannot see lines taken from the end after the last closed
round, nor protects from who can write all the files again."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final

import psycopg

from kbot.db.roles import DATABASE, SOCKET_DIR
from kbot.watchdog.registro import Registro, RegistroError, Ronda, falta, foto, leer

REGISTRO: Final = Path("/var/lib/kbot-watchdog/registro")
REPOSITORIO: Final = Path(__file__).resolve().parents[3]
CONFIGURACION: Final = Path("config/procesos.json")
ACCIONES: Final = "SELECT action_id FROM ops.watchdog_actions WHERE paper_account_id = %s"


def _actuaciones(carpeta: Path) -> Mapping[str, bool]:
    """Each action of the register, and whether it has its result."""
    lineas = [x for c in leer(carpeta)[0] for x in c.lineas]
    hechas = {x.datos["actuacion"] for x in lineas if x.clase == "resultado"}
    given = (x.datos["actuacion"] for x in lineas if x.clase == "actuacion")
    return {name: name in hechas for name in given}


def verificar(carpeta: Path, base: tuple[psycopg.Connection, int] | None = None) -> list[str]:
    """What does not hold: of the register alone, or against the actions of an account."""
    cadenas, roturas = leer(carpeta)
    if (carpeta / "ronda").exists():
        ronda = Ronda.de((carpeta / "ronda").read_bytes())
        if ronda is not None:  # one that was cut is of a round that did not end
            roturas = [*roturas, *falta(ronda, cadenas)]
    found = [f"{r.archivo}, línea {r.linea}: {r.motivo}" for r in roturas]
    if cadenas and not (carpeta / "ronda").exists():
        found.append("ronda: falta el archivo")
    for linea in (x for c in cadenas for x in c.lineas if x.clase == "infraccion"):
        try:
            foto(carpeta, linea.datos["foto_sha256"])
        except RegistroError as error:
            found.append(f"infracción {linea.huella}: su foto no está: {error}")
    if base is None:
        return found
    conn, cuenta = base
    before = _actuaciones(carpeta)
    # the base in the middle: the watchdog may go on meanwhile
    there = {name for (name,) in conn.execute(ACCIONES, (cuenta,)).fetchall()}
    after = _actuaciones(carpeta)
    found += [f"actuación {n}: con resultado y sin estar en la base"
              for n, done in before.items() if done and n not in there]  # fmt: skip
    found += [f"actuación {n}: en la base y no en el registro" for n in sorted(there - set(after))]
    return found


def _conectar() -> psycopg.Connection:
    role = f"host={SOCKET_DIR} dbname={DATABASE} user=kbot_watchdog"
    return psycopg.connect(os.environ.get("KBOT_PROCESO_DSN", role))


def _resumen(cuenta: int, dia: date | None, registro: Path, carpeta: Path | None) -> int:
    """Its modules are only of the summary: the line of a failed service needs none of them."""
    from kbot.procesos.configuracion import leer as configuracion
    from kbot.watchdog.resumen import RESUMENES, DiaPorLlegar, resumir

    def cadencia() -> timedelta:
        return configuracion(REPOSITORIO / CONFIGURACION, REPOSITORIO).calendario.cadencia

    now = datetime.now(UTC)
    day = dia or now.date() - timedelta(days=1)
    try:
        whole = resumir(_conectar, cuenta, day, registro, carpeta or RESUMENES, cadencia, now)
    except DiaPorLlegar as error:
        print(f"no se puede: {error}", file=sys.stderr)
        return 2
    return 0 if whole else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="el registro local del watchdog (02 §7.7.8)")
    parser.add_argument("--registro", type=Path, default=REGISTRO)
    orders = parser.add_subparsers(dest="orden", required=True)
    check = orders.add_parser("verificar")
    check.add_argument("--cuenta", type=int, help="sin ella, solo el registro")
    alert = orders.add_parser("alerta")
    alert.add_argument("unidad")
    daily = orders.add_parser("resumen")
    daily.add_argument("--cuenta", type=int, required=True)
    daily.add_argument("--dia", type=date.fromisoformat, help="AAAA-MM-DD, en UTC")
    daily.add_argument("--carpeta", type=Path)
    given = parser.parse_args(argv)
    try:
        if given.orden == "alerta":
            register = Registro(given.registro, lambda: datetime.now(UTC))
            register.anotar("fallo", {"unidad": given.unidad})
            print(f"alerta: {given.unidad} ha fallado")
            return 0
        if given.orden == "resumen":
            return _resumen(given.cuenta, given.dia, given.registro, given.carpeta)
        if given.cuenta is None:
            found = verificar(given.registro)
        else:
            with _conectar() as conn:
                found = verificar(given.registro, (conn, given.cuenta))
    except (OSError, RegistroError, psycopg.Error) as error:
        print(f"no se puede: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    for line in found:
        print(line)
    print("el registro no se sostiene" if found else "el registro se sostiene")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

"""``python -m kbot.watchdog verificar|alerta`` (``02`` §7.7.8): whether the local register of the
watchdog holds, and says the same as the base; and the line that systemd leaves in it when a service
fails (``kbot-alerta@.service``).

``verificar`` writes nothing, and it can be run with the watchdog alive. What it finds comes out
one line each, and it ends with 1. It cannot see lines taken from the end after the last closed
round, nor protects from who can write all the files again."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import psycopg

from kbot.db.roles import DATABASE, SOCKET_DIR
from kbot.watchdog.registro import Registro, RegistroError, Ronda, falta, foto, leer

REGISTRO: Final = Path("/var/lib/kbot-watchdog/registro")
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="el registro local del watchdog (02 §7.7.8)")
    parser.add_argument("--registro", type=Path, default=REGISTRO)
    orders = parser.add_subparsers(dest="orden", required=True)
    check = orders.add_parser("verificar")
    check.add_argument("--cuenta", type=int, help="sin ella, solo el registro")
    alert = orders.add_parser("alerta")
    alert.add_argument("unidad")
    given = parser.parse_args(argv)
    try:
        if given.orden == "alerta":
            register = Registro(given.registro, lambda: datetime.now(UTC))
            register.anotar("fallo", {"unidad": given.unidad})
            print(f"alerta: {given.unidad} ha fallado")
            return 0
        if given.cuenta is None:
            found = verificar(given.registro)
        else:
            role = f"host={SOCKET_DIR} dbname={DATABASE} user=kbot_watchdog"
            with psycopg.connect(os.environ.get("KBOT_PROCESO_DSN", role)) as conn:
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

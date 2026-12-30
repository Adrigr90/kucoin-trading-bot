"""``python -m kbot.propietario`` (``02`` §7.8.2): what only the owner of a paper account may do,
while there is no panel (F7). It runs in the server as the system user ``postgres`` and takes the
role ``kbot_owner``, the only one that the functions it calls admit.

**It writes nothing by itself,** and it does not decide whether something can be done: the function
does, in its transaction, with the account taken. Before calling it, it shows the account, what
there is and what it is going to ask for, and waits for its name to be typed. Without a terminal it
does nothing, unless ``--confirmo`` says the name.

**What is asked has an identity,** shown before it is sent: an ``audit_id``, a hold, or the name of
what it is about. If the answer is lost, the same order with it gives the same result.

It is no second factor: who can run it is already an administrator of the server."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

import psycopg
from psycopg.types.json import Jsonb

from kbot.capa.foto import UNBOUNDED
from kbot.core.instancia import INSTANCE
from kbot.db.conexion import connect
from kbot.db.roles import OWNER
from kbot.limits import DmParseError, parse_dm_limits
from kbot.procesos.configuracion import LIMITES
from kbot.watchdog.resumen import EN_CONFLICTO, NoDisponible, Resumen

REPOSITORIO: Final = Path(__file__).resolve().parents[2]
TOMAR: Final = "SELECT trading.lock_account(%s, 'propietario')"
ABRIR: Final = "SELECT trading.open_account(%s, %s)"
PARADA: Final = "SELECT ops.owner_halt(%s, %s, %s)"
ACCION: Final = "SELECT trading.record_owner_action(%s, %s)"
RENUNCIA: Final = "SELECT trading.ask_resolution(%s, %s)"
DECLARACION: Final = "SELECT trading.declare_input(%s, %s)"
EVENTO: Final = "SELECT ops.resolve_event(%s, %s)"
ACTUACION: Final = "SELECT ops.resolve_watchdog(%s, %s, %s)"
CONSERVAR: Final = "SELECT market.feed_keep(%s, %s)"
SOLTAR: Final = "SELECT market.feed_keep_end(%s)"

CUENTA: Final = """
SELECT a.paper_account_id, a.name, a.capital, a.created_at FROM trading.paper_accounts a
"""
FALLIDOS: Final = """
SELECT e.event_id::text, e.dedupe_key FROM ops.events e
JOIN ops.event_results r ON r.event_id = e.event_id AND r.terminal AND r.outcome = 'fallido'
WHERE e.paper_account_id = %(cuenta)s
  AND NOT EXISTS (SELECT 1 FROM ops.event_resolutions s WHERE s.event_id = e.event_id)
ORDER BY e.seq
"""
SIN_RESPUESTA: Final = """
SELECT 'acción ' || a.kind, a.audit_id, a.received_at FROM trading.owner_actions a
WHERE a.paper_account_id = %(cuenta)s
  AND NOT EXISTS (SELECT 1 FROM trading.owner_action_results r WHERE r.audit_id = a.audit_id)
UNION ALL
SELECT 'renuncia de ' || q.result_id, q.audit_id, q.asked_at FROM trading.result_resolutions q
WHERE q.paper_account_id = %(cuenta)s
  AND NOT EXISTS (SELECT 1 FROM trading.result_resolution_ends e WHERE e.audit_id = q.audit_id)
ORDER BY 3, 2
"""
RETENCIONES: Final = """
SELECT h.hold_id::text, h.desde FROM market.feed_holds h
WHERE h.kind = 'abierta' AND h.interest_id IS NULL AND NOT EXISTS (
    SELECT 1 FROM market.feed_holds c WHERE c.hold_id = h.hold_id AND c.kind = 'cerrada'
)
ORDER BY h.desde, h.hold_id
"""
# What is known of a result: its last revision, and the ends that its last step saw (§7.6.6).
RESULTADO: Final = """
SELECT v.revision, s.worst_known::text, s.open_ends, v.evidence::jsonb ->> 'falta',
    v.evidence::jsonb ->> 'retenido', r.position_id, r.market
FROM trading.sim_results r
JOIN LATERAL (
    SELECT x.revision, x.evidence FROM trading.sim_evidence x
    WHERE x.result_id = r.result_id ORDER BY x.revision DESC LIMIT 1
) v ON true
LEFT JOIN trading.life_steps s
    ON s.paper_account_id = r.paper_account_id AND s.position_id = r.position_id
WHERE r.paper_account_id = %s AND r.result_id = %s
"""
PEDIDA: Final = """
SELECT q.revision, q.worst_known::text, q.open_ends FROM trading.result_resolutions q
WHERE q.audit_id = %s
"""
ESTADO: Final = """
SELECT s.state FROM trading.risk_states s WHERE s.paper_account_id = %s AND s.seq = %s
"""
DEL_EVENTO: Final = (
    "SELECT e.paper_account_id, e.dedupe_key FROM ops.events e WHERE e.event_id = %s"
)

ACCIONES: Final = (
    "reiniciar_pico", "reanudar_tras_dd", "reanudar_parada", "restablecer_estado",
)  # fmt: skip
# What the owner has to do for each block that waits for them.
SALIDAS: Final[Mapping[str, str]] = {
    "pausa_propietario": "quitar-pausa {cuenta} --causa …",
    "halt_dd": "accion {cuenta} reanudar_tras_dd",
    "parada_general": "accion {cuenta} reanudar_parada",
}
NOMBRE: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")


# What says that a record was not written by this version of ``svc-risk``.
AJENO: Final = (LookupError, TypeError, ValueError)


class NoSePuede(Exception):
    """What was asked cannot even be sent."""


@dataclass(frozen=True, slots=True)
class Cuenta:
    numero: int
    nombre: str
    capital: Decimal
    abierta: datetime


@dataclass(frozen=True, slots=True)
class Orden:
    """What is going to be asked: how it is shown, what has to be typed and the call."""

    pide: str
    clave: str  # what is typed to confirm it
    sql: str
    args: tuple[Any, ...]
    cuenta: Cuenta | None = None  # the one that is shown, and taken before the call
    repetir: str = ""  # the identity that repeats it, as an option of the order
    datos: tuple[str, ...] = ()
    toma: bool = True


@dataclass(slots=True)
class Consola:
    """What is said and what is typed."""

    dice: Callable[[str], None] = print
    lee: Callable[[str], str] = input
    terminal: Callable[[], bool] = field(default=lambda: sys.stdin.isatty())


def conectar() -> psycopg.Connection:
    given = f"{INSTANCE.dsn('postgres')} application_name=propietario"
    conn = connect(os.environ.get("KBOT_PROPIETARIO_DSN", given), autocommit=True)
    conn.execute(f"SET ROLE {OWNER}")
    return conn


def _hora(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def cuentas(conn: psycopg.Connection) -> list[Cuenta]:
    return [Cuenta(*row) for row in conn.execute(CUENTA + " ORDER BY 1").fetchall()]


def cuenta_de(conn: psycopg.Connection, nombre: str) -> Cuenta:
    row = conn.execute(CUENTA + " WHERE a.name = %s", (nombre,)).fetchone()
    if row is None:
        there = ", ".join(c.nombre for c in cuentas(conn)) or "ninguna"
        raise NoSePuede(f"no hay ninguna cuenta «{nombre}»; hay: {there}")
    return Cuenta(*row)


# -- what there is -------------------------------------------------------------------------------


def _situacion(conn: psycopg.Connection, cuenta: Cuenta) -> Iterator[str]:
    """The same that the daily summary says of the moment."""
    now = datetime.now(UTC)
    said = Resumen(conn, cuenta.numero, now.date(), Path(), lambda: now - now, now)
    yield f"cuenta {cuenta.nombre} (número {cuenta.numero}), abierta el {_hora(cuenta.abierta)}"
    yield f"  capital inicial: {cuenta.capital:f} {INSTANCE.currency}"
    for title, read in (
        ("estado", said.estado),
        ("equity", said.equity),
        ("posiciones", said.posiciones),
        ("paradas", said.paradas),
    ):
        try:
            first, *rest = read()
        except NoDisponible as error:
            first, rest = f"no disponible: {error}", []
        except AJENO as error:
            first, rest = f"no se entiende lo que hay escrito: {error!r}", []
        yield f"  {title}: {first}"
        yield from (f"  {line}" for line in rest)


def _pendiente(conn: psycopg.Connection, cuenta: Cuenta) -> Iterator[str]:
    """What waits for the owner, each thing with the order that answers it."""
    who, name = {"cuenta": cuenta.numero}, cuenta.nombre
    now = datetime.now(UTC)
    said = Resumen(conn, cuenta.numero, now.date(), Path(), lambda: now - now, now)
    blocks: set[str] = set()
    try:
        blocks |= set(said._paradas())
        with suppress(NoDisponible):
            blocks |= set(said._ultima()[1]["account_blocks"])
    except AJENO as error:
        yield f"no se sabe qué bloqueos hay, y sin saberlo no se dice cómo quitarlos: {error!r}"
    for kind, how in SALIDAS.items():
        if kind in blocks:
            yield f"{kind}: {how.format(cuenta=name)}"
    if "estado_no_fiable" in blocks:
        yield f"estado_no_fiable: accion {name} restablecer_estado --fila …"
    for event, key in conn.execute(FALLIDOS, who).fetchall():
        yield f"evento fallido {key}: evento {name} {event} --causa …"
    for (action,) in conn.execute(EN_CONFLICTO, who).fetchall():
        yield f"actuación del watchdog en conflicto: actuacion {name} {action} --causa …"
    for (result,) in conn.execute(UNBOUNDED, who).fetchall():
        found = conn.execute(RESULTADO, (cuenta.numero, result)).fetchone()
        why = f" ({found[3]})" if found is not None and found[3] else ""
        yield f"resultado sin cota{why}: renunciar {name} {result} --motivo …"


def estado(conn: psycopg.Connection, nombre: str | None) -> Iterator[str]:
    """What there is, and what each order would change. It only reads."""
    found = cuentas(conn) if nombre is None else [cuenta_de(conn, nombre)]
    if not found:
        yield f"no hay ninguna cuenta: abrir <nombre> --capital <{INSTANCE.currency}>"
    for cuenta in found:
        yield from _situacion(conn, cuenta)
        waiting = list(_pendiente(conn, cuenta))
        yield f"  espera al propietario: {len(waiting) or 'nada'}"
        yield from (f"    {line}" for line in waiting)
        asked = conn.execute(SIN_RESPUESTA, {"cuenta": cuenta.numero}).fetchall()
        if asked:
            yield f"  pedido y sin respuesta: {len(asked)}"
        yield from (f"    {what}, --audit {audit}, el {_hora(at)}" for what, audit, at in asked)
    holds = conn.execute(RETENCIONES).fetchall()
    yield f"retenciones del alimento abiertas: {len(holds) or 'ninguna'}"
    yield from (f"  {hold}, desde el {_hora(since)}" for hold, since in holds)


# -- the orders ----------------------------------------------------------------------------------


def _audit(given: argparse.Namespace) -> str:
    return str(given.audit or uuid.uuid4())


def _abrir(conn: psycopg.Connection, given: argparse.Namespace) -> Orden:
    if not NOMBRE.fullmatch(given.cuenta):
        raise NoSePuede("el nombre lleva solo minúsculas, cifras y guiones, hasta 41")
    # The daily loss and the drawdown count from the capital of the limits: with another one the
    # account would be born stopped by its drawdown, or with more to lose than what was approved.
    try:
        limits = parse_dm_limits((REPOSITORIO / LIMITES).read_text(encoding="utf-8"))
    except (OSError, DmParseError) as error:
        raise NoSePuede(f"no se leen los límites de riesgo: {error}") from error
    if given.capital != limits.initial_capital_usdt:
        raise NoSePuede(
            f"los límites de riesgo cuentan desde {limits.initial_capital_usdt:f}"
            f" {INSTANCE.currency}: la cuenta se abre con ese capital y con ninguno más"
        )
    pide = f"abrir la cuenta «{given.cuenta}» con {given.capital:f} {INSTANCE.currency}"
    pide += " simulados, en pausa"
    return Orden(pide, given.cuenta, ABRIR, (given.cuenta, given.capital))


def _parada(conn: psycopg.Connection, given: argparse.Namespace) -> Orden:
    cuenta, raised = cuenta_de(conn, given.cuenta), given.orden == "pausar"
    what = (
        "pausar las entradas nuevas; las salidas siguen"
        if raised
        else "quitar la pausa: podrá haber entradas nuevas"
    )
    args = (cuenta.numero, raised, given.causa)
    return Orden(what, cuenta.nombre, PARADA, args, cuenta, datos=(f"causa: {given.causa}",))


def _accion(conn: psycopg.Connection, given: argparse.Namespace) -> Orden:
    cuenta, audit = cuenta_de(conn, given.cuenta), _audit(given)
    asked = {"audit_id": audit, "kind": given.clase}
    said: tuple[str, ...] = ()
    if (given.clase == "restablecer_estado") != (given.fila is not None):
        raise NoSePuede("--fila es de restablecer_estado, y solo de ella")
    if given.fila is not None:  # the text as it was recorded, to the byte: its hash is of it
        row = conn.execute(ESTADO, (cuenta.numero, given.fila)).fetchone()
        if row is None:
            raise NoSePuede(f"la cuenta no tiene ningún estado {given.fila}")
        asked["restored"] = row[0]
        said = (f"el estado de la fila {given.fila}:", f"  {row[0]}")
    what = f"{given.clase}: la aplicará svc-risk en su próxima evaluación, si procede"
    args = (cuenta.numero, Jsonb(asked))
    return Orden(what, cuenta.nombre, ACCION, args, cuenta, f"--audit {audit}", said)


def _renunciar(conn: psycopg.Connection, given: argparse.Namespace) -> Orden:
    cuenta, audit = cuenta_de(conn, given.cuenta), _audit(given)
    found = conn.execute(RESULTADO, (cuenta.numero, given.resultado)).fetchone()
    if found is None:
        raise NoSePuede(f"la cuenta no tiene ningún resultado {given.resultado}")
    revision, worst, ends, lacks, kept, position, market = found
    before = conn.execute(PEDIDA, (audit,)).fetchone()
    if before is not None:  # it was sent: what was shown then is what is said again
        revision, worst, ends = before
    said = (
        f"resultado {given.resultado}, revisión {revision}, de {position} ({market})",
        f"  asentado: {kept} {INSTANCE.currency}; peor final conocido: {worst or 'ninguno'}",
        f"  continuaciones sin final: {'sin saber' if ends is None else ends}",
        f"  por qué no tiene cota: {lacks or 'no lo dice'}",
        f"motivo: {given.motivo}",
    )
    asked = {
        "audit_id": audit,
        "result_id": str(given.resultado),
        "revision": revision,
        "reason": given.motivo,
        "worst": worst,
        "open": ends,
    }
    what = "renunciar a la cota: queda no_verificable, fuera de las estadísticas"
    args = (cuenta.numero, Jsonb(asked))
    return Orden(what, cuenta.nombre, RENUNCIA, args, cuenta, f"--audit {audit}", said)


def _declarar(conn: psycopg.Connection, given: argparse.Namespace) -> Orden:
    cuenta, audit = cuenta_de(conn, given.cuenta), _audit(given)
    if (given.clase == "tasa") != (given.valor is not None):
        raise NoSePuede("--valor es de una tasa, y solo de ella")
    asked = {
        "audit_id": audit,
        "position_id": given.posicion,
        "kind": given.clase,
        "moment": given.momento.isoformat(),
        "value": None if given.valor is None else str(given.valor),
        "reason": given.motivo,
    }
    datum = "un minuto sin operaciones" if given.clase == "minuto_vacio" else "la tasa del funding"
    value = "" if given.valor is None else f" {given.valor:f}"
    what = f"declarar {datum}{value}, de {_hora(given.momento)}, para {given.posicion}"
    args = (cuenta.numero, Jsonb(asked))
    said = (f"motivo: {given.motivo}",)
    return Orden(what, cuenta.nombre, DECLARACION, args, cuenta, f"--audit {audit}", said)


def _evento(conn: psycopg.Connection, given: argparse.Namespace) -> Orden:
    cuenta = cuenta_de(conn, given.cuenta)
    row = conn.execute(DEL_EVENTO, (given.evento,)).fetchone()
    if row is None or row[0] != cuenta.numero:
        raise NoSePuede(f"la cuenta no tiene ningún evento {given.evento}")
    said = (f"evento: {row[1]}", f"causa: {given.causa}")
    what, args = "dar por visto un evento fallido", (given.evento, given.causa)
    return Orden(what, cuenta.nombre, EVENTO, args, cuenta, toma=False, datos=said)


def _actuacion(conn: psycopg.Connection, given: argparse.Namespace) -> Orden:
    cuenta = cuenta_de(conn, given.cuenta)
    what = "resolver una actuación del watchdog en conflicto: si era la última, quita su parada"
    said = (f"actuación: {given.actuacion}", f"causa: {given.causa}")
    args = (cuenta.numero, given.actuacion, given.causa)
    return Orden(what, cuenta.nombre, ACTUACION, args, cuenta, datos=said)


def _conservar(conn: psycopg.Connection, given: argparse.Namespace) -> Orden:
    hold = given.retencion or uuid.uuid4()
    what = f"conservar el alimento desde el {_hora(given.desde)}, hasta que se suelte: ocupa disco"
    said = (f"retención: {hold}",)
    again = f"--retencion {hold}"
    return Orden(what, str(hold)[:8], CONSERVAR, (hold, given.desde), repetir=again, datos=said)


def _soltar(conn: psycopg.Connection, given: argparse.Namespace) -> Orden:
    what = f"soltar la retención {given.retencion}: sus días se podarán"
    return Orden(what, str(given.retencion)[:8], SOLTAR, (given.retencion,))


def pedir(conn: psycopg.Connection, orden: Orden, confirmo: str | None, consola: Consola) -> bool:
    """Shows it, waits for its confirmation and sends it. Whether it was sent."""
    if orden.cuenta is not None:
        for line in _situacion(conn, orden.cuenta):
            consola.dice(line)
    consola.dice(f"se va a pedir: {orden.pide}")
    for line in orden.datos:
        consola.dice(f"  {line}")
    if orden.repetir:
        consola.dice(f"si se pierde la respuesta, la misma orden con {orden.repetir}")
    if confirmo is None:
        if not consola.terminal():
            raise NoSePuede(f"sin terminal hace falta --confirmo {orden.clave}")
        confirmo = consola.lee(f"escribe {orden.clave} para confirmarlo: ").strip()
    if confirmo != orden.clave:
        consola.dice("no se ha confirmado: no se ha pedido nada")
        return False
    with conn.transaction():
        if orden.cuenta is not None and orden.toma:
            conn.execute(TOMAR, (orden.cuenta.numero,))
        [(answer,)] = conn.execute(orden.sql, orden.args).fetchall()
    consola.dice(f"hecho: {_respuesta(answer)}")
    return True


def _respuesta(given: Any) -> str:
    if isinstance(given, bool):
        return "ha cambiado" if given else "ya estaba así, no ha cambiado nada"
    if isinstance(given, dict):
        return json.dumps(given, ensure_ascii=False, sort_keys=True)
    return str(given)


# -- the command line ----------------------------------------------------------------------------


def _momento(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise argparse.ArgumentTypeError("la hora lleva su zona: 2027-01-05T00:00:00Z")
    return at.astimezone(UTC)


def _numero(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"no es un número: {text}") from None
    if not value.is_finite():
        raise argparse.ArgumentTypeError(f"no es un número: {text}")
    return value


ORDENES: Final[Mapping[str, Callable[[psycopg.Connection, argparse.Namespace], Orden]]] = {
    "abrir": _abrir,
    "pausar": _parada,
    "quitar-pausa": _parada,
    "accion": _accion,
    "renunciar": _renunciar,
    "declarar": _declarar,
    "evento": _evento,
    "actuacion": _actuacion,
    "conservar": _conservar,
    "dejar-de-conservar": _soltar,
}


def analizador() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m kbot.propietario", description="lo que solo puede hacer el propietario"
    )
    orders = parser.add_subparsers(dest="orden", required=True)
    orders.add_parser("estado", help="solo lee").add_argument("cuenta", nargs="?")

    def order(name: str, *options: tuple[str, dict[str, Any]], cuenta: bool = True) -> None:
        sub = orders.add_parser(name)
        if cuenta:
            sub.add_argument("cuenta", help="su nombre")
        for option, how in options:
            sub.add_argument(option, **how)
        sub.add_argument("--confirmo", help="lo que se escribiría para confirmarlo")

    cause = ("--causa", {"required": True})
    reason = ("--motivo", {"required": True})
    audit = ("--audit", {"type": uuid.UUID, "help": "para repetir una petición"})
    order("abrir", ("--capital", {"type": _numero, "required": True}))
    order("pausar", cause)
    order("quitar-pausa", cause)
    order(
        "accion",
        ("clase", {"choices": ACCIONES}),
        ("--fila", {"type": int, "help": "el estado que se restablece, de trading.risk_states"}),
        audit,
    )
    order("renunciar", ("resultado", {"type": uuid.UUID}), reason, audit)
    order(
        "declarar",
        ("posicion", {}),
        ("clase", {"choices": ("minuto_vacio", "tasa")}),
        ("momento", {"type": _momento}),
        ("--valor", {"type": _numero}),
        reason,
        audit,
    )
    order("evento", ("evento", {"type": uuid.UUID}), cause)
    order("actuacion", ("actuacion", {}), cause)
    since = ("--desde", {"type": _momento, "required": True})
    order("conservar", since, ("--retencion", {"type": uuid.UUID}), cuenta=False)
    order("dejar-de-conservar", ("retencion", {"type": uuid.UUID}), cuenta=False)
    return parser


def main(
    argv: Sequence[str] | None = None,
    conecta: Callable[[], psycopg.Connection] = conectar,
    consola: Consola | None = None,
) -> int:
    """0 if it is done, 1 if it was not confirmed, 2 if it cannot be, and 3 if nobody knows."""
    given, console = analizador().parse_args(argv), consola or Consola()
    order: Orden | None = None
    try:
        with conecta() as conn:
            if given.orden == "estado":
                for line in estado(conn, given.cuenta):
                    console.dice(line)
                return 0
            order = ORDENES[given.orden](conn, given)
            return 0 if pedir(conn, order, given.confirmo, console) else 1
    except NoSePuede as error:
        console.dice(f"no se puede: {error}")
        return 2
    except psycopg.Error as error:
        if order is not None and error.sqlstate is None:  # the base did not say it: it was cut
            again = order.repetir or "los mismos datos"
            console.dice(f"se ha cortado, y no se sabe si se hizo. Repite la orden con {again}")
            return 3
        if error.sqlstate is None:
            console.dice(f"la base no responde, y no se ha pedido nada: {error}")
            return 2
        console.dice(f"la base no lo admite: {error.diag.message_primary or error}")
        if error.diag.message_detail:
            console.dice(f"  {error.diag.message_detail}")
        return 2


if __name__ == "__main__":
    sys.exit(main())

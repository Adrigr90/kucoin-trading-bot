"""The consumer of the persistent events (``02`` §7.5.10): it claims, and then does each effect
in one transaction with the end of its event.

An event may be tried more than once, never done twice: if the attempt lost its lease, its end is
refused and the effect goes with it. What fails leaves its error and waits for the next attempt;
after eight, the base fails the event with an alert."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import psycopg

registro = logging.getLogger(__name__)

LARGO_ERROR: Final = 500  # what the result keeps of an error


class Definitivo(Exception):
    """An event that no other attempt can do: it fails now, with its alert."""


@dataclass(frozen=True)
class Evento:
    event_id: str
    attempt: int
    kind: str
    dedupe_key: str
    correlation_id: str
    paper_account_id: int | None
    market: str | None
    symbol: str | None
    origin: str | None
    payload: Mapping[str, Any]
    lease_until: datetime


Efecto = Callable[[psycopg.Connection, Evento], None]


def _evento(row: Mapping[str, Any]) -> Evento:
    read = {
        "payload": json.loads(row["payload"]),  # its canonical text
        "lease_until": datetime.fromisoformat(row["lease_until"]),
    }
    return Evento(**{**row, **read})


def _terminar(conn: psycopg.Connection, evento: Evento, outcome: str, error: str | None) -> None:
    conn.execute(
        "SELECT ops.finish_event(%s, %s, %s, %s)", (evento.event_id, evento.attempt, outcome, error)
    )


def _concesion_perdida(error: psycopg.Error) -> bool:
    return str(error).startswith("concesion_perdida")


def atender(
    conn: psycopg.Connection, consumidor: str, run_id: str, hacer: Efecto, limite: int = 20
) -> tuple[Evento, ...]:
    """One pass over the events of ``consumidor``; those that it completed. ``hacer`` runs inside
    the transaction of the end of its event, and takes there the account if it needs it."""
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        row = conn.execute(
            "SELECT ops.claim_events(%s, %s, %s)", (consumidor, run_id, limite)
        ).fetchone()
    done: list[Evento] = []
    for evento in map(_evento, row[0] if row else ()):
        try:
            with conn.transaction():
                conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                hacer(conn, evento)
                _terminar(conn, evento, "completado", None)
        except psycopg.OperationalError as error:
            if conn.closed:
                raise
            _fallo(conn, evento, error)
        except Exception as error:
            _fallo(conn, evento, error)
        else:
            done.append(evento)
    return tuple(done)


def _fallo(conn: psycopg.Connection, evento: Evento, error: Exception) -> None:
    """The end of an attempt that did not do its effect, already undone."""
    if isinstance(error, psycopg.Error) and _concesion_perdida(error):
        registro.warning("evento %s: concesión perdida", evento.event_id)
        return  # another attempt has it, or will
    registro.warning("evento %s, intento %s: %r", evento.event_id, evento.attempt, error)
    outcome = "fallido" if isinstance(error, Definitivo) else "reintentable"
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            _terminar(conn, evento, outcome, repr(error)[:LARGO_ERROR])
    except psycopg.errors.RaiseException as lost:
        if not _concesion_perdida(lost):
            raise


__all__ = ["Definitivo", "Efecto", "Evento", "atender"]

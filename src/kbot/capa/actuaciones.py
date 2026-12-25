"""What the watchdog sees by itself, and how ``svc-risk`` takes it in (``02`` §7.7.7).

**The watchdog looks without taking the account** (``observar``), in a transaction that writes
nothing: the same snapshot and the same F4 as ``svc-risk``, over the last state stored and without
any action of the owner. A **breach** is one of the three halts that the F4 keeps, in its result
and not in the state from which it started. It carries everything that repeats it.

**How it ends** (``desenlace``) depends on what ``svc-risk`` did from then on, never on what a later
snapshot shows: the F4 saw it too, or it could have seen it and did not, or it is not evaluating.

**An action that was applied** is taken in by repeating the very evaluation of the watchdog
(``integrar``): its snapshot, at its instant and from the same state. What cannot be repeated is a
conflict, which only the owner resolves. It is never evaluated with other inputs."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from kbot.capa.auditoria import foto_guardada
from kbot.capa.cuenta import en_cuenta
from kbot.capa.foto import Proceso
from kbot.capa.parametros import Conjunto, Irrecuperable, vigente
from kbot.capa.riesgo import (
    APLICADA,
    CONJUNTO,
    ESTADO,
    EVALUAR,
    MOTIVOS,
    Auditoria,
    Memoria,
    Partida,
    Servicio,
    canonico,
    en_vigor,
    huella,
    identidad_f4,
    solicitud,
    tomar,
    uno,
)
from kbot.core.clock import from_rfc3339, to_rfc3339
from kbot.limits import RiskLimits
from kbot.risk.quantize import Trace
from kbot.risk.snapshot import Snapshot
from kbot.risk.states import RiskState, evaluar

# The halts that the F4 keeps in its state (§6.10.2), and where.
PARADAS: Final = {
    "limite_diario": "daily_limit_until",
    "halt_dd": "halt_dd_since",
    "parada_general": "general_stop_since",
}
# Longer than the longest transaction of ``svc-risk`` (20 s): when it ends, none that began before
# the breach can still be committed.
ESPERA: Final = timedelta(seconds=30)

Causa = Literal["desacuerdo", "riesgo_parado"]

SIN_VER: Final = "SELECT ops.unseen_breaches(%s, %s, %s)"
ACTUAR: Final = "SELECT ops.watchdog_act(%s, %s, %s)"
CONFLICTO: Final = "SELECT ops.watchdog_conflict(%s, %s, %s)"

# An evaluation since then that could have begun one of those halts: a financial one needs its
# measure, over a valuation that G18 let count; the general one, a snapshot with its form.
PUDO_VERLA: Final = """
SELECT EXISTS (
    SELECT 1
    FROM trading.risk_evaluations e
    CROSS JOIN LATERAL (SELECT e.record::jsonb -> 'evaluacion' AS f4) d
    WHERE e.paper_account_id = %(cuenta)s AND e.evaluated_at >= %(visto)s
      AND NOT (d.f4 -> 'account_blocks' ? 'foto_invalida')
      AND ('parada_general' = ANY(%(faltan)s::text[]) OR (
          NOT (d.f4 -> 'account_blocks' ?| ARRAY['cuenta_a_medias', 'stops_sin_supervisar'])
          AND ('limite_diario' = ANY(%(faltan)s::text[]) AND d.f4 #>> '{measures,loss}' IS NOT NULL
              OR 'halt_dd' = ANY(%(faltan)s::text[])
                  AND d.f4 #>> '{measures,drawdown}' IS NOT NULL)
      ))
)
"""

# The halts of the actions that have not ended.
SIN_ACABAR: Final = """
SELECT DISTINCT p.name
FROM ops.watchdog_actions a
CROSS JOIN LATERAL jsonb_array_elements_text(a.request::jsonb -> 'paradas') AS p (name)
WHERE a.paper_account_id = %s AND NOT EXISTS (
    SELECT 1 FROM ops.watchdog_action_states s
    WHERE s.action_id = a.action_id AND s.state IN ('superada', 'integrada', 'resuelta')
)
"""


@dataclass(frozen=True)
class Vigia:
    """What the watchdog brings to an account; everything else comes from the base."""

    cuenta: int
    run_id: str
    limites: RiskLimits  # the ones of the installed code
    aprobados: Path


@dataclass(frozen=True)
class Infraccion:
    """A breach as it was seen: what repeats it, and its snapshot apart, for its size."""

    datos: Mapping[str, Any]
    foto: str

    @property
    def visto(self) -> datetime:
        return from_rfc3339(self.datos["visto"])

    @property
    def paradas(self) -> tuple[str, ...]:
        return tuple(self.datos["paradas"])

    def peticion(self, causa: str) -> str:
        """The request of its action. Its hash is the identity, so the same one is one."""
        return canonico({**self.datos, "causa": causa})

    def salvo(self, paradas: Collection[str]) -> Infraccion | None:
        """The same one, of the halts that are not among ``paradas``; nothing if none is left."""
        left = [name for name in self.paradas if name not in paradas]
        return replace(self, datos={**self.datos, "paradas": left}) if left else None


def sin_evidencia(cuenta: int, origen: str) -> str:
    """The request for what may have been lost: ``origen`` is the round, or the line, of it."""
    return canonico({"cuenta": cuenta, "causa": "sin_evidencia", "origen": origen})


@dataclass(frozen=True)
class Vista:
    """A look at the account."""

    at: datetime
    infraccion: Infraccion | None = None
    motivo: Literal["sin_conjunto", "sin_estado"] | None = None  # there is nothing to evaluate


def infringidas(antes: RiskState | str, despues: RiskState) -> tuple[str, ...]:
    """The halts that an evaluation leaves and that the state before it did not have."""
    before = antes if isinstance(antes, RiskState) else None
    return tuple(
        name
        for name, where in PARADAS.items()
        if (now := getattr(despues, where)) is not None and now != getattr(before, where, None)
    )


@contextmanager
def mirando(conn: psycopg.Connection) -> Iterator[datetime]:
    """A look at the base that writes nothing and takes nobody's place: everything in it is of one
    instant, not after the one it gives."""
    if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
        raise ValueError("mirando opens its own transaction: an idle autocommit connection")
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL TimeZone = 'UTC'")
        # the first query fixes what is seen, and then it reads the clock
        yield uno(conn, "SELECT clock_timestamp()")


def _conjunto(conn: psycopg.Connection, vigia: Vigia, memoria: Memoria) -> Memoria:
    seq = uno(conn, CONJUNTO, vigia.cuenta)
    if memoria.vigente is not None and memoria.vigente[0] == seq:
        return memoria
    found: Conjunto | None = vigente(conn, vigia.cuenta, vigia.aprobados)
    return replace(memoria, vigente=None if found is None else (seq, found))


def observar(conn: psycopg.Connection, vigia: Vigia, memoria: Memoria) -> tuple[Vista, Memoria]:
    """The F4 over the account as it is now, from the last state stored. Without the halts of an
    action that has not ended: there is no other for them. ``Irrecuperable`` if the set in force
    cannot be read."""
    with mirando(conn) as at:
        after = replace(memoria, seguidor=memoria.seguidor.al_dia(conn))
        row = conn.execute(ESTADO, (vigia.cuenta,)).fetchone()
        if row is None:
            return Vista(at, motivo="sin_estado"), after  # nobody has evaluated it yet
        after = _conjunto(conn, vigia, after)
        if after.vigente is None:
            return Vista(at, motivo="sin_conjunto"), after
        conjunto = after.vigente[1]
        process = Proceso(
            run_id=vigia.run_id,
            evaluation_id=str(uuid.uuid4()),
            ledger=after.seguidor.resultado.consistente,
            auditoria=True,  # it audits nothing, so it has no difference to tell
            arranque=False,  # nor proves the start of anybody
            latido_watchdog=at,
        )
        taken = tomar(conn, vigia.cuenta, at, conjunto, process, ())
        covered = {name for (name,) in conn.execute(SIN_ACABAR, (vigia.cuenta,)).fetchall()}
    start = Partida.de(row, False)
    found = evaluar(taken.foto, start.estado, (), conjunto.parametros, vigia.limites)
    halts = infringidas(start.estado, found.state)
    if not halts:
        return Vista(at), after
    seq, _, stored = row
    given = {
        "cuenta": vigia.cuenta,
        "estado_base": seq,
        "estado_base_sha256": stored,
        "estado_sha256": huella(start.deja(found.state)),
        "f4_sha256": identidad_f4(),
        "foto_sha256": huella(taken.texto),
        "limites_sha256": vigia.limites.fingerprint(),
        "parametros_sha256": hashlib.sha256(conjunto.cuerpo).hexdigest(),
        "paradas": list(halts),
        "visto": to_rfc3339(at),
    }
    return Vista(at, Infraccion(given, taken.texto).salvo(covered)), after


def desenlace(
    conn: psycopg.Connection, cuenta: int, infraccion: Infraccion, desde: datetime
) -> Literal["atendida"] | Causa | None:
    """How a breach ends, or nothing if it has to wait. One of before ``desde``, when the session
    began, does not wait: ``svc-risk`` could evaluate first an account that has recovered."""
    seen = infraccion.visto
    with mirando(conn) as at:
        missing = uno(conn, SIN_VER, cuenta, list(infraccion.paradas), seen)
        if not missing:
            return "atendida"
        given = {"cuenta": cuenta, "visto": seen, "faltan": missing}
        (could,) = conn.execute(PUDO_VERLA, given).fetchone() or (False,)
    if could:
        return "desacuerdo"
    return "riesgo_parado" if seen < desde or at - seen >= ESPERA else None


def actuar(conn: psycopg.Connection, cuenta: int, peticion: str, foto: str | None) -> str:
    """The action in the base, with its halt: its state. The same one again only says it."""

    def trabajo(conn: psycopg.Connection, _: datetime) -> str:
        state: str = uno(conn, ACTUAR, cuenta, peticion, foto)
        return state

    return en_cuenta(conn, cuenta, "watchdog", trabajo)


# from here, svc-risk


@dataclass(frozen=True)
class Integrada:
    """An action that was applied, and how it ended."""

    actuacion: str
    conflicto: str | None  # why it could not be repeated


class _Distinta(Exception):
    """The evaluation of the watchdog cannot be repeated."""


def _repetida(
    conn: psycopg.Connection,
    servicio: Servicio,
    memoria: Memoria,
    given: Mapping[str, Any],
    texto: str,
) -> tuple[dict[str, Any], Memoria]:
    """The request of the same evaluation, decided again with everything as it was."""
    try:
        after = replace(memoria, vigente=en_vigor(conn, servicio, memoria))
    except Irrecuperable as error:
        raise _Distinta(f"conjunto irrecuperable: {error}") from error
    if after.vigente is None:
        raise _Distinta("no hay conjunto en vigor")
    conjunto = after.vigente[1]
    row = conn.execute(ESTADO, (servicio.cuenta,)).fetchone()
    start = Partida.de(row, False)
    now = {
        "f4_sha256": identidad_f4(),
        "limites_sha256": servicio.limites.fingerprint(),
        "parametros_sha256": hashlib.sha256(conjunto.cuerpo).hexdigest(),
        "estado_base": start.seq,
        "estado_base_sha256": row[2] if row else None,
        "foto_sha256": huella(texto),
    }
    other = [name for name, value in now.items() if given[name] != value]
    if other:
        raise _Distinta(f"no son los mismos: {', '.join(other)}")
    try:
        foto = foto_guardada(texto)
        found = evaluar(foto, start.estado, (), conjunto.parametros, servicio.limites)
        left = huella(start.deja(found.state))
    except (ArithmeticError, LookupError, TypeError, ValueError) as error:
        raise _Distinta(f"no se puede repetir: {type(error).__name__}: {error}"[:1000]) from error
    if left != given["estado_sha256"]:
        raise _Distinta(f"el estado sale con otra huella: {left}")
    # the audit of svc-risk is not in that snapshot, so this evaluation covers none
    audit = Auditoria(servicio.auditoria.desde, servicio.auditoria.desde, False)
    request = solicitud(
        servicio=replace(servicio, auditoria=audit),
        evaluation_id=foto.health.evaluation_id
        if isinstance(foto, Snapshot)
        else foto.evaluation_id,
        partida=start,
        foto=foto,
        texto_foto=texto,
        evaluacion=found,
        conjunto=conjunto,
        adoptado=False,
        motivos=uno(conn, MOTIVOS, servicio.cuenta) or {},  # nothing of svc-risk changes here
        redondeos=Trace(),
    )
    return request, after


def integrar(
    conn: psycopg.Connection, servicio: Servicio, memoria: Memoria
) -> tuple[Integrada | None, Memoria]:
    """The oldest action that waits, taken in or in conflict; nothing if none does."""

    def trabajo(conn: psycopg.Connection, _: datetime) -> tuple[Integrada | None, Memoria]:
        row = conn.execute(APLICADA, (servicio.cuenta,)).fetchone()
        if row is None:
            return None, memoria
        action, text, photo = row
        try:
            request, after = _repetida(conn, servicio, memoria, json.loads(text), photo)
        except _Distinta as error:
            conn.execute(CONFLICTO, (servicio.cuenta, action, str(error)))
            return Integrada(action, str(error)), memoria
        request["watchdog_action"] = action
        conn.execute(EVALUAR, (servicio.cuenta, Jsonb(request)))
        return Integrada(action, None), after

    return en_cuenta(conn, servicio.cuenta, "riesgo", trabajo)


__all__ = [
    "Causa",
    "Infraccion",
    "Integrada",
    "Vigia",
    "Vista",
    "actuar",
    "desenlace",
    "infringidas",
    "integrar",
    "mirando",
    "observar",
    "sin_evidencia",
]

"""What a round of ``svc-broker`` does over the base (``02`` §7.7.5), each thing in a transaction
of its own with the library of §7.5. Nothing is decided here: the order is of ``broker.Bucle``."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

import psycopg
from psycopg.types.json import Jsonb

from kbot.capa import broker, consumo
from kbot.capa.alimento import Corte
from kbot.capa.caso import muertas
from kbot.capa.cuenta import en_cuenta
from kbot.capa.foto import UNSETTLED
from kbot.capa.libro import Seguidor
from kbot.capa.riesgo import canonico
from kbot.procesos.broker import Agotada, Plan
from kbot.procesos.comun import Sesion, caducar, todas

AHORA: Final = "SELECT clock_timestamp()"
# The last batch, and since when it is seen (§7.7.10). Alone in its transaction, what the query sees
# is of after the first hour and of before the second. ``statement_timestamp()`` is not the first:
# PostgreSQL takes it again after what the query sees.
VISTA: Final = """
SELECT b.batch_id, b.hasta, (SELECT max(m.batch_id) FROM market.feed_batches m),
       transaction_timestamp(), clock_timestamp()
FROM (VALUES (true)) una (fila)
LEFT JOIN LATERAL (
    SELECT f.batch_id, f.hasta FROM market.feed_batches f
    WHERE f.recorded_at <= clock_timestamp()
    ORDER BY f.batch_id DESC LIMIT 1
) b ON true
"""
MEDIAS: Final = """
SELECT r.half_settled FROM trading.account_rounds r
WHERE r.paper_account_id = %s ORDER BY r.seq DESC LIMIT 1
"""

# The lives that are not released, those longest without a step first: with an order still to be
# settled or a position open, or closed already.
VIDAS: Final = """
SELECT r.reservation_id::text,
       NOT EXISTS (SELECT 1 FROM trading.reservation_ends e
                   WHERE e.reservation_id = r.reservation_id)
       OR coalesce((
           SELECT p.status FROM trading.position_states p
           WHERE p.paper_account_id = r.paper_account_id AND p.position_id = r.position_id
           ORDER BY p.seq DESC LIMIT 1
       ) = 'abierta', false) AS abierta,
       r.position_id, r.market, r.symbol, greatest(s.processed_until, c.consumed_at) AS hasta
FROM trading.risk_reservations r
JOIN trading.consumptions c ON c.intent_id = r.intent_id AND c.outcome = 'consumida'
LEFT JOIN trading.life_steps s ON s.reservation_id = r.reservation_id
WHERE r.paper_account_id = %s AND NOT EXISTS (
    SELECT 1 FROM trading.life_releases l WHERE l.reservation_id = r.reservation_id
)
ORDER BY s.recorded_at NULLS FIRST, c.consumed_at, r.reservation_id
"""
# What the owner asked and has no end yet (§7.6.6).
PETICIONES: Final = """
SELECT r.audit_id
FROM trading.result_resolutions r
WHERE r.paper_account_id = %s AND NOT EXISTS (
    SELECT 1 FROM trading.result_resolution_ends e WHERE e.audit_id = r.audit_id
)
ORDER BY r.asked_at, r.audit_id
"""
SUPERVISAR: Final = "SELECT trading.supervise(%s, %s, %s)"
TIEMPOS: Final = "SELECT trading.record_times(%s, %s, %s, %s)"
CONFIRMAR: Final = "SELECT trading.confirm_step(%s, %s, %s, %s)"
# The steps of other sessions that nobody confirmed: they died, or never knew if it was committed.
SIN_CONFIRMAR: Final = """
SELECT t.reservation_id::text, t.batch_id
FROM trading.step_times t
WHERE t.paper_account_id = %s AND t.run_id <> %s AND NOT EXISTS (
    SELECT 1 FROM trading.step_confirmations c
    WHERE c.reservation_id = t.reservation_id AND c.batch_id = t.batch_id
)
ORDER BY t.escrito_at, t.reservation_id
"""


# A step of a life with its account taken, and the batch that it is given up to.
Paso = Callable[[psycopg.Connection, datetime, Seguidor], tuple[broker.Hecho, Corte | None]]


@dataclass(frozen=True)
class Visto:
    """Since when a batch is seen: it was committed between the two hours."""

    lote: int
    no_visto: datetime | None  # the start of the last query that did not see it
    visto: datetime


@dataclass
class TareasBroker:
    sesion: Sesion
    servicio: broker.Servicio
    latencia: timedelta  # lambda (§7.2.4), of each order that is consumed
    seguidor: Seguidor = field(init=False)
    dichas: set[str] = field(default_factory=set)  # the keys of what is already told
    visto: Visto | None = None  # the last batch of a round
    mirada: tuple[int, datetime] | None = None  # the last query: up to which batch, and its start
    acotados: bool = False  # whether the steps of other sessions are confirmed
    # the steps of this one that are not yet, with the hour at which they were already committed
    hechos: dict[tuple[str, int], datetime | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.seguidor = Seguidor(self.sesion.cuenta)

    @property
    def conn(self) -> psycopg.Connection:
        return self.sesion.conn

    @property
    def cuenta(self) -> int:
        return self.sesion.cuenta

    def _uno(self, sql: str, *args: Any) -> Any:
        row = self.conn.execute(sql, args).fetchone()
        return None if row is None else row[0]

    def plan(self) -> Plan | None:
        lote = self._mira()
        if lote is None:
            return None
        half = self._uno(MEDIAS, self.cuenta)
        lives = self.conn.execute(VIDAS, (self.cuenta,)).fetchall()
        return Plan(
            lote,
            half is not False,  # without any row it is
            tuple(row[0] for row in lives if not row[1]),
            tuple(row[0] for row in lives if row[1]),
        )

    def _mira(self) -> Corte | None:
        """The last batch, and since when it is seen."""
        ((batch, until, last, began, seen),) = self.conn.execute(VISTA).fetchall()
        before, self.mirada = self.mirada, (last or 0, began)
        if batch is None:
            return None
        if self.visto is None or self.visto.lote != batch:
            unseen = before is not None and before[0] < batch
            self.visto = Visto(batch, before[1] if before and unseen else None, seen)
        return Corte(batch, until)

    def pendientes(self) -> Sequence[str]:
        return consumo.pendientes(self.conn, self.cuenta)

    def consumir(self, intencion: str) -> None:
        consumo.consumir(self.conn, self.cuenta, intencion, self.latencia)

    def paso(self, vida: str, lote: Corte) -> None:
        self._da(
            lambda conn, at, after: (broker.dar(conn, at, self.servicio, after, vida, lote), lote)
        )

    def peticiones(self) -> Sequence[str]:
        return [row[0] for row in self.conn.execute(PETICIONES, (self.cuenta,)).fetchall()]

    def resolver(self, peticion: str) -> None:
        self._da(
            lambda conn, at, after: broker.resolver(conn, at, self.servicio, after, peticion)[:2]
        )

    def _da(self, step: Paso) -> None:
        asks: datetime = self._uno(AHORA)
        told: list[str] = []

        def work(
            conn: psycopg.Connection, at: datetime
        ) -> tuple[Seguidor, broker.Hecho, Corte | None]:
            after = self.seguidor.al_dia(conn)
            done, lote = step(conn, at, after)
            told.extend(self._desmentidos(done))
            if done.calculado is not None and lote is not None:
                seen = self.visto
                if seen is None or seen.lote != lote.lote:
                    seen = Visto(lote.lote, None, asks)
                self._tiempos(conn, done, lote, seen, asks)  # the last thing before its COMMIT
            return after, done, lote

        self.seguidor, done, lote = en_cuenta(self.conn, self.cuenta, "broker", work)
        self.dichas.update(told)
        if done.calculado is not None and lote is not None:
            self.hechos[done.vida, lote.lote] = self._confirmado()
        if done.agotada is not None:
            raise Agotada(done.agotada)

    def _desmentidos(self, done: broker.Hecho) -> list[str]:
        """What the life supposed and is not so (§7.6.6), once each, in the transaction of the step
        that saw it: the next one may not see it, because the life is released. Its keys."""
        told = []
        for x in done.desmentidos:
            key = f"supuesto:{done.vida}:{x.supuesto}:{x.instante.isoformat()}"
            if key not in self.dichas:
                said = {"gravedad": "aviso", "motivo": "supuesto_desmentido", "vida": done.vida}
                self.sesion.alertar(key, said | x.dicho(), done.par)
                told.append(key)
        return told

    def _tiempos(
        self,
        conn: psycopg.Connection,
        done: broker.Hecho,
        lote: Corte,
        seen: Visto,
        asks: datetime,
    ) -> None:
        said = {
            "no_visto": seen.no_visto and seen.no_visto.isoformat(),
            "visto": seen.visto.isoformat(),
            "pide": asks.isoformat(),
            "calculado": done.calculado and done.calculado.isoformat(),
            "recibidos": canonico(done.recibidos),
        }
        conn.execute(TIEMPOS, (self.cuenta, done.vida, lote.lote, Jsonb(said)))

    def _confirmado(self) -> datetime | None:
        """The hour at which the step was already committed, read at once. The step is done: if this
        fails, it is only not measured. A connection that is lost is seen by what comes next."""
        try:
            at: datetime = self._uno(AHORA)
        except psycopg.Error:
            return None
        return at

    def confirmar(self) -> None:
        """The steps already committed (§7.7.10): those that another session left without
        confirming, once, and each one of this, with the hour that was read then."""
        if not self.acotados:
            given = (self.cuenta, self.sesion.run_id)
            left = self.conn.execute(SIN_CONFIRMAR, given).fetchall()
            todas(left, lambda step: self._confirma(*step, None))
            self.acotados = True

        def una(step: tuple[str, int]) -> None:
            self._confirma(*step, self.hechos[step])
            del self.hechos[step]

        todas(list(self.hechos), una)

    def _confirma(self, vida: str, lote: int, at: datetime | None) -> None:
        self.conn.execute(CONFIRMAR, (self.cuenta, vida, lote, at))

    def supervisar(self, lote: Corte) -> bool:
        def work(conn: psycopg.Connection, _: datetime) -> bool:
            lives = conn.execute(VIDAS, (self.cuenta,)).fetchall()
            until = min([lote.hasta, *(row[5] for row in lives if row[1])])
            row = conn.execute(SUPERVISAR, (self.cuenta, lote.lote, until)).fetchone()
            return bool(row and row[0])

        return en_cuenta(self.conn, self.cuenta, "broker", work)

    def sin_asentar(self) -> None:
        """Each order that acted more than tau_ejec ago and has no lot yet, once (§7.5.9). It
        solves itself, when the feed lets its life give the step."""
        modelo = self.servicio.modelo
        lives = {r[2]: (r[3], r[4]) for r in self._abiertas()}
        known = {
            "cuenta": self.cuenta,
            "at": self._uno(AHORA),
            "plazo": modelo.ejecucion + modelo.L,
            "abiertas": list(lives),
        }
        for (order,) in self.conn.execute(UNSETTLED, known).fetchall():
            if order in self.dichas:
                continue
            said = {"gravedad": "critica", "motivo": "orden_sin_asentar", "orden": order}
            self.sesion.alertar(f"orden_sin_asentar:{order}", said)
            self.dichas.add(order)

    def _abiertas(self) -> list[tuple[Any, ...]]:
        return [r for r in self.conn.execute(VIDAS, (self.cuenta,)).fetchall() if r[1]]

    def barrer(self) -> None:
        def soltar(reserva: str) -> None:
            en_cuenta(
                self.conn,
                self.cuenta,
                "broker",
                lambda conn, at: broker.soltar(conn, at, self.cuenta, reserva),
            )

        caducar(self.conn, self.cuenta)
        todas([r for r, _, _ in muertas(self.conn, self.cuenta)], soltar)

    def latir(self, estado: str) -> None:
        self.sesion.latir(estado)


__all__ = ["TareasBroker"]

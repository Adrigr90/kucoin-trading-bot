"""What a round of ``svc-broker`` does over the base (``02`` §7.7.5), each thing in a transaction
of its own with the library of §7.5. Nothing is decided here: the order is of ``broker.Bucle``."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

import psycopg

from kbot.capa import broker, consumo
from kbot.capa.alimento import Corte, corte
from kbot.capa.caso import muertas
from kbot.capa.cuenta import en_cuenta
from kbot.capa.foto import UNSETTLED
from kbot.capa.libro import Seguidor
from kbot.procesos.broker import Agotada, Plan
from kbot.procesos.comun import Sesion, todas

AHORA: Final = "SELECT clock_timestamp()"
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
SUPERVISAR: Final = "SELECT trading.supervise(%s, %s, %s)"
CADUCADAS: Final = """
SELECT r.reservation_id::text FROM trading.risk_reservations r
WHERE r.paper_account_id = %s AND r.expires_at <= clock_timestamp()
  AND NOT EXISTS (SELECT 1 FROM trading.consumptions c WHERE c.intent_id = r.intent_id)
  AND NOT EXISTS (
      SELECT 1 FROM trading.reservation_ends e WHERE e.reservation_id = r.reservation_id
  )
ORDER BY r.expires_at, r.reservation_id
"""
CADUCAR: Final = "SELECT trading.expire_reservation(%s, %s)"


def caducar(conn: psycopg.Connection, cuenta: int) -> None:
    """The end of the reservations that expired without being consumed, each in its transaction.
    Another service may have been first: then it does nothing."""

    def una(reserva: str) -> None:
        en_cuenta(conn, cuenta, "barrido", lambda conn, _: conn.execute(CADUCAR, (cuenta, reserva)))

    todas([r for (r,) in conn.execute(CADUCADAS, (cuenta,)).fetchall()], una)


@dataclass
class TareasBroker:
    sesion: Sesion
    servicio: broker.Servicio
    latencia: timedelta  # lambda (§7.2.4), of each order that is consumed
    seguidor: Seguidor = field(init=False)
    dichas: set[str] = field(default_factory=set)  # the orders already told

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
        lote = corte(self.conn, self._uno(AHORA))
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

    def pendientes(self) -> Sequence[str]:
        return consumo.pendientes(self.conn, self.cuenta)

    def consumir(self, intencion: str) -> None:
        consumo.consumir(self.conn, self.cuenta, intencion, self.latencia)

    def paso(self, vida: str, lote: Corte) -> None:
        def work(conn: psycopg.Connection, at: datetime) -> tuple[Seguidor, broker.Hecho]:
            after = self.seguidor.al_dia(conn)
            return after, broker.dar(conn, at, self.servicio, after, vida, lote)

        self.seguidor, done = en_cuenta(self.conn, self.cuenta, "broker", work)
        if done.agotada is not None:
            raise Agotada(done.agotada)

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


__all__ = ["TareasBroker", "caducar"]

"""What a turn of ``svc-risk`` does over the base (``02`` §7.7.4), each thing in a transaction of
its own with the library of §7.5. Nothing is decided here: the order is of ``riesgo.Bucle``.

**The session starts with nothing.** The ledger is replayed, the bridge is taken from the base and
the start is proved again, whatever the session before had."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import DecimalException
from typing import Any, Final

import psycopg
import structlog
from pydantic import ValidationError

from kbot.capa import puente as puentes
from kbot.capa import riesgo as capa
from kbot.capa import vidas
from kbot.capa.actuaciones import integrar
from kbot.capa.alimento import corte
from kbot.capa.auditoria import auditar
from kbot.capa.cuenta import en_cuenta
from kbot.capa.foto import BROKEN, LIMITS, WATERMARK, repetidas
from kbot.capa.parametros import Conjunto, Irrecuperable, vigente
from kbot.procesos.comun import Sesion, caducar
from kbot.procesos.riesgo import Puente, Solicitud
from kbot.risk.snapshot import Snapshot, SnapshotError
from kbot.risk.states import WATCHDOG_LIMIT

log = structlog.get_logger("kbot.procesos")

# A beat of before the session proves nothing (§7.7.3). By its number, not by its hour.
VIGILADO: Final = """
SELECT h.number, h.beat_at FROM ops.sessions s
JOIN ops.heartbeats h ON h.paper_account_id = s.paper_account_id AND h.service = 'svc-watchdog'
WHERE s.run_id = %s AND h.number > s.after_beat
"""
SOLICITUDES: Final = """
SELECT i.intent_id, i.kind, i.request_sha256, i.market, i.symbol, i.deadline
FROM trading.intents i
WHERE i.paper_account_id = %s
  AND NOT EXISTS (SELECT 1 FROM trading.risk_decisions d WHERE d.intent_id = i.intent_id)
  AND NOT EXISTS (SELECT 1 FROM trading.intent_refusals r WHERE r.intent_id = i.intent_id)
ORDER BY i.kind = 'entrada', i.deadline, i.recorded_at, i.intent_id COLLATE "C"
"""
ARRANQUE: Final = "SELECT ops.record_startup(%s, %s, %s)"

# A live reservation without its decision, or an entry that expired and nobody ended.
HUERFANAS: Final = """
SELECT 'entrada_sin_decision:' || r.reservation_id
FROM trading.risk_reservations r
WHERE r.paper_account_id = %(cuenta)s
  AND NOT EXISTS (SELECT 1 FROM trading.risk_decisions d WHERE d.intent_id = r.intent_id)
  AND NOT EXISTS (
      SELECT 1 FROM trading.reservation_ends e WHERE e.reservation_id = r.reservation_id
  )
UNION ALL
SELECT 'cierre_sin_decision:' || c.close_reservation_id
FROM trading.close_reservations c
WHERE c.paper_account_id = %(cuenta)s
  AND NOT EXISTS (SELECT 1 FROM trading.risk_decisions d WHERE d.intent_id = c.intent_id)
  AND NOT EXISTS (
      SELECT 1 FROM trading.reservation_ends e
      WHERE e.close_reservation_id = c.close_reservation_id
  )
UNION ALL
SELECT 'caducada:' || r.reservation_id
FROM trading.risk_reservations r
WHERE r.paper_account_id = %(cuenta)s AND r.expires_at <= %(at)s
  AND NOT EXISTS (SELECT 1 FROM trading.consumptions c WHERE c.intent_id = r.intent_id)
  AND NOT EXISTS (
      SELECT 1 FROM trading.reservation_ends e WHERE e.reservation_id = r.reservation_id
  )
ORDER BY 1
"""


@dataclass
class TareasRiesgo:
    sesion: Sesion
    base: capa.Servicio  # its audit, its start and its beat are the ones of here
    puentes: puentes.Servicio
    memoria: capa.Memoria = field(init=False)
    vistas: puentes.Memoria = field(default_factory=puentes.Memoria)
    auditoria: capa.Auditoria | None = None  # None: the point where the last one got
    completo: bool = False
    dichas: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.memoria = capa.Memoria.nueva(self.sesion.cuenta)

    @property
    def conn(self) -> psycopg.Connection:
        return self.sesion.conn

    @property
    def cuenta(self) -> int:
        return self.sesion.cuenta

    def _uno(self, sql: str, *args: Any) -> Any:
        row = self.conn.execute(sql, args).fetchone()
        return None if row is None else row[0]

    def _latido(self) -> tuple[int, datetime] | None:
        """The last beat of the watchdog, its number and its hour, if it is of this session. How
        old it may be is said by who reads it: the F4 and the start."""
        return self.conn.execute(VIGILADO, (self.sesion.run_id,)).fetchone()

    def _servicio(self) -> capa.Servicio:
        if self.auditoria is None:
            self.auditoria = auditar(self.conn, self.cuenta, self.base.limites, tope=0)
        beat = self._latido()
        return replace(
            self.base,
            auditoria=self.auditoria,
            arranque=self.completo,
            latido_watchdog=None if beat is None else beat[1],
        )

    # -- the bridge -------------------------------------------------------------------------------

    def puente(self, e: datetime) -> Puente:
        self.vistas, found = puentes.evaluar_puente(self.conn, self.puentes, self.vistas, e)
        if isinstance(found, puentes.Evaluacion):
            return "hecha"
        if found.motivo == "pronto":
            return "pronto"
        log.warning("puente_perdido", e=e.isoformat(), motivo=found.motivo)
        return "perdida"

    def preparar(self, e: datetime) -> int:
        self.vistas, missing = puentes.preparar(self.conn, self.puentes, self.vistas, e)
        return missing

    def perdidas(self, desde: datetime) -> None:
        said = {"gravedad": "critica", "motivo": "puente_sin_evaluar", "desde": desde}
        self.sesion.alertar(f"puente_perdido:{desde.isoformat()}", said)

    # -- the requests -----------------------------------------------------------------------------

    def solicitudes(self) -> Sequence[Solicitud]:
        return [
            Solicitud(intent, kind, sha256, (market, symbol), deadline)
            for intent, kind, sha256, market, symbol, deadline in self.conn.execute(
                SOLICITUDES, (self.cuenta,)
            ).fetchall()
        ]

    def decidir(self, solicitud: Solicitud) -> None:
        given = (solicitud.clase, solicitud.intencion, solicitud.sha256)
        done, self.memoria = capa.decidir_intencion(
            self.conn, self._servicio(), self.memoria, *given
        )
        if done.resultado is not None:
            self.auditoria = None  # its evaluation says how far it got
        if done.espera == "actuacion_pendiente":
            self._integrar()

    # -- the account ------------------------------------------------------------------------------

    def watchdog(self) -> bool:
        return self._latido() is not None

    def medias(self) -> bool:
        return self._uno(capa.A_MEDIAS, self.cuenta) is not False

    def barrer(self) -> None:
        caducar(self.conn, self.cuenta)

    def evaluar(self) -> bool:
        done, self.memoria = capa.evaluar_cuenta(self.conn, self._servicio(), self.memoria)
        if isinstance(done, capa.SinEvaluar) and done.motivo == "actuacion_pendiente":
            self._integrar()
            done, self.memoria = capa.evaluar_cuenta(self.conn, self._servicio(), self.memoria)
        if isinstance(done, capa.SinEvaluar):
            self._sin_evaluar(done)
            return True
        self.auditoria = None
        return not (isinstance(done.foto, Snapshot) and done.foto.health.cuenta_a_medias)

    def _integrar(self) -> None:
        """What the watchdog saw goes in before anything else (§7.7.7): each action, in order."""
        while True:
            done, self.memoria = integrar(self.conn, self._servicio(), self.memoria)
            if done is None:
                return
            self.auditoria = None
            log.warning("actuacion", actuacion=done.actuacion, conflicto=done.conflicto)

    def _sin_evaluar(self, done: capa.SinEvaluar) -> None:
        """Without a set of parameters nothing is watched: told once in each session."""
        if done.motivo not in self.dichas:
            said = {"gravedad": "critica", "motivo": done.motivo, "detalle": done.detalle}
            self.sesion.alertar(f"sin_evaluar:{done.motivo}:{self.sesion.run_id}", said)
            self.dichas.add(done.motivo)

    def auditar(self) -> bool:
        self.auditoria = auditar(self.conn, self.cuenta, self.base.limites, 1, self.auditoria)
        return not self.auditoria.completa

    def latir(self, estado: str) -> None:
        self.sesion.latir(estado)

    # -- the start --------------------------------------------------------------------------------

    def arrancar(self) -> bool:
        """What §4.2 asks for, all of it in one look at the account. Each change is recorded."""
        beat = self._latido()

        def work(conn: psycopg.Connection, at: datetime) -> tuple[bool, capa.Memoria]:
            after = replace(self.memoria, seguidor=self.memoria.seguidor.al_dia(conn))
            found = self._comprobar(conn, at, after, None if beat is None else beat[1])
            ready = not any(found.values())
            said: dict[str, Any] = dict(found)
            if ready and beat is not None:  # the base keeps only the last one (§7.8.6)
                said["latido"] = {"numero": beat[0], "at": beat[1]}
            conn.execute(ARRANQUE, (self.cuenta, ready, capa.canonico(said)))
            if not ready:
                log.warning("arranque_incompleto", **{k: v for k, v in found.items() if v})
            return ready, after

        self.completo, self.memoria = en_cuenta(self.conn, self.cuenta, "riesgo", work)
        return self.completo

    def _comprobar(
        self, conn: psycopg.Connection, at: datetime, memoria: capa.Memoria, beat: datetime | None
    ) -> dict[str, list[str]]:
        """What fails of each thing. Without instants: a row is written when it changes."""
        ledger = memoria.seguidor.resultado
        limits = conn.execute(LIMITS).fetchone()
        installed = self.base.limites.fingerprint()
        known = {"cuenta": self.cuenta, "at": at}
        alive = beat is not None and at - beat < WATCHDOG_LIMIT
        found: dict[str, list[str]] = {
            "ledger": [] if ledger.consistente else [f"{ledger.event_id}: {ledger.motivo}"],
            "limites": [] if limits == (installed,) else ["no son los del código instalado"],
            "reservas": [row[0] for row in conn.execute(HUERFANAS, known).fetchall()],
            "watchdog": [] if alive else ["sin latido de esta sesión"],
            "conjunto": [],
            "vidas": [],
            "datos": [],
        }
        try:
            given = self._conjunto(conn, memoria)
        except Irrecuperable as error:
            found["conjunto"] = [str(error)]
            return found
        if given is None:
            found["conjunto"] = [self.base.propuesta_invalida or "no hay ninguno"]
            return found
        params = given.parametros
        found["vidas"] = self._vidas(conn, at, timedelta(seconds=params.reservation_ttl_seconds))
        limit = timedelta(seconds=params.tau_exec_seconds)
        batch, mark = corte(conn, at), conn.execute(WATERMARK, known).fetchone()
        if batch is None or at - batch.hasta >= limit:
            found["datos"].append("el último lote no es reciente")
        if mark is None or at - mark[0] >= limit:
            found["datos"].append("la marca de supervisión no es reciente")
        return found

    def _conjunto(self, conn: psycopg.Connection, memoria: capa.Memoria) -> Conjunto | None:
        """The set in force, or the proposed one of an account that never had any."""
        if memoria.vigente is not None:
            return memoria.vigente[1]
        return vigente(conn, self.cuenta, self.base.aprobados) or self.base.propuesta

    def _vidas(self, conn: psycopg.Connection, at: datetime, ttl: timedelta) -> list[str]:
        try:
            lives = vidas.leer(conn, self.cuenta, at, ttl)
        except (SnapshotError, ValidationError, DecimalException) as error:
            return [f"{type(error).__name__}: {error}"[:1000]]
        opened = [p.position_id for p in (*lives.spot, *lives.futures)]
        rows = conn.execute(BROKEN, {"cuenta": self.cuenta, "abiertas": opened}).fetchall()
        return [*repetidas(lives.entradas, at), *(row[0] for row in rows)]


__all__ = ["TareasRiesgo"]

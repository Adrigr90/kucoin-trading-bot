"""What a turn of ``svc-watchdog`` does over the base (``02`` §7.7.6 and §7.7.7), each thing in a
transaction of its own. Nothing is decided here: the order is of ``watchdog.Bucle``.

**The session starts with nothing:** the ledger is replayed and the set is read again."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

import psycopg
import structlog

from kbot.capa import actuaciones as capa
from kbot.capa.actuaciones import Causa, Infraccion, Vigia
from kbot.capa.riesgo import Memoria
from kbot.procesos.comun import Sesion

log = structlog.get_logger("kbot.procesos")

PARADO: Final = timedelta(seconds=60)  # [R] as long as the F4 waits for a beat of the watchdog
ALERTAS: Final = 20  # of one look at the queue
# Without a capture of the fees (§7.7.9): it is taken every 24 h and tried every 30 min, so by then
# two tries have failed, and the fees of before are still good for 11 h.
SIN_CAPTURA: Final = timedelta(hours=25)
PRIMERA_CAPTURA: Final = timedelta(hours=1)  # of the session, if there has never been one

# The beats of the others, and the last batch of the recorder. Of before the session nothing is
# told: while the base was down nobody could beat.
LATIDOS: Final = """
SELECT s.name, coalesce(h.number, 0), h.beat_at, h.state, clock_timestamp()
FROM unnest(ARRAY['svc-risk', 'svc-broker']) AS s (name)
LEFT JOIN ops.heartbeats h ON h.paper_account_id = %s AND h.service = s.name
"""
LOTE: Final = """
SELECT coalesce(b.batch_id, 0), b.recorded_at, n.now FROM (SELECT clock_timestamp() AS now) n
LEFT JOIN LATERAL (
    SELECT f.batch_id, f.recorded_at FROM market.feed_batches f ORDER BY f.batch_id DESC LIMIT 1
) b ON true
"""
CAPTURA: Final = """
SELECT max(f.received_at), clock_timestamp() FROM trading.fee_observations f
WHERE f.source = 'captura_diaria'
"""
RECLAMAR: Final = "SELECT ops.claim_events('alertas', %s, %s)"
ENTREGAR: Final = "SELECT ops.deliver_alert(%s, %s)"


@dataclass
class TareasWatchdog:
    sesion: Sesion
    vigia: Vigia
    memoria: Memoria = field(init=False)

    def __post_init__(self) -> None:
        self.memoria = Memoria.nueva(self.sesion.cuenta)

    @property
    def conn(self) -> psycopg.Connection:
        return self.sesion.conn

    @property
    def cuenta(self) -> int:
        return self.sesion.cuenta

    def observar(self) -> Infraccion | None:
        found, self.memoria = capa.observar(self.conn, self.vigia, self.memoria)
        return found.infraccion

    def desenlace(self, infraccion: Infraccion) -> Literal["atendida"] | Causa | None:
        return capa.desenlace(self.conn, self.cuenta, infraccion, self.sesion.inicio)

    def actuar(self, peticion: str, foto: str | None) -> str:
        return capa.actuar(self.conn, self.cuenta, peticion, foto)

    def vigilar(self) -> None:
        for name, number, beat, state, now in self.conn.execute(LATIDOS, (self.cuenta,)).fetchall():
            if self._viejo(beat, now):
                said = {"servicio": name, "desde": beat, "estado": state}
                self._parado(f"servicio_parado:{name}:{number}", said)
        for batch, last, now in self.conn.execute(LOTE).fetchall():
            if self._viejo(last, now):
                self._parado(f"sin_lotes:{batch}", {"servicio": "svc-ingest", "desde": last})
        for last, now in self.conn.execute(CAPTURA).fetchall():
            limit = self.sesion.inicio + PRIMERA_CAPTURA if last is None else last + SIN_CAPTURA
            if now >= limit:
                said = {"gravedad": "critica", "motivo": "sin_comisiones", "desde": last}
                since = "nunca" if last is None else last.astimezone(UTC).isoformat()
                self.sesion.alertar(f"sin_comisiones:{since}", said)

    def _viejo(self, last: datetime | None, now: datetime) -> bool:
        since = self.sesion.inicio if last is None else max(last, self.sesion.inicio)
        return bool(now - since >= PARADO)

    def _parado(self, key: str, said: dict[str, Any]) -> None:
        self.sesion.alertar(key, {"gravedad": "critica", "motivo": "servicio_parado", **said})

    def alertas(self) -> Sequence[str]:
        """Each one by itself: one that cannot be delivered does not take with it the others of
        the same claim, that would spend their attempts without being looked at. It is tried again
        by the queue, that says when it gives it up."""
        taken = []
        row = self.conn.execute(RECLAMAR, (self.sesion.run_id, ALERTAS)).fetchone()
        for event in row[0] if row else ():
            try:
                self.conn.execute(ENTREGAR, (event["event_id"], event["attempt"]))
            except psycopg.Error as error:
                if self.sesion.perdida():
                    raise
                log.warning("alerta_sin_entregar", clave=event["dedupe_key"], error=str(error))
                continue
            log.warning("alerta", clave=event["dedupe_key"], dicho=event["payload"])
            taken.append(event["dedupe_key"])
        return taken

    def latir(self) -> None:
        self.sesion.latir("sana")


__all__ = ["TareasWatchdog"]

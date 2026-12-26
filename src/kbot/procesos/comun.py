"""What the services have in common (``02`` §7.7.2): one process, one thread, one connection.

* **``mantener``** opens a session after another. One that loses its connection ends, whatever it
  was doing; the next one is a new start for everything: another ``run_id`` and nothing kept.
* **``Averias``** isolates each thing that a service does: what fails is told once and tried again
  later, and the rest goes on. An account that somebody else has taken is no failure: that waits
  for the next pass (``kbot.capa.cuenta``).
* **The clocks.** ``ahora`` says in which evaluation of the grid it is, and ``tic`` measures the
  waits: a correction of the clock changes no wait. No instant that is written comes from here,
  they are all of the base."""

from __future__ import annotations

import os
import re
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Protocol

import psycopg
import structlog
from psycopg.pq import TransactionStatus

from kbot.capa.captura import Par
from kbot.capa.cuenta import CuentaOcupada, SinAcuerdo, en_cuenta
from kbot.capa.riesgo import canonico

log = structlog.get_logger("kbot.procesos")

SESION: Final = "SELECT ops.begin_session(%s, %s)"
ALERTA: Final = "SELECT ops.raise_alert(%s, %s, %s, %s, %s)"
LATIDO: Final = "SELECT ops.beat(%s, %s)"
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

# Between a session that ends without being told to and the next one: it doubles up to the most.
ESPERA_S: Final = 1.0
ESPERA_TOPE_S: Final = 30.0
ESTABLE_S: Final = 60.0  # one that lasted this long begins to count again

AVISO_S: Final = 5.0  # between two messages of being alive
VIVO: Final = "WATCHDOG=1"
LISTO: Final = "READY=1"


class ConexionPerdida(Exception):
    """The session is over: nothing of it goes on."""


# What ends a session and not the service. PostgreSQL closes one that passes a limit of time of
# its role (§7.7.2), and says so with errors that psycopg does not count among the operational.
ACABADA: Final = (
    ConexionPerdida,
    psycopg.OperationalError,
    psycopg.errors.TransactionTimeout,
    psycopg.errors.IdleInTransactionSessionTimeout,
)


class Reloj(Protocol):
    def ahora(self) -> datetime:
        """The instant of the machine, in UTC."""

    def tic(self) -> float:
        """Seconds that never go back."""

    def dormir(self, segundos: float) -> None:
        """Less, if the service is told to stop."""

    def parado(self) -> bool:
        """Whether it was told to stop."""


@dataclass(frozen=True)
class RelojReal:
    parada: threading.Event = field(default_factory=threading.Event)

    def ahora(self) -> datetime:
        return datetime.now(UTC)

    def tic(self) -> float:
        return time.monotonic()

    def dormir(self, segundos: float) -> None:
        if segundos > 0:
            self.parada.wait(segundos)

    def parado(self) -> bool:
        return self.parada.is_set()


@dataclass
class Systemd:
    """The messages to systemd (``sd_notify``), if it started the process. That it is alive is
    said at each thing done, and sent once in a while."""

    reloj: Reloj
    a: str | None = field(default_factory=lambda: os.environ.get("NOTIFY_SOCKET"))
    ultimo: float = float("-inf")

    def __call__(self, texto: str) -> None:
        now = self.reloj.tic()
        if not self.a or (texto == VIVO and now - self.ultimo < AVISO_S):
            return
        address = "\0" + self.a[1:] if self.a.startswith("@") else self.a
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.sendto(texto.encode(), address)
        self.ultimo = now


@dataclass(frozen=True)
class Sesion:
    conn: psycopg.Connection
    cuenta: int
    run_id: str
    inicio: datetime  # the instant of the base in which it began

    def perdida(self) -> bool:
        status = self.conn.info.transaction_status
        return self.conn.closed or status == TransactionStatus.UNKNOWN

    def alertar(self, clave: str, dicho: dict[str, Any], par: Par | None = None) -> None:
        """Something for the owner, once for each key (``ops.raise_alert``)."""
        given = (*(par or (None, None)), clave, canonico(dicho))
        self.conn.execute(ALERTA, (self.cuenta, *given))

    def latir(self, estado: str) -> None:
        self.conn.execute(LATIDO, (self.cuenta, estado))


@contextmanager
def abrir(conectar: Callable[[], psycopg.Connection], cuenta: int) -> Iterator[Sesion]:
    """A connection of the service, with its session begun. Another copy that runs is an error."""
    with conectar() as conn:
        conn.autocommit = True
        run = str(uuid.uuid4())
        row = conn.execute(SESION, (cuenta, run)).fetchone()
        if row is None or row[0] is None:
            raise RuntimeError("ops.begin_session gave no instant")
        yield Sesion(conn, cuenta, run, row[0])


def mantener(
    sesiones: Callable[[], Any],
    servir: Callable[[Sesion], None],
    reloj: Reloj,
    avisar: Callable[[str], None],
) -> None:
    """One session after another until it is told to stop. ``servir`` comes back only then."""
    wait = ESPERA_S
    while not reloj.parado():
        began = reloj.tic()
        try:
            with sesiones() as sesion:
                log.info("sesion", cuenta=sesion.cuenta, run_id=sesion.run_id)
                servir(sesion)
        except ACABADA as error:
            log.warning("sesion_perdida", error=f"{type(error).__name__}: {error}")
        else:
            continue
        if reloj.tic() - began >= ESTABLE_S:
            wait = ESPERA_S
        avisar(VIVO)  # without the base there is nothing to do: it is not stuck
        reloj.dormir(wait)
        wait = min(2 * wait, ESPERA_TOPE_S)


def nombre(error: Exception) -> str:
    """The kind of an error: the same for one that only changes its numbers and its instants."""
    first = (str(error).splitlines() or [""])[0]
    return f"{type(error).__name__}: {re.sub(r'\d+', '#', first)}"[:200]


def todas[T](cosas: Iterable[T], hacer: Callable[[T], object]) -> None:
    """Each of them, also after one that fails; then, the first failure."""
    failed: Exception | None = None
    for cosa in cosas:
        try:
            hacer(cosa)
        except Exception as error:
            failed = failed or error
    if failed is not None:
        raise failed


def caducar(conn: psycopg.Connection, cuenta: int) -> None:
    """The end of the reservations that expired without being consumed, each in its transaction.
    Another service may have been first: then it does nothing."""

    def una(reserva: str) -> None:
        en_cuenta(conn, cuenta, "barrido", lambda conn, _: conn.execute(CADUCAR, (cuenta, reserva)))

    todas([r for (r,) in conn.execute(CADUCADAS, (cuenta,)).fetchall()], una)


@dataclass
class Averias:
    """What failed, until when it is not tried again, and what was already told."""

    reloj: Reloj
    alertar: Callable[[str, dict[str, Any], Par | None], None]
    perdida: Callable[[], bool]
    hasta: dict[str, float] = field(default_factory=dict)
    dichas: set[str] = field(default_factory=set)

    def espera(self, que: str) -> bool:
        """Whether it failed and it is too early to try it again."""
        return self.reloj.tic() < self.hasta.get(que, float("-inf"))

    def intentar[T](
        self, que: str, cada: float, trabajo: Callable[[], T], par: Par | None = None
    ) -> T | None:
        """What ``trabajo`` gives, or None if it could not be: then, not before ``cada``."""
        try:
            found = trabajo()
        except (CuentaOcupada, SinAcuerdo) as error:
            log.warning("ocupada", que=que, error=str(error))
            return None
        except ConexionPerdida:
            raise
        except Exception as error:
            if self.perdida():
                raise ConexionPerdida(f"{que}: {type(error).__name__}: {error}") from error
            self.hasta[que] = self.reloj.tic() + cada
            self._decir(que, error, par)
            return None
        self.hasta.pop(que, None)
        return found

    def _decir(self, que: str, error: Exception, par: Par | None) -> None:
        key = f"{que}:{nombre(error)}"
        text = f"{type(error).__name__}: {error}"[:1000].replace("\0", "")
        log.error("averia", que=que, error=text)
        if key in self.dichas:
            return
        try:
            self.alertar(key, {"gravedad": "critica", "que": que, "error": text}, par)
        except Exception as failed:
            if self.perdida():
                raise ConexionPerdida(f"{key}: {failed}") from failed
            log.error("alerta_sin_escribir", clave=key, error=str(failed))
            return
        self.dichas.add(key)


__all__ = [
    "ACABADA",
    "LISTO",
    "VIVO",
    "Averias",
    "ConexionPerdida",
    "Reloj",
    "RelojReal",
    "Sesion",
    "Systemd",
    "abrir",
    "caducar",
    "mantener",
    "nombre",
    "todas",
]

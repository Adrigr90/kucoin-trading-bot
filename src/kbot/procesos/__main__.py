"""``svc-risk``, ``svc-broker`` and ``svc-watchdog``: ``python -m kbot.procesos
riesgo|broker|watchdog --cuenta N`` (``02`` §7.7).

Each one connects only through the Unix socket of PostgreSQL, with ``peer``, as the role of its
service (``KBOT_PROCESO_DSN`` changes it). A configuration that cannot be used ends it with 2.
SIGTERM ends it after what it is doing: every thing is a transaction of its own.

``svc-watchdog`` keeps besides its local register (§7.7.8), in ``--registro``: one process at a
time, whatever the base says."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Final

import psycopg
import structlog

from kbot.capa import broker as capa_broker
from kbot.capa.actuaciones import Vigia
from kbot.capa.arranque import arranque
from kbot.capa.riesgo import Auditoria
from kbot.capa.riesgo import Servicio as ServicioRiesgo
from kbot.db.roles import DATABASE, SOCKET_DIR
from kbot.kucoin.ratelimit import RestBudgetInUse, acquire_machine_lock
from kbot.procesos import broker, riesgo, watchdog
from kbot.procesos.comun import (
    LISTO,
    Averias,
    ConexionPerdida,
    RelojReal,
    Sesion,
    Systemd,
    abrir,
    mantener,
)
from kbot.procesos.configuracion import Configuracion, ConfiguracionInvalida, leer
from kbot.procesos.tareas_broker import TareasBroker
from kbot.procesos.tareas_riesgo import TareasRiesgo
from kbot.procesos.tareas_watchdog import TareasWatchdog
from kbot.watchdog.cuaderno import Cuaderno, OtraCuenta
from kbot.watchdog.registro import Registro, RegistroError

log = structlog.get_logger("kbot.procesos")
ROLES: Final = {"riesgo": "kbot_risk", "broker": "kbot_broker", "watchdog": "kbot_watchdog"}
CONFIGURACION: Final = Path("config/procesos.json")
REGISTRO: Final = Path("/var/lib/kbot-watchdog/registro")
type Sesiones = Callable[[], AbstractContextManager[Sesion]]


def servir_riesgo(
    configuracion: Configuracion, reloj: RelojReal, avisar: Callable[[str], None]
) -> Callable[[Sesion], None]:
    def servir(sesion: Sesion) -> None:
        base = ServicioRiesgo(
            cuenta=sesion.cuenta,
            run_id=sesion.run_id,
            limites=configuracion.limites,
            aprobados=configuracion.aprobados,
            propuesta=configuracion.propuesta,
            propuesta_invalida=configuracion.propuesta_invalida,
            auditoria=Auditoria(0, 0, False),
            arranque=False,
            latido_watchdog=None,
        )
        tareas = TareasRiesgo(sesion, base, configuracion.puente(sesion.cuenta, sesion.run_id))
        averias = Averias(reloj, sesion.alertar, sesion.perdida)
        riesgo.Bucle(tareas, reloj, averias, configuracion.calendario, avisar).servir()

    return servir


def servir_broker(
    configuracion: Configuracion, reloj: RelojReal, avisar: Callable[[str], None]
) -> Callable[[Sesion], None]:
    def servir(sesion: Sesion) -> None:
        start = arranque(configuracion.puente(sesion.cuenta, sesion.run_id))
        servicio = capa_broker.Servicio(sesion.cuenta, configuracion.modelo, start)
        tareas = TareasBroker(sesion, servicio, configuracion.latencia)
        averias = Averias(reloj, sesion.alertar, sesion.perdida)
        broker.Bucle(tareas, reloj, averias, avisar).servir()

    return servir


def servir_watchdog(
    configuracion: Configuracion, bucle: watchdog.Bucle
) -> Callable[[Sesion], None]:
    def servir(sesion: Sesion) -> None:
        vigia = Vigia(sesion.cuenta, sesion.run_id, configuracion.limites, configuracion.aprobados)
        averias = Averias(bucle.reloj, sesion.alertar, sesion.perdida)
        bucle.servir(TareasWatchdog(sesion, vigia), averias)

    return servir


def con_registro(sesiones: Sesiones, bucle: watchdog.Bucle) -> Sesiones:
    """The same sessions, and in the register when the base is not there."""

    @contextmanager
    def abierta() -> Iterator[Sesion]:
        try:
            with sesiones() as sesion:
                yield sesion
        except (ConexionPerdida, psycopg.OperationalError) as error:
            bucle.perdida(error)
            raise

    return abierta


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="svc-risk, svc-broker y svc-watchdog (02 §7.7)")
    parser.add_argument("servicio", choices=sorted(ROLES))
    parser.add_argument("--cuenta", type=int, required=True, help="la cuenta de paper")
    parser.add_argument("--repositorio", type=Path, default=Path())
    parser.add_argument("--configuracion", type=Path, help="config/procesos.json del repositorio")
    parser.add_argument("--registro", type=Path, default=REGISTRO, help="del watchdog")
    given = parser.parse_args(argv)
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    )
    try:
        configuracion = leer(
            given.configuracion or given.repositorio / CONFIGURACION, given.repositorio
        )
    except ConfiguracionInvalida as error:
        log.error("configuracion_invalida", error=str(error))
        return 2
    if configuracion.propuesta_invalida is not None:
        log.warning("propuesta_invalida", motivo=configuracion.propuesta_invalida)
    role = ROLES[given.servicio]
    dsn = os.environ.get("KBOT_PROCESO_DSN", f"host={SOCKET_DIR} dbname={DATABASE} user={role}")
    reloj = RelojReal()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: reloj.parada.set())
    avisar = Systemd(reloj)

    def sesiones() -> AbstractContextManager[Sesion]:
        return abrir(lambda: psycopg.connect(dsn), given.cuenta)

    serve: tuple[Sesiones, Callable[[Sesion], None]]
    if given.servicio == "watchdog":
        try:
            # until the process ends: another one would take its open round for one of a dead one
            acquire_machine_lock(given.registro / "proceso.lock")
            notebook = Cuaderno(Registro(given.registro, reloj.ahora), given.cuenta)
        except OtraCuenta as error:
            log.error("configuracion_invalida", error=str(error))
            return 2
        except (OSError, RegistroError, RestBudgetInUse) as error:
            log.error("registro", error=f"{type(error).__name__}: {error}")
            return 1
        loop = watchdog.Bucle(notebook, reloj, avisar)
        serve = con_registro(sesiones, loop), servir_watchdog(configuracion, loop)
    elif given.servicio == "riesgo":
        serve = sesiones, servir_riesgo(configuracion, reloj, avisar)
    else:
        serve = sesiones, servir_broker(configuracion, reloj, avisar)
    log.info("proceso", servicio=given.servicio, configuracion=configuracion.version)
    avisar(LISTO)
    mantener(*serve, reloj, avisar)
    log.info("proceso_terminado", servicio=given.servicio)
    return 0


if __name__ == "__main__":
    sys.exit(main())

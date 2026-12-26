"""``svc-risk`` and ``svc-broker``: ``python -m kbot.procesos riesgo|broker --cuenta N`` (``02``
§7.7).

Each one connects only through the Unix socket of PostgreSQL, with ``peer``, as the role of its
service (``KBOT_PROCESO_DSN`` changes it). A configuration that cannot be used ends it with 2.
SIGTERM ends it after what it is doing: every thing is a transaction of its own."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

import psycopg
import structlog

from kbot.capa import broker as capa_broker
from kbot.capa.arranque import arranque
from kbot.capa.riesgo import Auditoria
from kbot.capa.riesgo import Servicio as ServicioRiesgo
from kbot.db.roles import DATABASE, SOCKET_DIR
from kbot.procesos import broker, riesgo
from kbot.procesos.comun import LISTO, Averias, RelojReal, Sesion, Systemd, abrir, mantener
from kbot.procesos.configuracion import Configuracion, ConfiguracionInvalida, leer
from kbot.procesos.tareas_broker import TareasBroker
from kbot.procesos.tareas_riesgo import TareasRiesgo

log = structlog.get_logger("kbot.procesos")
ROLES: Final = {"riesgo": "kbot_risk", "broker": "kbot_broker"}
CONFIGURACION: Final = Path("config/procesos.json")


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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="svc-risk y svc-broker (02 §7.7)")
    parser.add_argument("servicio", choices=sorted(ROLES))
    parser.add_argument("--cuenta", type=int, required=True, help="la cuenta de paper")
    parser.add_argument("--repositorio", type=Path, default=Path())
    parser.add_argument("--configuracion", type=Path, help="config/procesos.json del repositorio")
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
    prepare = servir_riesgo if given.servicio == "riesgo" else servir_broker
    log.info("proceso", servicio=given.servicio, configuracion=configuracion.version)
    avisar(LISTO)
    mantener(
        lambda: abrir(lambda: psycopg.connect(dsn), given.cuenta),
        prepare(configuracion, reloj, avisar),
        reloj,
        avisar,
    )
    log.info("proceso_terminado", servicio=given.servicio)
    return 0


if __name__ == "__main__":
    sys.exit(main())

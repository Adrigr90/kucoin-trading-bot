"""Run the recorder of Kraken's public data: ``python -m kbot.kraken`` (02 §7.10).

It writes to its own database, ``kbot_kraken``, as kbot_ingest over the Unix socket with peer
authentication. It has no account and no keys, and it sends no orders.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys

import structlog

from kbot.core.instancia import INSTANCES, KRAKEN
from kbot.db import conexion
from kbot.ingest.comisiones import RegistroDB
from kbot.kraken.almacen import AlmacenDB
from kbot.kraken.grabador import GrabadorKraken

# one more than those that the risk looks at (02 §7.12.6): its window does not start on the hour
DIAS_PREVIOS = 31


def _configure_logging() -> None:
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    )


async def _main(minutes: float) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    if os.name != "nt":
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stop.set)
    if minutes:
        loop.call_later(minutes * 60, stop.set)
    dsn = os.environ.get("KBOT_KRAKEN_DSN", INSTANCES[KRAKEN].dsn("kbot_ingest"))
    fees = RegistroDB(dsn, INSTANCES[KRAKEN])
    with conexion.connect(dsn, autocommit=True, instance=INSTANCES[KRAKEN]) as conn:
        await GrabadorKraken(AlmacenDB(conn), comisiones=fees, dias_previos=DIAS_PREVIOS).run(stop)


def main() -> int:
    parser = argparse.ArgumentParser(description="Kraken public market data recorder")
    parser.add_argument("--minutes", type=float, default=0, help="stop after this many minutes")
    arguments = parser.parse_args()
    _configure_logging()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main(arguments.minutes))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""``svc-strategy``: ``python -m kbot.strategies`` (``02`` §12.6.4; F3-E5b).

Connects only through the Unix socket of PostgreSQL, with ``peer``, as ``kbot_strategy``
(``KBOT_STRATEGY_DSN`` changes it), and never imports the KuCoin client. Without a version
of the code (a followed file changed, or no commit) it does not start. It runs a cycle at
once and then at minutes 01, 16, 31 and 46 of each hour, second 30. ``--una-vez`` runs a
single cycle and ends, with an error code if it failed.

**What is watched is the cycle** (§7.8.4): systemd is told at the end of each one, good or bad,
so one that hangs is started again. After three bad ones in a row it ends with an error, and
its alert is raised. No new signals is the usual thing, and it is not told.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

import structlog

from kbot.core.instancia import INSTANCE
from kbot.core.systemd import LISTO, VIVO, Reloj, RelojReal, Systemd
from kbot.db.conexion import connect
from kbot.strategies.breakout import Breakout
from kbot.strategies.mean_reversion import MeanReversion
from kbot.strategies.service import Cycle, Service, next_cycle, postgres
from kbot.strategies.trend import Trend
from kbot.strategies.version import NoVersion, repository_commit

log = structlog.get_logger("kbot.strategies")
DSN = INSTANCE.dsn("kbot_strategy")
FALLOS: Final = 3  # cycles in a row that do not end well


def girar(
    ciclo: Callable[[], Cycle], reloj: Reloj, avisar: Callable[[str], None], una_vez: bool = False
) -> int:
    """A cycle at each instant of theirs, until ``FALLOS`` in a row do not end well."""
    failed = 0
    while True:
        try:
            done = ciclo()
        except Exception:  # what it finished stays; the next one computes the rest
            failed += 1
            log.exception("strategy_cycle_failed", in_a_row=failed)
        else:
            failed = 0
            log.info(
                "strategy_cycle",
                corte=done.corte.isoformat(),
                computed=done.computed,
                signals=done.signals,
            )
        avisar(VIVO)
        if una_vez or failed == FALLOS:
            return 1 if failed else 0
        now = reloj.ahora()
        reloj.dormir((next_cycle(now) - now).total_seconds())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="svc-strategy (02 §12.6.4)")
    parser.add_argument("--repositorio", type=Path, default=Path())
    parser.add_argument("--una-vez", action="store_true", help="un solo ciclo")
    arguments = parser.parse_args(argv)
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    )
    try:
        commit = repository_commit(arguments.repositorio)
    except NoVersion as error:
        log.error("strategy_without_version", error=str(error))
        return 2
    dsn = os.environ.get("KBOT_STRATEGY_DSN", DSN)
    open_view, write = postgres(lambda: connect(dsn))
    # The three fichas with the parameters approved by the owner on 20 November 2026; only
    # those whose version is in config.strategy_versions run.
    service = Service([Trend(), Breakout(), MeanReversion()], commit)
    reloj = RelojReal()
    avisar = Systemd(reloj)
    log.info("strategy_started", commit=commit, run_id=str(service.run_id))
    avisar(LISTO)
    return girar(
        lambda: service.cycle(open_view, write, reloj.ahora()), reloj, avisar, arguments.una_vez
    )


if __name__ == "__main__":
    sys.exit(main())

"""What a life starts with (``02`` §7.4.6 and §7.5.7): its target, computed by the card of its
signal from the real mean price of the whole entry, or the close that takes its place.

It is written by the transaction of the lot of the entry, or not at all."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg

from kbot.capa.broker import Arranque
from kbot.capa.caso import CasoInvalido, Vida
from kbot.capa.puente import Servicio, leida_de
from kbot.capa.riesgo import canonico, huella
from kbot.puente.gestion import inicio
from kbot.risk.quantize import exact_text

MICRO: Final = timedelta(microseconds=1)
# The same metadata as the ones of its instrument (``caso.leer``): those that decided the entry.
TICK: Final = """
SELECT i.tick_size FROM market.instruments i
WHERE i.market = %s AND i.symbol = %s AND i.observed_at <= %s
ORDER BY i.observed_at DESC
LIMIT 1
"""


def _pedido(kind: str, text: str) -> dict[str, Any]:
    return {"kind": kind, "request": text, "request_sha256": huella(text)}


def arranque(puente: Servicio) -> Arranque:
    """The start of the lives of the bridge ``puente``."""

    def start(
        conn: psycopg.Connection, vida: Vida, media: tuple[Decimal, Decimal], at: datetime
    ) -> dict[str, Any]:
        plan, posicion = vida.caso.plan, vida.caso.posicion.id
        leida = leida_de(conn, puente, vida.correlacion, vida.solicitud["strategy_version"])
        row = conn.execute(TICK, (*vida.par, plan.t_d)).fetchone()
        if row is None or row[0] is None:
            raise CasoInvalido(f"{vida.reserva}: no tick size at {plan.t_d}")
        found = inicio(puente.ficha(leida.version), leida, posicion, media, plan.stop, row[0], at)
        if found.efecto is not None:
            return _pedido(found.efecto.intent.kind, found.efecto.canonica)
        if found.objetivo is None:
            return {"kind": "sin_objetivo"}
        # Its source, exact: the one of the card is a float, of any number of decimals.
        trace = found.redondeo
        source = found.objetivo if trace is None else trace.original
        text = canonico(
            {
                "efecto": "objetivo",
                "position_id": posicion,
                "fuente": exact_text(source),
                "limite": found.objetivo,
            }
        )
        return _pedido("objetivo", text) | {
            "limit_price": exact_text(found.objetivo),
            "latency_us": vida.caso.tiempos.lam // MICRO,
        }

    return start


__all__ = ["arranque"]

"""What the broker consumes (``02`` §7.4.4 and §7.5.6): each decision that can be consumed, once,
in a transaction of its own and at its own instant.

The ways out and the stops go first: an entry can wait and a protection cannot. Within a life the
order is that of its effects, which the base requires."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Final

import psycopg

from kbot.capa.cuenta import en_cuenta

MICRO: Final = timedelta(microseconds=1)

# Without those that wait for an effect of the same life that nobody has decided yet: ``consume``
# refuses them, and they come back in the next pass.
PENDIENTES: Final = """
SELECT i.intent_id
FROM trading.risk_decisions d
JOIN trading.intents i USING (intent_id)
LEFT JOIN trading.bridge_effects e ON e.paper_account_id = i.paper_account_id
  AND e.kind = i.kind AND e.key = i.intent_id
WHERE i.paper_account_id = %s AND d.consumable
  AND NOT EXISTS (SELECT 1 FROM trading.consumptions c WHERE c.intent_id = i.intent_id)
  AND NOT EXISTS (
    SELECT 1 FROM trading.bridge_effects b
    WHERE b.paper_account_id = e.paper_account_id AND b.position_id = e.position_id
      AND b.seq < e.seq AND b.kind <> 'objetivo'
      AND NOT EXISTS (SELECT 1 FROM trading.risk_decisions p WHERE p.intent_id = b.key)
      AND NOT EXISTS (SELECT 1 FROM trading.intent_refusals r WHERE r.intent_id = b.key)
  )
ORDER BY i.kind = 'entrada', e.seq NULLS FIRST, i.created_at, i.intent_id
"""


def pendientes(conn: psycopg.Connection, cuenta: int) -> tuple[str, ...]:
    return tuple(row[0] for row in conn.execute(PENDIENTES, (cuenta,)))


def consumir(
    conn: psycopg.Connection, cuenta: int, intent_id: str, latencia: timedelta
) -> dict[str, Any]:
    """The intent with its consumption, whatever its outcome: the one it already had, if any."""

    def trabajo(conn: psycopg.Connection, at: datetime) -> dict[str, Any]:
        row = conn.execute(
            "SELECT trading.consume(%s, %s, %s)", (cuenta, intent_id, latencia // MICRO)
        ).fetchone()
        view: dict[str, Any] = row[0] if row else {}
        return view

    return en_cuenta(conn, cuenta, "broker", trabajo)


__all__ = ["consumir", "pendientes"]

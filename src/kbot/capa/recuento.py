"""How each result counts in the statistics (``02`` §7.2.8 and §7.6.6). Nobody reads them yet, so
no service has the permissions for it."""

from __future__ import annotations

from typing import Final

import psycopg

from kbot.capa.cierre import leida
from kbot.sim.clasificador import Estado, estadistica

RESULTADOS: Final = """
SELECT r.result_id::text, c.revision, c.classification,
    (SELECT max(e.revision) FROM trading.sim_evidence e WHERE e.result_id = r.result_id),
    EXISTS (SELECT 1 FROM trading.result_objections o WHERE o.result_id = r.result_id)
FROM trading.sim_results r
LEFT JOIN LATERAL (
    SELECT s.revision, s.classification FROM trading.sim_classifications s
    WHERE s.result_id = r.result_id
    ORDER BY s.seq DESC
    LIMIT 1
) c ON true
WHERE r.paper_account_id = %s
ORDER BY r.recorded_at, r.result_id
"""


def estadisticas(conn: psycopg.Connection, cuenta: int) -> dict[str, Estado | None]:
    """How each result of the account counts in the statistics (§7.2.8): nothing while its last
    evidence is not classified, and apart if something contradicts what it rests on (§7.6.6)."""
    out: dict[str, Estado | None] = {}
    for result, revision, said, last, objected in conn.execute(RESULTADOS, (cuenta,)):
        settled = said is not None and revision == last
        out[result] = estadistica(leida(revision, said) if settled else None, objected)
    return out


__all__ = ["estadisticas"]

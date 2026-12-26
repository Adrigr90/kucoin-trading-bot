"""The snapshot of §6.9.2 from the base (``02`` §7.5.9): the account, the market and the health,
read with the account taken, in the transaction of the evaluation, and only what is committed.

**The snapshot has no default values.** What is missing goes as absent, and the F4 decides. What
breaks a life of the account is not a snapshot at all: ``SnapshotError``, and nobody evaluates.

**What only the process knows** comes in ``Proceso``: the replay of the ledger, the audit and the
reconciliation at start are not made inside this transaction (the replay needs another
isolation), and the watchdog has no table yet (F5-E6)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import DecimalException
from typing import Any, Final

import psycopg
from pydantic import ValidationError

from kbot.capa import mercado, vidas
from kbot.capa.captura import Par
from kbot.capa.parametros import Conjunto
from kbot.core.decimal import accounting
from kbot.risk.quantize import Trace
from kbot.risk.snapshot import Health, Reservation, Snapshot, SnapshotError, build_snapshot

HALTS: Final = """
SELECT h.kind FROM (
    SELECT DISTINCT ON (f.kind) f.kind, f.raised
    FROM ops.halt_flags f
    WHERE f.paper_account_id = %(cuenta)s
    ORDER BY f.kind, f.seq DESC
) h
WHERE h.raised
ORDER BY h.kind
"""

# Still waiting for its lot after its deadline. A target waits for its price, not for a deadline;
# a liquidation and a sale of dust are born with their lot.
UNSETTLED: Final = """
SELECT o.order_id::text
FROM trading.sim_orders o
WHERE o.paper_account_id = %(cuenta)s AND o.acts_at < %(at)s - %(plazo)s
  AND CASE o.class
    WHEN 'entrada' THEN EXISTS (
        SELECT 1 FROM trading.risk_reservations r
        WHERE r.intent_id = o.intent_id AND NOT EXISTS (
            SELECT 1 FROM trading.reservation_ends e WHERE e.reservation_id = r.reservation_id
        )
    )
    WHEN 'salida' THEN EXISTS (
        SELECT 1 FROM trading.close_reservations c
        WHERE c.intent_id = o.intent_id AND NOT EXISTS (
            SELECT 1 FROM trading.reservation_ends e
            WHERE e.close_reservation_id = c.close_reservation_id
        )
    )
    WHEN 'stop' THEN o.position_id = ANY (%(abiertas)s)
    WHEN 'polvo' THEN o.position_id = ANY (%(abiertas)s)
    ELSE false
  END
ORDER BY o.acts_at, o.order_id
"""

# The last evidence of each result; one that does not say it is taken as without a bound. If the
# owner gave it up in that revision (§7.6.6), it does not block the account.
UNBOUNDED: Final = """
SELECT r.result_id::text
FROM trading.sim_results r
JOIN LATERAL (
    SELECT v.revision, v.evidence FROM trading.sim_evidence v
    WHERE v.result_id = r.result_id
    ORDER BY v.revision DESC LIMIT 1
) v ON true
WHERE r.paper_account_id = %(cuenta)s
  AND v.evidence::jsonb -> 'sin_cota' IS DISTINCT FROM 'false'::jsonb
  AND NOT EXISTS (
      SELECT 1 FROM trading.result_resolutions q
      JOIN trading.result_resolution_ends e ON e.audit_id = q.audit_id
      WHERE q.result_id = r.result_id AND q.revision = v.revision AND e.outcome = 'aplicada'
  )
ORDER BY r.result_id
"""

# The invariants of §7.5.7 that the form of the snapshot does not show.
BROKEN: Final = """
SELECT 'consumo_tras_el_fin:' || r.intent_id
FROM trading.risk_reservations r
JOIN trading.consumptions c ON c.intent_id = r.intent_id AND c.outcome = 'consumida'
JOIN trading.reservation_ends e ON e.reservation_id = r.reservation_id
WHERE r.paper_account_id = %(cuenta)s AND e.ended_at <= c.consumed_at
UNION ALL
SELECT 'cierre_sin_pendiente:' || c.close_reservation_id
FROM trading.close_reservations c
WHERE c.paper_account_id = %(cuenta)s
  AND NOT EXISTS (
      SELECT 1 FROM trading.reservation_ends e
      WHERE e.close_reservation_id = c.close_reservation_id
  )
  AND c.quantity <= coalesce((
      SELECT sum(m.quantity) FROM trading.close_reservation_moves m
      WHERE m.close_reservation_id = c.close_reservation_id
  ), 0)
UNION ALL
SELECT 'vida_liberada:' || l.reservation_id
FROM trading.life_releases l
WHERE l.paper_account_id = %(cuenta)s AND (
    l.position_id = ANY (%(abiertas)s)
    OR NOT EXISTS (
        SELECT 1 FROM trading.reservation_ends e WHERE e.reservation_id = l.reservation_id
    )
)
ORDER BY 1
"""

WATERMARK: Final = """
SELECT w.processed_until FROM trading.stop_watermarks w
WHERE w.paper_account_id = %(cuenta)s ORDER BY w.seq DESC LIMIT 1
"""

LIMITS: Final = "SELECT l.limits_hash FROM config.risk_limits l ORDER BY l.version DESC LIMIT 1"

# A failed event of no account blocks its instrument in every account.
FAILED: Final = """
SELECT DISTINCT e.symbol
FROM ops.events e
JOIN ops.event_results r ON r.event_id = e.event_id AND r.outcome = 'fallido'
WHERE e.is_risk AND (e.paper_account_id = %(cuenta)s OR e.paper_account_id IS NULL)
  AND NOT EXISTS (SELECT 1 FROM ops.event_resolutions s WHERE s.event_id = e.event_id)
ORDER BY e.symbol
"""


@dataclass(frozen=True)
class Proceso:
    """What the process that evaluates has proved in this run (§4.2, §5.8.7, §7.5.1)."""

    run_id: str
    evaluation_id: str
    ledger: bool  # the replay of the ledger gives its balances
    auditoria: bool  # the last audit of the layer found nothing
    arranque: bool  # the reconciliation at start, by this run_id
    latido_watchdog: datetime | None


@dataclass(frozen=True)
class Foto:
    snapshot: Snapshot
    fuera: Mapping[Par, str]  # instruments left out, with the reason
    sin_comision: Mapping[Par, str]  # instruments without a fee, with the reason
    sin_reconciliar: tuple[str, ...]  # why ``reconciled`` is false
    rotos: tuple[str, ...]  # why ``invariants_ok`` is false


def repetidas(entradas: Iterable[Reservation], at: datetime) -> tuple[str, ...]:
    """The instruments with more than one live entry (§7.5.6). The other invariants of the lives
    are of the form of the snapshot, which is refused without them."""
    live = Counter(entry.symbol for entry in entradas if entry.expires_at > at)
    return tuple(f"exclusion:{symbol}" for symbol, count in sorted(live.items()) if count > 1)


def leer(
    conn: psycopg.Connection,
    cuenta: int,
    at: datetime,
    conjunto: Conjunto,
    proceso: Proceso,
    pares: Iterable[Par],
    trace: Trace,
) -> Foto:
    """The snapshot of the account at ``at``, the instant of its lock. ``pares`` are the
    instruments that are asked for; the ones of a life of the account always go.

    It is the same whatever the decimal context of the caller, and an amount that the accounting
    context cannot hold leaves no snapshot (F5E5B-01)."""
    try:
        with accounting():
            return _leer(conn, cuenta, at, conjunto, proceso, pares, trace)
    except DecimalException as error:
        raise SnapshotError(f"out of the accounting domain: {type(error).__name__}") from error


def _leer(
    conn: psycopg.Connection,
    cuenta: int,
    at: datetime,
    conjunto: Conjunto,
    proceso: Proceso,
    pares: Iterable[Par],
    trace: Trace,
) -> Foto:
    params = conjunto.parametros
    ttl = timedelta(seconds=params.reservation_ttl_seconds)
    try:
        lives = vidas.leer(conn, cuenta, at, ttl)
    except ValidationError as error:
        raise SnapshotError(f"a life without its form: {error}") from error
    market = mercado.leer(
        conn,
        at,
        pares,
        necesarios=lives.simbolos(),
        calibrada=conjunto.identidades,
        ventana_funding=timedelta(seconds=params.w_rho_seconds),
        asentado={p.symbol: p.funding_booked_through for p in lives.futures},
    )
    known: dict[str, Any] = {
        "cuenta": cuenta,
        "at": at,
        "plazo": timedelta(seconds=params.tau_exec_seconds),
        "abiertas": [p.position_id for p in (*lives.spot, *lives.futures)],
    }

    def column(sql: str) -> list[Any]:
        return [row[0] for row in conn.execute(sql, known).fetchall()]

    pending = [] if proceso.arranque else ["arranque"]
    pending += [f"parada:{kind}" for kind in column(HALTS)]
    pending += [f"orden_sin_asentar:{order}" for order in column(UNSETTLED)]
    pending += [f"sin_cota:{result}" for result in column(UNBOUNDED)]
    broken = [*repetidas(lives.entradas, at), *column(BROKEN)]
    if not proceso.auditoria:
        broken.append("auditoria")
    limits = column(LIMITS)
    if not limits:
        raise SnapshotError("the base has no risk limits")
    (new,) = column("SELECT trading.account_is_new(%(cuenta)s)")
    (half,) = column("SELECT trading.is_half_settled(%(cuenta)s)")
    watermark = column(WATERMARK)
    snapshot = build_snapshot(
        at=at,
        account=lives.account,
        spot_positions=lives.spot,
        futures_positions=lives.futures,
        dust=lives.dust,
        reservations=lives.reservas(at, ttl, market.multiplicadores(), trace),
        instruments=market.instrumentos,
        health=Health(
            ledger_consistent=proceso.ledger,
            invariants_ok=not broken,
            reconciled=not pending,
            account_new=new,
            run_id=proceso.run_id,
            evaluation_id=proceso.evaluation_id,
            watchdog_heartbeat_at=proceso.latido_watchdog,
            stops_watermark_at=watermark[0] if watermark else None,
            cuenta_a_medias=half,
            limits_fingerprint=limits[0],
            failed_risk_events=tuple(column(FAILED)),
        ),
    )
    return Foto(snapshot, market.fuera, market.sin_comision, tuple(pending), tuple(broken))

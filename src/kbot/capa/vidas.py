"""What the snapshot says of the account (``02`` §7.5.9): its cash, its open positions, its dust
and its reservations, read with the account taken and only from what is committed.

Nothing has a default value. A position without its state, its stop or its balances breaks an
invariant of §7.5.7: the reading fails, and it is never completed with a guess.

**The ``expires_at`` of a reservation** (F5E5-07): a prepared entry carries its own. An entry
consumed and not ended, and a close with something pending, do not expire: they carry ``at`` plus
the lifetime of the set, so that the F4 counts them in every snapshot until they end.

**The exposure of a close reservation** is what is pending at its stop in force. The F4 reads
``close_reserved`` of the position for a close, never this value; its form asks for one.

**Its arithmetic is exact** (F5E5B-01): it runs in the accounting context, whatever the one of the
caller, and what does not fit in it raises instead of being rounded."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Literal

import psycopg

from kbot.risk.quantize import Trace, exact, up18
from kbot.risk.snapshot import (
    Account,
    Dust,
    FuturesPosition,
    Reservation,
    RiskTierTable,
    SnapshotError,
    SpotPosition,
)

QUOTE: Final = "USDT"

BALANCES: Final = """
SELECT a.kind, a.asset, a.position_id, coalesce(sum(p.amount), 0)
FROM ledger.accounts a
LEFT JOIN ledger.postings p ON p.ledger_account_id = a.ledger_account_id
WHERE a.paper_account_id = %s
  AND a.kind IN ('cash_free', 'deficit_simulado', 'futures_margin', 'spot_qty', 'spot_cost',
                 'dust', 'dust_cost')
GROUP BY a.kind, a.asset, a.position_id
"""

POSITIONS: Final = """
SELECT p.position_id, p.market, p.symbol, p.family, p.strategy_version, p.direction, p.opened_at,
       p.risk_tiers, s.contracts, s.entry_notional, s.opening_value, s.funding_booked_through,
       t.stop, c.triggered_at
FROM trading.paper_positions p
LEFT JOIN LATERAL (
    SELECT * FROM trading.position_states s
    WHERE s.paper_account_id = p.paper_account_id AND s.position_id = p.position_id
    ORDER BY s.seq DESC LIMIT 1
) s ON true
LEFT JOIN LATERAL (
    SELECT t.stop FROM trading.position_stops t
    WHERE t.paper_account_id = p.paper_account_id AND t.position_id = p.position_id
    ORDER BY t.seq DESC LIMIT 1
) t ON true
LEFT JOIN LATERAL (
    SELECT min(c.triggered_at) AS triggered_at FROM trading.stop_crossings c
    WHERE c.paper_account_id = p.paper_account_id AND c.position_id = p.position_id
) c ON true
WHERE p.paper_account_id = %s AND s.status IS DISTINCT FROM 'cerrada'
ORDER BY p.position_id
"""

ENTRIES: Final = """
SELECT r.reservation_id::text, r.family, r.strategy_version, r.symbol, r.direction, r.exposure,
       r.planned_risk, r.cash_reserved, r.expires_at, coalesce(c.outcome = 'consumida', false)
FROM trading.risk_reservations r
LEFT JOIN trading.consumptions c ON c.intent_id = r.intent_id
WHERE r.paper_account_id = %s AND NOT EXISTS (
    SELECT 1 FROM trading.reservation_ends e WHERE e.reservation_id = r.reservation_id
)
ORDER BY r.reservation_id
"""

CLOSES: Final = """
SELECT c.close_reservation_id::text, c.position_id, p.family, p.strategy_version, p.symbol,
       p.direction, c.quantity - coalesce((
    SELECT sum(m.quantity) FROM trading.close_reservation_moves m
    WHERE m.close_reservation_id = c.close_reservation_id
), 0)
FROM trading.close_reservations c
JOIN trading.paper_positions p USING (paper_account_id, position_id)
WHERE c.paper_account_id = %s AND NOT EXISTS (
    SELECT 1 FROM trading.reservation_ends e WHERE e.close_reservation_id = c.close_reservation_id
)
ORDER BY c.seq
"""


class VidaRota(SnapshotError):
    """What the base keeps of a life does not fit: an invariant of §7.5.7 is broken."""


@dataclass(frozen=True)
class Cierre:
    """A close reservation with something pending."""

    reservation_id: str
    position_id: str
    family: str
    strategy_version: str
    symbol: str
    direction: Literal[1, -1]
    pendiente: Decimal


@dataclass(frozen=True)
class Vidas:
    account: Account
    spot: tuple[SpotPosition, ...]
    futures: tuple[FuturesPosition, ...]
    dust: tuple[Dust, ...]
    entradas: tuple[Reservation, ...]
    cierres: tuple[Cierre, ...]

    def simbolos(self) -> set[tuple[str, str]]:
        """The (market, symbol) that the snapshot needs because of a life of the account."""
        found = {("SPOT", item.symbol) for item in (*self.spot, *self.dust)}
        found |= {("FUTURES", p.symbol) for p in self.futures}
        return found | {(_market(r.symbol), r.symbol) for r in self.entradas}

    @exact
    def reservas(
        self, at: datetime, ttl: timedelta, multiplicador: Mapping[str, Decimal], trace: Trace
    ) -> tuple[Reservation, ...]:
        """The entries and the closes, as the snapshot carries them."""
        stops = {p.position_id: p.stop for p in (*self.spot, *self.futures)}
        closes = []
        for close in self.cierres:
            size = Decimal(1) if _market(close.symbol) == "SPOT" else multiplicador[close.symbol]
            value = close.pendiente * stops[close.position_id] * size
            closes.append(
                Reservation(
                    reservation_id=close.reservation_id,
                    kind="cierre",
                    family=close.family,
                    strategy_version=close.strategy_version,
                    symbol=close.symbol,
                    direction=close.direction,
                    exposure=up18(value, reason="exposicion_cierre", trace=trace),
                    planned_risk=Decimal(0),
                    cash_reserved=Decimal(0),
                    expires_at=at + ttl,
                )
            )
        return (*self.entradas, *closes)


def _market(symbol: str) -> str:
    return "SPOT" if "-" in symbol else "FUTURES"


def _needed(value: Any, what: str) -> Any:
    if value is None:
        raise VidaRota(f"{what}: missing")
    return value


@exact
def leer(conn: psycopg.Connection, cuenta: int, at: datetime, ttl: timedelta) -> Vidas:
    """The lives of the account, in the transaction that has it taken (``kbot.capa.cuenta``)."""
    balances: dict[tuple[str, str | None], Decimal] = {}
    for kind, asset, position, amount in conn.execute(BALANCES, (cuenta,)).fetchall():
        key = (kind, position or asset)
        if key in balances:
            raise VidaRota(f"{kind} of {key[1]}: two accounts")
        balances[key] = amount

    entries = []
    for row in conn.execute(ENTRIES, (cuenta,)).fetchall():
        ident, family, version, symbol, direction, exposure, risk, cash, expires_at, consumed = row
        entries.append(
            Reservation(
                reservation_id=ident,
                kind="entrada",
                family=family,
                strategy_version=version,
                symbol=symbol,
                direction=direction,
                exposure=exposure,
                planned_risk=risk,
                cash_reserved=cash,
                expires_at=at + ttl if consumed else expires_at,
            )
        )
    closes = [Cierre(*row) for row in conn.execute(CLOSES, (cuenta,)).fetchall() if row[-1] != 0]
    pending: defaultdict[str, Decimal] = defaultdict(Decimal)
    for close in closes:
        if close.pendiente < 0:
            raise VidaRota(f"close reservation {close.reservation_id}: used more than reserved")
        pending[close.position_id] += close.pendiente

    spot: list[SpotPosition] = []
    futures: list[FuturesPosition] = []
    for row in conn.execute(POSITIONS, (cuenta,)).fetchall():
        ident, market, symbol, family, version, direction, opened_at, tiers = row[:8]
        contracts, entry_notional, opening_value, booked_through, stop, crossed = row[8:]
        reserved = pending.pop(ident, Decimal(0))
        common = {
            "position_id": ident,
            "family": family,
            "symbol": symbol,
            "stop": _needed(stop, f"stop of {ident}"),
            "stop_triggered_at": crossed,
            "opened_at": opened_at,
        }
        if market == "SPOT":
            spot.append(
                SpotPosition(
                    q=_needed(balances.get(("spot_qty", ident)), f"spot_qty of {ident}"),
                    spot_cost=_needed(balances.get(("spot_cost", ident)), f"spot_cost of {ident}"),
                    close_reserved=reserved,
                    **common,
                )
            )
            continue
        if reserved != reserved.to_integral_value():
            raise VidaRota(f"close reservations of {ident}: {reserved} contracts")
        futures.append(
            FuturesPosition(
                strategy_version=version,
                direction=direction,
                contracts=_needed(contracts, f"state of {ident}"),
                entry_notional=_needed(entry_notional, f"entry_notional of {ident}"),
                opening_value=_needed(opening_value, f"opening_value of {ident}"),
                margin=_needed(balances.get(("futures_margin", ident)), f"margin of {ident}"),
                funding_booked_through=_needed(booked_through, f"funding of {ident}"),
                close_reserved=int(reserved),
                risk_tiers=RiskTierTable.model_validate_json(tiers),
                **common,
            )
        )
    if pending:
        raise VidaRota(f"close reservations without an open position: {sorted(pending)}")

    dust = tuple(
        Dust(
            asset=str(asset),
            symbol=f"{asset}-{QUOTE}",
            q_dust=amount,
            dust_cost=balances.get(("dust_cost", asset), Decimal(0)),
        )
        for (kind, asset), amount in sorted(balances.items(), key=str)
        if kind == "dust" and amount != 0
    )
    account = Account(
        cash_free=_needed(balances.get(("cash_free", None)), "cash_free"),
        # the ledger books what is owed as a balance below 0
        deficit=Decimal(0) - balances.get(("deficit_simulado", None), Decimal(0)),
    )
    return Vidas(account, tuple(spot), tuple(futures), dust, tuple(entries), tuple(closes))

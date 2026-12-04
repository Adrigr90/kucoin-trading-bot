"""Projected funding (spec 02 §6.2.3 and §6.9.6).

Everything about the calendar and the settlements belongs to the contract, never to the account
(F4E2-07). The projected funding of a position is a lower bound (``cota_inferior``) when the
calendar contradicts what was observed or when its history does not reach the position's booking
mark (F4E2-11); a window without history uses ``cap_abs`` and never a smaller denominator
(F4E2-13).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from kbot.risk.costs import Quality
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import exact
from kbot.risk.snapshot import Funding, FundingCalendar, FuturesMetadata

_TICK = timedelta(microseconds=1)


def instants(calendar: FundingCalendar, lo: datetime, hi: datetime) -> list[datetime]:
    """The expected settlement instants ``t`` with ``lo <= t < hi``."""
    out: list[datetime] = []
    periods = calendar.periods
    for index, period in enumerate(periods):
        start = period.first
        end = periods[index + 1].first if index + 1 < len(periods) else None
        step = timedelta(seconds=period.granularity_seconds)
        lower = max(lo, start)
        upper = hi if end is None else min(hi, end)
        if lower >= upper:
            continue
        k = -(-(lower - start) // step)  # first multiple at or after lower
        moment = start + k * step
        while moment < upper:
            out.append(moment)
            moment += step
    return out


def granularity_at(calendar: FundingCalendar, moment: datetime) -> timedelta:
    current = calendar.periods[0]
    for period in calendar.periods:
        if period.first <= moment:
            current = period
    return timedelta(seconds=current.granularity_seconds)


@exact
def cap_abs(metadata: FuturesMetadata) -> Decimal | None:
    if metadata.funding_rate_cap is None or metadata.funding_rate_floor is None:
        return None
    return max(abs(metadata.funding_rate_cap), abs(metadata.funding_rate_floor))


def calendar_changed(funding: Funding, at: datetime) -> bool:
    """A settlement observed, or the next ``fundingTime``, outside the expected sequence.

    Membership is checked against the whole sequence, not against the future: a next rate that
    is already past ``at`` is stale (``projected_rate`` caps it as not valid), not a change of
    calendar (F4E2-18).
    """
    calendar = funding.calendar
    expected = set(instants(calendar, calendar.history_from, at + _TICK))
    for settlement in funding.unique_settlements():
        if calendar.history_from <= settlement.at <= at and settlement.at not in expected:
            return True
    nxt = funding.next_rate
    if nxt is not None and nxt.funding_time >= calendar.history_from:
        sequence = instants(calendar, calendar.history_from, nxt.funding_time + _TICK)
        if nxt.funding_time not in sequence:
            return True
    return False


@exact
def q95(funding: Funding, at: datetime, window: timedelta) -> Decimal | None:
    """Nearest-rank 95th percentile of |rho| of the accepted settlements of ``[at - W, at)``."""
    values = sorted(
        abs(s.rate) for s in funding.unique_settlements() if s.accepted and at - window <= s.at < at
    )
    if not values:
        return None
    rank = -(-95 * len(values) // 100)
    return values[rank - 1]


@dataclass(frozen=True)
class RateProjection:
    rate: Decimal | None
    reason: str
    cap: Decimal | None
    q95: Decimal | None
    next_rate_valid: bool
    accepted: int
    expected: int


@exact
def projected_rate(
    funding: Funding,
    metadata: FuturesMetadata,
    direction: int,
    at: datetime,
    params: RiskParameters,
) -> RateProjection:
    """``rho^proy`` (§6.2.3): only a cost, always >= 0, with d applied once."""
    cap = cap_abs(metadata)
    window = timedelta(seconds=params.w_rho_seconds)
    calendar = funding.calendar
    percentile = q95(funding, at, window)
    if cap is None:
        return RateProjection(None, "tope_funding_ausente", None, percentile, False, 0, 0)

    expected = set(instants(calendar, at - window, at))
    accepted = sum(1 for s in funding.unique_settlements() if s.accepted and s.at in expected)
    next_valid = False
    nxt = funding.next_rate
    if nxt is not None and nxt.accepted:
        future = instants(calendar, at + _TICK, at + _TICK + 2 * granularity_at(calendar, at))
        past = instants(calendar, calendar.periods[0].first, at + _TICK)
        last_expected = past[-1] if past else None
        next_valid = bool(future) and nxt.funding_time == future[0]
        if last_expected is not None and nxt.obtained_at <= last_expected:
            next_valid = False

    def capped(reason: str) -> RateProjection:
        return RateProjection(cap, reason, cap, percentile, next_valid, accepted, len(expected))

    if calendar.history_from > at - window:
        return capped("ventana_sin_historia")
    if not expected or accepted * 100 < params.c_min_pct * len(expected):
        return capped("cobertura_insuficiente")
    if percentile is None:
        return capped("sin_liquidaciones_aceptadas")
    if not next_valid or nxt is None:
        return capped("rho_sig_no_valida")
    rate = min(cap, max(max(Decimal(0), direction * nxt.rate), percentile))
    return RateProjection(rate, "normal", cap, percentile, True, accepted, len(expected))


@dataclass(frozen=True)
class SettlementCount:
    n_f: int
    future: int
    pending: int
    quality: Quality
    flags: tuple[str, ...]


def settlement_count(
    funding: Funding,
    at: datetime,
    t_entry: datetime,
    t_max: timedelta,
    booked_through: datetime | None,
) -> SettlementCount:
    """``n_f``: the settlements of ``(at, t_fin]`` plus the past ones not yet booked.

    ``booked_through`` is None when sizing (nothing is pending). The pending settlements are the
    expected instants of ``(booked_through, at]``; the stored history must reach that mark.
    """
    calendar = funding.calendar
    flags: list[str] = []
    quality: Quality = "completa"
    t_fin = max(t_entry + t_max, at + granularity_at(calendar, at))
    future = len(instants(calendar, at + _TICK, t_fin + _TICK))
    pending = 0
    if booked_through is not None:
        if calendar.history_from > booked_through:
            flags.append("historia_insuficiente")
            quality = "cota_inferior"
        pending = len(instants(calendar, booked_through + _TICK, at + _TICK))
    if calendar_changed(funding, at):
        flags.append("calendario_cambiado")
        quality = "cota_inferior"
    return SettlementCount(max(1, future + pending), future, pending, quality, tuple(flags))


@exact
def funding_flow(direction: int, rate: Decimal, quantity: Decimal, mark: Decimal) -> Decimal:
    """``φ_k = d·rho_k·X·P^mark``: the only place where d is applied to the funding (§6.2.3).

    ``φ_k > 0`` means the position pays. When F5 books it, the margin and the result change by
    ``-φ_k`` (§5.4, F4E2-14).
    """
    return direction * rate * quantity * mark


@exact
def projected_funding(
    n_f: int, rate: Decimal, quantity: Decimal, reference_price: Decimal
) -> Decimal:
    """``F^proy(X) = n_f·rho^proy·X·P_ref``, exact (a derived magnitude)."""
    return n_f * rate * quantity * reference_price

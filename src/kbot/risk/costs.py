"""Exit cost, stress slippage and taker fees (spec 02 §6.2.2, §6.8 and §6.9.5)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Literal

from kbot.risk.params import RiskParameters
from kbot.risk.quantize import (
    SCALE_18,
    UP,
    Trace,
    directed_quotient,
    exact,
    from_float_up,
    up18,
)
from kbot.risk.snapshot import BookLevel, FuturesMetadata, Instrument, SpotMetadata

Side = Literal["bids", "asks"]
Quality = Literal["completa", "cota_inferior"]

FEE_CLASSES = {"classA": "A", "classB": "B", "classC": "C"}


@dataclass(frozen=True)
class Slippage:
    """``s^mod`` with its three terms (None when a term does not apply) and how good it is."""

    value: Decimal | None
    spread_term: Decimal | None
    impact_term: Decimal | None
    atr_term: Decimal | None
    quality: Quality
    flags: tuple[str, ...] = field(default=())


def fresh(observed_at: datetime, at: datetime, params: RiskParameters) -> bool:
    return (at - observed_at).total_seconds() <= params.tau_fresh_seconds


def entry_side(direction: int) -> Side:
    return "asks" if direction == 1 else "bids"


def exit_side(direction: int) -> Side:
    return "bids" if direction == 1 else "asks"


@exact
def depth(instrument: Instrument, side: Side) -> Decimal:
    """Visible size of one side of a valid book, in base units; 0 without a valid book."""
    if not instrument.book.valid:
        return Decimal(0)
    return sum((level.size for level in getattr(instrument.book, side)), Decimal(0))


def _walk(levels: tuple[BookLevel, ...], quantity: Decimal) -> tuple[Decimal, Decimal]:
    """Notional and quantity taken walking ``levels`` for up to ``quantity`` units."""
    taken = Decimal(0)
    notional = Decimal(0)
    for level in levels:
        if taken >= quantity:
            break
        take = min(level.size, quantity - taken)
        notional += take * level.price
        taken += take
    return notional, taken


@exact
def slippage(
    instrument: Instrument,
    quantity: Decimal,
    price: Decimal,
    side: Side,
    at: datetime,
    params: RiskParameters,
    trace: Trace,
    *,
    for_entry: bool,
) -> Slippage:
    """``s^mod(X)`` evaluated at ``price`` on ``side`` of the book (§6.9.5).

    For an entry, a quantity beyond the visible depth is not admissible (value None) and the
    entry needs a fresh spread and an ATR. For an open position the impact uses what is visible,
    and a stale spread or a missing ATR is left out; each of those makes the result a lower
    bound (``cota_inferior``), which F4-E3 propagates (§6.9.10, F4E2-15). Only an invalid book
    keeps the floor ``s_min`` of §6.2.2 as a complete estimate.
    """
    flags: list[str] = []
    quality: Quality = "completa"
    quotes = instrument.quotes

    spread_term: Decimal | None = None
    if (
        quotes.bid is not None
        and quotes.ask is not None
        and fresh(quotes.bid.observed_at, at, params)
        and fresh(quotes.ask.observed_at, at, params)
    ):
        spread_term = directed_quotient(
            quotes.ask.price - quotes.bid.price,
            2 * price,
            SCALE_18,
            UP,
            reason="s_mod.diferencial",
            trace=trace,
        )
    else:
        flags.append("diferencial_no_fresco")
        if for_entry:
            return Slippage(None, None, None, None, quality, tuple(flags))
        # without a fresh spread the cost is only a lower bound (F4E2-15)
        quality = "cota_inferior"

    impact_term: Decimal | None = None
    if instrument.book.valid:
        levels = getattr(instrument.book, side)
        notional, taken = _walk(levels, quantity)
        if taken < quantity:
            flags.append("profundidad_insuficiente")
            if for_entry:
                return Slippage(None, spread_term, None, None, quality, tuple(flags))
            quality = "cota_inferior"
        if taken > 0:
            best = levels[0].price
            impact_term = directed_quotient(
                abs(notional - best * taken),
                taken * price,
                SCALE_18,
                UP,
                reason="s_mod.impacto",
                trace=trace,
            )
    else:
        flags.append("libro_no_valido")
        if for_entry:
            # without a valid book the depth is zero: no entry size (F4E2-26)
            return Slippage(None, spread_term, None, None, quality, tuple(flags))

    atr_term: Decimal | None = None
    k_atr = params.k_atr.get(instrument.symbol)
    if k_atr is None:
        # an instrument outside the set (§6.11.9): an entry never gets here, the sizing rejects
        # it first; for an open position the term is left out, and the cost is a lower bound
        flags.append("parametro_ausente: k_atr")
        if for_entry:
            return Slippage(None, spread_term, impact_term, None, quality, tuple(flags))
        quality = "cota_inferior"
    elif instrument.atr_1m is not None:
        atr = from_float_up(instrument.atr_1m.value, reason="atr_1m", trace=trace)
        if atr < 0:
            raise ValueError("ATR cannot be negative")
        atr_term = directed_quotient(
            k_atr * atr, price, SCALE_18, UP, reason="s_mod.atr", trace=trace
        )
    else:
        flags.append("atr_ausente")
        if for_entry:
            return Slippage(None, spread_term, impact_term, None, quality, tuple(flags))
        # without the ATR the cost is only a lower bound (F4E2-15)
        quality = "cota_inferior"

    terms = [t for t in (spread_term, impact_term, atr_term) if t is not None]
    value = max(terms) if terms else Decimal(0)
    return Slippage(value, spread_term, impact_term, atr_term, quality, tuple(flags))


@exact
def stress_exit(
    s_mod: Decimal, symbol: str, params: RiskParameters, trace: Trace
) -> tuple[Decimal, str | None]:
    """``s_x^est = max(s_min, κ·s^mod)`` of the instrument, a quantized primitive (§6.9.4).

    Without ``s_min`` or ``κ`` for the instrument (§6.11.9), it gives ``s^mod`` itself with the
    flag ``parametro_ausente``: a lower bound, because ``κ >= 1`` and ``s_min >= 0``. The sizing
    rejects an entry before, so only an open position can get here."""
    s_min = params.s_min.get(symbol)
    kappa = params.kappa.get(symbol)
    if s_min is None or kappa is None:
        return s_mod, f"parametro_ausente: {'s_min' if s_min is None else 'kappa'}"
    return max(s_min, up18(kappa * s_mod, reason="s_x_est", trace=trace)), None


@dataclass(frozen=True)
class Fee:
    rate: Decimal | None
    reason: str | None = None


def taker_fee(instrument: Instrument, params: RiskParameters) -> Fee:
    """``f_e = f_x``: Futures from its metadata; Spot only when two official sources agree and
    both coefficients are exactly 1 (F4E1-02)."""
    metadata = instrument.metadata
    if isinstance(metadata, FuturesMetadata):
        if metadata.taker_fee_rate is None:
            return Fee(None, "comision_no_verificada: takerFeeRate ausente")
        return Fee(metadata.taker_fee_rate)
    if not (isinstance(metadata, SpotMetadata)):
        raise RuntimeError("broken invariant: isinstance(metadata, SpotMetadata)")
    table = params.spot_fee_table
    fee_class = FEE_CLASSES.get(metadata.fee_category or "")
    if fee_class is None:
        return Fee(None, f"comision_no_verificada: clase {metadata.fee_category!r}")
    if metadata.taker_fee_coefficient is None:
        return Fee(None, "comision_no_verificada: takerFeeCoefficient ausente")
    if metadata.taker_fee_coefficient != 1:
        return Fee(None, "comision_no_verificada: takerFeeCoefficient distinto de 1")
    pair = table.pairs.get(instrument.symbol)
    if pair is None:
        return Fee(None, "comision_no_verificada: el par no está en la tabla")
    if pair.taker_coefficient != 1:
        return Fee(None, "comision_no_verificada: takerCoefficient distinto de 1")
    class_rate = table.class_rates.get(fee_class)  # type: ignore[call-overload]
    if class_rate is None or pair.taker_fee_rate != class_rate:
        return Fee(None, "comision_no_verificada: la tasa del par no es la de su clase")
    return Fee(pair.taker_fee_rate)


@exact
def exit_cost(quantity: Decimal, price: Decimal, fee: Decimal, s_x_est: Decimal) -> Decimal:
    """``C^salida(X, P) = X·P·(f_x + s_x^est)``, exact (a derived magnitude, §6.9.4)."""
    return quantity * price * (fee + s_x_est)

"""The risk snapshot: the first part of the contract with F5 (spec 02 §6.9.2).

F5 builds it from the ledger and the market data in one coherent read. The risk library takes it
as it comes, checks its form and reads nothing else. A snapshot that breaks its form raises
``SnapshotError`` with the field and the rule; F4-E3 treats that as a failure that blocks entries.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError, model_validator

Market = Literal["SPOT", "FUTURES"]


class SnapshotError(ValueError):
    """The snapshot does not have the form of §6.9.2."""


def _finite(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("must be finite")
    return value


def _scale18(value: Decimal) -> Decimal:
    _finite(value)
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -18:
        raise ValueError("at most 18 decimals")
    return value


def _positive(value: Decimal) -> Decimal:
    _scale18(value)
    if value <= 0:
        raise ValueError("must be > 0")
    return value


def _non_negative(value: Decimal) -> Decimal:
    _scale18(value)
    if value < 0:
        raise ValueError("must be >= 0")
    return value


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() != timedelta(0):
        raise ValueError("must be UTC")
    return moment


Amount = Annotated[Decimal, AfterValidator(_scale18)]
Positive = Annotated[Decimal, AfterValidator(_positive)]
NonNegative = Annotated[Decimal, AfterValidator(_non_negative)]
Exact = Annotated[Decimal, AfterValidator(_finite)]
Instant = Annotated[datetime, AfterValidator(_utc)]
Direction = Literal[1, -1]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


class Quote(_Frozen):
    price: Positive
    observed_at: Instant


class Quotes(_Frozen):
    bid: Quote | None = None
    ask: Quote | None = None
    last: Quote | None = None
    mark: Quote | None = None


class BookLevel(_Frozen):
    price: Positive
    size: Positive


class Book(_Frozen):
    """A book is valid or not (§3.3); bids descend and asks ascend. Sizes are in base units
    (contracts times the multiplier in Futures)."""

    valid: bool
    bids: tuple[BookLevel, ...] = ()
    asks: tuple[BookLevel, ...] = ()

    @model_validator(mode="after")
    def _ordered(self) -> Book:
        # each level against the one before it
        if any(
            nxt.price >= prev.price for nxt, prev in zip(self.bids[1:], self.bids, strict=False)
        ):
            raise ValueError("bids must strictly descend")
        if any(
            nxt.price <= prev.price for nxt, prev in zip(self.asks[1:], self.asks, strict=False)
        ):
            raise ValueError("asks must strictly ascend")
        return self


class RiskTier(_Frozen):
    level: int
    min_risk_limit: NonNegative
    max_risk_limit: Positive
    maintain_margin: Positive


class RiskTierTable(_Frozen):
    """A version of the risk-limit table, with its identifier (the model convention of §6.8)."""

    table_id: str
    tiers: tuple[RiskTier, ...]

    @model_validator(mode="after")
    def _contiguous(self) -> RiskTierTable:
        if not self.tiers:
            raise ValueError("a tier table needs tiers")
        for index, tier in enumerate(self.tiers):
            if tier.level != index + 1 or tier.max_risk_limit <= tier.min_risk_limit:
                raise ValueError("tiers must be levels 1..n with increasing limits")
            if index and tier.min_risk_limit != self.tiers[index - 1].max_risk_limit:
                raise ValueError("tiers must be contiguous")
        if self.tiers[0].min_risk_limit != 0:
            raise ValueError("the first tier starts at 0")
        return self


class SpotMetadata(_Frozen):
    market: Literal["SPOT"]
    version: str
    base_order_step: Positive
    min_base_order_size: Positive
    min_funds: Positive
    max_base_order_size: Positive
    tick_size: Positive
    fee_category: str | None
    taker_fee_coefficient: Amount | None


class FuturesMetadata(_Frozen):
    market: Literal["FUTURES"]
    version: str
    lot_size: int
    multiplier: Positive
    max_order_qty: int
    tick_size: Positive
    risk_tiers: RiskTierTable | None
    taker_fee_rate: NonNegative | None
    funding_rate_cap: Amount | None
    funding_rate_floor: Amount | None

    @model_validator(mode="after")
    def _lots(self) -> FuturesMetadata:
        if self.lot_size <= 0 or self.max_order_qty <= 0:
            raise ValueError("lot_size and max_order_qty must be positive")
        return self


class Atr(_Frozen):
    value: float
    observed_at: Instant


class HourlyClose(_Frozen):
    hour: Instant
    close: Positive


class NextRate(_Frozen):
    rate: Amount
    funding_time: Instant
    obtained_at: Instant
    accepted: bool


class Settlement(_Frozen):
    at: Instant
    rate: Amount
    accepted: bool


class CalendarPeriod(_Frozen):
    """From ``first`` (a settlement instant) on, one settlement every ``granularity_seconds``."""

    first: Instant
    granularity_seconds: int


class FundingCalendar(_Frozen):
    """The stored calendar, complete from ``history_from``. Later periods replace earlier ones
    from their ``first`` instant; an announced change is one more period (§6.9.6)."""

    history_from: Instant
    periods: tuple[CalendarPeriod, ...]

    @model_validator(mode="after")
    def _ordered(self) -> FundingCalendar:
        if not self.periods:
            raise ValueError("a calendar needs at least one period")
        if self.periods[0].first > self.history_from:
            raise ValueError("the first period must start at or before history_from")
        for a, b in zip(self.periods, self.periods[1:], strict=False):
            if b.first <= a.first:
                raise ValueError("periods must be in order")
        if any(p.granularity_seconds <= 0 for p in self.periods):
            raise ValueError("granularity must be positive")
        return self


class Funding(_Frozen):
    """Everything here belongs to the contract, never to the account (F4E2-07)."""

    next_rate: NextRate | None
    settlements: tuple[Settlement, ...]
    calendar: FundingCalendar


class Instrument(_Frozen):
    market: Market
    symbol: str
    base_asset: str
    metadata: SpotMetadata | FuturesMetadata
    quotes: Quotes
    book: Book
    atr_1m: Atr | None = None
    hourly_closes: tuple[HourlyClose, ...] = ()
    funding: Funding | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Instrument:
        if self.metadata.market != self.market:
            raise ValueError("metadata of another market")
        if self.market == "SPOT" and self.funding is not None:
            raise ValueError("spot has no funding")
        return self


class Account(_Frozen):
    cash_free: NonNegative
    deficit: NonNegative


class SpotPosition(_Frozen):
    position_id: str
    family: str
    symbol: str
    q: Positive
    spot_cost: Positive
    stop: Positive
    stop_triggered_at: Instant | None
    opened_at: Instant
    close_reserved: NonNegative

    @model_validator(mode="after")
    def _reserved(self) -> SpotPosition:
        if self.close_reserved > self.q:
            raise ValueError("close_reserved cannot exceed q")
        return self


class FuturesPosition(_Frozen):
    position_id: str
    family: str
    symbol: str
    direction: Direction
    contracts: int
    entry_notional: Positive
    opening_value: Positive
    margin: Amount
    stop: Positive
    stop_triggered_at: Instant | None
    opened_at: Instant
    funding_booked_through: Instant
    close_reserved: int
    risk_tiers: RiskTierTable

    @model_validator(mode="after")
    def _counts(self) -> FuturesPosition:
        if self.contracts <= 0 or not 0 <= self.close_reserved <= self.contracts:
            raise ValueError("contracts > 0 and 0 <= close_reserved <= contracts")
        if self.funding_booked_through < self.opened_at:
            raise ValueError("funding_booked_through cannot precede opened_at")
        return self


class Dust(_Frozen):
    asset: str
    symbol: str
    q_dust: Positive
    dust_cost: NonNegative


class Reservation(_Frozen):
    reservation_id: str
    kind: Literal["entrada", "cierre"]
    family: str
    symbol: str
    direction: Direction
    exposure: Positive
    planned_risk: NonNegative
    cash_reserved: NonNegative
    expires_at: Instant

    @model_validator(mode="after")
    def _entry_risk(self) -> Reservation:
        if self.kind == "entrada" and self.planned_risk <= 0:
            raise ValueError("an entry reservation carries planned risk > 0")
        return self


class References(_Frozen):
    """E0 and the peak are exact values: they are never rounded (§6.9.11)."""

    cutoff_at: Instant
    e0: Exact
    peak: Exact
    peak_at: Instant


class Health(_Frozen):
    """What F5 has proved about the ledger (F4-E3 adds the rest of 02 §4.2)."""

    ledger_consistent: bool


class Snapshot(_Frozen):
    at: Instant
    account: Account
    spot_positions: tuple[SpotPosition, ...] = ()
    futures_positions: tuple[FuturesPosition, ...] = ()
    dust: tuple[Dust, ...] = ()
    reservations: tuple[Reservation, ...] = ()
    instruments: tuple[Instrument, ...]
    references: References | None = None
    health: Health

    @model_validator(mode="after")
    def _form(self) -> Snapshot:
        by_symbol = {}
        for instrument in self.instruments:
            if instrument.symbol in by_symbol:
                raise ValueError(f"instrument {instrument.symbol} appears twice")
            by_symbol[instrument.symbol] = instrument
            for name in ("bid", "ask", "last", "mark"):
                quote = getattr(instrument.quotes, name)
                if quote is not None and quote.observed_at > self.at:
                    raise ValueError(f"{instrument.symbol} {name} observed after at")
            if instrument.atr_1m is not None and instrument.atr_1m.observed_at > self.at:
                raise ValueError(f"{instrument.symbol} atr observed after at")

        def market_of(symbol: str, market: Market) -> None:
            instrument = by_symbol.get(symbol)
            if instrument is None:
                raise ValueError(f"{symbol} is not in instruments")
            if instrument.market != market:
                raise ValueError(f"{symbol} is not a {market} instrument")

        held: set[str] = set()
        for position in self.spot_positions:
            market_of(position.symbol, "SPOT")
            if position.symbol in held:
                raise ValueError(f"two open positions in {position.symbol}")
            held.add(position.symbol)
        for position in self.futures_positions:
            market_of(position.symbol, "FUTURES")
            if position.symbol in held:
                raise ValueError(f"two open positions in {position.symbol}")
            held.add(position.symbol)
        for dust in self.dust:
            market_of(dust.symbol, "SPOT")
        for reservation in self.reservations:
            if reservation.symbol not in by_symbol:
                raise ValueError(f"{reservation.symbol} is not in instruments")
            if reservation.kind == "entrada" and reservation.symbol in held:
                raise ValueError(
                    f"entry reservation in {reservation.symbol}, which has a position: entries "
                    "are immediate-or-cancel (F4E2-12)"
                )
        return self

    def instrument(self, symbol: str) -> Instrument:
        for instrument in self.instruments:
            if instrument.symbol == symbol:
                return instrument
        raise KeyError(symbol)


def build_snapshot(**fields: object) -> Snapshot:
    """Build a snapshot, turning any form error into ``SnapshotError``."""
    try:
        return Snapshot(**fields)  # type: ignore[arg-type]
    except ValidationError as error:
        raise SnapshotError(str(error)) from error

"""Builders for risk snapshots and parameters in the tests of F4-E2 (synthetic values only)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from kbot.core.instancia import INSTANCE
from kbot.limits import RiskLimits
from kbot.risk.params import GTauPoint, PairFee, RiskParameters, SideValues, SpotFeeTable
from kbot.risk.snapshot import (
    Account,
    Atr,
    Book,
    BookLevel,
    CalendarPeriod,
    Funding,
    FundingCalendar,
    FuturesMetadata,
    FuturesPosition,
    Health,
    Instrument,
    NextRate,
    Quote,
    Quotes,
    RiskTier,
    RiskTierTable,
    Settlement,
    Snapshot,
    SpotMetadata,
    SpotPosition,
)

D = Decimal
ONE = Decimal("1.00")
AT = datetime(2026, 12, 1, 0, 0, 0, 1, tzinfo=UTC)  # one microsecond after a settlement
EIGHT_HOURS = 8 * 3600

LIMITS = RiskLimits(
    initial_capital_usdt=D("10000"),
    max_risk_per_trade_pct=D("0.5"),
    max_daily_loss_pct=D("2"),
    max_futures_leverage=D("2"),
    max_drawdown_pct=D("10"),
    stop_loss_required=True,
    futures_margin_mode="isolated",
    averaging_down_forbidden=True,
)


def params(**changes: object) -> RiskParameters:
    """The synthetic parameters of §6.9.14 (not D22): s_min 0,0005, κ 2 and k_ATR 0,48."""
    values: dict[str, object] = {
        "version": "prueba",
        "exchange": INSTANCE.name,
        "s_min": D("0.0005"),
        "kappa": D("2"),
        "k_atr": D("0.48"),
        "b_d": {
            "XBTUSDTM": SideValues(long=D("0.001"), short=D("0.001")),
            "ETHUSDTM": SideValues(long=D("0.001"), short=D("0.001")),
        },
        "g_1m": {"XBTUSDTM": D("0.002"), "ETH-USDT": D("0.002"), "ETHUSDTM": D("0.002")},
        "m_safe": D("0.1"),
        "g_tau": (
            GTauPoint(tau_seconds=0, g=D("0.001")),
            GTauPoint(tau_seconds=60, g=D("0.002")),
            GTauPoint(tau_seconds=3600, g=D("0.02")),
        ),
        "g_val": D("0.01"),
        "g_cont": D("0.05"),
        "tau_fresh_seconds": 60,
        "tau_max_seconds": 600,
        "tau_indet_seconds": 3600,
        "w_rho_seconds": 30 * 86400,
        "c_min_pct": D("80"),
        "t_max_seconds": {
            "tendencia": {"v": 86400},
            "breakout": {"v": 86400},
            "reversion_media": {"v": 86400},
        },
        "spot_fee_table": SpotFeeTable(
            source="prueba",
            fetched_at="2026-12-01T00:00:00Z",
            class_rates={"A": D("0.001"), "B": D("0.002"), "C": D("0.003")},
            pairs={"ETH-USDT": PairFee(taker_fee_rate=D("0.001"), taker_coefficient=D("1"))},
        ),
        "reservation_ttl_seconds": 120,
        "tau_exec_seconds": 5,
    }
    values.update(changes)
    # s_min, κ and k_ATR go per instrument since F4-E4 (§6.11.9): a single value given here is
    # the one of every instrument of the set, the keys of g_1m
    for name in ("s_min", "kappa", "k_atr"):
        if isinstance(values[name], D):
            values[name] = dict.fromkeys(values["g_1m"], values[name])  # type: ignore[call-overload]
    return RiskParameters(**values)  # type: ignore[arg-type]


def quote(price: str, age: float = 1.0, at: datetime = AT) -> Quote:
    return Quote(price=D(price), observed_at=at - timedelta(seconds=age))


def book(bid: str, ask: str, size: str = "5", depth: int = 1, tick: str = "0.1") -> Book:
    step = D(tick)
    bids = tuple(BookLevel(price=D(bid) - i * step, size=D(size)) for i in range(depth))
    asks = tuple(BookLevel(price=D(ask) + i * step, size=D(size)) for i in range(depth))
    return Book(valid=True, bids=bids, asks=asks)


def spot_instrument(
    symbol: str = "ETH-USDT",
    bid: str = "2999.9",
    ask: str = "3000",
    atr: float | None = 1.53125,
    age: float = 1.0,
    fee_category: str | None = "classA",
    coefficient: Decimal | None = ONE,
    instrument_book: Book | None = None,
    step: str = "0.0001",
) -> Instrument:
    return Instrument(
        market="SPOT",
        symbol=symbol,
        base_asset=symbol.split("-")[0],
        metadata=SpotMetadata(
            market="SPOT",
            version="v1",
            base_order_step=D(step),
            min_base_order_size=D(step),
            min_funds=D("0.1"),
            max_base_order_size=D("10000000"),
            tick_size=D("0.1"),
            fee_category=fee_category,
            taker_fee_coefficient=coefficient,
        ),
        quotes=Quotes(bid=quote(bid, age), ask=quote(ask, age), last=quote(bid, age)),
        book=instrument_book if instrument_book is not None else book(bid, ask),
        atr_1m=Atr(value=atr, observed_at=AT - timedelta(seconds=1)) if atr is not None else None,
    )


TIERS = RiskTierTable(
    table_id="xbt-1",
    tiers=(
        RiskTier(
            level=1, min_risk_limit=D("0"), max_risk_limit=D("250000"), maintain_margin=D("0.004")
        ),
        RiskTier(
            level=2,
            min_risk_limit=D("250000"),
            max_risk_limit=D("600000"),
            maintain_margin=D("0.005"),
        ),
    ),
)


def calendar(history_days: int = 40, granularity: int = EIGHT_HOURS) -> FundingCalendar:
    first = datetime(2026, 10, 1, tzinfo=UTC)
    return FundingCalendar(
        history_from=AT - timedelta(days=history_days),
        periods=(CalendarPeriod(first=first, granularity_seconds=granularity),),
    )


def settlements(
    rate: str = "0.0001", days: int = 30, cal: FundingCalendar | None = None
) -> tuple[Settlement, ...]:
    from kbot.risk.funding import instants

    cal = cal or calendar()
    moments = instants(cal, AT - timedelta(days=days), AT)
    return tuple(Settlement(at=m, rate=D(rate), accepted=True) for m in moments)


def funding(
    next_rate: str = "0.0001",
    rate: str = "0.0001",
    cal: FundingCalendar | None = None,
    history: tuple[Settlement, ...] | None = None,
) -> Funding:
    cal = cal or calendar()
    return Funding(
        next_rate=NextRate(
            rate=D(next_rate),
            funding_time=datetime(2026, 12, 1, 8, tzinfo=UTC),
            obtained_at=AT - timedelta(microseconds=0),
            accepted=True,
        ),
        settlements=history if history is not None else settlements(rate, cal=cal),
        calendar=cal,
    )


def futures_instrument(
    symbol: str = "XBTUSDTM",
    bid: str = "59999.9",
    ask: str = "60000",
    mark: str | None = None,
    atr: float | None = 30.78125,
    age: float = 1.0,
    taker: str | None = "0.0006",
    instrument_book: Book | None = None,
    instrument_funding: Funding | None = None,
    tiers: RiskTierTable | None = TIERS,
    cap: str | None = "0.003",
    tick: str = "0.1",
    base_asset: str = "XBT",
) -> Instrument:
    return Instrument(
        market="FUTURES",
        symbol=symbol,
        base_asset=base_asset,
        metadata=FuturesMetadata(
            market="FUTURES",
            version="v1",
            lot_size=1,
            multiplier=D("0.001"),
            max_order_qty=1000000,
            tick_size=D(tick),
            risk_tiers=tiers,
            taker_fee_rate=D(taker) if taker is not None else None,
            funding_rate_cap=D(cap) if cap is not None else None,
            funding_rate_floor=-D(cap) if cap is not None else None,
        ),
        quotes=Quotes(
            bid=quote(bid, age),
            ask=quote(ask, age),
            last=quote(bid, age),
            mark=quote(mark or bid, age),
        ),
        book=instrument_book if instrument_book is not None else book(bid, ask),
        atr_1m=Atr(value=atr, observed_at=AT - timedelta(seconds=1)) if atr is not None else None,
        funding=instrument_funding if instrument_funding is not None else funding(),
    )


def healthy(**changes: object) -> Health:
    """A Health in which nothing blocks: F5 proved everything, one second ago."""
    values: dict[str, object] = {
        "ledger_consistent": True,
        "invariants_ok": True,
        "reconciled": True,
        "account_new": False,
        "run_id": "run-1",
        "evaluation_id": "ev-1",
        "watchdog_heartbeat_at": AT - timedelta(seconds=1),
        "stops_watermark_at": AT - timedelta(seconds=1),
        "cuenta_a_medias": False,
        "limits_fingerprint": LIMITS.fingerprint(),
        "failed_risk_events": (),
    }
    values.update(changes)
    return Health(**values)  # type: ignore[arg-type]


def snapshot(
    instruments: tuple[Instrument, ...],
    cash: str = "10000",
    deficit: str = "0",
    ledger_consistent: bool = True,
    **fields: object,
) -> Snapshot:
    return Snapshot(
        at=AT,
        account=Account(cash_free=D(cash), deficit=D(deficit)),
        instruments=instruments,
        health=healthy(ledger_consistent=ledger_consistent),
        **fields,  # type: ignore[arg-type]
    )


def spot_position(
    q: str = "1", cost: str = "3000", stop: str = "2940", **changes: object
) -> SpotPosition:
    values: dict[str, object] = {
        "position_id": "p-spot",
        "family": "tendencia",
        "symbol": "ETH-USDT",
        "q": D(q),
        "spot_cost": D(cost),
        "stop": D(stop),
        "stop_triggered_at": None,
        "opened_at": AT - timedelta(hours=1),
        "close_reserved": D("0"),
    }
    values.update(changes)
    return SpotPosition(**values)  # type: ignore[arg-type]


def futures_position(
    contracts: int = 10,
    entry: str = "60000",
    margin: str | None = None,
    stop: str = "59000",
    direction: int = 1,
    **changes: object,
) -> FuturesPosition:
    notional = contracts * D("0.001") * D(entry)
    values: dict[str, object] = {
        "position_id": "p-fut",
        "family": "tendencia",
        "strategy_version": "v",
        "symbol": "XBTUSDTM",
        "direction": direction,
        "contracts": contracts,
        "entry_notional": notional,
        "opening_value": notional,
        "margin": D(margin) if margin is not None else notional,
        "stop": D(stop),
        "stop_triggered_at": None,
        "opened_at": AT - timedelta(hours=1),
        "funding_booked_through": AT - timedelta(hours=1),
        "close_reserved": 0,
        "risk_tiers": TIERS,
    }
    values.update(changes)
    return FuturesPosition(**values)  # type: ignore[arg-type]

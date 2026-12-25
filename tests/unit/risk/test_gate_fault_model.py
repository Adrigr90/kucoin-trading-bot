"""The state test of F4-E3 (02 §6.10.8): a world, an oracle written apart, and rules G1 to G18.

The world is one account as F5 keeps it: cash, positions with their stop, margin and tier table,
entry reservations, prices with the instant they were seen, the funding calendar, the clock, the
watchdog, the stop watermark, whether the account is half settled, the limits fingerprint, the
ledger's health, the ``run_id`` and the saved state. Each step changes the world, builds the
snapshot, calls ``evaluar`` or ``decidir``, and then carries out the effects and the approved
intents as F5 would.

The oracle follows E0, the peak and its floor, L_día, DD, the persistent blocks, the expected
blocks and the expected decision with exact fractions. From the approved F4-E2 library it takes
only the valuation, the open risk, ``size_entry`` (the expected quantity) and ``close_quantity``;
everything of F4-E3 it derives on its own, from the world.

After each step every rule says what it finds broken, and the step fails with all the broken rules
at once (``G7, G16: ...``): the mutation tool (``tools/mutantes_riesgo.py``) reads which rule caught
each mutant. The traces at the end reach each mutant's scenario on purpose.
"""

from __future__ import annotations

import copy
import math
import os
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_FLOOR, Decimal, localcontext
from fractions import Fraction
from typing import Any

from hypothesis import HealthCheck, Phase, event, settings
from hypothesis import strategies as st
from hypothesis.control import currently_in_test_context
from hypothesis.stateful import RuleBasedStateMachine, initialize, precondition, rule

from kbot.core.jcs import canonicalize
from kbot.risk import liquidation
from kbot.risk.closes import close_quantity
from kbot.risk.exposure import TotalRisk, total_risk
from kbot.risk.funding import instants
from kbot.risk.gate import Decision, decidir
from kbot.risk.params import RiskParameters, SideValues
from kbot.risk.quantize import Trace, to_record
from kbot.risk.sizing import size_entry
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
    Reservation,
    RiskTier,
    RiskTierTable,
    Settlement,
    Snapshot,
    SnapshotError,
    SpotMetadata,
    SpotPosition,
    build_snapshot,
)
from kbot.risk.states import Evaluation, InvalidSnapshot, OwnerAction, RiskState, evaluar
from kbot.risk.valuation import Valuation, value_account
from tests.unit.risk.support import LIMITS, TIERS, params

D = Decimal
SPOT, ETHF, XBT = "ETH-USDT", "ETHUSDTM", "XBTUSDTM"
SYMBOLS = (SPOT, ETHF, XBT)
BASE = {SPOT: "ETH", ETHF: "ETH", XBT: "XBT"}
TICK = D("0.1")
STEP = D("0.0001")
MULTIPLIER = D("0.001")
SPOT_FEE = D("0.001")
TAKER = D("0.0006")
CAP = D("0.003")
RATE = D("0.0001")
ATR = {SPOT: 1.53125, ETHF: 1.53125, XBT: 30.78125}
DEPTH = {SPOT: D("5"), ETHF: D("5"), XBT: D("1")}  # base units per level, five levels a side
START = datetime(2026, 12, 1, 0, 0, 30, tzinfo=UTC)
SECOND = timedelta(seconds=1)
MICRO = timedelta(microseconds=1)
DAY = timedelta(days=1)
GRANULARITY = 8 * 3600
CALENDAR_START = datetime(2026, 10, 1, tzinfo=UTC)
TIERS_V2 = RiskTierTable(
    table_id="tramos-2",
    tiers=(
        RiskTier(
            level=1, min_risk_limit=D("0"), max_risk_limit=D("250000"), maintain_margin=D("0.01")
        ),
        RiskTier(
            level=2,
            min_risk_limit=D("250000"),
            max_risk_limit=D("600000"),
            maintain_margin=D("0.02"),
        ),
    ),
)
PARAMS = {
    "base": params(),
    "otra_version": params(version="prueba-2"),
    # b_d of ETHUSDTM is missing: no entry there, and its open positions cannot be checked
    "sin_b_d": params(b_d={XBT: SideValues(long=D("0.001"), short=D("0.001"))}),
}
TAU_FRESH = timedelta(seconds=PARAMS["base"].tau_fresh_seconds)
TAU_MAX = timedelta(seconds=PARAMS["base"].tau_max_seconds)
TAU_EXEC = timedelta(seconds=PARAMS["base"].tau_exec_seconds)
WATCHDOG = timedelta(seconds=60)  # 02 §4.2, written here apart from the module's constant
DAILY = Fraction(LIMITS.max_daily_loss_pct) / 100
DD_LIMIT = Fraction(LIMITS.max_drawdown_pct) / 100
CAPITAL = LIMITS.initial_capital_usdt

# the precedence the gate declares when several blocks are active (§6.10.3 and §6.10.4)
ACCOUNT_PRECEDENCE = (
    "foto_invalida",
    "estado_no_fiable",
    "arranque",
    "no_reconciliado",
    "parada_general",
    "halt_dd",
    "limite_diario",
    "equity_invalida",
    "equity_no_determinable",
    "estimacion_incompleta",
    "sin_watchdog",
    "cuenta_a_medias",
    "stops_sin_supervisar",
    "limites_alterados",
    "e0_pendiente",
)
INSTRUMENT_PRECEDENCE = (
    "datos_antiguos",
    "stop_atravesado_pendiente",
    "evento_de_riesgo_fallido",
    "calendario_cambiado",
    "profundidad_insuficiente",
    "comision_no_verificada",
    "ocupado",
)
# flaws that break the intent's own form (pydantic), and those the gate finds against the snapshot
FORM_FLAWS = (
    "sin_stop",
    "nan",
    "cantidad_negativa",
    "campo_extra",
    "sin_version",
    "sin_senal",
)
SNAPSHOT_FLAWS = (
    "posicion_inexistente",
    "futura",
    "spot_corto",
    "simbolo_inexistente",
    "stop_cero",
)
ZERO = D("0")


# -- exact arithmetic of the oracle -------------------------------------------------------------
def fr(value: Decimal) -> Fraction:
    return Fraction(value)


def up18(value: Fraction) -> Fraction:
    return Fraction(math.ceil(value * 10**18), 10**18)


def down18(value: Fraction) -> Fraction:
    return Fraction(math.floor(value * 10**18), 10**18)


def on_tick(value: Decimal, direction: int) -> Fraction:
    """The final stop: on the tick, down for a long and up for a short (§6.10.4)."""
    steps = fr(value) / fr(TICK)
    return (math.floor(steps) if direction == 1 else math.ceil(steps)) * fr(TICK)


def dec(value: Fraction) -> Decimal:
    with localcontext() as context:
        context.prec = 200
        out = Decimal(value.numerator) / Decimal(value.denominator)
    if Fraction(out) != value:
        raise AssertionError(f"{value} is not a finite decimal")
    return out


def ledger(value: Fraction, up: bool) -> Decimal:
    """An amount of the world's own ledger, on 8 decimals."""
    scaled = value * 10**8
    return D(math.ceil(scaled) if up else math.floor(scaled)).scaleb(-8)


def midnight(moment: datetime) -> datetime:
    return datetime.combine(moment.date(), time(0), tzinfo=UTC)


# -- the oracle's own reference state ------------------------------------------------------------
@dataclass
class Expected:
    cutoff: datetime
    e0: Decimal | None = None
    e0_at: datetime | None = None
    e0_degraded: bool = False
    peak: Decimal | None = None
    peak_at: datetime | None = None
    floor: Decimal | None = None
    daily_until: datetime | None = None
    halt_since: datetime | None = None
    stop_since: datetime | None = None
    request: str | None = None
    unreliable: bool = False
    run_id: str | None = None
    failing: tuple[str, ...] = ()

    @classmethod
    def new(cls, at: datetime) -> Expected:
        return cls(midnight(at), peak=CAPITAL, peak_at=at, floor=CAPITAL)

    @classmethod
    def lost(cls, at: datetime) -> Expected:
        return cls(midnight(at), request="estado_perdido", unreliable=True)

    @classmethod
    def of(cls, state: RiskState) -> Expected:
        if state.cutoff_at is None:
            raise AssertionError("a restored state carries its cutoff")
        return cls(
            state.cutoff_at,
            state.e0_exact,
            state.e0_at,
            state.e0_degraded,
            state.peak_exact,
            state.peak_at,
            state.peak_floor_exact,
            state.daily_limit_until,
            state.halt_dd_since,
            state.general_stop_since,
            state.pending_owner_request,
            state.unreliable,
            state.run_id,
        )

    def restored(self) -> RiskState:
        """The state F5 rebuilds from its audit (C01), as the owner approves it."""
        return RiskState(
            cutoff_at=self.cutoff,
            e0_exact=self.e0,
            e0_at=self.e0_at,
            e0_degraded=self.e0_degraded,
            peak_exact=self.peak,
            peak_at=self.peak_at,
            peak_floor_exact=self.floor,
            daily_limit_until=self.daily_until,
            halt_dd_since=self.halt_since,
            general_stop_since=self.stop_since,
            pending_owner_request=self.request,
            unreliable=False,
            run_id=self.run_id,
            active_blocks=(),
            strategy_mode="normal",
            liquidation_failing=(),
            version=0,
        )

    def cut(self, at: datetime) -> None:
        if at >= self.cutoff + DAY:
            self.cutoff = midnight(at)
            self.daily_until = None
            self.e0, self.e0_at, self.e0_degraded = None, None, False

    def persistent(self) -> set[str]:
        blocks = set()
        if self.unreliable:
            blocks.add("estado_no_fiable")
        if self.daily_until is not None:
            blocks.add("limite_diario")
        if self.halt_since is not None:
            blocks.add("halt_dd")
        if self.stop_since is not None:
            blocks.add("parada_general")
        return blocks

    def mode(self) -> str:
        if self.stop_since is not None or self.unreliable:
            return "detenidas"
        if self.halt_since is not None:
            return "suspendidas"
        if self.daily_until is not None:
            return "sombra"
        return "normal"


@dataclass
class Outlook:
    """What the oracle expects from one evaluation."""

    state: Expected
    account: set[str]
    instrument: dict[str, tuple[str, ...]]
    actions: list[tuple[str, str, bool, str]]
    started: set[str]
    valuation: Valuation | None = None
    risk: TotalRisk | None = None
    cap_b2: Fraction | None = None
    fresh: bool = True
    holds: dict[str, bool] = field(default_factory=dict)
    previous_failing: tuple[str, ...] = ()
    measures: dict[str, Fraction | None] = field(default_factory=dict)
    fresh_start: bool = False
    held: Expected | None = None  # with G18, the state after the cutoff and the actions


@dataclass(frozen=True)
class Plan:
    """An intent as the world sends it, with what the oracle needs to judge it."""

    kind: str
    payload: dict[str, Any]
    flaw: str | None = None
    symbol: str | None = None
    direction: int | None = None
    stop: Decimal | None = None
    position_id: str | None = None
    new_stop: Decimal | None = None
    quantity: Decimal | None = None


@dataclass
class Pending:
    reservation: Reservation
    stop: Decimal


# -- the world: one account as F5 keeps it --------------------------------------------------------
@dataclass
class World:
    now: datetime = START
    price: dict[str, Decimal] = field(
        default_factory=lambda: {SPOT: D("3000.0"), ETHF: D("3000.0"), XBT: D("60000.0")}
    )
    seen: dict[str, datetime] = field(default_factory=lambda: dict.fromkeys(SYMBOLS, START))
    cash: Decimal = CAPITAL
    deficit: Decimal = ZERO
    spot: dict[str, SpotPosition] = field(default_factory=dict)
    futures: dict[str, FuturesPosition] = field(default_factory=dict)
    pending: dict[str, Pending] = field(default_factory=dict)
    heartbeat: datetime | None = START - SECOND
    watchdog_alive: bool = True
    watermark: datetime | None = START - SECOND
    watermark_alive: bool = True
    half: bool = False  # F5 has some lives settled further than others (§7.7.1)
    fingerprint_ok: bool = True
    ledger_ok: bool = True
    invariants_ok: bool = True
    reconciled: bool = True
    run: int = 1
    account_new: bool = True
    saved: RiskState | str = "cuenta_nueva"
    failed: set[str] = field(default_factory=set)
    stale: set[str] = field(default_factory=set)
    calendar_moved: set[str] = field(default_factory=set)
    no_book: set[str] = field(default_factory=set)
    meta: dict[str, str] = field(default_factory=lambda: dict.fromkeys(SYMBOLS, "normal"))
    params_key: str = "base"
    serial: int = 0
    evaluations: int = 0  # the evaluation ids of F5's audit
    corrupt: bool = False  # the saved state carries a reference ahead of the snapshot
    _funding: dict[tuple[str, datetime, bool], Funding] = field(default_factory=dict)

    @property
    def params(self) -> RiskParameters:
        return PARAMS[self.params_key]

    def next_id(self, prefix: str) -> str:
        self.serial += 1
        return f"{prefix}{self.serial}"

    def positions(self) -> list[SpotPosition | FuturesPosition]:
        return [*self.spot.values(), *self.futures.values()]

    def position(self, symbol: str) -> SpotPosition | FuturesPosition | None:
        return self.spot.get(symbol) or self.futures.get(symbol)

    def by_id(self, position_id: str) -> SpotPosition | FuturesPosition | None:
        return next((p for p in self.positions() if p.position_id == position_id), None)

    def fresh(self, symbol: str) -> bool:
        return self.now - self.seen[symbol] <= TAU_FRESH

    def positions_fresh(self) -> bool:
        return all(self.fresh(p.symbol) for p in self.positions())

    # the snapshot F5 builds
    def funding(self, symbol: str) -> Funding:
        key = (symbol, self.now, symbol in self.calendar_moved)
        if any(k[1] != self.now for k in self._funding):
            self._funding = {}
        if key not in self._funding:
            calendar = FundingCalendar(
                history_from=self.now - timedelta(days=40),
                periods=(CalendarPeriod(first=CALENDAR_START, granularity_seconds=GRANULARITY),),
            )
            past = instants(calendar, self.now - timedelta(days=31), self.now + MICRO)
            following = instants(
                calendar, self.now + MICRO, self.now + timedelta(seconds=2 * GRANULARITY)
            )[0]
            if symbol in self.calendar_moved:
                following += timedelta(hours=1)  # off the sequence, without notice
            self._funding[key] = Funding(
                next_rate=NextRate(
                    rate=RATE, funding_time=following, obtained_at=self.now, accepted=True
                ),
                settlements=tuple(Settlement(at=m, rate=RATE, accepted=True) for m in past),
                calendar=calendar,
            )
        return self._funding[key]

    def instrument(self, symbol: str) -> Instrument:
        bid = self.price[symbol]
        ask = bid + TICK
        seen = self.seen[symbol]
        book = (
            Book(valid=False)
            if symbol in self.no_book
            else Book(
                valid=True,
                bids=tuple(BookLevel(price=bid - i * TICK, size=DEPTH[symbol]) for i in range(5)),
                asks=tuple(BookLevel(price=ask + i * TICK, size=DEPTH[symbol]) for i in range(5)),
            )
        )
        atr = Atr(value=ATR[symbol], observed_at=self.now - SECOND)
        meta = self.meta[symbol]
        if symbol == SPOT:
            return Instrument(
                market="SPOT",
                symbol=symbol,
                base_asset=BASE[symbol],
                metadata=SpotMetadata(
                    market="SPOT",
                    version=f"spot-{meta}",
                    base_order_step=STEP,
                    min_base_order_size=STEP,
                    min_funds=D("0.1"),
                    max_base_order_size=D("10000000"),
                    tick_size=TICK,
                    fee_category=None if meta == "sin_comision" else "classA",
                    taker_fee_coefficient=D("1"),
                ),
                quotes=Quotes(
                    bid=Quote(price=bid, observed_at=seen),
                    ask=Quote(price=ask, observed_at=seen),
                    last=Quote(price=bid, observed_at=seen),
                ),
                book=book,
                atr_1m=atr,
            )
        return Instrument(
            market="FUTURES",
            symbol=symbol,
            base_asset=BASE[symbol],
            metadata=FuturesMetadata(
                market="FUTURES",
                version=f"{symbol}-{meta}",
                lot_size=1,
                multiplier=MULTIPLIER,
                max_order_qty=1000000,
                tick_size=TICK,
                risk_tiers=TIERS_V2 if meta == "tramos_v2" else TIERS,
                taker_fee_rate=None if meta == "sin_comision" else TAKER,
                funding_rate_cap=None if meta == "sin_tope" else CAP,
                funding_rate_floor=None if meta == "sin_tope" else -CAP,
            ),
            quotes=Quotes(
                bid=Quote(price=bid, observed_at=seen),
                ask=Quote(price=ask, observed_at=seen),
                last=Quote(price=bid, observed_at=seen),
                mark=Quote(price=bid, observed_at=seen),
            ),
            book=book,
            atr_1m=atr,
            funding=self.funding(symbol),
        )

    def snapshot(self) -> Snapshot | InvalidSnapshot:
        self.evaluations += 1
        try:
            return build_snapshot(
                at=self.now,
                account=Account(cash_free=self.cash, deficit=self.deficit),
                spot_positions=tuple(self.spot.values()),
                futures_positions=tuple(self.futures.values()),
                reservations=tuple(p.reservation for p in self.pending.values()),
                instruments=tuple(self.instrument(s) for s in SYMBOLS),
                health=Health(
                    ledger_consistent=self.ledger_ok,
                    invariants_ok=self.invariants_ok,
                    reconciled=self.reconciled,
                    account_new=self.account_new,
                    run_id=f"run-{self.run}",
                    evaluation_id=f"ev-{self.evaluations}",
                    watchdog_heartbeat_at=self.heartbeat,
                    stops_watermark_at=self.watermark,
                    cuenta_a_medias=self.half,
                    limits_fingerprint=LIMITS.fingerprint() if self.fingerprint_ok else "otra",
                    failed_risk_events=tuple(sorted(self.failed)),
                ),
            )
        except SnapshotError as error:
            return InvalidSnapshot(
                self.now, str(error).splitlines()[0], f"run-{self.run}", f"ev-{self.evaluations}"
            )

    def instrument_blocks(self, symbol: str) -> tuple[str, ...]:
        held = self.position(symbol)
        live = any(
            p.reservation.symbol == symbol and p.reservation.expires_at > self.now
            for p in self.pending.values()
        )
        found = {
            "datos_antiguos": not self.fresh(symbol),
            "stop_atravesado_pendiente": held is not None and held.stop_triggered_at is not None,
            "evento_de_riesgo_fallido": symbol in self.failed,
            "calendario_cambiado": symbol in self.calendar_moved,
            "profundidad_insuficiente": symbol in self.no_book,
            "comision_no_verificada": self.meta[symbol] == "sin_comision",
            "ocupado": held is not None or live,
        }
        return tuple(code for code in INSTRUMENT_PRECEDENCE if found[code])

    # what F5 does with the account
    def watch_stops(self) -> None:
        """F5's stop supervision: a stop crossed by the valuation price is triggered."""
        for position in self.positions():
            direction = position.direction if isinstance(position, FuturesPosition) else 1
            crossed = direction * (self.price[position.symbol] - position.stop) <= 0
            if crossed and position.stop_triggered_at is None:
                self.replace(position, stop_triggered_at=self.now)

    def replace(self, position: SpotPosition | FuturesPosition, **changes: object) -> None:
        book = self.spot if isinstance(position, SpotPosition) else self.futures
        book[position.symbol] = position.model_copy(update=changes)

    def remove(self, position: SpotPosition | FuturesPosition) -> None:
        book = self.spot if isinstance(position, SpotPosition) else self.futures
        del book[position.symbol]

    def credit(self, amount: Fraction) -> None:
        cash = fr(self.cash) + amount
        if cash < 0:
            self.deficit += ledger(-cash, up=True)
            cash = Fraction(0)
        self.cash = ledger(cash, up=False)

    def reserve(self, decision: Decision) -> None:
        sizing = decision.sizing_b2
        if sizing is None or sizing.exposure is None or sizing.r_plan is None:
            raise AssertionError("an approved entry carries its sizing")
        entry = sizing.entry_price or D(0)
        rates = (sizing.fee or D(0)) + (sizing.s_e or D(0))
        money = min(self.cash, ledger(fr(sizing.exposure) * fr(entry) * (1 + fr(rates)), True))
        identifier = self.next_id("r")
        self.cash -= money
        self.pending[identifier] = Pending(
            Reservation(
                reservation_id=identifier,
                kind="entrada",
                family="tendencia",
                strategy_version="v",
                symbol=sizing.symbol,
                direction=sizing.direction,  # type: ignore[arg-type]
                exposure=sizing.exposure,
                planned_risk=sizing.r_plan,
                cash_reserved=money,
                expires_at=decision.reservation_expires_at or self.now,
            ),
            sizing.stop or D(1),
        )

    def release(self, identifier: str) -> None:
        pending = self.pending.pop(identifier)
        self.cash += pending.reservation.cash_reserved

    def fill(self, identifier: str, fraction: Fraction) -> None:
        """Immediate-or-cancel: the reservation goes at the first fill, whole or in part."""
        pending = self.pending[identifier]
        reservation = pending.reservation
        self.release(identifier)
        symbol, direction = reservation.symbol, reservation.direction
        if fraction == 0 or self.position(symbol) is not None:
            return
        bid = self.price[symbol]
        if symbol == SPOT:
            q = dec(math.floor(fr(reservation.exposure) * fraction / fr(STEP)) * fr(STEP))
            cost = (q * (bid + TICK) * (1 + SPOT_FEE)).normalize()
            if q < STEP or cost > self.cash:
                return
            self.cash -= cost
            self.spot[symbol] = SpotPosition(
                position_id=self.next_id("p"),
                family="tendencia",
                symbol=symbol,
                q=q,
                spot_cost=cost,
                stop=pending.stop,
                stop_triggered_at=None,
                opened_at=self.now,
                close_reserved=D(0),
            )
        else:
            contracts = math.floor(fr(reservation.exposure) / fr(MULTIPLIER) * fraction)
            price = bid + TICK if direction == 1 else bid
            notional = contracts * MULTIPLIER * price
            fee = notional * TAKER
            if contracts < 1 or notional + fee > self.cash:
                return
            self.cash -= notional + fee
            self.futures[symbol] = FuturesPosition(
                position_id=self.next_id("p"),
                family="tendencia",
                strategy_version="v",
                symbol=symbol,
                direction=direction,
                contracts=contracts,
                entry_notional=notional,
                opening_value=notional,
                margin=notional,
                stop=pending.stop,
                stop_triggered_at=None,
                opened_at=self.now,
                funding_booked_through=self.now,
                close_reserved=0,
                risk_tiers=TIERS_V2 if self.meta[symbol] == "tramos_v2" else TIERS,
            )
        self.watch_stops()

    def close(self, position: SpotPosition | FuturesPosition, quantity: Decimal) -> None:
        """A reduce-only close at the market, as F5 carries it out."""
        bid = self.price[position.symbol]
        if isinstance(position, SpotPosition):
            part = min(fr(quantity), fr(position.q))
            self.credit(part * fr(bid) * (1 - fr(SPOT_FEE)))
            left = fr(position.q) - part
            if left == 0:
                self.remove(position)
            else:
                cost = ledger(fr(position.spot_cost) * left / fr(position.q), up=True)
                self.replace(position, q=dec(left), spot_cost=cost)
            return
        contracts = min(int(quantity), position.contracts)
        share = Fraction(contracts, position.contracts)
        price = bid if position.direction == 1 else bid + TICK
        exit_value = contracts * fr(MULTIPLIER) * fr(price)
        pnl = position.direction * (exit_value - fr(position.entry_notional) * share)
        self.credit(fr(position.margin) * share + pnl - exit_value * fr(TAKER))
        left = position.contracts - contracts
        if left == 0:
            self.remove(position)
        else:
            keep = Fraction(left, position.contracts)
            self.replace(
                position,
                contracts=left,
                entry_notional=ledger(fr(position.entry_notional) * keep, up=True),
                opening_value=ledger(fr(position.opening_value) * keep, up=True),
                margin=ledger(fr(position.margin) * keep, up=False),
            )

    def book_funding(self) -> None:
        """F5 books the settlements since each position's mark: margin and result by -φ_k."""
        for position in list(self.futures.values()):
            calendar = self.funding(position.symbol).calendar
            moments = instants(calendar, position.funding_booked_through + MICRO, self.now + MICRO)
            if not moments:
                continue
            flow = len(moments) * position.direction * fr(RATE) * position.contracts
            flow *= fr(MULTIPLIER) * fr(self.price[position.symbol])
            self.replace(
                position,
                margin=dec(fr(position.margin) - flow),
                funding_booked_through=moments[-1],
            )

    def advance(self, delta: timedelta) -> None:
        self.now += delta
        for symbol in SYMBOLS:
            if symbol not in self.stale:
                self.seen[symbol] = self.now
        if self.watchdog_alive:
            self.heartbeat = self.now - SECOND
        if self.watermark_alive:
            self.watermark = self.now - SECOND


MEASURE_RULES = {
    "drawdown": "G7",
    "pnl": "G6",
    "loss": "G6",
    "excess": "G6",
    "r_total": "G2",
    "b1": "G2",
    "b2": "G2",
}


def expected_holds(
    photo: Snapshot, valuation: Valuation, risk: TotalRisk | None, params: RiskParameters
) -> dict[str, bool]:
    """Whether the condition of §6.3 holds for each open Futures position (§6.10.7), with all
    its inputs complete: its own tier table, M_act, F^proy and s_x^est of the approved F4-E2
    risk, and the parameters in force. A missing or lower-bound input fails it (F4E3-18)."""
    prices = {v.position_id: v.price.value for v in valuation.positions}
    open_risks = {r.position_id: r for r in risk.positions} if risk is not None else {}
    out = {}
    for position in photo.futures_positions:
        metadata = photo.instrument(position.symbol).metadata
        if not isinstance(metadata, FuturesMetadata):
            raise AssertionError("a Futures position on a Futures contract")
        quantity = position.contracts * metadata.multiplier
        price = prices.get(position.position_id)
        open_risk = open_risks.get(position.position_id)
        sides = params.b_d.get(position.symbol)
        check = liquidation.check(
            direction=position.direction,
            entry_notional=position.entry_notional,
            quantity=quantity,
            margin=position.margin,
            projected_funding=open_risk.funding.value_exact if open_risk else D(0),
            stop=position.stop,
            tier_value=max(position.opening_value, quantity * price)
            if price
            else position.opening_value,
            tiers=position.risk_tiers,
            taker_fee_rate=metadata.taker_fee_rate,
            b_d=sides.for_direction(position.direction) if sides is not None else None,
            g=params.g_1m.get(position.symbol),
            s_x_est=open_risk.s_x_est if open_risk else None,
            m_safe=params.m_safe,
            tick=metadata.tick_size,
            trace=Trace(),
        )
        complete = open_risk is not None and open_risk.funding.quality == "completa"
        slip = open_risk.exit_slippage if open_risk is not None else None
        complete = complete and (slip is None or slip.quality == "completa")
        out[position.position_id] = check.holds is True and complete
    return out


def _rule_number(rule: str) -> int:
    return int(rule[1:])


def _events(
    evaluation: Evaluation, decision: Decision | None, plan: Plan | None, outlook: Outlook
) -> None:
    """What the search reached, for ``--hypothesis-show-statistics``."""
    if not currently_in_test_context():  # a trace drives the machine by hand
        return
    if decision is not None and plan is not None:
        reason = decision.reason.split(":")[0]
        event(f"decisión {plan.kind}: {decision.result} ({reason})")
    for code in outlook.started:
        event(f"empieza {code}")
    for effect in evaluation.effects:
        if effect.kind != "alerta":
            event(f"efecto {effect.kind}")
    for action in evaluation.actions:
        event(f"acción {action.kind}: {action.reason.split(':')[0]}")
    if evaluation.state.e0_degraded:
        event("E0 degradado")


# -- the machine -----------------------------------------------------------------------------------
MOVES = tuple(D(m) for m in ("-0.15", "-0.06", "-0.02", "-0.005", "0.005", "0.02", "0.06", "0.15"))
PRICE_GROUPS = {
    SPOT: (SPOT,),
    ETHF: (ETHF,),
    XBT: (XBT,),
    "ETH": (SPOT, ETHF),
    "mercado": SYMBOLS,
}
WAITS = (1, 29, 59, 61, 300, 601, 3601, 8 * 3600, 86400, 2 * 86400 + 7)
CUTOFF_OFFSETS = (0, 30, 60, 61, 599, 600, 601, 3600)
DISTANCES = (D("0.003"), D("0.003"), D("0.01"), D("0.03"), D("0.08"), D("-0.01"))
KINDS = ("entrada", "entrada", "entrada", "acercar_stop", "alejar_stop", "cierre", "ampliacion")
KINDS += ("repetir",)
FLAWS = (None,) * 12 + FORM_FLAWS + SNAPSHOT_FLAWS
ACTIONS = ("reiniciar_pico", "reanudar_tras_dd", "reanudar_parada", "restablecer_estado")
# the positions an example may start with, opened through the gate like any other, and the
# moves after them; the last one leaves Cap_B2 below R_max for a Spot long (B2 reduces)
OPENINGS = (
    ((), ()),
    (((XBT, 1, D("0.003")),), ()),
    (((XBT, 1, D("0.03")), (ETHF, -1, D("0.03"))), ()),
    (((SPOT, 1, D("0.03")),), ()),
    (((ETHF, 1, D("0.01")),), ()),
    (((SPOT, 1, D("0.03")), (XBT, -1, D("0.01"))), ()),
    (((XBT, 1, D("0.03")), (ETHF, -1, D("0.03"))), (("ETH", D("0.06")), ("ETH", D("0.005")))),
)
ADJUSTMENTS = ("acercar_stop", "alejar_stop", "cierre", "ampliacion")
FAULTS = (
    *(f"watchdog:{k}" for k in ("pierde", "59.999999", "60", "60.000001", "futuro", "vuelve")),
    *(f"marca:{k}" for k in ("pierde", "4.999999", "5", "5.000001", "futuro", "vuelve")),
    "cuenta:a_medias",
    "cuenta:completa",
    "ledger:inconsistente",
    "ledger:deficit",
    "ledger:invariantes",
    "ledger:repara",
    "ledger:repara",
    "huella:otra",
    "huella:vuelve",
    "conciliacion:no",
    "conciliacion:si",
)
MARKET = (
    "feed:para",
    "feed:vuelve",
    "libro:sin",
    "libro:vuelve",
    "calendario:mueve",
    "calendario:vuelve",
    *(f"meta:{v}" for v in ("normal", "tramos_v2", "sin_comision", "sin_tope")),
    *(f"params:{k}" for k in PARAMS),
    "evento:falla",
    "evento:vuelve",
)


class GateStates(RuleBasedStateMachine):
    """One account under random events; G1 to G18 after every evaluation and decision."""

    def __init__(self) -> None:
        super().__init__()
        self.world = World()
        self.expected: Expected | None = None
        self.audit: Expected | None = None  # the last reliable state, as F5's audit keeps it
        self.last_plan: Plan | None = None
        self.applied: set[str] = set()  # every identity F5 has applied (F4E3-20)

    # ---- one step: the snapshot, the library, the oracle, the rules and F5 --------------------
    def step(self, actions: tuple[OwnerAction, ...] = (), plan: Plan | None = None) -> None:
        world = self.world
        photo = world.snapshot()
        estado = world.saved
        before = estado.liquidation_failing if isinstance(estado, RiskState) else ()
        params = world.params
        decision: Decision | None = None
        if plan is None:
            evaluation = evaluar(photo, estado, actions, params, LIMITS)
            twice: object = evaluar(photo, estado, actions, params, LIMITS)
            record, again = to_record(evaluation), to_record(twice)
        else:
            result = decidir(photo, estado, actions, plan.payload, params, LIMITS)
            evaluation, decision = result.evaluation, result.decision
            twice = decidir(photo, estado, actions, plan.payload, params, LIMITS)
            record, again = to_record(result), to_record(twice)
        same = canonicalize(record) == canonicalize(again)
        if isinstance(photo, Snapshot) and plan is None:
            # the same values written with another scale are the same snapshot (F4E3-20)
            cash = photo.account.cash_free.quantize(D("1E-12"))
            rescaled = photo.model_copy(
                update={"account": photo.account.model_copy(update={"cash_free": cash})}
            )
            other = to_record(evaluar(rescaled, estado, actions, params, LIMITS))
            same = same and canonicalize(record) == canonicalize(other)
        outlook = self.oracle(photo, estado, actions, params)
        broken = self.judge(photo, evaluation, decision, outlook, plan, same, before, params)
        if plan is not None and decision is not None:
            self.check_decision(photo, plan, decision, outlook, params, broken)
        # a transition happens once: its identity is never applied again, also across a lost
        # state. The cancellation and the request of an episode, and an expiry, keep theirs.
        transitions = {
            e.identity
            for e in evaluation.effects
            if e.kind in ("alerta", "modo_estrategias", "alerta_liquidacion")
            or e.identity.startswith("peticion:estado_perdido:")
        }
        repeated = sorted(transitions & self.applied)
        if repeated:
            broken.setdefault("G12", f"identidades ya aplicadas en otra evaluación: {repeated}")
        self.applied |= transitions
        self.carry_out(evaluation, decision, plan, broken)
        _events(evaluation, decision, plan, outlook)
        if broken:
            ordered = sorted(broken, key=_rule_number)
            details = "; ".join(f"{rule}: {broken[rule]}" for rule in ordered)
            raise AssertionError(f"{', '.join(ordered)} | {details}")
        self.expected = outlook.state
        if not outlook.state.unreliable:
            self.audit = copy.copy(outlook.state)

    # ---- the oracle --------------------------------------------------------------------------
    def oracle(
        self,
        photo: Snapshot | InvalidSnapshot,
        estado: RiskState | str,
        actions: tuple[OwnerAction, ...],
        params: RiskParameters,
    ) -> Outlook:
        world = self.world
        at = world.now
        saved = isinstance(estado, RiskState) and not world.corrupt
        if saved:
            if self.expected is None:
                raise AssertionError("a saved state without a previous evaluation")
            s = copy.copy(self.expected)
        elif estado == "cuenta_nueva" and isinstance(photo, Snapshot) and world.account_new:
            s = Expected.new(at)
        else:
            s = Expected.lost(at)
        previous_failing = s.failing
        s.cut(at)
        ordered = sorted(actions, key=lambda a: a.audit_id)
        if isinstance(photo, InvalidSnapshot):
            return Outlook(
                s,
                s.persistent() | {"foto_invalida"},
                {},
                [(a.audit_id, a.kind, False, "foto_invalida") for a in ordered],
                set(),
                previous_failing=previous_failing,
                measures=dict.fromkeys(MEASURE_RULES),
                fresh_start=not saved,
            )
        valuation = value_account(photo, params, LIMITS, Trace())
        determinable = valuation.state == "determinable"
        risk = total_risk(photo, valuation, params, Trace()) if determinable else None
        fresh = world.positions_fresh()
        unwatched = self.unwatched()
        holding = world.half or unwatched  # G18: nothing of the valuation moves the state
        results = [self.apply(action, s, valuation, fresh) for action in ordered]
        s.failing = previous_failing  # a restored state does not bring the last checks
        s.cut(at)
        held = copy.copy(s) if holding else None
        marks = (s.daily_until, s.halt_since, s.stop_since)
        market, prudent = valuation.e_market_exact, valuation.e_prudent_exact
        if s.peak is not None and not s.unreliable and not holding:
            peak = max(s.peak, s.floor) if s.floor is not None else s.peak
            if determinable and fresh and market is not None:
                peak = max(peak, market)
            if peak != s.peak:
                s.peak, s.peak_at = peak, at
        window = s.cutoff <= at <= s.cutoff + TAU_MAX
        first = s.e0 is None and not s.unreliable and not holding and window
        if first and determinable and market is not None:
            s.e0, s.e0_at, s.e0_degraded = market, at, at > s.cutoff + TAU_FRESH
        cap_b2 = None
        measures: dict[str, Fraction | None] = dict.fromkeys(MEASURE_RULES)
        measures["r_total"] = (
            fr(risk.total) if risk is not None and risk.total is not None else None
        )
        if determinable and prudent is not None and s.e0 is not None:
            exact_loss = max(Fraction(0), fr(s.e0) - fr(prudent))
            loss = up18(exact_loss)
            measures["pnl"] = down18(fr(prudent) - fr(s.e0))
            measures["loss"] = loss
            measures["excess"] = up18(max(Fraction(0), exact_loss - fr(s.e0) * DAILY))
            if loss >= fr(s.e0) * DAILY and s.daily_until is None and not holding:
                s.daily_until = s.cutoff + DAY
            if risk is not None and risk.total_exact is not None:
                pnl = fr(prudent) - fr(s.e0)
                cap_b2 = down18(fr(s.e0) * DAILY + pnl - fr(risk.total_exact))
                measures["b1"] = down18(fr(s.e0) * DAILY - exact_loss - fr(risk.total_exact))
                measures["b2"] = cap_b2
        if determinable and prudent is not None and s.peak is not None and not s.unreliable:
            dd = up18((fr(s.peak) - fr(prudent)) / fr(s.peak))
            measures["drawdown"] = dd
            if dd >= DD_LIMIT and s.halt_since is None and not holding:
                s.halt_since, s.request = at, "halt_dd"
        if (not world.invariants_ok or world.deficit > 0) and s.stop_since is None:
            s.stop_since = at
        now = (s.daily_until, s.halt_since, s.stop_since)
        started = {
            code
            for code, mark, current in zip(
                ("limite_diario", "halt_dd", "parada_general"), marks, now, strict=True
            )
            if mark is None and current is not None
        }
        account = s.persistent()
        run_id = f"run-{world.run}"
        if run_id != s.run_id:
            if world.reconciled and fresh:
                s.run_id = run_id
            else:
                account.add("arranque")
        if not world.reconciled:
            account.add("no_reconciliado")
        if not world.ledger_ok:
            account.add("equity_invalida")
        elif valuation.state == "no_determinable":
            account.add("equity_no_determinable")
        if valuation.quality != "completa" or (risk is not None and risk.quality != "completa"):
            account.add("estimacion_incompleta")
        if world.heartbeat is None or at - world.heartbeat >= WATCHDOG:
            account.add("sin_watchdog")
        if world.half:
            account.add("cuenta_a_medias")
        if unwatched:
            account.add("stops_sin_supervisar")
        if not world.fingerprint_ok:
            account.add("limites_alterados")
        if s.e0 is None:
            account.add("e0_pendiente")
        instrument = {symbol: world.instrument_blocks(symbol) for symbol in SYMBOLS}
        holds = expected_holds(photo, valuation, risk, params)
        s.failing = tuple(sorted(p for p, ok in holds.items() if not ok))
        return Outlook(
            s,
            account,
            instrument,
            results,
            started,
            valuation,
            risk,
            cap_b2,
            fresh,
            holds,
            previous_failing,
            measures,
            not saved,
            held,
        )

    def unwatched(self) -> bool:
        mark = self.world.watermark
        return mark is None or self.world.now - mark >= TAU_EXEC

    def apply(
        self, action: OwnerAction, s: Expected, valuation: Valuation, fresh: bool
    ) -> tuple[str, str, bool, str]:
        world = self.world

        def out(applied: bool, reason: str) -> tuple[str, str, bool, str]:
            return (action.audit_id, action.kind, applied, reason)

        if action.kind == "restablecer_estado":
            if not s.unreliable:
                return out(False, "estado_fiable")
            restored = action.restored
            if restored is None or restored.unreliable:
                return out(False, "estado_reconstruido_no_valido")
            if (
                (s.daily_until is not None and restored.daily_limit_until is None)
                or (s.halt_since is not None and restored.halt_dd_since is None)
                or (s.stop_since is not None and restored.general_stop_since is None)
            ):
                return out(False, "estado_reconstruido_no_valido: faltan bloqueos persistentes")
            s.__dict__.update(Expected.of(restored).__dict__)
            return out(True, "aplicada")
        if action.kind == "reiniciar_pico":
            if s.unreliable:
                return out(False, "estado_no_fiable")
            if world.half or self.unwatched():
                return out(False, "cuenta_a_medias" if world.half else "stops_sin_supervisar")
            market = valuation.e_market_exact
            if valuation.state != "determinable" or not fresh or market is None or market <= 0:
                return out(False, "pico_no_valido")
            s.peak = s.floor = market
            s.peak_at = world.now
            return out(True, "aplicada")
        if action.kind == "reanudar_tras_dd":
            if s.halt_since is None:
                return out(False, "sin_halt_dd")
            if world.half or self.unwatched():
                return out(False, "cuenta_a_medias" if world.half else "stops_sin_supervisar")
            prudent = valuation.e_prudent_exact
            if (
                s.unreliable
                or s.peak is None
                or valuation.state != "determinable"
                or prudent is None
            ):
                return out(False, "dd_no_evaluable")
            if up18((fr(s.peak) - fr(prudent)) / fr(s.peak)) >= DD_LIMIT:
                return out(False, "dd_aun_activo")
            s.halt_since = s.request = None
            return out(True, "aplicada")
        if s.stop_since is None:
            return out(False, "sin_parada")
        if not world.invariants_ok or world.deficit > 0:
            return out(False, "causa_no_resuelta")
        s.stop_since = None
        return out(True, "aplicada")

    def expected_decision(
        self,
        photo: Snapshot | InvalidSnapshot,
        plan: Plan,
        outlook: Outlook,
        params: RiskParameters,
    ) -> tuple[str, str, Decimal | None]:
        """§6.10.4 in its order. Reasons that come from pydantic are compared by their prefix."""
        if plan.flaw in FORM_FLAWS:
            return ("rechazada", "intencion_invalida", None)
        if isinstance(photo, InvalidSnapshot):
            reason = "foto_invalida" if plan.kind == "entrada" else "no_evaluable: foto_invalida"
            return ("rechazada", reason, None)
        if plan.flaw == "futura":
            return ("rechazada", "intencion_invalida: created_at posterior a la foto", None)
        if plan.kind == "ampliacion":
            return ("rechazada", "ampliacion_no_admitida", None)
        if plan.kind == "entrada":
            return self.expected_entry(photo, plan, outlook, params)
        position = self.world.by_id(plan.position_id or "")
        if position is None:
            return ("rechazada", "intencion_invalida: position_id no está en la foto", None)
        direction = position.direction if isinstance(position, FuturesPosition) else 1
        if plan.kind == "cierre":
            spot = isinstance(position, SpotPosition)
            quantity = close_quantity(
                plan.quantity or D(0),
                position.q if spot else D(position.contracts),  # type: ignore[union-attr]
                position.close_reserved if spot else D(position.close_reserved),  # type: ignore[arg-type]
                STEP if spot else D(1),
                Trace(),
            )
            if quantity == 0:
                return ("rechazada", "nada_que_cerrar", None)
            return ("aprobada", "cierre_reduce_only", quantity)
        final = on_tick(plan.new_stop or D(0), direction)
        if final <= 0:
            return ("rechazada", "intencion_invalida: stop_cero_tras_tick", None)
        if plan.kind == "alejar_stop" or direction * (final - fr(position.stop)) <= 0:
            return ("rechazada", "alejar_stop_prohibido", None)
        return ("aprobada", "stop_acercado", None)

    def expected_entry(
        self, photo: Snapshot, plan: Plan, outlook: Outlook, params: RiskParameters
    ) -> tuple[str, str, Decimal | None]:
        symbol, direction = plan.symbol or "", plan.direction or 1
        if symbol not in SYMBOLS:
            return ("rechazada", "intencion_invalida: symbol no está en la foto", None)
        if symbol == SPOT and direction != 1:
            return ("rechazada", "intencion_invalida: Spot solo admite largos", None)
        stop = on_tick(plan.stop or D(0), direction)
        if stop <= 0:
            return ("rechazada", "intencion_invalida: stop_cero_tras_tick", None)
        for code in ACCOUNT_PRECEDENCE:
            if code in outlook.account:
                return ("rechazada", code, None)
        codes = outlook.instrument.get(symbol, ())
        if codes:
            return ("rechazada", codes[0], None)
        mode = outlook.state.mode()
        if mode != "normal":
            return ("rechazada", f"modo_{mode}", None)
        valuation = outlook.valuation
        if valuation is None or valuation.r_max is None or outlook.cap_b2 is None:
            return ("rechazada", "e0_pendiente", None)
        if any(value < 0 for value in self.d20(valuation, BASE[symbol], direction)):
            return ("rechazada", "promediar_a_la_baja", None)
        budget = min(valuation.r_max, dec(outlook.cap_b2))
        sizes = [
            size_entry(
                photo,
                valuation,
                symbol=symbol,
                direction=direction,
                stop=dec(stop),
                family="tendencia",
                strategy_version="v",
                params=params,
                limits=LIMITS,
                trace=Trace(),
                budget=limit,
            )
            for limit in (None, budget)
        ]
        q_dm = sizes[0].candidate or D(0)
        q_b2 = sizes[1].candidate or D(0)
        if q_dm == 0:
            return ("rechazada", sizes[0].reason, None)
        if q_b2 == 0:
            return ("rechazada", "sin_capacidad_b2", None)
        if sizes[1].quantity is None:
            return ("rechazada", sizes[1].reason, None)
        if q_b2 < q_dm:
            return ("reducida", "b2_limita", sizes[1].quantity)
        return ("aprobada", "aprobable", sizes[1].quantity)

    def d20(self, valuation: Valuation, base: str, direction: int) -> list[Fraction]:
        """``V_p = U - C^est`` of each open position with the same base and direction (D20)."""
        values = {v.position_id: v for v in valuation.positions}
        out = []
        for position in self.world.positions():
            side = position.direction if isinstance(position, FuturesPosition) else 1
            if side != direction or BASE[position.symbol] != base:
                continue
            value = values[position.position_id]
            if value.price.value is None:
                continue
            price = fr(value.price.value)
            if isinstance(position, SpotPosition):
                unrealized = fr(position.q) * price - fr(position.spot_cost)
            else:
                exposure = position.contracts * fr(MULTIPLIER) * price
                unrealized = side * (exposure - fr(position.entry_notional))
            out.append(unrealized - fr(value.closing_cost_exact))
        return out

    # ---- the rules ---------------------------------------------------------------------------
    def judge(
        self,
        photo: Snapshot | InvalidSnapshot,
        evaluation: Evaluation,
        decision: Decision | None,
        outlook: Outlook,
        plan: Plan | None,
        same: bool,
        before: tuple[str, ...],
        params: RiskParameters,
    ) -> dict[str, str]:
        broken: dict[str, str] = {}

        def fail(rule: str, text: str) -> None:
            broken.setdefault(rule, text)

        at = self.world.now
        state, o = evaluation.state, outlook.state
        identities = {effect.identity for effect in evaluation.effects}
        approved_entry = (
            decision is not None
            and plan is not None
            and plan.kind == "entrada"
            and decision.result in ("aprobada", "reducida")
        )
        if approved_entry and plan is not None and decision is not None:
            symbol = plan.symbol or ""
            # G1: on its own record
            if evaluation.account_blocks or evaluation.blocks_for(symbol):
                fail(
                    "G1",
                    f"entrada aprobada con {evaluation.account_blocks} y "
                    f"{evaluation.blocks_for(symbol)}",
                )
            # G10: against the account blocks the oracle expects
            if outlook.account:
                fail("G10", f"entrada aprobada con {sorted(outlook.account)}")
            self.check_entry(plan, decision, outlook, fail)

        # G6: the daily limit begins with its cancellation, also without an intent
        for code, began in (
            ("limite_diario", at),
            ("halt_dd", o.halt_since),
            ("parada_general", o.stop_since),
        ):
            if code in outlook.started and began is not None:
                identity = f"cancelar_reservas:{code}:{began.isoformat()}"
                if code not in evaluation.account_blocks or identity not in identities:
                    fail("G6", f"{code} empieza sin su bloqueo o sin {identity}")

        # G7: the persistent blocks and their actions
        for name, mine, theirs in (
            ("daily_limit_until", state.daily_limit_until, o.daily_until),
            ("halt_dd_since", state.halt_dd_since, o.halt_since),
            ("general_stop_since", state.general_stop_since, o.stop_since),
            ("pending_owner_request", state.pending_owner_request, o.request),
            ("unreliable", state.unreliable, o.unreliable),
        ):
            if mine != theirs:
                fail("G7", f"{name}: {mine} en lugar de {theirs}")
        if o.unreliable and "estado_no_fiable" not in evaluation.account_blocks:
            fail("G7", "estado perdido sin estado_no_fiable")
        if (
            "halt_dd" in outlook.started
            and o.halt_since is not None
            and f"peticion:halt_dd:{o.halt_since.isoformat()}" not in identities
        ):
            fail("G7", "HALT_DD sin su petición al propietario")
        got = [(a.audit_id, a.kind, a.applied, a.reason) for a in evaluation.actions]
        for mine, theirs in zip(got, outlook.actions, strict=False):
            if mine != theirs:
                rule = "G9" if theirs[1] == "reiniciar_pico" else "G7"
                if theirs[3] in ("cuenta_a_medias", "stops_sin_supervisar"):
                    rule = "G18"
                fail(rule, f"acción {mine}, no {theirs}")
        if len(got) != len(outlook.actions):
            fail("G7", f"{len(got)} resultados de acciones para {len(outlook.actions)}")

        # G8: the cutoff and E0
        if state.cutoff_at != o.cutoff:
            fail("G8", f"corte {state.cutoff_at} en lugar de {o.cutoff}")
        e0_mine = fr(state.e0_exact) if state.e0_exact is not None else None
        e0_theirs = fr(o.e0) if o.e0 is not None else None
        if (e0_mine, state.e0_at, state.e0_degraded) != (e0_theirs, o.e0_at, o.e0_degraded):
            fail("G8", f"E0 {state.e0_exact} en {state.e0_at} en lugar de {o.e0} en {o.e0_at}")
        cutoff = state.cutoff_at
        if (
            state.e0_at is not None
            and cutoff is not None
            and not cutoff <= state.e0_at <= cutoff + TAU_MAX
        ):
            fail("G8", f"E0 de {state.e0_at}, fuera de la ventana de {cutoff}")
        until = state.daily_limit_until
        if until is not None and cutoff is not None and until != cutoff + DAY:
            fail("G8", f"limite_diario hasta {until}")

        # G9: the peak and its floor
        for name, mine, theirs in (
            ("pico", state.peak_exact, o.peak),
            ("suelo", state.peak_floor_exact, o.floor),
        ):
            if (fr(mine) if mine is not None else None) != (
                fr(theirs) if theirs is not None else None
            ):
                fail("G9", f"{name} {mine} en lugar de {theirs}")

        # G18: with the account half settled, or nobody watching its stops, the valuation moves
        # no reference and begins no financial limit; the general stop is not one of them
        if outlook.held is not None:
            still = outlook.held
            for name, mine, theirs in (
                ("pico", state.peak_exact, still.peak),
                ("E0", state.e0_exact, still.e0),
                ("limite_diario", state.daily_limit_until, still.daily_until),
                ("halt_dd", state.halt_dd_since, still.halt_since),
            ):
                if mine != theirs:
                    fail("G18", f"{name}: {mine} en lugar de {theirs}, sin la cuenta al día")

        # G11: the same inputs give the same record
        if not same:
            fail("G11", "dos registros distintos para las mismas entradas")

        # G12: the same snapshot again, with the state that resulted, starts nothing new
        repeat = evaluar(photo, state, (), params, LIMITS)
        new = [
            e.identity
            for e in repeat.effects
            if e.kind != "caducar_reserva" or e.identity not in identities
        ]
        if new or repeat.state != state:
            fail("G12", f"reevaluar da {new} y {'otro' if repeat.state != state else 'el'} estado")

        if isinstance(photo, Snapshot):
            # G13: the condition of §6.3 the oracle derives apart (F4E3-21), and an alert for
            # every change of it
            checks = dict(evaluation.liquidation_checks)
            for position_id, holds in outlook.holds.items():
                check = checks.get(position_id)
                if check is None or (check.holds is True) != holds:
                    found = None if check is None else check.holds
                    fail("G13", f"{position_id}: condición {found} en lugar de {holds}")
                if (not holds) != (position_id in outlook.previous_failing):
                    sense = "cumple" if holds else "incumple"
                    prefix = f"liquidacion:{position_id}:{sense}:"
                    if not any(identity.startswith(prefix) for identity in identities):
                        fail("G13", f"falta {prefix}…")
            if state.liquidation_failing != o.failing:
                fail("G13", f"liquidation_failing {state.liquidation_failing}, no {o.failing}")
            # G14: every expired entry reservation has its effect, and no risk
            for reservation in photo.reservations:
                if reservation.kind == "entrada" and reservation.expires_at <= at:
                    identity = (
                        f"caducar:{reservation.reservation_id}:{reservation.expires_at.isoformat()}"
                    )
                    if identity not in identities:
                        fail("G14", f"falta {identity}")
            if evaluation.risk is not None:
                live = sum(
                    (
                        fr(r.planned_risk)
                        for r in photo.reservations
                        if r.kind == "entrada" and r.expires_at > at
                    ),
                    Fraction(0),
                )
                if fr(evaluation.risk.reservations) != live:
                    fail("G14", f"R_res {evaluation.risk.reservations} en lugar de {live}")

        # G16: exactly the expected blocks, the active ones and the mode
        if set(evaluation.account_blocks) != outlook.account:
            extra = sorted(set(evaluation.account_blocks) - outlook.account)
            missing = sorted(outlook.account - set(evaluation.account_blocks))
            fail("G16", f"bloqueos de cuenta de más {extra} y de menos {missing}")
        for symbol in SYMBOLS:
            expected = outlook.instrument.get(symbol, ())
            if evaluation.blocks_for(symbol) != expected:
                fail("G16", f"{symbol}: {evaluation.blocks_for(symbol)} en lugar de {expected}")
        active = tuple(
            sorted(
                {
                    *outlook.account,
                    *(f"{s}:{c}" for s, codes in outlook.instrument.items() for c in codes),
                }
            )
        )
        if state.active_blocks != active:
            fail("G16", f"active_blocks {state.active_blocks} en lugar de {active}")
        if state.strategy_mode != o.mode():
            fail("G16", f"modo {state.strategy_mode} en lugar de {o.mode()}")
        # without a saved state the strategies' mode is not known: it is sent (F4E3-20)
        if outlook.fresh_start and not any(
            e.kind == "modo_estrategias" for e in evaluation.effects
        ):
            fail("G16", "estado sin guardar y sin efecto de modo")

        # the measures, against the oracle's (F4E3-21)
        measures = evaluation.measures
        caps = measures.capacities
        for name, mine in (
            ("drawdown", measures.drawdown),
            ("pnl", measures.pnl),
            ("loss", measures.loss),
            ("excess", measures.excess_over_daily_limit),
            ("r_total", measures.r_total),
            ("b1", caps.b1 if caps is not None else None),
            ("b2", caps.b2 if caps is not None else None),
        ):
            theirs = outlook.measures.get(name)
            if (fr(mine) if mine is not None else None) != theirs:
                fail(MEASURE_RULES[name], f"medida {name} {mine} en lugar de {theirs}")
        return broken

    def check_entry(self, plan: Plan, decision: Decision, outlook: Outlook, fail: Any) -> None:
        """G2 and G3 on an approved or reduced entry."""
        sizing = decision.sizing_b2
        valuation, risk, e0 = outlook.valuation, outlook.risk, outlook.state.e0
        if sizing is None or sizing.r_plan is None or decision.quantity is None:
            fail("G2", "entrada aprobada sin su cantidad con B2")
            return
        if valuation is None or valuation.r_max is None or outlook.cap_b2 is None:
            fail("G2", "entrada aprobada sin capacidad B2 esperada")
        elif fr(sizing.r_plan) > min(fr(valuation.r_max), outlook.cap_b2):
            fail(
                "G2",
                f"R_plan {sizing.r_plan} > min(R_max, Cap_B2) = "
                f"{min(fr(valuation.r_max), outlook.cap_b2)}",
            )
        elif risk is not None and risk.total_exact is not None and e0 is not None:
            prudent = valuation.e_prudent_exact or D(0)
            room = fr(e0) * DAILY + fr(prudent) - fr(e0)
            if fr(risk.total_exact) + fr(sizing.r_plan) > room:
                fail("G2", "R_total + R_plan supera 2 % de E0 + PnL en el dominio exacto")
        direction = plan.direction or 1
        stop, entry = decision.stop, sizing.entry_price
        if stop is None or entry is None or direction * (entry - stop) <= 0:
            fail("G3", f"stop {stop} no está del lado de la pérdida de {entry}")
        if "ocupado" in outlook.instrument.get(plan.symbol or "", ()):
            fail("G3", "entrada aprobada en un instrumento ocupado")
        if valuation is not None and any(
            v < 0 for v in self.d20(valuation, BASE[plan.symbol or SPOT], direction)
        ):
            fail("G3", "entrada aprobada que promedia a la baja (D20)")
        if plan.symbol == SPOT:
            if decision.quantity < STEP or decision.quantity * (entry or D(0)) < D("0.1"):
                fail("G3", f"cantidad {decision.quantity} bajo el mínimo")
        else:
            if decision.quantity < 1:
                fail("G3", f"cantidad {decision.quantity} bajo el mínimo")
            if sizing.liquidation is None or sizing.liquidation.holds is not True:
                fail("G3", "entrada de Futures sin la condición de §6.3")

    def check_decision(
        self,
        photo: Snapshot | InvalidSnapshot,
        plan: Plan,
        decision: Decision,
        outlook: Outlook,
        params: RiskParameters,
        broken: dict[str, str],
    ) -> None:
        """G4, G5 and G15: the decision the oracle expects, in both directions."""
        result, reason, quantity = self.expected_decision(photo, plan, outlook, params)
        if reason.startswith("intencion_invalida"):
            matches = decision.result == "rechazada" and decision.reason.startswith(reason)
        else:
            matches = (decision.result, decision.reason) == (result, reason) and (
                quantity is None or decision.quantity == quantity
            )
        if plan.kind in ("alejar_stop", "ampliacion") and decision.result != "rechazada":
            broken.setdefault("G5", f"{plan.kind} {decision.result}")
        if matches:
            return
        found = f"{decision.result} ({decision.reason}, {decision.quantity})"
        text = f"{plan.kind}: {found} en lugar de {result} ({reason}, {quantity})"
        if plan.kind == "entrada" or plan.flaw is not None:
            broken.setdefault("G15", text)
        elif plan.kind in ("alejar_stop", "ampliacion"):
            broken.setdefault("G5", text)
        else:
            broken.setdefault("G4", text)

    # ---- F5 carries out the effects and the approved intents ---------------------------------
    def carry_out(
        self,
        evaluation: Evaluation,
        decision: Decision | None,
        plan: Plan | None,
        broken: dict[str, str],
    ) -> None:
        world = self.world
        for effect in evaluation.effects:
            if effect.kind == "cancelar_reservas":
                for identifier in list(world.pending):
                    world.release(identifier)
            elif effect.kind == "caducar_reserva":
                identifier = effect.identity.split(":")[1]
                if identifier in world.pending:
                    world.release(identifier)
        world.saved = evaluation.state
        world.account_new = False
        world.corrupt = False
        if decision is None or plan is None or decision.result == "rechazada":
            return
        if plan.kind == "entrada":
            # G17: at most one pending entry per instrument, and never beside its position
            symbol = plan.symbol or ""
            live = [
                p
                for p in world.pending.values()
                if p.reservation.symbol == symbol and p.reservation.expires_at > world.now
            ]
            if live or world.position(symbol) is not None:
                broken.setdefault("G17", f"segunda entrada en {symbol} con {len(live)} reservas")
                return
            for identifier in [
                i for i, p in world.pending.items() if p.reservation.symbol == symbol
            ]:
                world.release(identifier)  # an expired one F5 retires now
            world.reserve(decision)
        elif plan.kind == "acercar_stop" and decision.stop is not None:
            position = world.by_id(plan.position_id or "")
            if position is not None:
                world.replace(position, stop=decision.stop)
                world.watch_stops()
        elif plan.kind == "cierre" and decision.quantity is not None:
            position = world.by_id(plan.position_id or "")
            if position is not None:
                world.close(position, decision.quantity)

    # ---- the events --------------------------------------------------------------------------
    @initialize(opening=st.sampled_from(range(len(OPENINGS))))
    def start(self, opening: int) -> None:
        """The first evaluation of a new account, and the positions it may start with."""
        self.first_evaluation()
        entries, moves = OPENINGS[opening]
        for symbol, direction, distance in entries:
            self.enter(symbol, direction, distance)
            if self.world.pending:
                self.execute_entry(0, Fraction(1))
        for group, change in moves:
            self.price_moves(group, change)

    def first_evaluation(self) -> None:
        self.step()

    @rule(symbol=st.sampled_from(tuple(PRICE_GROUPS)), change=st.sampled_from(MOVES))
    def price_moves(self, symbol: str, change: Decimal) -> None:
        """The price goes up or down, also in a gap through a stop: one instrument, both
        ETH instruments, or the whole market. A stale feed still delivers it, with its old
        instant."""
        world = self.world
        for name in PRICE_GROUPS[symbol]:
            moved = (world.price[name] * (1 + change)).quantize(TICK, ROUND_FLOOR)
            world.price[name] = max(moved, D("10.0"))
            if name not in world.stale:
                world.seen[name] = world.now
        world.watch_stops()
        self.step()

    @rule(seconds=st.sampled_from(WAITS))
    def clock(self, seconds: int) -> None:
        self.world.advance(timedelta(seconds=seconds))
        self.step()

    @rule(offset=st.sampled_from(CUTOFF_OFFSETS))
    def next_cutoff(self, offset: int) -> None:
        world = self.world
        world.advance(midnight(world.now) + DAY + timedelta(seconds=offset) - world.now)
        self.step()

    @rule()
    def quiet(self) -> None:
        """A stretch without intents: only the clock, the prices and the heartbeats (F4-AL-01)."""
        self.world.advance(SECOND)
        self.step()

    @rule(
        symbol=st.sampled_from(SYMBOLS),
        direction=st.sampled_from((1, -1)),
        distance=st.sampled_from(DISTANCES),
    )
    def enter(self, symbol: str, direction: int, distance: Decimal) -> None:
        """A well-formed entry of a strategy."""
        self.step(plan=self.plan("entrada", symbol, direction, distance, 0, "todo", False, None))

    # the market and the entries come more often than the faults: the same events again
    @rule(symbol=st.sampled_from(tuple(PRICE_GROUPS)), change=st.sampled_from(MOVES))
    def price_moves_again(self, symbol: str, change: Decimal) -> None:
        self.price_moves(symbol, change)

    @rule(
        symbol=st.sampled_from(SYMBOLS),
        direction=st.sampled_from((1, -1)),
        distance=st.sampled_from(DISTANCES),
    )
    def enter_again(self, symbol: str, direction: int, distance: Decimal) -> None:
        self.enter(symbol, direction, distance)

    @precondition(lambda self: bool(self.world.positions()))
    @rule(
        kind=st.sampled_from(ADJUSTMENTS),
        which=st.integers(0, 5),
        amount=st.sampled_from(("todo", "mitad", "doble")),
        across=st.booleans(),
    )
    def adjust(self, kind: str, which: int, amount: str, across: bool) -> None:
        """An intent on an open position: move its stop, close it or widen it."""
        self.step(plan=self.plan(kind, SPOT, 1, D("0.01"), which, amount, across, None))

    @precondition(lambda self: bool(self.world.pending))
    @rule(which=st.integers(0, 5), fraction=st.sampled_from((Fraction(1), Fraction(1, 2), 0)))
    def execute_entry(self, which: int, fraction: Fraction) -> None:
        """An approved entry fills, whole or in part, or is cancelled (immediate-or-cancel)."""
        world = self.world
        identifier = sorted(world.pending)[which % len(world.pending)]
        world.fill(identifier, Fraction(fraction))
        self.step()

    @precondition(lambda self: any(p.stop_triggered_at for p in self.world.positions()))
    @rule(which=st.integers(0, 5))
    def execute_stop(self, which: int) -> None:
        world = self.world
        triggered = [p for p in world.positions() if p.stop_triggered_at is not None]
        position = triggered[which % len(triggered)]
        quantity = position.q if isinstance(position, SpotPosition) else D(position.contracts)
        world.close(position, quantity)
        self.step()

    @precondition(lambda self: bool(self.world.futures))
    @rule()
    def funding_settles(self) -> None:
        self.world.book_funding()
        self.step()

    @rule(kind=st.sampled_from(FAULTS))
    def fault(self, kind: str, evaluate: bool = True) -> None:
        """The watchdog or the watermark are lost, run ahead (a future instant, a form error)
        or come back; the account is half settled, and whole again; the ledger breaks or shows
        a deficit, and is repaired; the limits fingerprint changes and comes back; the
        reconciliation fails and comes back."""
        world = self.world
        what, how = kind.split(":")
        if what == "watchdog":
            world.watchdog_alive = how == "vuelve"
            world.heartbeat = _beat(world.now, how)
        elif what == "marca":
            world.watermark_alive = how == "vuelve"
            world.watermark = _beat(world.now, how)
        elif what == "cuenta":
            world.half = how == "a_medias"
        elif kind == "ledger:inconsistente":
            world.ledger_ok = False
        elif kind == "ledger:deficit":
            world.deficit += D("5")
        elif kind == "ledger:invariantes":
            world.invariants_ok = False
        elif kind == "ledger:repara":
            world.ledger_ok = world.invariants_ok = True
            if world.deficit:
                world.cash = max(D(0), world.cash - world.deficit)
                world.deficit = D(0)
        elif what == "huella":
            world.fingerprint_ok = how == "vuelve"
        else:
            world.reconciled = how == "si"
        if evaluate:  # a trace may stage the fault and send an intent in the same step
            self.step()

    @rule(kind=st.sampled_from(MARKET), symbol=st.sampled_from(SYMBOLS))
    def market(self, kind: str, symbol: str) -> None:
        """A feed stops or comes back; a book loses its depth; the calendar changes without
        notice; a contract's metadata change (open positions keep their tier table); a
        parameter is missing or changes its version; a risk event fails."""
        world = self.world
        what, how = kind.split(":")
        if what == "feed":
            if how == "vuelve":
                world.stale.discard(symbol)
                world.seen[symbol] = world.now
            else:
                world.stale.add(symbol)
        elif what == "libro":
            (world.no_book.discard if how == "vuelve" else world.no_book.add)(symbol)
        elif what == "calendario" and symbol != SPOT:
            (world.calendar_moved.add if how == "mueve" else world.calendar_moved.discard)(symbol)
        elif what == "meta":
            spot_only = symbol == SPOT and how in ("tramos_v2", "sin_tope")
            world.meta[symbol] = "normal" if spot_only else how
        elif what == "params":
            world.params_key = how
        elif what == "evento":
            (world.failed.add if how == "falla" else world.failed.discard)(symbol)
        self.step()

    @rule(
        kind=st.sampled_from(
            (
                "con_estado",
                "estado_perdido",
                "estado_perdido_mismo_proceso",
                "cuenta_nueva_falsa",
                "estado_corrupto",
            )
        )
    )
    def restart(self, kind: str) -> None:
        world = self.world
        world.run += 1
        if kind == "estado_perdido":
            world.saved = "estado_perdido"
        elif kind == "cuenta_nueva_falsa":
            world.saved = "cuenta_nueva"
        elif kind == "estado_perdido_mismo_proceso":
            world.run -= 1  # F5 loses the state it holds, without a restart (F4E3-20)
            world.saved = "estado_perdido"
        elif kind == "estado_corrupto" and isinstance(world.saved, RiskState):
            world.saved = world.saved.model_copy(update={"peak_at": world.now + DAY})
            world.corrupt = True
        self.step()

    @rule(
        kinds=st.lists(st.sampled_from(ACTIONS), min_size=1, max_size=3),
        complete=st.booleans(),
    )
    def owner(self, kinds: list[str], complete: bool) -> None:
        """The owner's actions, also in a batch; a rebuilt state may lack a general stop."""
        actions = []
        for kind in kinds:
            restored = self.rebuilt(complete) if kind == "restablecer_estado" else None
            self.world.serial += 1
            audit_id = f"a{self.world.serial:08d}"
            actions.append(OwnerAction(kind=kind, audit_id=audit_id, restored=restored))  # type: ignore[arg-type]
        # they arrive in any order and apply in the order of their audit id
        self.step(actions=tuple(reversed(actions)))

    def rebuilt(self, complete: bool) -> RiskState:
        source = copy.copy(self.audit) if self.audit is not None else Expected.new(START)
        current = self.expected
        if current is not None and current.stop_since is not None and source.stop_since is None:
            source.stop_since = current.stop_since
        if not complete:
            source.stop_since = None
        return source.restored()

    @rule(
        kind=st.sampled_from(KINDS),
        symbol=st.sampled_from(SYMBOLS),
        direction=st.sampled_from((1, -1)),
        distance=st.sampled_from(DISTANCES),
        which=st.integers(0, 5),
        amount=st.sampled_from(("todo", "mitad", "doble")),
        across=st.booleans(),
        flaw=st.sampled_from(FLAWS),
    )
    def intend(
        self,
        kind: str,
        symbol: str,
        direction: int,
        distance: Decimal,
        which: int,
        amount: str,
        across: bool,
        flaw: str | None,
    ) -> None:
        """An intent of any kind, also repeated or malformed."""
        if kind == "repetir" and self.last_plan is not None:
            plan = self.last_plan
            if plan.flaw == "futura" and plan.payload["created_at"] <= self.world.now:
                plan = replace(plan, flaw=None)
        else:
            plan = self.plan(
                "entrada" if kind == "repetir" else kind,
                symbol,
                direction,
                distance,
                which,
                amount,
                across,
                flaw,
            )
        self.last_plan = plan
        self.step(plan=plan)

    def plan(
        self,
        kind: str,
        symbol: str,
        direction: int,
        distance: Decimal,
        which: int,
        amount: str,
        across: bool,
        flaw: str | None,
    ) -> Plan:
        world = self.world
        identifier = world.next_id("i")
        common: dict[str, Any] = {
            "intent_id": identifier,
            "origin": "propietario",
            "created_at": world.now,
        }
        if flaw == "futura":
            common["created_at"] = world.now + MICRO
        positions = world.positions()
        if kind != "entrada" and not positions and flaw is None:
            flaw = "posicion_inexistente"
        if flaw in (
            "sin_stop",
            "nan",
            "campo_extra",
            "sin_version",
            "sin_senal",
            "spot_corto",
            "simbolo_inexistente",
        ):
            kind = "entrada"
        if flaw == "stop_cero":
            kind, symbol, direction = "entrada", XBT, 1
        if flaw in ("cantidad_negativa", "posicion_inexistente"):
            kind = "cierre"
        if kind == "entrada":
            if flaw == "spot_corto":
                symbol, direction = SPOT, -1
            elif symbol == SPOT:
                direction = 1
            if flaw == "simbolo_inexistente":
                symbol = "NOPE-USDT"
            price = world.price.get(symbol, D("100"))
            stop = Decimal.from_float(float(price) * float(1 - direction * distance))
            if flaw == "stop_cero":
                stop = D("0.05")
            payload = {
                **common,
                "kind": "entrada",
                "origin": "estrategia",
                "family": "tendencia",
                "strategy_version": "v",
                "signal_id": f"s-{identifier}",
                "symbol": symbol,
                "direction": direction,
                "stop": D("NaN") if flaw == "nan" else stop,
            }
            if flaw == "sin_stop":
                del payload["stop"]
            if flaw == "sin_version":
                del payload["strategy_version"]
            if flaw == "sin_senal":
                del payload["signal_id"]
            if flaw == "campo_extra":
                payload["extra"] = 1
            return Plan("entrada", payload, flaw, symbol, direction, stop)
        if flaw == "posicion_inexistente" or not positions:
            quantity = D("-1") if flaw == "cantidad_negativa" else D("1")
            payload = {**common, "kind": "cierre", "position_id": "p-nadie", "quantity": quantity}
            return Plan(
                "cierre",
                payload,
                flaw or "posicion_inexistente",
                position_id="p-nadie",
                quantity=quantity,
            )
        position = positions[which % len(positions)]
        side = position.direction if isinstance(position, FuturesPosition) else 1
        if kind == "cierre":
            held = position.q if isinstance(position, SpotPosition) else D(position.contracts)
            quantity = {"todo": held, "mitad": held / 2, "doble": held * 2}[amount]
            if flaw == "cantidad_negativa":
                quantity = D("-1")
            payload = {
                **common,
                "kind": "cierre",
                "position_id": position.position_id,
                "quantity": quantity,
            }
            return Plan(
                "cierre", payload, flaw, position_id=position.position_id, quantity=quantity
            )
        if kind == "ampliacion":
            payload = {**common, "kind": "ampliacion", "position_id": position.position_id}
            return Plan("ampliacion", payload, flaw, position_id=position.position_id)
        price = world.price[position.symbol]
        if kind == "acercar_stop":
            if amount == "doble":  # equal to the stop once on the tick
                target = position.stop + side * TICK / 3
            elif across:
                target = price - side * TICK * 5 if side == -1 else price + TICK * 5
            else:
                target = position.stop + (price - position.stop) / 2
        else:
            target = position.stop - side * price * D("0.01")
        new_stop = max(target, D("0.01"))
        payload = {
            **common,
            "kind": kind,
            "position_id": position.position_id,
            "new_stop": new_stop,
        }
        return Plan(kind, payload, flaw, position_id=position.position_id, new_stop=new_stop)


def _beat(now: datetime, kind: str) -> datetime | None:
    if kind == "pierde":
        return None
    if kind == "futuro":
        return now + MICRO
    if kind == "vuelve":
        return now - SECOND
    return now - timedelta(microseconds=int(D(kind) * 1_000_000))


TestGateStates = GateStates.TestCase
# the mutation tool only needs to know whether a mutant is caught, not its smallest example
SHRINK = os.environ.get("KBOT_GATE_SHRINK", "1") == "1"
TestGateStates.settings = settings(
    max_examples=int(os.environ.get("KBOT_GATE_EXAMPLES", "30")),
    stateful_step_count=50,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    phases=tuple(p for p in Phase if SHRINK or p not in (Phase.shrink, Phase.explain)),
)


# -- the fixed traces: each one reaches the scenario of one mutant of §6.10.8 ---------------------
LONG, SHORT = 1, -1
NEAR, MID = D("0.003"), D("0.01")


def trace(*steps: tuple[Any, ...]) -> GateStates:
    """Drive the machine by hand: the first evaluation, then each step with its arguments."""
    machine = GateStates()
    machine.first_evaluation()
    for name, *args in steps:
        getattr(machine, name)(*args)
    return machine


def position_of(machine: GateStates, symbol: str) -> SpotPosition | FuturesPosition:
    position = machine.world.position(symbol)
    if position is None:
        raise AssertionError(f"the trace expected a position in {symbol}")
    return position


def test_trace_g1_an_entry_after_the_daily_limit_and_the_recovery() -> None:
    """The 2 % starts in a gap through the stop, the price comes back and B2 has room again:
    the entry in another instrument is still rejected by limite_diario."""
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", XBT, D("-0.06")),
        ("price_moves", XBT, D("0.06")),
        ("enter", ETHF, LONG, NEAR),
    )
    assert "limite_diario" in machine.world.saved.active_blocks  # type: ignore[union-attr]
    assert not machine.world.pending


def test_trace_g2_b2_reduces_after_a_realised_loss() -> None:
    """A loss realised by a stop and a second position gapped through its stop leave Cap_B2
    below R_max: the third entry is reduced, and its planned risk stays within Cap_B2."""
    machine = trace(
        ("enter", XBT, LONG, MID),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", XBT, D("-0.02")),
        ("execute_stop", 0),
        ("enter", ETHF, LONG, MID),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", ETHF, D("-0.02")),
        ("enter", XBT, LONG, MID),
    )
    assert machine.world.pending


def test_trace_g3_a_futures_long_on_a_losing_spot_base_is_averaging_down() -> None:
    trace(
        ("enter", SPOT, LONG, D("0.03")),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", "ETH", D("-0.02")),
        ("enter", ETHF, LONG, MID),
    )


def test_trace_g4_a_close_in_halt_dd() -> None:
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", XBT, D("-0.15")),
    )
    assert machine.world.saved.halt_dd_since is not None  # type: ignore[union-attr]
    machine.intend("cierre", XBT, LONG, NEAR, 0, "todo", False, None)
    assert machine.world.position(XBT) is None


def test_trace_g5_an_amplification() -> None:
    trace(
        ("enter", XBT, LONG, MID),
        ("execute_entry", 0, Fraction(1)),
        ("intend", "ampliacion", XBT, LONG, MID, 0, "todo", False, None),
    )


def test_trace_g6_the_daily_limit_starts_without_any_intent() -> None:
    trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", XBT, D("-0.06")),
    )


def test_trace_g7_halt_dd_survives_the_cutoff() -> None:
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", XBT, D("-0.15")),
        ("next_cutoff", 30),
    )
    assert machine.world.saved.halt_dd_since is not None  # type: ignore[union-attr]


def test_trace_g7_a_lost_state_is_not_a_new_account() -> None:
    machine = trace(("restart", "estado_perdido"), ("enter", XBT, LONG, NEAR))
    assert machine.world.saved.unreliable  # type: ignore[union-attr]


def test_trace_g8_e0_comes_from_the_new_day() -> None:
    machine = trace(("next_cutoff", 30))
    state = machine.world.saved
    assert isinstance(state, RiskState)
    assert state.e0_at == midnight(machine.world.now) + 30 * SECOND


def test_trace_g9_no_peak_from_a_stale_price() -> None:
    trace(
        ("enter", SPOT, LONG, D("0.03")),
        ("execute_entry", 0, Fraction(1)),
        ("market", "feed:para", SPOT),
        ("clock", 61),
        ("price_moves", SPOT, D("0.06")),
    )


def test_trace_g9_a_peak_reset_below_the_capital_is_not_undone() -> None:
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", XBT, D("-0.06")),
        ("owner", ["reiniciar_pico"], True),
        ("quiet",),
    )
    peak = machine.world.saved.peak_exact  # type: ignore[union-attr]
    assert peak is not None and peak < CAPITAL


def test_trace_g10_an_old_heartbeat_in_the_same_step_as_an_entry() -> None:
    machine = trace()
    machine.fault("watchdog:60", False)
    machine.enter(XBT, LONG, NEAR)
    assert not machine.world.pending


def test_trace_g12_the_same_snapshot_twice_starts_nothing() -> None:
    trace(("fault", "watchdog:pierde"), ("fault", "huella:otra"))


def test_trace_g13_an_open_position_that_can_no_longer_be_checked() -> None:
    trace(
        ("enter", ETHF, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("market", "params:sin_b_d", ETHF),
        ("market", "params:base", ETHF),
    )


def test_trace_g14_an_expired_reservation() -> None:
    machine = trace(("enter", XBT, LONG, NEAR), ("clock", 300))
    assert not machine.world.pending


def test_trace_g15_an_entry_that_b2_does_not_reduce() -> None:
    machine = trace(("enter", XBT, LONG, NEAR))
    assert machine.world.pending


def test_trace_g16_the_general_stop() -> None:
    trace(
        ("fault", "ledger:invariantes"),
        ("fault", "ledger:repara"),
        ("owner", ["reanudar_parada"], True),
    )


def test_trace_g16_a_transient_block_goes_with_its_cause() -> None:
    trace(("fault", "watchdog:pierde"), ("fault", "watchdog:vuelve"))


def test_trace_g13_a_lower_bound_input_makes_the_condition_fail() -> None:
    """The contract loses its funding cap: the projected funding of the open position is only a
    lower bound, so its condition of §6.3 is not evaluable (F4E3-18), and comes back."""
    machine = trace(
        ("enter", ETHF, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("market", "meta:sin_tope", ETHF),
    )
    state = machine.world.saved
    assert isinstance(state, RiskState) and state.liquidation_failing
    machine.market("meta:normal", ETHF)


def test_trace_g7_a_saved_state_with_a_reference_ahead_is_a_lost_one() -> None:
    machine = trace(("enter", XBT, LONG, NEAR), ("restart", "estado_corrupto"))
    state = machine.world.saved
    assert isinstance(state, RiskState) and state.unreliable


def test_trace_g17_one_pending_entry_per_instrument() -> None:
    machine = trace(("enter", XBT, LONG, NEAR), ("enter", XBT, LONG, MID))
    assert len(machine.world.pending) == 1


def test_trace_g18_a_loss_and_a_gain_settled_apart_begin_nothing() -> None:
    """Two closes of the same moment, the loss first: the account in between never was."""
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("fault", "cuenta:a_medias"),
        ("price_moves", XBT, D("-0.15")),
        ("price_moves", XBT, D("0.18")),
        ("fault", "cuenta:completa"),
    )
    state = machine.world.saved
    assert isinstance(state, RiskState)
    assert state.halt_dd_since is None and state.daily_limit_until is None


def test_trace_g18_the_limits_begin_with_the_account_whole() -> None:
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("fault", "cuenta:a_medias"),
        ("price_moves", XBT, D("-0.15")),
        ("quiet",),
        ("fault", "cuenta:completa"),
    )
    state = machine.world.saved
    assert isinstance(state, RiskState)
    assert state.halt_dd_since == machine.world.now
    assert state.daily_limit_until is not None


def test_trace_g18_a_gain_settled_first_is_no_peak() -> None:
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("fault", "cuenta:a_medias"),
        ("price_moves", XBT, D("0.06")),
        ("price_moves", XBT, D("-0.06")),
        ("fault", "cuenta:completa"),
    )
    assert machine.world.saved.peak_exact == CAPITAL  # type: ignore[union-attr]


def test_trace_g18_e0_waits_for_the_account_whole() -> None:
    machine = trace(
        ("fault", "cuenta:a_medias"),
        ("next_cutoff", 5),
        ("clock", 1),
        ("fault", "cuenta:completa"),
    )
    state = machine.world.saved
    assert isinstance(state, RiskState)
    assert state.e0_at == machine.world.now, "G18 | E0 of an account half settled"


def test_trace_g18_nobody_watching_the_stops_moves_nothing_either() -> None:
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("fault", "marca:pierde"),
        ("price_moves", XBT, D("-0.15")),
        ("price_moves", XBT, D("0.20")),
        ("next_cutoff", 5),
        ("owner", ["reiniciar_pico"], True),
    )
    state = machine.world.saved
    assert isinstance(state, RiskState)
    assert state.halt_dd_since is None and state.e0_at is None
    assert state.peak_exact == CAPITAL


def test_trace_g18_a_deficit_stops_everything_all_the_same() -> None:
    machine = trace(("fault", "cuenta:a_medias"), ("fault", "ledger:deficit"))
    assert machine.world.saved.general_stop_since is not None  # type: ignore[union-attr]


def test_trace_g18_the_owner_waits_too() -> None:
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", XBT, D("-0.15")),
        ("fault", "cuenta:a_medias"),
        ("owner", ["reiniciar_pico", "reanudar_tras_dd"], True),
    )
    state = machine.world.saved
    assert isinstance(state, RiskState)
    assert state.halt_dd_since is not None and state.peak_exact == CAPITAL


def test_trace_g18_with_the_price_back_the_owner_waits_all_the_same() -> None:
    machine = trace(
        ("enter", XBT, LONG, NEAR),
        ("execute_entry", 0, Fraction(1)),
        ("price_moves", XBT, D("-0.15")),
        ("price_moves", XBT, D("0.18")),
        ("fault", "cuenta:a_medias"),
        ("owner", ["reanudar_tras_dd"], True),
    )
    assert machine.world.saved.halt_dd_since is not None, "G18 | resumed"  # type: ignore[union-attr]

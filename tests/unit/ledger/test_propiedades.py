"""Random sequences of events against the invariants and an oracle of its own (02 §5.8.8).

Each check names its rule, for ``tools/mutantes_ledger.py``: L1 the balance by unit of each
entry; L2 the identity of each asset; L3 Res is the sum of its labels; L4 the two forms of
the market equity; L5 Res against the oracle; L6 cash, deficit and equity against the
oracle; L7 the memory of Futures against the oracle; L8 closed accounts are 0; L9 the daily
result; L10 the reference cases; L11 an event that breaks a rule changes nothing; L12 no
silent rounding.

The oracle follows the events with ``fractions.Fraction`` and never reads the state of the
library: cash, deficit and, for each position, quantity, cost, notional and margin. It
predicts Res and the market equity; the library may differ only by the declared
quantizations, at most 1e-18 for each rounding event it recorded.
"""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from fractions import Fraction as F

import hypothesis.strategies as st
from hypothesis import HealthCheck, Phase, settings
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from kbot.ledger import accounts as acc
from kbot.ledger.accounts import Kind
from kbot.ledger.book import Book, LedgerError, aplicar
from kbot.ledger.entries import Template
from kbot.ledger.events import (
    Apertura,
    CierreFutures,
    Comision,
    CompraSpot,
    Fee,
    Funding,
    Liberacion,
    Liquidacion,
    MargenFutures,
    Reserva,
    VentaPolvo,
    VentaSpot,
)
from kbot.ledger.measures import equity, pnl_diario, res

T0 = datetime(2026, 12, 1, tzinfo=UTC)
CAPITAL = D("10000")
M = D("0.001")
ASSETS = ("BTC", "ETH")
SYMBOLS = ("XBTUSDTM", "ETHUSDTM")
STEP = D("0.0001")
MIN_BASE = D("0.001")
EPS = F(1, 10**18)


def dec(units: int, places: int) -> D:
    return D(units).scaleb(-places)


class Oracle:
    def __init__(self) -> None:
        self.cash = F(10000)
        self.reserved: dict[str, F] = {}
        self.deficit = F(0)
        self.spot: dict[str, list] = {}  # pos -> [asset, qty, cost]
        self.fut: dict[str, list] = {}  # pos -> [symbol, d, N, K, M]
        self.dust: dict[str, list] = defaultdict(lambda: [F(0), F(0)])  # asset -> [q, cost]
        self.res = F(0)

    def equity(self, bids: dict[str, D], marks: dict[str, D]) -> F:
        total = self.cash + sum(self.reserved.values(), F(0)) - self.deficit
        for asset, q, _ in self.spot.values():
            total += q * F(bids[asset])
        for asset, (q, _) in self.dust.items():
            total += q * F(bids[asset])
        for symbol, d, n, k, margin in self.fut.values():
            total += margin + d * (n * F(M) * F(marks[symbol]) - k)
        return total


class LedgerMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.book = Book()
        self.o = Oracle()
        self.n = 0
        self.minutes = 0
        self.roundings = 0
        self.days: list = []

    def at(self) -> datetime:
        self.minutes += 97
        moment = T0 + timedelta(minutes=self.minutes)
        if not self.days or self.days[-1] != moment.date():
            self.days.append(moment.date())
        return moment

    def key(self) -> str:
        self.n += 1
        return f"k{self.n}"

    def post(self, event) -> tuple:
        entries, self.book = aplicar(self.book, event)
        for entry in entries:
            self.roundings += len(entry.rounding)
            totals: dict[str, D] = defaultdict(D)
            for posting in entry.postings:
                totals[posting.unit] += posting.amount
            assert all(v == 0 for v in totals.values()), f"L1 | {entry.template} {dict(totals)}"
        return entries

    @initialize()
    def open_account(self) -> None:
        self.post(Apertura(self.at(), self.key(), CAPITAL))

    # Spot ---------------------------------------------------------------------------

    @rule(
        asset=st.sampled_from(ASSETS),
        q=st.integers(20, 40000),
        price=st.integers(100, 9000),
        base_fee=st.booleans(),
    )
    def buy(self, asset: str, q: int, price: int, base_fee: bool) -> None:
        qty, p = dec(q, 4), dec(price, 1)
        cost = qty * p
        quote_fee = (cost * D("0.001")).quantize(D("0.000001")) if not base_fee else D(0)
        reserve = cost + quote_fee + D(1)
        if F(reserve) > self.o.cash:
            return
        pos, order = f"s{self.n}", f"o{self.n}"
        fee_b = (qty * D("0.001")).quantize(D("0.00000001")) if base_fee else D(0)
        self.post(Reserva(self.at(), self.key(), order, pos, reserve))
        fee = Fee(fee_b, asset, D("0.001"), "modelo", T0) if base_fee else None
        self.post(CompraSpot(self.at(), self.key(), order, pos, asset, qty, p, fee, False))
        if quote_fee:
            self.post(
                Comision(
                    self.at(),
                    self.key(),
                    pos,
                    Fee(quote_fee, "USDT", D("0.001"), "modelo", T0),
                    order,
                    False,
                )
            )
        left = self.book.balance(acc.reserved(order))
        self.post(Liberacion(self.at(), self.key(), order, pos, left, True))
        self.o.cash -= F(cost) + F(quote_fee)
        self.o.spot[pos] = [asset, F(qty) - F(fee_b), F(cost) - F(fee_b) * F(p)]
        self.o.res -= F(fee_b) * F(p) + F(quote_fee)

    @precondition(lambda self: bool(self.o.spot))
    @rule(data=st.data(), price=st.integers(100, 9000), base_fee=st.booleans())
    def sell(self, data, price: int, base_fee: bool) -> None:
        pos = data.draw(st.sampled_from(sorted(self.o.spot)))
        asset, held, cost = self.o.spot[pos]
        total = data.draw(st.booleans())
        p = dec(price, 1)
        rate = D("0.001") if base_fee else D(0)
        if total:
            q = (D(held.numerator) / D(held.denominator) / (1 + rate)).quantize(
                STEP, rounding="ROUND_FLOOR"
            )
            q -= data.draw(st.sampled_from([D(0), D(0), STEP / 10]))  # sometimes leave dust
        else:
            q = (D(held.numerator) / D(held.denominator) / 2).quantize(STEP, rounding="ROUND_FLOOR")
        if q <= 0:
            return
        fee_b = (q * rate).quantize(D("0.00000001"), rounding="ROUND_CEILING") if base_fee else D(0)
        if F(q) + F(fee_b) > held:
            return
        bid = p - D("0.1")
        entries = self.post(
            VentaSpot(
                self.at(),
                self.key(),
                pos,
                asset,
                q,
                p,
                Fee(fee_b, asset, rate, "modelo", T0) if base_fee else None,
                MIN_BASE,
                bid,
            )
        )
        sold = F(q) + F(fee_b)
        c = cost if sold == held else cost * sold / held
        self.o.cash += F(q) * F(p)
        self.o.res += F(q) * F(p) - c
        left_q, left_c = held - sold, cost - c
        if left_q == 0:
            del self.o.spot[pos]
        elif F(left_q) < F(MIN_BASE):
            assert entries[-1].template is Template.TRASPASO_POLVO, (
                "L5 | the residue stayed in the position"
            )
            value = left_q * F(bid)
            self.o.res += value - left_c
            self.o.dust[asset][0] += left_q
            self.o.dust[asset][1] += value
            del self.o.spot[pos]
        else:
            self.o.spot[pos] = [asset, left_q, left_c]

    @precondition(lambda self: any(q >= F(MIN_BASE) for q, _ in self.o.dust.values()))
    @rule(data=st.data(), price=st.integers(100, 9000))
    def sell_dust(self, data, price: int) -> None:
        asset = data.draw(
            st.sampled_from(sorted(a for a, (q, _) in self.o.dust.items() if q >= F(MIN_BASE)))
        )
        q_d, c_d = self.o.dust[asset]
        q = D(q_d.numerator) / D(q_d.denominator)
        p = dec(price, 1)
        self.post(VentaPolvo(self.at(), self.key(), asset, q, p, None))
        self.o.cash += F(q) * F(p)
        self.o.res += F(q) * F(p) - c_d
        self.o.dust[asset] = [F(0), F(0)]

    # Futures ------------------------------------------------------------------------

    @rule(
        symbol=st.sampled_from(SYMBOLS),
        direction=st.sampled_from([1, -1]),
        n=st.integers(1, 100),
        price=st.integers(10000, 90000),
        leverage=st.sampled_from([1, 3]),
    )
    def open_futures(self, symbol: str, direction: int, n: int, price: int, leverage: int) -> None:
        notional = n * M * dec(price, 0)
        margin = (notional / leverage).quantize(D("0.0001"))
        fee = (notional * D("0.0006")).quantize(D("0.000001"))
        reserve = margin + fee + D(1)
        if F(reserve) > self.o.cash:
            return
        pos, order = f"f{self.n}", f"o{self.n}"
        self.post(Reserva(self.at(), self.key(), order, pos, reserve))
        self.post(
            MargenFutures(
                self.at(),
                self.key(),
                order,
                pos,
                symbol,
                direction,
                M,
                n,
                dec(price, 0),
                margin,
                False,
            )
        )
        self.post(
            Comision(
                self.at(),
                self.key(),
                pos,
                Fee(fee, "USDT", D("0.0006"), "modelo", T0),
                order,
                False,
            )
        )
        self.post(
            Liberacion(
                self.at(), self.key(), order, pos, self.book.balance(acc.reserved(order)), True
            )
        )
        self.o.cash -= F(margin) + F(fee)
        self.o.res -= F(fee)
        self.o.fut[pos] = [symbol, direction, n, F(notional), F(margin)]

    @precondition(lambda self: bool(self.o.fut))
    @rule(data=st.data(), paid=st.integers(-5000, 5000))
    def funding(self, data, paid: int) -> None:
        pos = data.draw(st.sampled_from(sorted(self.o.fut)))
        if paid == 0:
            return
        self.post(Funding(self.at(), self.key(), pos, dec(paid, 4)))
        self.o.fut[pos][4] -= F(dec(paid, 4))
        self.o.res -= F(dec(paid, 4))

    @precondition(lambda self: bool(self.o.fut))
    @rule(data=st.data(), price=st.integers(1000, 200000))
    def close_futures(self, data, price: int) -> None:
        pos = data.draw(st.sampled_from(sorted(self.o.fut)))
        symbol, d, n, k, margin = self.o.fut[pos]
        n_c = data.draw(st.integers(1, n))
        entries = self.post(CierreFutures(self.at(), self.key(), pos, n_c, dec(price, 0)))
        k_b, m_r = (k, margin) if n_c == n else (k * n_c / n, margin * n_c / n)
        pi = d * (n_c * F(M) * price - k_b)
        self.o.res += pi
        if pi >= -m_r:
            self.o.cash += m_r + pi
        else:
            assert entries[0].template is Template.CIERRE_CON_DEFICIT, (
                "L6 | a loss beyond the margin without D32"
            )
            shortfall = -pi - m_r
            taken = min(self.o.cash, shortfall)
            self.o.cash -= taken
            self.o.deficit += shortfall - taken
        if n_c == n:
            del self.o.fut[pos]
        else:
            self.o.fut[pos] = [symbol, d, n - n_c, k - k_b, margin - m_r]

    @precondition(lambda self: bool(self.o.fut))
    @rule(data=st.data())
    def liquidate(self, data) -> None:
        pos = data.draw(st.sampled_from(sorted(self.o.fut)))
        self.post(Liquidacion(self.at(), self.key(), pos))
        self.o.res -= self.o.fut[pos][4]
        del self.o.fut[pos]

    @rule(order=st.text("ab", min_size=1, max_size=1))
    def broken_events_change_nothing(self, order: str) -> None:
        before = self.book
        try:
            aplicar(self.book, Reserva(self.at(), self.key(), order, "x", D("100000")))
        except LedgerError:
            pass
        else:
            raise AssertionError("L11 | a reservation above cash_free was booked")
        assert self.book is before, "L11 | the book changed"

    # Invariants ---------------------------------------------------------------------

    def tolerance(self) -> F:
        return EPS * (self.roundings + 1)

    @invariant()
    def identity_of_each_asset(self) -> None:
        totals: dict[str, D] = defaultdict(D)
        for account, value in self.book.balances.items():
            if account.kind in acc.ASSET_UNIT:
                totals[account.unit] += value
        assert all(v == 0 for v in totals.values()), f"L2 | {dict(totals)}"

    @invariant()
    def closed_accounts_are_zero(self) -> None:
        for account in self.book.closed:
            assert self.book.balance(account) == 0, f"L8 | {account.key}"

    @invariant()
    def res_and_equity_match_the_oracle(self) -> None:
        if not self.book.opened:
            return
        assert abs(F(res(self.book)) - self.o.res) <= self.tolerance(), (
            f"L5 | Res {res(self.book)} and the oracle {float(self.o.res)}"
        )
        assert sum(self.book.res.values(), D(0)) == res(self.book), "L3 | Res by label"
        bids = {a: D(1000) for a in ASSETS}
        marks = {s: D(50000) for s in SYMBOLS}
        value = equity(self.book, CAPITAL, bids, marks)
        assert value.by_result == value.direct, f"L4 | {value.by_result} and {value.direct}"
        assert abs(F(value.direct) - self.o.equity(bids, marks)) <= self.tolerance(), "L6 | equity"
        assert abs(F(self.book.balance(acc.CASH_FREE)) - self.o.cash) <= self.tolerance(), (
            "L6 | cash"
        )
        assert abs(F(-self.book.balance(acc.DEFICIT)) - self.o.deficit) <= self.tolerance(), (
            "L6 | deficit"
        )

    @invariant()
    def futures_memory_matches_the_oracle(self) -> None:
        assert set(self.book.futures) == set(self.o.fut), "L7 | open positions"
        for pos, memory in self.book.futures.items():
            _, _, n, k, margin = self.o.fut[pos]
            assert memory.contracts == n, "L7 | contracts"
            assert abs(F(memory.notional) - k) <= self.tolerance(), "L7 | notional"
            assert abs(F(self.book.balance(acc.margin(pos))) - margin) <= self.tolerance(), (
                "L7 | margin"
            )

    @invariant()
    def the_daily_result_adds_up(self) -> None:
        if not self.days:
            return
        labels = {label for label, _ in self.book.res_day}
        valuations = {d: {label: D(i) for i, label in enumerate(sorted(labels))} for d in self.days}
        pnl = pnl_diario(self.book, self.days, valuations)
        for label in labels:
            total = sum((pnl[(label, d)] for d in self.days), D(0))
            assert total == self.book.res.get(label, D(0)) + valuations[self.days[-1]].get(
                label, D(0)
            ), f"L9 | {label}"
        previous = D(0)
        for d in self.days:
            day_total = sum((pnl[(label, d)] for label in labels), D(0))
            e_neta = res_through(self.book, d) + sum(valuations[d].values(), D(0))
            assert day_total == e_neta - previous, f"L9 | {d}"
            previous = e_neta


def res_through(book: Book, day) -> D:
    return sum((v for (_, d), v in book.res_day.items() if d <= day), D(0))


SHRINK = os.environ.get("KBOT_LEDGER_SHRINK", "1") == "1"
LedgerMachine.TestCase.settings = settings(
    max_examples=int(os.environ.get("KBOT_LEDGER_EXAMPLES", "150")),
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    phases=tuple(p for p in Phase if SHRINK or p not in (Phase.shrink, Phase.explain)),
)
TestLedger = LedgerMachine.TestCase


def test_kind_list_is_the_chart_of_accounts() -> None:
    assert {k.value for k in Kind} == {
        "cash_free",
        "cash_reserved",
        "futures_margin",
        "spot_cost",
        "spot_qty",
        "mercado",
        "fees_especie",
        "dust",
        "dust_cost",
        "capital_inicial",
        "realized_pnl",
        "fees",
        "funding",
        "liquidation_loss",
        "deficit_simulado",
    }

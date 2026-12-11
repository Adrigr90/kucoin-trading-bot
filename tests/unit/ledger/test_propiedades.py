"""Random sequences of events against the invariants and an oracle of its own (02 §5.8.8).

Each check names its rule, for ``tools/mutantes_ledger.py``: L1 the balance by unit of each
entry; L2 the identity of each asset; L3 Res is the sum of its labels; L4 the two forms of
the market equity; L5 Res against the oracle; L6 cash, deficit and equity against the
oracle; L7 the memory of Futures and the Spot positions against the oracle; L8 closed
accounts are 0; L9 the daily identity; L11 an event that breaks a rule changes nothing;
L13 the trace of every quantization against the oracle; L15 the reconciliation; L17 the
economy without quantizing, within the budget of the oracle.

The state is compared after every event, not only after every rule, and the legs of each
reservation, release and funding are the oracle's own (F5E1A-05). L6 also covers a valid event
that the book refuses: the oracle admits it, so the cash or the positions diverged.

The oracle follows the events with ``fractions.Fraction`` and never reads the state of the
library. It quantizes each primitive of §5.8.4 itself (ROUND_HALF_EVEN on the exact
fraction, the rest on totals), so the library must match it exactly (F5E1-08). A second,
unquantized oracle gives the economy, which may differ by at most 1e-18 for each rounding
the first oracle counted itself.
"""

from __future__ import annotations

import dataclasses
import os
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN
from decimal import Decimal as D
from fractions import Fraction as F

import hypothesis.strategies as st
from hypothesis import HealthCheck, Phase, settings
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
from pydantic import TypeAdapter, ValidationError

from kbot.ledger import accounts as acc
from kbot.ledger.accounts import Kind
from kbot.ledger.book import Book, LedgerError, aplicar
from kbot.ledger.entries import Template
from kbot.ledger.events import (
    Apertura,
    CierreFutures,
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
from kbot.ledger.measures import MeasureError, equity, identidad_diaria, pnl_diario, res
from kbot.ledger.reconcile import reconciliar, stored
from kbot.risk.snapshot import Positive

T0 = datetime(2026, 12, 1, tzinfo=UTC)
CAPITAL = D("10000")
M = D("0.001")
ASSETS = ("BTC", "ETH")
SYMBOLS = ("XBTUSDTM", "ETHUSDTM")
STEP = D("0.0001")
MIN_BASE = D("0.001")
EPS = F(1, 10**18)
STEP_18 = D("1E-18")
POSITIVE = TypeAdapter(Positive)  # the validator of entry_notional in the F4 snapshot


def dec(units: int, places: int) -> D:
    return D(units).scaleb(-places)


def as_dec(value: F) -> D:
    return D(value.numerator) / D(value.denominator)


def exact(value: F) -> str:
    places = 0
    while (value * 10**places).denominator != 1:
        places += 1
    digits = str(abs(value.numerator * 10**places // value.denominator)).rjust(places + 1, "0")
    sign = "-" if value < 0 else ""
    whole, frac = digits[: len(digits) - places], digits[len(digits) - places :].rstrip("0")
    return f"{sign}{whole}.{frac}" if frac else f"{sign}{whole}"


def fee_usdt(amount: D) -> Fee | None:
    return Fee(amount, "USDT", D("0.001"), "modelo", T0) if amount else None


def holds(rule: str, *args, **kwargs) -> None:
    """The telescoping identity, as a failure of its rule (never a bare MeasureError)."""
    try:
        identidad_diaria(*args, **kwargs)
    except MeasureError as error:
        raise AssertionError(f"{rule} | {error}") from None


class Oracle:
    """The ledger by hand. ``quantize`` False gives the economy without any rounding."""

    def __init__(self, quantize: bool) -> None:
        self.quantize = quantize
        self.cash = F(10000)
        self.deficit = F(0)
        self.spot: dict[str, list] = {}  # pos -> [asset, qty, cost]
        self.fut: dict[str, list] = {}  # pos -> [symbol, d, N, K, M]
        self.dust: dict[str, list] = defaultdict(lambda: [F(0), F(0)])  # asset -> [q, cost]
        self.res = F(0)
        self.res_by: dict[str, F] = defaultdict(F)
        self.reserved: dict[str, F] = {}  # order -> its own reservation, never the book's
        self.trace: list[tuple[str, str, D, D, str]] = []
        self.roundings = 0

    def product(self, value: F, reason: str) -> F:
        return self._round(value, reason, exact(value))

    def quotient(self, value: F, reason: str) -> F:
        return self._round(value, reason, f"{value.numerator}/{value.denominator}")

    def _round(self, value: F, reason: str, text: str) -> F:
        if not self.quantize:
            return value
        scaled = value * 10**18
        floor = scaled.numerator // scaled.denominator
        rest = scaled - floor
        if rest > F(1, 2) or (rest == F(1, 2) and floor % 2 == 1):
            floor += 1
        result = F(floor, 10**18)
        if result != value:
            self.trace.append((reason, text, D(floor).scaleb(-18), STEP_18, ROUND_HALF_EVEN))
            self.roundings += 1
        return result

    def cap(self, reason: str, value: F) -> F:
        """A partial cost or notional that would take the whole: one step down (F5E1-10)."""
        if not self.quantize:
            return value
        self.trace.append((reason, exact(value), as_dec(value - EPS), STEP_18, ROUND_FLOOR))
        return value - EPS

    def reserve(self, order: str, amount: F) -> None:
        self.cash -= amount
        self.reserved[order] = amount

    def release(self, order: str) -> F:
        """The final release: what is left of the oracle's own reservation."""
        left = self.reserved.pop(order)
        self.cash += left
        return left

    def result(self, label: str, amount: F) -> None:
        self.res += amount
        self.res_by[label] += amount

    def pay(self, amount: F) -> None:
        """An exit fee or a debt: from cash, the rest to the deficit."""
        taken = min(self.cash, amount)
        self.cash -= taken
        self.deficit += amount - taken

    def equity(self, bids: dict[str, D], marks: dict[str, D]) -> F:
        total = self.cash - self.deficit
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
        self.o = Oracle(quantize=True)
        self.raw = Oracle(quantize=False)
        self.n = 0
        self.minutes = 0
        self.days: list = []
        self.records: list = []

    def oracles(self) -> tuple[Oracle, Oracle]:
        return self.o, self.raw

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
        try:
            record, self.book = aplicar(
                self.book, dataclasses.replace(event, event_id=f"e{self.n}")
            )
        except LedgerError as error:
            raise AssertionError(
                f"L6 | the oracle admits {event.name} and the book refuses it: {error}"
            ) from None
        self.records.append(record)
        for entry in record.entries:
            totals: dict[str, D] = defaultdict(D)
            for posting in entry.postings:
                totals[posting.unit] += posting.amount
            assert all(v == 0 for v in totals.values()), f"L1 | {entry.template} {dict(totals)}"
        self.compare()
        return record.entries

    def compare(self) -> None:
        """The state after each event against the oracle, also inside a rule (F5E1A-05)."""
        assert F(self.book.balance(acc.CASH_FREE)) == self.o.cash, "L6 | cash after the event"
        assert F(-self.book.balance(acc.DEFICIT)) == self.o.deficit, "L6 | deficit after the event"
        reserved = {
            str(a.order): F(v)
            for a, v in self.book.balances.items()
            if a.kind is Kind.CASH_RESERVED and a not in self.book.closed
        }
        assert reserved == self.o.reserved, (
            f"L6 | reservations {reserved} and the oracle {self.o.reserved}"
        )
        self.positions_match_the_oracle()

    def legs(self, entries: tuple, rule: str, expected: dict) -> None:
        """The single entry of a reservation, release or funding, leg by leg."""
        mine = [{p.account.key: F(p.amount) for p in e.postings} for e in entries]
        theirs = [{account.key: amount for account, amount in expected.items()}]
        assert mine == theirs, f"{rule} | legs {mine} and the oracle {theirs}"

    def check_trace(self, entries: tuple) -> None:
        mine = [
            (r.reason, r.exact, r.result, r.step, r.rounding) for e in entries for r in e.rounding
        ]
        assert mine == self.o.trace, f"L13 | trace {mine} and the oracle {self.o.trace}"
        self.o.trace = []

    @initialize()
    def open_account(self) -> None:
        self.post(Apertura(self.at(), self.key(), CAPITAL))

    def reserve(self, order: str, pos: str, amount: D) -> None:
        for o in self.oracles():
            o.reserve(order, F(amount))
        entries = self.post(Reserva(self.at(), self.key(), order, pos, amount))
        self.legs(entries, "L6", {acc.CASH_FREE: -F(amount), acc.reserved(order): F(amount)})

    def release(self, order: str, pos: str) -> None:
        """The final release of what the oracle itself says is left (F5E1A-05)."""
        left = self.o.release(order)
        self.raw.release(order)
        entries = self.post(Liberacion(self.at(), self.key(), order, pos, as_dec(left), True))
        self.legs(entries, "L6", {acc.reserved(order): -left, acc.CASH_FREE: left})
        closes = [a for e in entries for a in e.closes]
        assert closes == [acc.reserved(order)], f"L6 | the release closes {closes}"

    # Spot ---------------------------------------------------------------------------

    @rule(
        asset=st.sampled_from(ASSETS),
        q=st.integers(20, 40000),
        price=st.integers(10**17, 9 * 10**20),
        places=st.sampled_from([15, 18]),
        fee_kind=st.sampled_from(["none", "base", "usdt"]),
    )
    def buy(self, asset: str, q: int, price: int, places: int, fee_kind: str) -> None:
        qty, p = dec(q, 4), dec(price, places)
        fee_b = (qty * D("0.001")).quantize(D("0.00000001")) if fee_kind == "base" else D(0)
        f_usdt = (qty * p * D("0.001")).quantize(D("0.000001")) if fee_kind == "usdt" else D(0)
        cents = F(qty) * F(p) * 100
        reserve = dec(-(-cents.numerator // cents.denominator), 2) + f_usdt + D(1)
        if F(reserve) > self.o.cash or fee_b >= qty:
            return
        pos, order = f"s{self.n}", f"o{self.n}"
        self.reserve(order, pos, reserve)
        for o in self.oracles():
            paid = o.product(F(qty) * F(p), "importe_ejecucion")
            value = o.product(F(fee_b) * F(p), "valor_comision_base")
            o.reserved[order] -= paid + F(f_usdt)
            o.result(pos, -value - F(f_usdt))
            o.spot[pos] = [asset, F(qty) - F(fee_b), paid - value]
        fee = Fee(fee_b, asset, D("0.001"), "modelo", T0) if fee_b else fee_usdt(f_usdt)
        entries = self.post(
            CompraSpot(self.at(), self.key(), order, pos, asset, qty, p, fee, False)
        )
        self.check_trace(entries)
        self.release(order, pos)

    @precondition(lambda self: bool(self.o.spot))
    @rule(
        data=st.data(),
        price=st.integers(10**17, 9 * 10**20),
        places=st.sampled_from([15, 18]),
        fee_kind=st.sampled_from(["none", "base", "usdt"]),
    )
    def sell(self, data, price: int, places: int, fee_kind: str) -> None:
        pos = data.draw(st.sampled_from(sorted(self.o.spot)))
        asset, held, _ = self.o.spot[pos]
        total = data.draw(st.booleans())
        p = dec(price, places)
        rate = D("0.001") if fee_kind == "base" else D(0)
        if total:
            q = (as_dec(held) / (1 + rate)).quantize(STEP, rounding="ROUND_FLOOR")
            q -= data.draw(st.sampled_from([D(0), D(0), STEP / 10]))  # sometimes leave dust
        else:
            q = (as_dec(held) / 2).quantize(STEP, rounding="ROUND_FLOOR")
        if q <= 0:
            return
        fee_b = (q * rate).quantize(D("0.00000001"), rounding="ROUND_CEILING")
        f_usdt = (q * p * D("0.001")).quantize(D("0.000001")) if fee_kind == "usdt" else D(0)
        if F(q) + F(fee_b) > held:
            return
        bid = (p * D("0.9")).quantize(D("1E-18"), "ROUND_FLOOR")
        for o in self.oracles():
            o_asset, o_held, o_cost = o.spot[pos]
            income = o.product(F(q) * F(p), "importe_ejecucion")
            o.product(F(fee_b) * F(p), "valor_comision_base")
            sold = F(q) + F(fee_b)
            c = o_cost
            if sold != o_held:
                c = o.quotient(o_cost * sold / o_held, "coste_baja")
                if c == o_cost:
                    c = o.cap("coste_baja_tope", c)
            o.cash += income
            o.result(pos, income - c - F(f_usdt))
            o.pay(F(f_usdt))
            left_q, left_c = o_held - sold, o_cost - c
            if left_q == 0:
                del o.spot[pos]
            elif left_q < F(MIN_BASE):
                value = o.product(left_q * F(bid), "valor_polvo")
                o.result(pos, value - left_c)
                o.dust[o_asset][0] += left_q
                o.dust[o_asset][1] += value
                del o.spot[pos]
            else:
                o.spot[pos] = [o_asset, left_q, left_c]
        fee = Fee(fee_b, asset, rate, "modelo", T0) if fee_b else fee_usdt(f_usdt)
        entries = self.post(VentaSpot(self.at(), self.key(), pos, asset, q, p, fee, MIN_BASE, bid))
        self.check_trace(entries)
        to_dust = 0 < held - F(q) - F(fee_b) < F(MIN_BASE)
        assert (entries[-1].template is Template.TRASPASO_POLVO) == to_dust, (
            "L5 | the residue stayed in the position"
        )

    @precondition(lambda self: any(q >= F(MIN_BASE) for q, _ in self.o.dust.values()))
    @rule(data=st.data(), price=st.integers(100, 9000), with_fee=st.booleans())
    def sell_dust(self, data, price: int, with_fee: bool) -> None:
        asset = data.draw(
            st.sampled_from(sorted(a for a, (q, _) in self.o.dust.items() if q >= F(MIN_BASE)))
        )
        q = as_dec(self.o.dust[asset][0])
        p = dec(price, 1)
        f_usdt = (q * p * D("0.001")).quantize(D("0.000001")) if with_fee else D(0)
        for o in self.oracles():
            q_d, c_d = o.dust[asset]
            income = o.product(q_d * F(p), "importe_ejecucion")
            o.cash += income
            o.result("residual", income - c_d - F(f_usdt))
            o.pay(F(f_usdt))
            o.dust[asset] = [F(0), F(0)]
        entries = self.post(VentaPolvo(self.at(), self.key(), asset, q, p, fee_usdt(f_usdt)))
        self.check_trace(entries)

    # Futures ------------------------------------------------------------------------

    @rule(
        symbol=st.sampled_from(SYMBOLS),
        direction=st.sampled_from([1, -1]),
        n=st.integers(1, 100),
        price=st.integers(10**12, 9 * 10**16),
        places=st.sampled_from([0, 12, 16]),
        leverage=st.sampled_from([1, 3]),
    )
    def open_futures(
        self, symbol: str, direction: int, n: int, price: int, places: int, leverage: int
    ) -> None:
        p = dec(price, places) if places else dec(price // 10**12, 0)
        if p <= 0:
            return
        notional = n * M * p
        margin = (notional / leverage).quantize(D("0.0001"))
        fee = (notional * D("0.0006")).quantize(D("0.000001"))
        reserve = margin + fee + D(1)
        if F(reserve) > self.o.cash or margin <= 0:
            return
        pos, order = f"f{self.n}", f"o{self.n}"
        self.reserve(order, pos, reserve)
        for o in self.oracles():
            k = o.product(n * F(M) * F(p), "nocional_ejecucion")
            o.reserved[order] -= F(margin) + F(fee)
            o.result(pos, -F(fee))
            o.fut[pos] = [symbol, direction, n, k, F(margin)]
        entries = self.post(
            MargenFutures(
                self.at(), self.key(), order, pos, symbol, direction, M, n, p, margin, False,
                fee_usdt(fee),
            )
        )  # fmt: skip
        self.check_trace(entries)
        self.release(order, pos)

    @precondition(lambda self: bool(self.o.fut))
    @rule(data=st.data(), paid=st.integers(-50000, 50000), places=st.sampled_from([4, 18]))
    def funding(self, data, paid: int, places: int) -> None:
        pos = data.draw(st.sampled_from(sorted(self.o.fut)))
        amount = dec(paid * 10**14 + 123456789 if places == 18 else paid, places)
        if amount == 0:
            return
        for o in self.oracles():
            o.fut[pos][4] -= F(amount)
            o.result(pos, -F(amount))
        entries = self.post(Funding(self.at(), self.key(), pos, amount))
        self.legs(entries, "L7", {acc.margin(pos): -F(amount), acc.FUNDING: F(amount)})

    @precondition(lambda self: bool(self.o.fut))
    @rule(data=st.data(), price=st.integers(1000, 200000), fee=st.integers(0, 500))
    def close_futures(self, data, price: int, fee: int) -> None:
        pos = data.draw(st.sampled_from(sorted(self.o.fut)))
        n = self.o.fut[pos][2]
        n_c = data.draw(st.integers(1, n))
        exit_fee = dec(fee, 3)
        templates = []
        for o in self.oracles():
            symbol, d, _, k, margin = o.fut[pos]
            executed = o.product(n_c * F(M) * price, "nocional_ejecucion")
            if n_c == n:
                k_b, m_r = k, margin
            else:
                k_b = o.quotient(k * n_c / n, "nocional_baja")
                if k_b == k:
                    k_b = o.cap("nocional_baja_tope", k_b)
                m_r = o.quotient(margin * n_c / n, "margen_liberado")
            pi = d * (executed - k_b)
            o.result(pos, pi - F(exit_fee))
            if pi >= -m_r:
                o.cash += m_r + pi
                templates.append(Template.CIERRE_FUTURES)
            else:
                o.pay(-pi - m_r)
                templates.append(Template.CIERRE_CON_DEFICIT)
            o.pay(F(exit_fee))
            if n_c == n:
                del o.fut[pos]
            else:
                o.fut[pos] = [symbol, d, n - n_c, k - k_b, margin - m_r]
        entries = self.post(
            CierreFutures(self.at(), self.key(), pos, n_c, dec(price, 0), fee_usdt(exit_fee))
        )
        self.check_trace(entries)
        assert entries[0].template is templates[0], "L6 | a loss beyond the margin without D32"

    @precondition(lambda self: bool(self.o.fut))
    @rule(data=st.data(), fee=st.integers(0, 500))
    def liquidate(self, data, fee: int) -> None:
        pos = data.draw(st.sampled_from(sorted(self.o.fut)))
        exit_fee = dec(fee, 3)
        for o in self.oracles():
            rest = o.fut[pos][4]
            if o.quantize:
                incident = rest < 0
            if rest >= 0:
                o.result(pos, -rest)
            else:
                o.pay(-rest)  # the funding owed: paid, never a gain (F5E1-03)
            o.result(pos, -F(exit_fee))
            o.pay(F(exit_fee))
            del o.fut[pos]
        entries = self.post(Liquidacion(self.at(), self.key(), pos, fee_usdt(exit_fee)))
        assert entries[0].incident == (incident or entries[0].deficit > 0), (
            "L6 | the D32 mark of a liquidation"
        )

    @rule(order=st.text("ab", min_size=1, max_size=1))
    def broken_events_change_nothing(self, order: str) -> None:
        before = self.book
        try:
            aplicar(self.book, Reserva(self.at(), self.key(), order, "x", D("1E12"), event_id="x"))
        except LedgerError:
            pass
        else:
            raise AssertionError("L11 | a reservation above cash_free was booked")
        assert self.book is before, "L11 | the book changed"

    # Invariants ---------------------------------------------------------------------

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
        assert F(res(self.book)) == self.o.res, (
            f"L5 | Res {res(self.book)} and the oracle {as_dec(self.o.res)}"
        )
        assert sum(self.book.res.values(), D(0)) == res(self.book), "L3 | Res by label"
        for label, value in self.o.res_by.items():
            assert F(self.book.res.get(label, D(0))) == value, f"L3 | Res of {label}"
        bids = {a: D(1000) for a in ASSETS}
        marks = {s: D(50000) for s in SYMBOLS}
        value = equity(self.book, CAPITAL, bids, marks)
        assert value.by_result == value.direct, f"L4 | {value.by_result} and {value.direct}"
        assert F(value.direct) == self.o.equity(bids, marks), "L6 | equity"
        assert F(self.book.balance(acc.CASH_FREE)) == self.o.cash, "L6 | cash"
        assert F(-self.book.balance(acc.DEFICIT)) == self.o.deficit, "L6 | deficit"
        budget = EPS * self.o.roundings
        assert abs(self.raw.res - self.o.res) <= budget, "L17 | Res beyond the budget"
        raw_equity = self.raw.equity(bids, marks)
        assert abs(raw_equity - self.o.equity(bids, marks)) <= budget, "L17 | equity"

    @invariant()
    def positions_match_the_oracle(self) -> None:
        assert set(self.book.futures) == set(self.o.fut), "L7 | open positions"
        for pos, memory in self.book.futures.items():
            try:
                POSITIVE.validate_python(memory.notional)
            except ValidationError:
                raise AssertionError(f"L7 | entry_notional {memory.notional}") from None
            _, _, n, k, margin = self.o.fut[pos]
            assert memory.contracts == n, "L7 | contracts"
            assert F(memory.notional) == k, "L7 | notional"
            assert F(self.book.balance(acc.margin(pos))) == margin, "L7 | margin"
        for pos, (asset, q, cost) in self.o.spot.items():
            assert F(self.book.balance(acc.spot_qty(asset, pos))) == q, "L7 | spot quantity"
            assert F(self.book.balance(acc.spot_cost(asset, pos))) == cost, "L7 | spot cost"
        for asset, (q, cost) in self.o.dust.items():
            assert F(self.book.balance(acc.dust(asset))) == q, "L7 | dust"
            assert F(self.book.balance(acc.dust_cost(asset))) == cost, "L7 | dust cost"

    @invariant()
    def the_daily_result_adds_up(self) -> None:
        if not self.days:
            return
        labels = {label for label, _ in self.book.res_day}
        valuations = {d: {label: D(i) for i, label in enumerate(sorted(labels))} for d in self.days}
        for label in labels:
            holds("L9", self.book, label, self.days, valuations)
            if len(self.days) > 1:
                start = valuations[self.days[0]].get(label, D(0))
                holds("L9", self.book, label, self.days[1:], valuations, start)
            pnl = pnl_diario(self.book, self.days, valuations)
            total = sum((pnl[(label, d)] for d in self.days), D(0))
            final = valuations[self.days[-1]].get(label, D(0))
            assert total == self.book.res.get(label, D(0)) + final, f"L9 | {label}"
        pnl = pnl_diario(self.book, self.days, valuations)
        previous = D(0)
        for d in self.days:
            day_total = sum((pnl[(label, d)] for label in labels), D(0))
            e_neta = res_through(self.book, d) + sum(valuations[d].values(), D(0))
            assert day_total == e_neta - previous, f"L9 | {d}"
            previous = e_neta

    def teardown(self) -> None:
        if self.records:
            result = reconciliar(stored(r, r.request) for r in self.records)
            assert result.consistente, f"L15 | {result}"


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

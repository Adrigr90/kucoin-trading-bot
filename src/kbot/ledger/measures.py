"""What is derived from the book (02 §5.2, §5.6 and §5.8.5): Res, the market equity in
its two forms, the daily result and the views the risk snapshot of F4 needs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from kbot.core.decimal import accounting
from kbot.ledger import accounts as acc
from kbot.ledger.accounts import RESULT, Kind
from kbot.ledger.book import ZERO, Book


class MeasureError(ValueError):
    """A measure that cannot be computed, or an identity that does not hold."""


def res(book: Book) -> Decimal:
    """Res, with gains positive: minus the balance of the result accounts (§5.2)."""
    with accounting():
        return -sum((v for a, v in book.balances.items() if a.kind in RESULT), ZERO)


def deficit(book: Book) -> Decimal:
    return -book.balance(acc.DEFICIT)


def _check_labels(book: Book) -> None:
    with accounting():
        total = sum(book.res.values(), ZERO)
        if total != res(book):
            raise MeasureError(f"Res by label {total} is not Res {res(book)}")


@dataclass(frozen=True, slots=True)
class Equity:
    by_result: Decimal  # 10,000 + Res + Σ_A(q_A P_A - cost_A) + Σ_p U_p
    direct: Decimal  # cash_free + Σ reserved + Σ_A q_A P_A + Σ_p (M + U) - deficit


def unrealized(book: Book, position: str, mark: Decimal) -> Decimal:
    """U = d (N_ab m P_mark - K_ab), without dividing by the mean price (§5.8.4)."""
    memory = book.futures[position]
    with accounting():
        return memory.direction * (memory.contracts * memory.multiplier * mark - memory.notional)


def equity(book: Book, capital: Decimal, bids: Mapping[str, Decimal], marks: Mapping[str, Decimal]) -> Equity:
    """The market equity in its two forms, which must be exactly equal (§5.8.5).

    ``bids`` by asset A, ``marks`` by Futures symbol. In the first form the cost of A is
    the ``spot_cost`` of its positions plus ``dust_cost:A``, because q_A includes the dust.
    """
    with accounting():
        quantity: dict[str, Decimal] = {}
        cost: dict[str, Decimal] = {}
        cash = margin_and_u = ZERO
        for account, value in book.balances.items():
            if account.kind in (Kind.SPOT_QTY, Kind.DUST):
                quantity[account.asset] = quantity.get(account.asset, ZERO) + value  # type: ignore[index]
            elif account.kind in (Kind.SPOT_COST, Kind.DUST_COST):
                cost[account.asset] = cost.get(account.asset, ZERO) + value  # type: ignore[index]
            elif account.kind in (Kind.CASH_FREE, Kind.CASH_RESERVED):
                cash += value
            elif account.kind is Kind.FUTURES_MARGIN and account.position in book.futures:
                margin_and_u += value
        u_total = ZERO
        for position, memory in book.futures.items():
            if memory.symbol not in marks:
                raise MeasureError(f"no mark for {memory.symbol}")
            u_total += unrealized(book, position, marks[memory.symbol])
        inventory = ZERO
        for asset, q in quantity.items():
            if q == 0:
                continue
            if asset not in bids:
                raise MeasureError(f"no bid for {asset}")
            inventory += q * bids[asset]
        by_result = capital + res(book) + inventory - sum(cost.values(), ZERO) + u_total
        direct = cash + inventory + margin_and_u + u_total - deficit(book)
        return Equity(by_result, direct)


def check_equity(book: Book, capital: Decimal, bids: Mapping[str, Decimal], marks: Mapping[str, Decimal]) -> Decimal:
    """The market equity, or ``MeasureError`` if its two forms differ: the book is ``invalida``."""
    _check_labels(book)
    value = equity(book, capital, bids, marks)
    if value.by_result != value.direct:
        raise MeasureError(f"the two forms of the equity differ: {value.by_result} and {value.direct}")
    return value.direct


def pnl_diario(
    book: Book,
    days: list[date],
    valuations: Mapping[date, Mapping[str, Decimal]],
) -> dict[tuple[str, date], Decimal]:
    """PnL_{p,d} = ΔRes_{p,d} + ΔV_{p,d} (§5.6) for each label and day of ``days``, in order.

    ``valuations[d][label]`` is V at the cut of day d (0 when the label has no value then);
    the cut before the first day has V = 0 for every label.
    """
    out: dict[tuple[str, date], Decimal] = {}
    labels = {label for label, _ in book.res_day} | {
        label for cut in valuations.values() for label in cut
    }
    with accounting():
        for label in sorted(labels):
            previous = ZERO
            for day in days:
                now = valuations.get(day, {}).get(label, ZERO)
                out[(label, day)] = book.res_day.get((label, day), ZERO) + now - previous
                previous = now
    return out


@dataclass(frozen=True, slots=True)
class Views:
    """The ledger side of the risk snapshot (§6.9.2); the rest comes from F5-E5."""

    cash_free: Decimal
    deficit: Decimal
    spot: Mapping[str, tuple[str, Decimal, Decimal]]  # position -> (asset, q, spot_cost)
    futures: Mapping[str, tuple[int, Decimal, Decimal]]  # position -> (N_ab, K_ab, M_act)
    dust: Mapping[str, tuple[Decimal, Decimal]]  # asset -> (q_dust, dust_cost)
    reserved: Mapping[str, Decimal]  # order -> cash_reserved


def views(book: Book) -> Views:
    spot: dict[str, tuple[str, Decimal, Decimal]] = {}
    dust: dict[str, tuple[Decimal, Decimal]] = {}
    reserved: dict[str, Decimal] = {}
    for account, value in sorted(book.balances.items()):
        if account in book.closed:
            continue
        if account.kind is Kind.SPOT_QTY and value != 0:
            assert account.asset is not None and account.position is not None
            cost = book.balance(acc.spot_cost(account.asset, account.position))
            spot[account.position] = (account.asset, value, cost)
        elif account.kind is Kind.DUST and value != 0:
            assert account.asset is not None
            dust[account.asset] = (value, book.balance(acc.dust_cost(account.asset)))
        elif account.kind is Kind.CASH_RESERVED:
            assert account.order is not None
            reserved[account.order] = value
    futures = {
        position: (m.contracts, m.notional, book.balance(acc.margin(position)))
        for position, m in book.futures.items()
    }
    return Views(
        cash_free=book.balance(acc.CASH_FREE),
        deficit=deficit(book),
        spot=spot,
        futures=futures,
        dust=dust,
        reserved=reserved,
    )
